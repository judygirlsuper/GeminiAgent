"""独立于 stdio MCP 客户端的本地任务托管守护进程（Unix Domain Socket 0600）。

为什么需要独立托管进程：
- MCP 客户端（Antigravity / Codex / Claude Code / Cursor）随时可能断开、重启或关闭 stdio；
- 由独立 Daemon 统一持有唯一 TaskScheduler 与单一串行 AX 执行队列，客户端断连后正在跑的
  Gemini 任务仍受正常托管、持续监控、导出 Worktree 补丁并冻结不可变快照，彻底避免孤儿任务与重复执行。
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import math
import os
import secrets
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Optional, TextIO

from gemini_agent.config import AgentConfig, atomic_write_bytes, atomic_write_json, canonical_path, ensure_private_dir
from gemini_agent.models import ExitCode, IsolationMode, ToolApprovalMode
from gemini_agent.scheduler import TaskScheduler, normalize_slot_prefix
from gemini_agent.win_compat import (
    IS_WINDOWS,
    acquire_file_lock,
    detached_popen_kwargs,
    exclusive_file_lock,
    is_pid_alive,
    is_reparse_point_path,
    release_file_lock,
)

if IS_WINDOWS:
    from gemini_agent.win_compat import (
        verify_win_private_path,
        win_open_locked_instance_file,
        win_read_private_file_bytes,
    )

# 调大已认证连接的 StreamReader 读取上限至 16 MiB（避免 Python 3.9 默认 64 KiB 上限在长任务书时崩溃）
MAX_IPC_LINE_BYTES = 16 * 1024 * 1024
MAX_UNAUTH_CLIENTS = 16
MAX_UNAUTH_LINE_BYTES = 4096
AUTH_TIMEOUT_SEC = 5.0
WIN_ENDPOINT_PROTOCOL_VERSION = 2


class LegacyDaemonRunningError(RuntimeError):
    """检测到协议版本不兼容的守护进程仍持有单实例锁运行时抛出（绝不向未认证监听者发送令牌或擅自中断在途任务）。"""

    def __init__(self, pid: int, endpoint: dict[str, Any], state_dir: str = ""):
        pv = endpoint.get("protocol_version", 1)
        loc = f" at {state_dir}" if state_dir else ""
        super().__init__(
            f"Incompatible GeminiAgent daemon (protocol_version={pv}, pid={pid}) is holding state lock{loc}; "
            f"wait for active tasks/idle timeout or stop pid {pid} and retry."
        )
        self.pid = pid
        self.endpoint = endpoint


def _compute_daemon_server_proof(token: str, client_nonce: str, server_nonce: str, pid: int) -> str:
    msg = f"ga-server-v1:{client_nonce}:{server_nonce}:{pid}".encode("utf-8")
    return hmac.new(token.encode("utf-8"), msg, hashlib.sha256).hexdigest()


def _compute_daemon_client_proof(token: str, client_nonce: str, server_nonce: str, pid: int) -> str:
    msg = f"ga-client-v1:{client_nonce}:{server_nonce}:{pid}".encode("utf-8")
    return hmac.new(token.encode("utf-8"), msg, hashlib.sha256).hexdigest()


def _strict_json_loads(raw: str) -> Any:
    """严格 JSON 解析：禁止 NaN/Infinity/1e309 溢出非有限浮点，拒绝同对象重复键。"""
    def _reject_constant(val: str) -> Any:
        raise ValueError(f"JSON 不允许非标准常量：{val}")

    def _finite_float(s: str) -> float:
        v = float(s)
        if not math.isfinite(v):
            raise ValueError(f"JSON 不允许非有限浮点值：{s}")
        return v

    def _no_dup_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for k, v in pairs:
            if k in out:
                raise ValueError(f"JSON 对象存在重复键：{k}")
            out[k] = v
        return out

    return json.loads(
        raw,
        parse_constant=_reject_constant,
        parse_float=_finite_float,
        object_pairs_hook=_no_dup_pairs,
    )


class SupervisorDaemon:
    """单用户本机任务托管守护进程（flock 单实例排他锁 + inode 归属安全清理）。"""

    def __init__(self, config: AgentConfig, *, scheduler: Optional[TaskScheduler] = None):
        self.config = config
        self.config.ensure_dirs()
        self.scheduler = scheduler or TaskScheduler(config)
        self._server: Optional[asyncio.AbstractServer] = None
        # Python 3.9 兼容：不在 __init__ 中绑定事件循环，改为运行中事件循环内惰性创建
        self._stop_event: Optional[asyncio.Event] = None
        self._stop_event_loop: Optional[asyncio.AbstractEventLoop] = None
        self._lock_file: Optional[TextIO] = None
        self._bound_sock_stat: Optional[tuple[int, int]] = None
        self._auth_token: str = ""
        self._bound_port: int = 0
        self._last_activity_mono: float = time.monotonic()
        self._active_rpc_clients: int = 0
        self._unauthenticated_clients: int = 0
        self._idle_watch_task: Optional[asyncio.Task[None]] = None

    def _get_stop_event(self) -> asyncio.Event:
        loop = asyncio.get_running_loop()
        if self._stop_event is None or self._stop_event_loop is not loop:
            self._stop_event = asyncio.Event()
            self._stop_event_loop = loop
        return self._stop_event

    def _acquire_instance_lock(self) -> None:
        ensure_private_dir(self.config.state_dir, 0o700)
        lock_path = self.config.daemon_lock_path
        if IS_WINDOWS:
            try:
                lf = win_open_locked_instance_file(lock_path, non_blocking=True, restrict_acl=True)
            except BlockingIOError as exc:
                raise RuntimeError(f"同状态目录已有另一守护进程实例正在运行（lock={lock_path}）") from exc
            try:
                lf.seek(0)
                lf.truncate()
                lf.write(f"{os.getpid()}\n")
                lf.flush()
            except BaseException:
                try:
                    release_file_lock(lf)
                except OSError:
                    pass
                lf.close()
                raise
            self._lock_file = lf
            return
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
        os.chmod(lock_path, 0o600)
        lf = os.fdopen(fd, "r+", encoding="utf-8")
        try:
            acquire_file_lock(lf, non_blocking=True)
            # 校验已加锁 FD 与当前路径 inode 一致，防锁文件被替换后形成双实例！
            st_fd = os.fstat(lf.fileno())
            st_path = os.lstat(str(lock_path))
            if (st_fd.st_dev, st_fd.st_ino) != (st_path.st_dev, st_path.st_ino):
                raise RuntimeError(f"锁文件 inode 已被替换，拒绝启动双实例（lock={lock_path}）")
        except BlockingIOError as exc:
            lf.close()
            raise RuntimeError(f"同状态目录已有另一守护进程实例正在运行（lock={lock_path}）") from exc
        except BaseException:
            lf.close()
            raise
        lf.seek(0)
        lf.truncate()
        lf.write(f"{os.getpid()}\n")
        lf.flush()
        self._lock_file = lf

    @staticmethod
    def _is_socket_alive(sock_path: Path) -> bool:
        if IS_WINDOWS:
            return False
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(0.5)
        try:
            s.connect(str(sock_path))
            return True
        except OSError:
            return False
        finally:
            try:
                s.close()
            except OSError:
                pass

    def _release_instance_lock(self) -> None:
        if self._lock_file is not None:
            try:
                release_file_lock(self._lock_file)
            except OSError:
                pass
            try:
                self._lock_file.close()
            except OSError:
                pass
            self._lock_file = None

    async def start(self) -> None:
        self._get_stop_event()
        self._acquire_instance_lock()
        try:
            if IS_WINDOWS:
                await self.scheduler.startup()
                self._auth_token = secrets.token_hex(32)
                self._server = await asyncio.start_server(
                    self._handle_client,
                    host="127.0.0.1",
                    port=0,
                    limit=MAX_UNAUTH_LINE_BYTES,
                )
                sockets = self._server.sockets or []
                if not sockets:
                    raise RuntimeError("Windows loopback IPC server failed to bind a local port")
                self._bound_port = int(sockets[0].getsockname()[1])
                atomic_write_json(
                    self.config.daemon_endpoint_path,
                    {
                        "protocol_version": WIN_ENDPOINT_PROTOCOL_VERSION,
                        "host": "127.0.0.1",
                        "port": self._bound_port,
                        "token": self._auth_token,
                        "pid": os.getpid(),
                        "state_dir": canonical_path(self.config.state_dir),
                    },
                    mode=0o600,
                    private_parent=True,
                )
            else:
                sock_path = self.config.socket_path
                if sock_path.exists() or sock_path.is_symlink():
                    # 双保险：即便锁文件曾被外部删改，若现有 socket 仍有活实例监听则绝不 unlink 覆盖！
                    if not sock_path.is_symlink() and self._is_socket_alive(sock_path):
                        raise RuntimeError(f"检测到已有活跃守护进程监听 {sock_path}，拒绝覆盖启动双实例")
                    sock_path.unlink()
                await self.scheduler.startup()
                old_umask = os.umask(0o177)
                try:
                    self._server = await asyncio.start_unix_server(
                        self._handle_client,
                        path=str(sock_path),
                        limit=MAX_IPC_LINE_BYTES,
                    )
                finally:
                    os.umask(old_umask)
                # fail-closed：私有 socket 权限设置与验证失败则拒绝启动
                os.chmod(sock_path, 0o600)
                st = os.lstat(str(sock_path))
                if (st.st_mode & 0o077) != 0:
                    raise PermissionError(f"socket 权限非私有：{oct(st.st_mode & 0o777)}")
                self._bound_sock_stat = (st.st_dev, st.st_ino)
            atomic_write_bytes(
                self.config.daemon_pid_path,
                f"{os.getpid()}\n".encode("utf-8"),
                mode=0o600,
                private_parent=True,
            )
            self._last_activity_mono = time.monotonic()
            idle_sec = float(getattr(self.config, "daemon_idle_timeout_sec", 900.0) or 0.0)
            if idle_sec > 0.0:
                self._idle_watch_task = asyncio.create_task(
                    self._idle_watchdog_loop(),
                    name="daemon-idle-watchdog",
                )
        except BaseException:
            if self._server is not None:
                self._server.close()
                try:
                    await self._server.wait_closed()
                except Exception:
                    pass
                self._server = None
            self._release_instance_lock()
            raise

    async def serve_forever(self) -> None:
        loop = asyncio.get_running_loop()
        stop_ev = self._get_stop_event()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, stop_ev.set)
            except NotImplementedError:
                pass
        await self.start()
        try:
            await stop_ev.wait()
        finally:
            await self.stop()

    def _is_idle(self) -> bool:
        if self._active_rpc_clients > 0:
            return False
        if (
            self.scheduler._running_coros
            or self.scheduler._inflight_submits
            or self.scheduler._orphan_cleanup_tasks
        ):
            return False
        try:
            active_tasks = self.scheduler.store.list_tasks(
                caller_id=None,
                allow_all_callers=True,
                include_terminal=False,
                limit=1,
            )
            if active_tasks:
                return False
        except Exception:
            return False
        return True

    async def _idle_watchdog_loop(self) -> None:
        timeout_sec = float(getattr(self.config, "daemon_idle_timeout_sec", 900.0) or 0.0)
        if timeout_sec <= 0.0:
            return
        check_interval = min(5.0, max(0.05, timeout_sec / 4.0))
        stop_ev = self._get_stop_event()
        while not stop_ev.is_set():
            try:
                await asyncio.wait_for(stop_ev.wait(), timeout=check_interval)
                return
            except asyncio.TimeoutError:
                pass
            if not self._is_idle():
                self._last_activity_mono = time.monotonic()
                continue
            if (time.monotonic() - self._last_activity_mono) >= timeout_sec:
                stop_ev.set()
                return

    def _cleanup_endpoint_and_pid_files(self) -> None:
        if IS_WINDOWS:
            ep_path = self.config.daemon_endpoint_path
            try:
                if ep_path.is_file() and not is_reparse_point_path(ep_path):
                    ep = json.loads(ep_path.read_text(encoding="utf-8"))
                    if isinstance(ep, dict) and ep.get("pid") == os.getpid():
                        ep_path.unlink()
            except (OSError, ValueError):
                pass
        else:
            # 仅当当前 socket 的 (st_dev, st_ino) 确属本实例绑定时才删除，绝不误删新实例 socket！
            sock_path = self.config.socket_path
            if self._bound_sock_stat is not None:
                try:
                    st = os.lstat(str(sock_path))
                    if (st.st_dev, st.st_ino) == self._bound_sock_stat:
                        sock_path.unlink()
                except OSError:
                    pass
                self._bound_sock_stat = None
        pid_path = self.config.daemon_pid_path
        try:
            if pid_path.is_file() and not is_reparse_point_path(pid_path) and pid_path.read_text(encoding="utf-8").strip() == str(os.getpid()):
                pid_path.unlink()
        except OSError:
            pass

    async def stop(self) -> None:
        if self._idle_watch_task is not None:
            self._idle_watch_task.cancel()
            try:
                await self._idle_watch_task
            except (asyncio.CancelledError, Exception):
                pass
            self._idle_watch_task = None
        # 先移除端点与 PID 文件再释放监听端口，彻底消除端口关闭后被其他本地进程复用并误连的窗口
        self._cleanup_endpoint_and_pid_files()
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None
        await self.scheduler.shutdown()
        self._cleanup_endpoint_and_pid_files()
        self._release_instance_lock()

    async def _handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if IS_WINDOWS and self._unauthenticated_clients >= MAX_UNAUTH_CLIENTS:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass
            return

        authenticated = not IS_WINDOWS
        if authenticated:
            self._active_rpc_clients += 1
            self._last_activity_mono = time.monotonic()
        else:
            self._unauthenticated_clients += 1

        try:
            if not authenticated:
                auth_deadline = time.monotonic() + AUTH_TIMEOUT_SEC
                pending_challenge: Optional[tuple[str, str]] = None
                for _frame_idx in range(2):
                    rem = auth_deadline - time.monotonic()
                    if rem <= 0.0:
                        return
                    try:
                        raw = await asyncio.wait_for(reader.readline(), timeout=rem)
                    except (asyncio.TimeoutError, ValueError):
                        resp = {"ok": False, "code": int(ExitCode.INVALID_ARGS), "error": "Pre-auth handshake timed out or exceeded size limit."}
                        writer.write((json.dumps(resp, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8"))
                        await writer.drain()
                        return
                    if not raw:
                        return
                    if len(raw) > MAX_UNAUTH_LINE_BYTES:
                        resp = {"ok": False, "code": int(ExitCode.INVALID_ARGS), "error": "Pre-auth frame too large."}
                        writer.write((json.dumps(resp, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8"))
                        await writer.drain()
                        return
                    try:
                        req = _strict_json_loads(raw.decode("utf-8"))
                        if not isinstance(req, dict):
                            raise ValueError("Request must be a JSON object.")
                    except Exception as exc:
                        resp = {"ok": False, "code": int(ExitCode.INVALID_ARGS), "error": f"Invalid RPC request: {exc}"}
                        writer.write((json.dumps(resp, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8"))
                        await writer.drain()
                        return

                    m_name = req.get("method")
                    if m_name == "__hello__":
                        c_nonce = req.get("client_nonce")
                        if pending_challenge is not None or not isinstance(c_nonce, str) or not (16 <= len(c_nonce) <= 128):
                            resp = {"ok": False, "code": int(ExitCode.INVALID_ARGS), "error": "Invalid __hello__ handshake."}
                            writer.write((json.dumps(resp, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8"))
                            await writer.drain()
                            return
                        s_nonce = secrets.token_hex(16)
                        s_proof = _compute_daemon_server_proof(self._auth_token, c_nonce, s_nonce, os.getpid())
                        pending_challenge = (c_nonce, s_nonce)
                        hello_resp = {
                            "ok": True,
                            "code": 0,
                            "pid": os.getpid(),
                            "server_nonce": s_nonce,
                            "server_proof": s_proof,
                        }
                        writer.write((json.dumps(hello_resp, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8"))
                        await writer.drain()
                        continue

                    if m_name == "__auth__":
                        c_proof = req.get("client_proof")
                        if (
                            pending_challenge is None
                            or not isinstance(c_proof, str)
                            or not self._auth_token
                            or not hmac.compare_digest(
                                c_proof,
                                _compute_daemon_client_proof(
                                    self._auth_token,
                                    pending_challenge[0],
                                    pending_challenge[1],
                                    os.getpid(),
                                ),
                            )
                        ):
                            resp = {"ok": False, "code": int(ExitCode.CALLER_FORBIDDEN), "error": "Invalid daemon client_proof."}
                            writer.write((json.dumps(resp, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8"))
                            await writer.drain()
                            return
                        self._unauthenticated_clients = max(0, self._unauthenticated_clients - 1)
                        authenticated = True
                        self._active_rpc_clients += 1
                        self._last_activity_mono = time.monotonic()
                        if hasattr(reader, "_limit"):
                            reader._limit = MAX_IPC_LINE_BYTES  # type: ignore[attr-defined]
                        writer.write((json.dumps({"ok": True, "code": 0}, ensure_ascii=False) + "\n").encode("utf-8"))
                        await writer.drain()
                        break

                    # 兼容直接单帧携带 auth_token 的短请求（认证失败立即断开连接）
                    supplied = req.get("auth_token")
                    if (
                        pending_challenge is not None
                        or not isinstance(supplied, str)
                        or not self._auth_token
                        or not hmac.compare_digest(supplied, self._auth_token)
                    ):
                        resp = {"ok": False, "code": int(ExitCode.CALLER_FORBIDDEN), "error": "Invalid or missing daemon auth_token."}
                        writer.write((json.dumps(resp, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8"))
                        await writer.drain()
                        return
                    self._unauthenticated_clients = max(0, self._unauthenticated_clients - 1)
                    authenticated = True
                    self._active_rpc_clients += 1
                    self._last_activity_mono = time.monotonic()
                    if hasattr(reader, "_limit"):
                        reader._limit = MAX_IPC_LINE_BYTES  # type: ignore[attr-defined]
                    resp = await self._dispatch_rpc(req)
                    self._last_activity_mono = time.monotonic()
                    writer.write((json.dumps(resp, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8"))
                    await writer.drain()
                    break

                if not authenticated:
                    return

            while True:
                try:
                    raw = await reader.readline()
                except ValueError as exc:
                    resp = {"ok": False, "code": int(ExitCode.INVALID_ARGS), "error": f"IPC message too large or read failed: {exc}"}
                    writer.write((json.dumps(resp, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8"))
                    await writer.drain()
                    break
                if not raw:
                    break
                self._last_activity_mono = time.monotonic()
                try:
                    req = _strict_json_loads(raw.decode("utf-8"))
                    if not isinstance(req, dict):
                        raise ValueError("Request must be a JSON object.")
                except Exception as exc:
                    resp = {"ok": False, "code": int(ExitCode.INVALID_ARGS), "error": f"Invalid RPC request: {exc}"}
                else:
                    resp = await self._dispatch_rpc(req)
                self._last_activity_mono = time.monotonic()
                writer.write((json.dumps(resp, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8"))
                await writer.drain()
        except (ConnectionResetError, BrokenPipeError):
            pass
        finally:
            if authenticated:
                self._active_rpc_clients = max(0, self._active_rpc_clients - 1)
                self._last_activity_mono = time.monotonic()
            else:
                self._unauthenticated_clients = max(0, self._unauthenticated_clients - 1)
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass

    async def _dispatch_rpc(self, req: dict[str, Any]) -> dict[str, Any]:
        method = str(req.get("method") or "")
        raw_params = req.get("params")
        if raw_params is None:
            params: dict[str, Any] = {}
        elif isinstance(raw_params, dict):
            params = raw_params
        else:
            return {"ok": False, "code": int(ExitCode.INVALID_ARGS), "error": "params must be an object or null."}
        caller_id = str(params.get("caller_id") or "default").strip() or "default"
        if caller_id == "*":
            return {"ok": False, "code": int(ExitCode.CALLER_FORBIDDEN), "error": "Wildcard caller_id='*' is forbidden."}

        try:
            if method == "ping":
                return {"ok": True, "code": 0, "pid": os.getpid(), "state_dir": str(self.config.state_dir)}

            if method == "shutdown":
                self._get_stop_event().set()
                return {"ok": True, "code": 0, "message": "daemon_stopping"}

            if method == "submit":
                iso_raw = str(params.get("isolation") or IsolationMode.NONE.value)
                try:
                    iso = IsolationMode(iso_raw)
                except ValueError:
                    return {"ok": False, "code": int(ExitCode.INVALID_ARGS), "error": f"Invalid isolation mode: {iso_raw}"}
                raw_prefix = params.get("slot_prefix", "")
                try:
                    slot_prefix = normalize_slot_prefix(raw_prefix) if raw_prefix != "" else ""
                except ValueError as exc:
                    return {"ok": False, "code": int(ExitCode.INVALID_ARGS), "error": str(exc)}
                return await self.scheduler.submit_task(
                    project_dir=str(params.get("project_dir") or ""),
                    brief_text=str(params.get("brief_text") or ""),
                    caller_id=caller_id,
                    client_name=str(params.get("client_name") or ""),
                    slot_prefix=slot_prefix,
                    client_request_id=str(params.get("client_request_id") or ""),
                    timeout_sec=params.get("timeout_sec"),
                    reserve_sec=params.get("reserve_sec"),
                    isolation=iso,
                    allow_dirty_base=bool(params.get("allow_dirty_base", False)),
                    followup_conv_id=str(params.get("conv_id") or ""),
                    parent_task_id=str(params.get("parent_task_id") or ""),
                    auto_cleanup_worktree=bool(params.get("auto_cleanup_worktree", True)),
                    enable_quality_gate=bool(params.get("enable_quality_gate", False)),
                )

            if method == "wait_task":
                tid = str(params.get("task_id") or "")
                raw_to = params.get("timeout_sec")
                wait_to = float(raw_to) if raw_to is not None else None
                stop_on_wait = bool(params.get("stop_on_waiting_approval", False))
                rec = await self.scheduler.wait_task(
                    tid,
                    caller_id=caller_id,
                    timeout_sec=wait_to,
                    stop_on_waiting_approval=stop_on_wait,
                )
                if rec is None:
                    return {"ok": False, "code": int(ExitCode.INVALID_ARGS), "error": f"Task not found or permission denied: {tid}"}
                return {"ok": True, "code": 0, "completed": rec.state.is_terminal, "task": rec.to_dict()}

            if method == "get_task":
                return self.scheduler.get_task_view(str(params.get("task_id") or ""), caller_id=caller_id)

            if method == "get_result":
                return await self.scheduler.get_result_page_async(
                    str(params.get("task_id") or ""),
                    caller_id=caller_id,
                    offset_chars=int(params.get("offset_chars") or 0),
                    max_chars=int(params.get("max_chars") or 32768),
                    include_patch=bool(params.get("include_patch", False)),
                    patch_offset_chars=(
                        int(params["patch_offset_chars"])
                        if params.get("patch_offset_chars") is not None
                        else None
                    ),
                )

            if method == "cancel":
                return await self.scheduler.cancel_task(
                    str(params.get("task_id") or ""),
                    caller_id=caller_id,
                    client_request_id=str(params.get("client_request_id") or ""),
                )

            if method == "list_tasks":
                tasks = self.scheduler.store.list_tasks(
                    caller_id=caller_id,
                    allow_all_callers=False,
                    include_terminal=bool(params.get("include_terminal", False)),
                    limit=int(params.get("limit") or 50),
                )
                return {"ok": True, "code": 0, "tasks": [t.to_dict() for t in tasks]}

            if method == "admin_list_tasks":
                tasks = self.scheduler.store.list_tasks(
                    caller_id=None,
                    allow_all_callers=True,
                    include_terminal=bool(params.get("include_terminal", False)),
                    limit=int(params.get("limit") or 50),
                )
                return {"ok": True, "code": 0, "tasks": [t.to_dict() for t in tasks]}

            if method == "prepare_pool":
                return await self.scheduler.prepare_pool(
                    project_dir=str(params.get("project_dir") or ""),
                    count=int(params.get("count") or 1),
                    name=str(params.get("name") or ""),
                    caller_id=caller_id,
                    client_name=str(params.get("client_name") or ""),
                    host_override=str(params.get("host") or ""),
                )

            if method == "rename_slot":
                return await self.scheduler.rename_slot(
                    conv_id=str(params.get("conv_id") or ""),
                    name=str(params.get("name") or ""),
                    account_alias=str(params.get("account_alias") or ""),
                )

            if method == "pool_status":
                self.scheduler.store.release_expired_reservations()
                slots = self.scheduler.store.list_slots(
                    account_alias=params.get("account_alias"),
                    canonical_project=params.get("project_dir"),
                )
                return {"ok": True, "code": 0, "slots": [s.to_dict() for s in slots]}

            if method == "reset_quarantine":
                ok = self.scheduler.store.reset_quarantined_slot(
                    str(params.get("account_alias") or ""),
                    str(params.get("conv_id") or ""),
                )
                return {
                    "ok": ok,
                    "code": 0 if ok else int(ExitCode.INVALID_ARGS),
                    "message": "Slot unquarantined and marked available." if ok else "No matching quarantined slot found.",
                    **({} if ok else {"error": "No matching quarantined slot found."}),
                }

            if method == "policy_get":
                pol = self.scheduler.policy_store.get_policy(str(params.get("project_dir") or ""))
                return {"ok": True, "code": 0, "policy": pol.to_dict()}

            if method == "policy_set":
                mode = ToolApprovalMode(str(params.get("mode") or ToolApprovalMode.MANUAL.value))
                pol = self.scheduler.policy_store.set_policy(
                    str(params.get("project_dir") or ""),
                    mode,
                    params.get("allowed_tools"),
                    force_allow_unsafe=bool(params.get("force_allow_unsafe", False)),
                )
                return {"ok": True, "code": 0, "policy": pol.to_dict()}

            if method == "guardrails_status":
                gd = self.scheduler.store.check_guardrails(self.config.guardrails)
                return {"ok": True, "code": 0, "allowed": gd.allowed, "reason": gd.reason, "guardrails": gd.snapshot, "state": self.scheduler.store.get_guardrail_state()}

            if method == "guardrails_reset":
                self.scheduler.store.reset_circuit_breaker()
                return {"ok": True, "code": 0, "message": "Safety circuit breaker reset."}

            if method == "doctor":
                res = await self.scheduler.doctor()
                res["code"] = 0 if res.get("ok") else 1
                return res

            return {"ok": False, "code": int(ExitCode.INVALID_ARGS), "error": f"Unknown RPC method: {method}"}
        except ValueError as exc:
            return {"ok": False, "code": int(ExitCode.INVALID_ARGS), "error": str(exc)}
        except Exception as exc:
            return {"ok": False, "code": int(ExitCode.INTERNAL_ERROR), "error": f"Daemon execution error: {exc}"}


def _detect_outermost_host_app() -> str:
    """在拉起脱离会话的后台 Daemon 前记录当前责任宿主 .app 名称，防止 Daemon 被 PID 1 收养后退化为 Python.app。"""
    existing = os.environ.get("GEMINI_AGENT_HOST_APP", "").strip()
    if existing and not existing.lower().startswith("python"):
        return existing
    if sys.platform != "darwin":
        return ""
    try:
        res = subprocess.run(
            ["/bin/ps", "-ax", "-o", "pid=,ppid=,comm="],
            capture_output=True,
            text=True,
            timeout=2.0,
        )
        if res.returncode != 0:
            return ""
        table: dict[int, tuple[int, str]] = {}
        for line in res.stdout.splitlines():
            parts = line.strip().split(None, 2)
            if len(parts) == 3:
                try:
                    table[int(parts[0])] = (int(parts[1]), parts[2])
                except ValueError:
                    pass
        cur = os.getppid()
        outer = ""
        for _ in range(16):
            info = table.get(cur)
            if not info or cur <= 1:
                break
            ppid, comm = info
            idx = comm.find(".app/")
            if idx != -1:
                app_name = Path(comm[: idx + 4]).name
                if app_name and not app_name.lower().startswith("python"):
                    outer = app_name
            if ppid == cur or ppid <= 1:
                break
            cur = ppid
        return outer
    except Exception:
        return ""


class DaemonClient:
    """CLI 与 MCP Server 复用的轻量异步 IPC 客户端（POSIX UDS / Windows loopback+token）。"""

    def __init__(self, config: AgentConfig):
        self.config = config

    def _read_win_endpoint(self) -> Optional[dict[str, Any]]:
        ep_path = self.config.daemon_endpoint_path
        if not ep_path.exists() and not is_reparse_point_path(ep_path):
            return None
        try:
            raw_bytes = win_read_private_file_bytes(ep_path, max_bytes=65536)
            data = json.loads(raw_bytes.decode("utf-8"))
        except Exception:
            return None
        if not isinstance(data, dict):
            return None
        if data.get("host") != "127.0.0.1":
            return None
        port = data.get("port")
        token = data.get("token")
        pid = data.get("pid")
        if isinstance(port, bool) or not isinstance(port, int) or port <= 0 or port > 65535:
            return None
        if not isinstance(token, str) or len(token) < 32:
            return None
        if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0 or not is_pid_alive(pid):
            return None
        ep_state = data.get("state_dir")
        if ep_state is not None:
            try:
                if os.path.normcase(canonical_path(str(ep_state))) != os.path.normcase(canonical_path(self.config.state_dir)):
                    return None
            except Exception:
                return None
        return data

    async def _handle_incompatible_win_endpoint(self, ep: dict[str, Any]) -> None:
        """安全处理 protocol_version 不匹配的端点文件：
        - 绝不向未经 v2 __hello__ HMAC 身份证明的监听者发送 auth_token 或 shutdown；
        - 始终先获取单实例 daemon.lock（由 OPEN_ALWAYS 原子创建或锁定，禁止无锁删除），并在持锁后复检端点仍不兼容才删除；
        - 若 daemon.lock 被占用，先短暂轮询等待新进程写完 v2 端点；仍不兼容则抛出 LegacyDaemonRunningError 交由用户决策。
        """
        ep_path = self.config.daemon_endpoint_path
        lock_path = self.config.daemon_lock_path
        try:
            self.config.ensure_dirs()
        except PermissionError:
            raise
        except OSError:
            raise LegacyDaemonRunningError(int(ep["pid"]), ep, str(self.config.state_dir))

        try:
            with exclusive_file_lock(lock_path, non_blocking=True):
                cur_locked_ep = self._read_win_endpoint()
                if cur_locked_ep is None or cur_locked_ep.get("protocol_version") != WIN_ENDPOINT_PROTOCOL_VERSION:
                    try:
                        ep_path.unlink(missing_ok=True)
                    except OSError:
                        pass
                return
        except BlockingIOError:
            pass
        except PermissionError:
            raise
        except OSError:
            raise LegacyDaemonRunningError(int(ep["pid"]), ep, str(self.config.state_dir))

        deadline = time.monotonic() + 0.6
        while time.monotonic() < deadline:
            cur_ep = self._read_win_endpoint()
            if cur_ep is None:
                return
            if cur_ep.get("protocol_version") == WIN_ENDPOINT_PROTOCOL_VERSION:
                return
            await asyncio.sleep(0.05)
        raise LegacyDaemonRunningError(int(ep["pid"]), ep, str(self.config.state_dir))

    async def ping(self, timeout_sec: float = 2.0) -> Optional[dict[str, Any]]:
        expected_pid: Optional[int] = None
        if IS_WINDOWS:
            ep = self._read_win_endpoint()
            if ep is None:
                return None
            if ep.get("protocol_version") != WIN_ENDPOINT_PROTOCOL_VERSION:
                return None
            expected_pid = int(ep["pid"])
        elif not self.config.socket_path.exists():
            return None
        try:
            resp = await self.call("ping", {}, timeout_sec=timeout_sec, auto_start=False)
        except PermissionError:
            raise
        except Exception:
            return None
        if not isinstance(resp, dict) or resp.get("ok") is not True:
            return None
        r_pid = resp.get("pid")
        if isinstance(r_pid, bool) or not isinstance(r_pid, int) or r_pid <= 0:
            return None
        if expected_pid is not None and r_pid != expected_pid:
            return None
        r_state = resp.get("state_dir")
        if not isinstance(r_state, str) or not r_state.strip():
            return None
        try:
            if os.path.normcase(canonical_path(r_state)) != os.path.normcase(canonical_path(self.config.state_dir)):
                return None
        except Exception:
            return None
        return resp

    async def ensure_running(self, startup_timeout_sec: float = 8.0) -> None:
        if await self.ping(timeout_sec=1.5) is not None:
            return
        if IS_WINDOWS:
            legacy_ep = self._read_win_endpoint()
            if legacy_ep is not None and legacy_ep.get("protocol_version") != WIN_ENDPOINT_PROTOCOL_VERSION:
                await self._handle_incompatible_win_endpoint(legacy_ep)
                if await self.ping(timeout_sec=1.5) is not None:
                    return
        self.config.ensure_dirs()
        pkg_root = str(Path(__file__).resolve().parent.parent)
        env = os.environ.copy()
        existing_pp = env.get("PYTHONPATH", "")
        if existing_pp:
            parts = [p for p in existing_pp.split(os.pathsep) if p]
            if pkg_root not in parts:
                env["PYTHONPATH"] = os.pathsep.join([pkg_root, *parts])
        else:
            env["PYTHONPATH"] = pkg_root
        env["GEMINI_AGENT_STATE_DIR"] = str(self.config.state_dir)
        env["GEMINI_AGENT_DAEMON_IDLE_TIMEOUT_SEC"] = str(self.config.daemon_idle_timeout_sec)
        host_app_hint = _detect_outermost_host_app()
        if host_app_hint:
            env["GEMINI_AGENT_HOST_APP"] = host_app_hint
        if self.config.helper_bin_override is not None:
            env["GEMINI_AGENT_HELPER_BIN"] = str(self.config.helper_bin_override)
        # 脱离当前进程会话独立常驻，防止 MCP stdio 关闭时连带终止
        subprocess.Popen(
            [sys.executable, "-m", "gemini_agent.daemon", "--state-dir", str(self.config.state_dir)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
            **detached_popen_kwargs(),
        )
        deadline = time.monotonic() + startup_timeout_sec
        while time.monotonic() < deadline:
            if await self.ping(timeout_sec=1.0) is not None:
                return
            await asyncio.sleep(0.1)
        ep_desc = self.config.daemon_endpoint_path if IS_WINDOWS else self.config.socket_path
        raise RuntimeError(f"Failed to start local supervisor daemon (endpoint={ep_desc})")

    async def call(
        self,
        method: str,
        params: Optional[dict[str, Any]] = None,
        *,
        timeout_sec: float = 30.0,
        auto_start: bool = True,
    ) -> dict[str, Any]:
        if auto_start:
            await self.ensure_running()
        expected_pid = 0
        if IS_WINDOWS:
            ep = self._read_win_endpoint()
            if ep is None:
                raise RuntimeError(f"Daemon endpoint file missing or invalid: {self.config.daemon_endpoint_path}")
            if ep.get("protocol_version") != WIN_ENDPOINT_PROTOCOL_VERSION:
                raise LegacyDaemonRunningError(int(ep["pid"]), ep, str(self.config.state_dir))
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(ep["host"], ep["port"], limit=MAX_IPC_LINE_BYTES),
                timeout=min(5.0, timeout_sec),
            )
            auth_token = ep["token"]
            expected_pid = int(ep["pid"])
        else:
            reader, writer = await asyncio.wait_for(
                asyncio.open_unix_connection(str(self.config.socket_path), limit=MAX_IPC_LINE_BYTES),
                timeout=min(5.0, timeout_sec),
            )
            auth_token = ""
        try:
            if IS_WINDOWS:
                hs_timeout = min(AUTH_TIMEOUT_SEC, max(0.5, timeout_sec))
                c_nonce = secrets.token_hex(16)
                hello_req = json.dumps({"method": "__hello__", "client_nonce": c_nonce}, ensure_ascii=False) + "\n"
                writer.write(hello_req.encode("utf-8"))
                await writer.drain()
                raw_hello = await asyncio.wait_for(reader.readline(), timeout=hs_timeout)
                if not raw_hello or len(raw_hello) > MAX_UNAUTH_LINE_BYTES:
                    raise RuntimeError("Daemon __hello__ handshake failed or closed")
                hello_obj = _strict_json_loads(raw_hello.decode("utf-8"))
                if not isinstance(hello_obj, dict) or hello_obj.get("ok") is not True:
                    raise RuntimeError("Daemon rejected __hello__ handshake")
                srv_pid = hello_obj.get("pid")
                s_nonce = hello_obj.get("server_nonce")
                s_proof = hello_obj.get("server_proof")
                if (
                    srv_pid != expected_pid
                    or not isinstance(s_nonce, str)
                    or not (16 <= len(s_nonce) <= 128)
                    or not isinstance(s_proof, str)
                    or not hmac.compare_digest(
                        s_proof,
                        _compute_daemon_server_proof(auth_token, c_nonce, s_nonce, expected_pid),
                    )
                ):
                    raise RuntimeError("Daemon server identity proof mismatch (refusing to send credentials or task)")

                c_proof = _compute_daemon_client_proof(auth_token, c_nonce, s_nonce, expected_pid)
                auth_req = json.dumps({"method": "__auth__", "client_proof": c_proof}, ensure_ascii=False) + "\n"
                writer.write(auth_req.encode("utf-8"))
                await writer.drain()
                raw_auth = await asyncio.wait_for(reader.readline(), timeout=hs_timeout)
                if not raw_auth or len(raw_auth) > MAX_UNAUTH_LINE_BYTES:
                    raise RuntimeError("Daemon __auth__ handshake failed or closed")
                auth_obj = _strict_json_loads(raw_auth.decode("utf-8"))
                if not isinstance(auth_obj, dict) or auth_obj.get("ok") is not True:
                    raise RuntimeError(f"Daemon authentication rejected: {auth_obj}")

            wire_params = {} if params is None else params
            msg_obj: dict[str, Any] = {"method": method, "params": wire_params}
            payload = json.dumps(msg_obj, ensure_ascii=False, allow_nan=False) + "\n"
            writer.write(payload.encode("utf-8"))
            await writer.drain()
            raw = await asyncio.wait_for(reader.readline(), timeout=timeout_sec)
            if not raw:
                raise RuntimeError("守护进程提前关闭连接")
            return _strict_json_loads(raw.decode("utf-8"))
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass


def main(argv: Optional[list[str]] = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="GeminiAgent local supervisor daemon")
    parser.add_argument("--state-dir", default="")
    args = parser.parse_args(argv)
    cfg = AgentConfig.load(args.state_dir or None)
    daemon = SupervisorDaemon(cfg)
    asyncio.run(daemon.serve_forever())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
