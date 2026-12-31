"""原生助手（macOS Swift AX / Windows C# UIA）编译、并发安全替换、哈希/架构校验与结构化 JSON 调用封装。"""
from __future__ import annotations

import hashlib
import json
import os
import platform
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Optional

from gemini_agent.config import AgentConfig, atomic_write_bytes, ensure_private_dir
from gemini_agent.models import ExitCode, RunPolicy
from gemini_agent.win_compat import (
    IS_WINDOWS,
    detached_popen_kwargs,
    exclusive_file_lock,
    hidden_popen_kwargs,
    is_pid_alive,
    is_reparse_point_path,
)

if IS_WINDOWS:
    from gemini_agent.win_compat import (
        restrict_win_file_acl,
        verify_win_private_path,
        win_read_private_file_bytes,
    )

PACKAGE_ROOT = Path(__file__).resolve().parent.parent
NATIVE_DIR = PACKAGE_ROOT / "native"
NATIVE_WIN_DIR = PACKAGE_ROOT / "native_win"
DEFAULT_HELPER_BIN = PACKAGE_ROOT / "bin" / ("gemini-agent-uia.exe" if IS_WINDOWS else "gemini-agent-ax")
SWIFT_SOURCES = (
    "Models.swift",
    "UISelectors.swift",
    "AccountAndFolders.swift",
    "AXCore.swift",
    "WindowAndSidebar.swift",
    "Submission.swift",
    "PolicyAndConfirm.swift",
    "Main.swift",
)
CSHARP_SOURCES = (
    "Models.cs",
    "UISelectors.cs",
    "AccountAndFolders.cs",
    "UiaCore.cs",
    "WindowAndSidebar.cs",
    "Submission.cs",
    "PolicyAndConfirm.cs",
    "Program.cs",
)

_MACOS_TOOLCHAIN_SWIFTC_CANDIDATES = (
    "/var/db/xcode_select_link/usr/bin/swiftc",
    "/Library/Developer/CommandLineTools/usr/bin/swiftc",
    "/Applications/Xcode.app/Contents/Developer/Toolchains/XcodeDefault.xctoolchain/usr/bin/swiftc",
    "/Applications/Xcode.app/Contents/Developer/usr/bin/swiftc",
)


def resolve_working_csc() -> Optional[str]:
    """解析 Windows 系统自带 .NET Framework 4.8 C# 编译器 (csc.exe)。"""
    if sys.platform != "win32":
        return None
    sys_root = os.environ.get("SystemRoot", r"C:\Windows")
    candidates = [
        Path(sys_root) / "Microsoft.NET" / "Framework64" / "v4.0.30319" / "csc.exe",
        Path(sys_root) / "Microsoft.NET" / "Framework" / "v4.0.30319" / "csc.exe",
    ]
    for cand in candidates:
        if cand.is_file():
            return str(cand)
    return shutil.which("csc")


def resolve_working_swiftc() -> Optional[str]:
    """解析真正可用的原生编译器（Windows 返回 csc.exe；macOS 返回 swiftc 并避开 xcselect 占位桩）。"""
    if sys.platform == "win32":
        return resolve_working_csc()
    swiftc = shutil.which("swiftc")
    if not swiftc:
        return None
    if sys.platform != "darwin" or os.path.normpath(swiftc).replace("\\", "/") != "/usr/bin/swiftc":
        return swiftc
    dev_dir = os.environ.get("DEVELOPER_DIR", "").strip()
    if dev_dir:
        cand = Path(dev_dir) / "usr" / "bin" / "swiftc"
        cand_tc = Path(dev_dir) / "Toolchains" / "XcodeDefault.xctoolchain" / "usr" / "bin" / "swiftc"
        if cand.is_file() or cand_tc.is_file():
            return swiftc
    for raw_cand in _MACOS_TOOLCHAIN_SWIFTC_CANDIDATES:
        if os.path.isfile(raw_cand):
            return swiftc
    return None


def compute_native_source_digest() -> str:
    h = hashlib.sha256()
    if IS_WINDOWS:
        src_dir, sources = NATIVE_WIN_DIR, CSHARP_SOURCES
    else:
        src_dir, sources = NATIVE_DIR, SWIFT_SOURCES
    found_count = 0
    for name in sources:
        p = src_dir / name
        if p.is_file():
            found_count += 1
            h.update(name.encode("utf-8"))
            h.update(b"\x00")
            h.update(p.read_bytes())
            h.update(b"\x00")
    if found_count != len(sources):
        missing = [name for name in sources if not (src_dir / name).is_file()]
        raise FileNotFoundError(f"Missing native helper source files in {src_dir}: {', '.join(missing)}")
    return h.hexdigest()


def _matches_host_arch(binary: Path) -> bool:
    if IS_WINDOWS:
        return True
    host_arch = platform.machine()
    lipo = shutil.which("lipo")
    if not host_arch or not lipo:
        return True
    try:
        res = subprocess.run([lipo, "-archs", str(binary)], capture_output=True, text=True, timeout=5)
        return res.returncode == 0 and (host_arch in res.stdout.split())
    except Exception:
        return True


def _is_quarantined(binary: Path) -> bool:
    if IS_WINDOWS:
        return False
    xattr = shutil.which("xattr")
    if not xattr:
        return False
    try:
        res = subprocess.run([xattr, "-p", "com.apple.quarantine", str(binary)], capture_output=True, text=True, timeout=5)
        return res.returncode == 0
    except Exception:
        return False


class AXClient:
    """对原生助手（macOS gemini-agent-ax / Windows gemini-agent-uia.exe）的强类型封装。"""

    def __init__(self, config: AgentConfig):
        self.config = config
        self._bg_proc: Optional[subprocess.Popen[bytes]] = None

    def _target_binary_path(self) -> Path:
        if self.config.helper_bin_override is not None:
            return self.config.helper_bin_override
        name = "gemini-agent-uia.exe" if IS_WINDOWS else "gemini-agent-ax"
        return self.config.state_dir / "bin" / name

    def _versioned_binary_path(self, digest: str) -> Path:
        short = digest[:16]
        name = f"gemini-agent-uia-{short}.exe" if IS_WINDOWS else f"gemini-agent-ax-{short}"
        return self.config.state_dir / "bin" / name

    def _build_status_path(self) -> Path:
        return self.config.state_dir / "build-status.json"

    def _write_build_status(
        self,
        state: str,
        *,
        error: str = "",
        reason: str = "",
        pid: Optional[int] = None,
    ) -> None:
        payload: dict[str, Any] = {
            "state": state,
            "updated_at": round(time.time(), 3),
        }
        if state == "building":
            payload["started_at"] = payload["updated_at"]
        if pid is not None:
            payload["pid"] = int(pid)
        if reason:
            payload["reason"] = reason
        if error:
            payload["error"] = error
        try:
            atomic_write_bytes(
                self._build_status_path(),
                (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"),
                mode=0o600,
                private_parent=True,
            )
        except Exception:
            pass

    @staticmethod
    def _is_pid_alive(pid: Any) -> bool:
        return is_pid_alive(pid)

    def read_build_status(self) -> Optional[dict[str, Any]]:
        """只读读取私有 state_dir 下的原生助手编译状态（顺带回收本实例持有的已退出后台编译子进程）。"""
        if self._bg_proc is not None:
            try:
                self._bg_proc.poll()
            except Exception:
                pass
        p = self._build_status_path()
        if not p.is_file() or p.is_symlink():
            return None
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            return None
        if not isinstance(data, dict):
            return None
        if data.get("state") == "building":
            if "pid" in data:
                data["process_alive"] = self._is_pid_alive(data.get("pid"))
            elif self._bg_proc is not None:
                data["process_alive"] = self._bg_proc.poll() is None
        return data

    @staticmethod
    def _replace_win_executable(bin_dir: Path, bin_path: Path, compiled_bytes: bytes) -> None:
        """Windows 可执行文件并发安全替换：若旧 .exe 刚退出仍存在短暂映像节映射导致直接覆盖报 WinError 5，
        先将旧文件原子改名为同目录 .old 暂存名（Windows 允许改名已映射 .exe），再原子发布新受保护文件并顺带清理历史 .old 残留。
        """
        for old_rem in bin_dir.glob(f".{bin_path.name}.old.*"):
            try:
                if not is_reparse_point_path(old_rem):
                    old_rem.unlink()
            except OSError:
                pass

        last_err: Optional[OSError] = None
        for attempt in range(5):
            try:
                atomic_write_bytes(bin_path, compiled_bytes, mode=0o700, private_parent=True)
                return
            except PermissionError as exc:
                last_err = exc
                if bin_path.exists() and not is_reparse_point_path(bin_path):
                    retired = bin_dir / f".{bin_path.name}.old.{os.getpid()}.{time.time_ns()}"
                    try:
                        os.replace(str(bin_path), str(retired))
                        atomic_write_bytes(bin_path, compiled_bytes, mode=0o700, private_parent=True)
                        try:
                            retired.unlink()
                        except OSError:
                            pass
                        return
                    except OSError as exc2:
                        last_err = exc2
                time.sleep(0.08 * (attempt + 1))
        if last_err is not None:
            raise last_err

    @staticmethod
    def _verify_cached_binary(target: Path, expected_digest: str) -> bool:
        """严格校验缓存的原生助手及其摘要文件：同一句柄完成独占私有权限与所有者核验、单链接、架构匹配，且源码摘要与二进制自身 SHA-256 双重一致。"""
        if not target.is_file() or is_reparse_point_path(target):
            return False
        df = target.with_suffix(".sha256")
        if not df.is_file() or is_reparse_point_path(df):
            return False
        if IS_WINDOWS:
            try:
                target_bytes = win_read_private_file_bytes(target, max_bytes=32 * 1024 * 1024)
                df_bytes = win_read_private_file_bytes(df, max_bytes=65536)
            except (PermissionError, ValueError, OSError):
                return False
            if not _matches_host_arch(target) or _is_quarantined(target):
                return False
            lines = [ln.strip() for ln in df_bytes.decode("utf-8", errors="replace").splitlines() if ln.strip()]
            if len(lines) < 2 or lines[0] != expected_digest:
                return False
            return lines[1] == hashlib.sha256(target_bytes).hexdigest()

        try:
            tst = os.lstat(str(target))
            dst = os.lstat(str(df))
        except OSError:
            return False
        uid = os.getuid()
        if (
            not stat.S_ISREG(tst.st_mode)
            or tst.st_uid != uid
            or tst.st_nlink != 1
            or (tst.st_mode & 0o077) != 0
        ):
            return False
        if (
            not stat.S_ISREG(dst.st_mode)
            or dst.st_uid != uid
            or dst.st_nlink != 1
            or (dst.st_mode & 0o077) != 0
        ):
            return False
        if not _matches_host_arch(target) or _is_quarantined(target):
            return False
        try:
            lines = [ln.strip() for ln in df.read_text(encoding="utf-8").splitlines() if ln.strip()]
            if len(lines) < 2 or lines[0] != expected_digest:
                return False
            actual_bin_sha = hashlib.sha256(target.read_bytes()).hexdigest()
            return lines[1] == actual_bin_sha
        except OSError:
            return False

    def is_invocation_binary_ready(self) -> bool:
        """零副作用快速检查 invoke() 实际执行的不可变版本化原生助手二进制是否已就绪且通过完整性与权限校验。"""
        if self.config.helper_bin_override is not None:
            return self.config.helper_bin_override.is_file() and not is_reparse_point_path(self.config.helper_bin_override)
        digest = compute_native_source_digest()
        return self._verify_cached_binary(self._versioned_binary_path(digest), digest)

    def is_binary_ready(self) -> bool:
        """零副作用快速检查私有 state_dir 下的原生助手二进制（版本化与共享入口）是否均已就绪且源码摘要+二进制哈希+权限均匹配。"""
        if self.config.helper_bin_override is not None:
            return self.config.helper_bin_override.is_file() and not is_reparse_point_path(self.config.helper_bin_override)
        digest = compute_native_source_digest()
        return self._verify_cached_binary(self._target_binary_path(), digest) and self._verify_cached_binary(
            self._versioned_binary_path(digest), digest
        )

    def spawn_background_build(self) -> dict[str, Any]:
        """启动受 flock 单实例锁保护的后台编译进程，防止首次冷模块缓存在 55s 工具超时下中断。"""
        if self.is_invocation_binary_ready():
            return {"started": False, "ready": True}
        if not resolve_working_swiftc():
            msg = (
                ".NET Framework 4.8 C# compiler (csc.exe) not found."
                if IS_WINDOWS
                else "Xcode Command Line Tools (swiftc) not found. Install it by running: xcode-select --install"
            )
            self._write_build_status("failed", reason="missing_swiftc", error=msg)
            return {"started": False, "ready": False, "failed": True, "reason": "missing_swiftc", "error": msg}

        cur_status = self.read_build_status()
        if cur_status and cur_status.get("state") == "building":
            started_at = float(cur_status.get("started_at") or cur_status.get("updated_at") or 0.0)
            if cur_status.get("process_alive") is True and (time.time() - started_at) < 310.0:
                return {"started": True, "ready": False, "already_running": True, "pid": cur_status.get("pid")}

        ensure_private_dir(self.config.state_dir, 0o700)
        # 必须在 Popen 之前写入初始 building 状态，由子进程接管更新 pid/ready/failed，绝不在 Popen 之后覆盖子进程状态！
        self._write_build_status("building")
        env = os.environ.copy()
        pkg_root = str(PACKAGE_ROOT)
        existing_pp = env.get("PYTHONPATH", "")
        if existing_pp:
            parts = [p for p in existing_pp.split(os.pathsep) if p]
            if pkg_root not in parts:
                env["PYTHONPATH"] = os.pathsep.join([pkg_root, *parts])
        else:
            env["PYTHONPATH"] = pkg_root
        env["GEMINI_AGENT_STATE_DIR"] = str(self.config.state_dir)
        bg_code = (
            "import os; "
            "from gemini_agent.ax_client import AXClient; "
            "from gemini_agent.config import AgentConfig; "
            "ax = AXClient(AgentConfig.load()); "
            "\ntry:\n"
            "    ax._write_build_status('building', pid=os.getpid())\n"
            "    ax.ensure_invocation_binary()\n"
            "except Exception as exc:\n"
            "    ax._write_build_status('failed', reason='compile_failed', error=str(exc), pid=os.getpid())\n"
            "    raise\n"
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", bg_code],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
            **detached_popen_kwargs(),
        )
        self._bg_proc = proc
        return {"started": True, "ready": False, "pid": proc.pid}

    def _compile_binaries_for_digest(self, expected_digest: str) -> tuple[Path, Path]:
        def _up_to_date(target: Path) -> bool:
            return self._verify_cached_binary(target, expected_digest)

        ensure_private_dir(self.config.state_dir, 0o700)
        bin_dir = self.config.state_dir / "bin"
        ensure_private_dir(bin_dir, 0o700)
        bin_path = bin_dir / ("gemini-agent-uia.exe" if IS_WINDOWS else "gemini-agent-ax")
        ver_bin_path = self._versioned_binary_path(expected_digest)
        ver_digest_file = ver_bin_path.with_suffix(".sha256")
        if _up_to_date(bin_path) and _up_to_date(ver_bin_path):
            return bin_path, ver_bin_path

        digest_file = bin_path.with_suffix(".sha256")
        mod_cache = self.config.state_dir / "swift-module-cache"

        ensure_private_dir(self.config.build_lock_path.parent, 0o700)
        with exclusive_file_lock(self.config.build_lock_path):
            if _up_to_date(bin_path) and _up_to_date(ver_bin_path):
                self._write_build_status("ready")
                return bin_path, ver_bin_path
            compiler = resolve_working_swiftc()
            if not compiler:
                msg = (
                    ".NET Framework 4.8 C# compiler (csc.exe) not found."
                    if IS_WINDOWS
                    else "Xcode Command Line Tools (swiftc) not found. Install it by running: xcode-select --install"
                )
                self._write_build_status("failed", reason="missing_swiftc", error=msg)
                raise RuntimeError(msg)
            self._write_build_status("building", pid=os.getpid())
            ensure_private_dir(bin_dir, 0o700)
            if IS_WINDOWS:
                fd, tmp_name = tempfile.mkstemp(prefix=".gemini-agent-uia-raw.", suffix=".exe", dir=str(bin_dir))
                os.close(fd)
                tmp_bin = Path(tmp_name)
                try:
                    src_files = [str(NATIVE_WIN_DIR / name) for name in CSHARP_SOURCES]
                    res = subprocess.run(
                        [
                            compiler,
                            "/nologo",
                            "/optimize+",
                            "/platform:anycpu",
                            "/target:exe",
                            f"/out:{tmp_bin}",
                            "/reference:System.dll",
                            "/reference:System.Core.dll",
                            "/reference:System.Runtime.Serialization.dll",
                            "/reference:System.Xml.dll",
                            "/reference:System.Web.Extensions.dll",
                            *src_files,
                        ],
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        timeout=120,
                        **hidden_popen_kwargs(),
                    )
                    if res.returncode != 0:
                        detail = (res.stderr or res.stdout).strip()
                        msg = f"Failed to compile gemini-agent-uia.exe:\n{detail}"
                        self._write_build_status("failed", reason="compile_failed", error=msg)
                        raise RuntimeError(msg)
                    compiled_bytes = tmp_bin.read_bytes()
                    bin_sha256 = hashlib.sha256(compiled_bytes).hexdigest()
                    digest_payload = f"{expected_digest}\n{bin_sha256}\n".encode("utf-8")
                    # 先发布按源码摘要隔离的不可变版本化可执行文件（跨版本并发执行互不覆盖！）
                    if not _up_to_date(ver_bin_path):
                        self._replace_win_executable(bin_dir, ver_bin_path, compiled_bytes)
                        atomic_write_bytes(ver_digest_file, digest_payload, mode=0o600, private_parent=True)
                    try:
                        digest_file.unlink()
                    except FileNotFoundError:
                        pass
                    self._replace_win_executable(bin_dir, bin_path, compiled_bytes)
                    atomic_write_bytes(digest_file, digest_payload, mode=0o600, private_parent=True)
                    self._write_build_status("ready")
                finally:
                    if tmp_bin.exists():
                        try:
                            tmp_bin.unlink()
                        except OSError:
                            pass
            else:
                ensure_private_dir(mod_cache, 0o700)
                fd, tmp_name = tempfile.mkstemp(prefix=".gemini-agent-ax.", suffix=".tmp", dir=str(bin_dir))
                os.close(fd)
                tmp_bin = Path(tmp_name)
                try:
                    src_files = [str(NATIVE_DIR / name) for name in SWIFT_SOURCES]
                    res = subprocess.run(
                        [
                            compiler,
                            "-O",
                            "-module-cache-path",
                            str(mod_cache),
                            "-framework",
                            "Cocoa",
                            "-framework",
                            "ApplicationServices",
                            "-lsqlite3",
                            *src_files,
                            "-o",
                            str(tmp_bin),
                        ],
                        capture_output=True,
                        text=True,
                        timeout=300,
                    )
                    if res.returncode != 0:
                        detail = (res.stderr or res.stdout).strip()
                        msg = f"Failed to compile gemini-agent-ax:\n{detail}"
                        self._write_build_status("failed", reason="compile_failed", error=msg)
                        raise RuntimeError(msg)
                    os.chmod(tmp_bin, 0o700)
                    compiled_bytes = tmp_bin.read_bytes()
                    bin_sha256 = hashlib.sha256(compiled_bytes).hexdigest()
                    digest_payload = f"{expected_digest}\n{bin_sha256}\n".encode("utf-8")
                    if not _up_to_date(ver_bin_path):
                        atomic_write_bytes(ver_bin_path, compiled_bytes, mode=0o700, private_parent=True)
                        atomic_write_bytes(ver_digest_file, digest_payload, mode=0o600, private_parent=True)
                    try:
                        digest_file.unlink()
                    except FileNotFoundError:
                        pass
                    os.replace(str(tmp_bin), str(bin_path))
                    atomic_write_bytes(digest_file, digest_payload, mode=0o600, private_parent=True)
                    self._write_build_status("ready")
                finally:
                    if tmp_bin.exists():
                        try:
                            tmp_bin.unlink()
                        except OSError:
                            pass
        return bin_path, ver_bin_path

    def ensure_binary(self) -> Path:
        if self.config.helper_bin_override is not None:
            return self.config.helper_bin_override

        expected_digest = compute_native_source_digest()
        bin_path, _ver_bin_path = self._compile_binaries_for_digest(expected_digest)
        return bin_path

    def ensure_invocation_binary(self) -> Path:
        """单次计算源码摘要并严格返回已通过哈希与私有权限校验的不可变版本化可执行文件路径（绝不二次计算摘要或回退共享路径）。"""
        if self.config.helper_bin_override is not None:
            return self.config.helper_bin_override
        expected_digest = compute_native_source_digest()
        ver_bin_path = self._versioned_binary_path(expected_digest)
        if self._verify_cached_binary(ver_bin_path, expected_digest):
            return ver_bin_path
        _bin_path, built_ver = self._compile_binaries_for_digest(expected_digest)
        if not self._verify_cached_binary(built_ver, expected_digest):
            raise RuntimeError(f"Versioned native helper failed integrity verification after build: {built_ver}")
        return built_ver

    def invoke(
        self,
        args: list[str],
        *,
        timeout_sec: Optional[float] = None,
        env_extra: Optional[dict[str, str]] = None,
    ) -> tuple[int, dict[str, Any]]:
        try:
            binary = self.ensure_invocation_binary()
        except Exception as exc:
            return int(ExitCode.HELPER_BUILD_OR_EXEC_ERROR), {
                "ok": False,
                "code": int(ExitCode.HELPER_BUILD_OR_EXEC_ERROR),
                "error": str(exc),
            }
        eff_timeout = max(0.5, float(timeout_sec if timeout_sec is not None else self.config.helper_timeout_sec))
        env = os.environ.copy()
        if env_extra:
            env.update(env_extra)
        try:
            cmd = [sys.executable, str(binary)] + args if (IS_WINDOWS and binary.suffix.lower() == ".py") else [str(binary)] + args
            res = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=eff_timeout,
                env=env,
                **hidden_popen_kwargs(),
            )
        except subprocess.TimeoutExpired:
            return int(ExitCode.TIMEOUT), {
                "ok": False,
                "code": int(ExitCode.TIMEOUT),
                "timeout": True,
                "error": f"gemini-agent-ax {args[0] if args else ''} timed out (>{eff_timeout:.1f}s)",
            }
        except OSError as exc:
            return int(ExitCode.HELPER_BUILD_OR_EXEC_ERROR), {
                "ok": False,
                "code": int(ExitCode.HELPER_BUILD_OR_EXEC_ERROR),
                "error": f"Failed to execute gemini-agent-ax: {exc}",
            }

        raw = (res.stdout or "").strip()
        data: dict[str, Any] = {}
        for line in reversed(raw.splitlines()):
            s = line.strip()
            if s.startswith("{") and s.endswith("}"):
                try:
                    parsed = json.loads(s)
                    if isinstance(parsed, dict):
                        data = parsed
                        break
                except json.JSONDecodeError:
                    pass
        if not data:
            data = {
                "ok": res.returncode == 0,
                "code": res.returncode,
                "error": (res.stderr or raw or f"Native helper exited unexpectedly (code={res.returncode}).").strip(),
            }
        return res.returncode, data

    def self_test(self) -> tuple[int, dict[str, Any]]:
        return self.invoke(["self-test"], timeout_sec=10.0)

    def check(self) -> tuple[int, dict[str, Any]]:
        return self.invoke(["check"], timeout_sec=15.0)

    def resolve_mount(self, project_dir: str) -> tuple[int, dict[str, Any]]:
        return self.invoke(["resolve-mount", "--dir", project_dir], timeout_sec=15.0)

    def conv_status(
        self,
        conv_id: str,
        *,
        policy: RunPolicy = RunPolicy.STRICT_BACKGROUND,
        allowed_tools: Optional[list[str]] = None,
        project_dir: str = "",
        expected_dev_ino: str = "",
        expected_account: str = "",
        verify_idle: bool = False,
        timeout_sec: Optional[float] = None,
    ) -> tuple[int, dict[str, Any]]:
        args = ["conv-status", "--policy", policy.value, "--conv-id", conv_id]
        if expected_account:
            args.extend(["--expected-account", expected_account])
        if verify_idle:
            args.append("--verify-idle")
        for t in (allowed_tools or []):
            args.extend(["--allow-tool", t])
        if allowed_tools and project_dir and expected_dev_ino:
            args.extend(["--project-dir", project_dir, "--expected-dev-ino", expected_dev_ino])
        return self.invoke(args, timeout_sec=timeout_sec)

    def send(
        self,
        *,
        conv_id: str,
        mount_dir: str,
        prompt: str,
        policy: RunPolicy = RunPolicy.STRICT_BACKGROUND,
        expected_account: str = "",
        skip_post_wait: bool = False,
        timeout_sec: Optional[float] = None,
    ) -> tuple[int, dict[str, Any]]:
        args = [
            "send",
            "--policy",
            policy.value,
            "--conv-id",
            conv_id,
            "--mount-dir",
            mount_dir,
            "--prompt",
            prompt,
        ]
        if expected_account:
            args.extend(["--expected-account", expected_account])
        if skip_post_wait:
            args.append("--skip-post-wait")
        rc, data = self.invoke(args, timeout_sec=timeout_sec)
        # 安全红线：send 的任何超时、信号崩溃、无 JSON 或无明确点击前失败证明，一律默认 submission_unknown！
        sub_state = str(data.get("submission_state") or "")
        if rc == 0 and data.get("ok") and sub_state == "confirmed":
            return rc, data
        if sub_state == "pre_send_failed":
            return rc, data
        if sub_state == "pending_send":
            return rc, data
        data = dict(data)
        data["ok"] = False
        data["submission_state"] = "submission_unknown"
        if not data.get("code") or data.get("code") == 0:
            data["code"] = int(ExitCode.SUBMISSION_UNKNOWN)
        return (rc if rc != 0 else int(ExitCode.SUBMISSION_UNKNOWN)), data

    def stop(
        self,
        conv_id: str,
        *,
        policy: RunPolicy = RunPolicy.STRICT_BACKGROUND,
        expected_account: str = "",
        wait_sec: float = 10.0,
    ) -> tuple[int, dict[str, Any]]:
        args = ["stop", "--policy", policy.value, "--conv-id", conv_id, "--wait-sec", f"{wait_sec:.1f}"]
        if expected_account:
            args.extend(["--expected-account", expected_account])
        return self.invoke(
            args,
            timeout_sec=max(self.config.stop_timeout_sec, wait_sec + 3.0),
        )

    def prepare_slot(
        self,
        *,
        mount_dir: str,
        project_dir: str,
        slot_name: str = "",
        expected_account: str = "",
        retry_rename: bool = False,
    ) -> tuple[int, dict[str, Any]]:
        """显式建槽维护接口：允许传 explicit-setup 策略并可选指定槽位显示名称。"""
        args = [
            "prepare-slot",
            "--policy",
            RunPolicy.EXPLICIT_SETUP.value,
            "--mount-dir",
            mount_dir,
            "--project-dir",
            project_dir,
        ]
        clean_name = str(slot_name or "").strip()
        if clean_name:
            args.extend(["--name", clean_name])
        if expected_account:
            args.extend(["--expected-account", expected_account])
        if retry_rename:
            args.append("--retry-rename")
        prog_file: Optional[Path] = None
        if IS_WINDOWS:
            ensure_private_dir(self.config.state_dir, 0o700)
            prog_file = self.config.state_dir / f".prepare-slot-{os.getpid()}-{time.time_ns()}.json"
            args.extend(["--progress-file", str(prog_file)])
        try:
            rc, data = self.invoke(args, timeout_sec=105.0 if retry_rename else 85.0)
            if IS_WINDOWS and prog_file is not None and not data.get("conv_id") and prog_file.is_file():
                try:
                    raw_prog = win_read_private_file_bytes(prog_file, max_bytes=65536)
                    prog_obj = json.loads(raw_prog.decode("utf-8"))
                    if isinstance(prog_obj, dict):
                        data = dict(data)
                        if prog_obj.get("conv_id") and not data.get("conv_id"):
                            data["conv_id"] = prog_obj["conv_id"]
                        if prog_obj.get("candidate_conv_ids") and not data.get("candidate_conv_ids"):
                            data["candidate_conv_ids"] = prog_obj["candidate_conv_ids"]
                except Exception:
                    pass
            return rc, data
        finally:
            if prog_file is not None:
                try:
                    prog_file.unlink()
                except OSError:
                    pass

    def rename_slot(
        self,
        *,
        conv_id: str,
        name: str,
        expected_account: str = "",
    ) -> tuple[int, dict[str, Any]]:
        """显式维护接口：重命名指定槽位在 Gemini.app 侧边栏中的显示标题（仅 explicit-setup）。"""
        args = [
            "rename-slot",
            "--policy",
            RunPolicy.EXPLICIT_SETUP.value,
            "--conv-id",
            conv_id,
            "--name",
            name,
        ]
        if expected_account:
            args.extend(["--expected-account", expected_account])
        return self.invoke(args, timeout_sec=30.0)

    def dismiss_modal(
        self,
        *,
        policy: RunPolicy = RunPolicy.STRICT_BACKGROUND,
        timeout_sec: float = 10.0,
    ) -> tuple[int, dict[str, Any]]:
        """安全兜底接口：检测并关闭 Gemini.app 中残留的 Rename this chat 或同类模态弹窗（仅 Cancel/AXCancel/Escape）。"""
        return self.invoke(["dismiss-modal", "--policy", policy.value], timeout_sec=timeout_sec)
