"""面向 Magpie JS/Bun 插件宿主的轻量 stdin/stdout JSON 桥接器（适配 55s ToolTimeout，异步无孤儿契约）。"""
from __future__ import annotations

import asyncio
import json
import os
import re
import signal
import sys
import threading
import time
import uuid
from typing import Any, Callable, Optional

from gemini_agent.ax_client import AXClient
from gemini_agent.config import AgentConfig, canonical_path, format_cli_command
from gemini_agent.daemon import DaemonClient, _strict_json_loads
from gemini_agent.mcp_server import AsyncMcpServer, TOOLS, _optional_int, _optional_number, _require_str
from gemini_agent.models import ExitCode

# Magpie 宿主对 tools 插件强制实施 55s ToolTimeout，因此桥接层仅暴露立即/有界返回的异步契约工具，
# 明确排除同步长阻塞的 dispatch / followup，彻底避免 55s 超时中断产生无 task_id 的孤儿任务。
ASYNC_BRIDGE_MCP_TOOLS = frozenset(
    t["name"] for t in TOOLS if t["name"] not in {"dispatch", "followup"}
)
SUPPORTED_BRIDGE_TOOLS = frozenset(ASYNC_BRIDGE_MCP_TOOLS | {"prepare_pool", "manage_pool"})
MANAGE_POOL_ACTIONS = frozenset({"list", "unquarantine", "reset_circuit", "rename_slot"})

_APP_LABEL = "Gemini" if sys.platform == "win32" else "Gemini.app"

PREPARE_POOL_DISABLED_MSG = (
    "prepare_pool is disabled by default to preserve strict zero-popup mode. "
    "Enable plugin option allowPreparePool=true (or autoPrepareSlot=true) in Magpie, or run `"
    + format_cli_command("--json", "prepare-pool", "--project", "<dir>", "--count", "1")
    + "` manually."
)

RENAME_SLOT_DISABLED_MSG = (
    f"manage_pool(action='rename_slot') opens the {_APP_LABEL} sidebar menu and is disabled by default "
    "to preserve strict zero-popup mode. Enable plugin option allowPreparePool=true in Magpie, or run `"
    + format_cli_command("--json", "rename-slot", "--conv-id", "<conv_id>", "--name", "<new_name>")
    + "` manually."
)


def normalize_caller_id(raw: Any, default: str = "magpie_tools") -> str:
    """规范化并隔离调用者身份，拒绝空值或通配符 `*`。"""
    text = str(raw or "").strip()
    if not text or text == "*":
        return default
    cleaned = re.sub(r"[^A-Za-z0-9._-]", "_", text).strip("._-")
    if not cleaned or cleaned == "*":
        return default
    if not cleaned.startswith("magpie_"):
        cleaned = f"magpie_{cleaned}"
    return cleaned[:64]


def _extract_payload(res: dict[str, Any], is_error: bool) -> dict[str, Any]:
    content = res.get("content") or []
    if content and isinstance(content[0], dict) and isinstance(content[0].get("text"), str):
        payload = _strict_json_loads(content[0]["text"])
        if isinstance(payload, dict):
            return payload
    return {"ok": not is_error, "raw": res}


async def _handle_manage_pool(
    args: dict[str, Any],
    *,
    cfg: AgentConfig,
    client: DaemonClient,
    allow_rename_slot: bool,
    remaining_budget_sec: float = 45.0,
) -> tuple[dict[str, Any], bool]:
    action = _require_str(args, "action").strip()
    if action not in MANAGE_POOL_ACTIONS:
        raise ValueError(f"Parameter `action` must be one of {sorted(MANAGE_POOL_ACTIONS)}.")

    raw_dir = args.get("dir")
    if raw_dir is not None and not isinstance(raw_dir, str):
        raise ValueError("Parameter `dir` must be a string when provided.")
    cproj = canonical_path(raw_dir) if isinstance(raw_dir, str) and raw_dir.strip() else None

    raw_acct = args.get("account_alias")
    if raw_acct is not None and not isinstance(raw_acct, str):
        raise ValueError("Parameter `account_alias` must be a string when provided.")
    acct = raw_acct.strip() if isinstance(raw_acct, str) and raw_acct.strip() else None

    if action == "list":
        slots_data: list[dict[str, Any]]
        if await client.ping(timeout_sec=1.0) is not None:
            resp = await client.call(
                "pool_status",
                {"account_alias": acct, "project_dir": cproj},
                auto_start=False,
            )
            if not resp.get("ok"):
                return resp, True
            slots_data = list(resp.get("slots") or [])
        elif cfg.db_path.is_file():
            from gemini_agent.store import StateStore

            st = StateStore(cfg.db_path)
            st.release_expired_reservations()
            slots_data = [s.to_dict() for s in st.list_slots(account_alias=acct, canonical_project=cproj)]
        else:
            slots_data = []

        by_state: dict[str, int] = {}
        for s in slots_data:
            sv = str(s.get("state") or "unknown")
            by_state[sv] = by_state.get(sv, 0) + 1
        return {
            "ok": True,
            "code": 0,
            "action": "list",
            "slots_count": len(slots_data),
            "slots_by_state": by_state,
            "slots": slots_data,
        }, False

    if action == "reset_circuit":
        if await client.ping(timeout_sec=1.0) is not None:
            resp = await client.call("guardrails_reset", {}, auto_start=False)
            gs = await client.call("guardrails_status", {}, auto_start=False)
            out = dict(resp)
            out["action"] = "reset_circuit"
            if gs.get("ok"):
                out["guardrails"] = gs.get("guardrails")
            return out, not bool(out.get("ok"))
        if cfg.db_path.is_file():
            from gemini_agent.store import StateStore

            st = StateStore(cfg.db_path)
            st.reset_circuit_breaker()
            snap = st.check_guardrails(cfg.guardrails).snapshot
        else:
            snap = {"circuit_open": False, "failure_streak": 0}
        return {
            "ok": True,
            "code": 0,
            "action": "reset_circuit",
            "message": "Safety circuit breaker reset.",
            "guardrails": snap,
        }, False

    if action == "unquarantine":
        conv_id = _require_str(args, "conv_id").strip()
        target_acct = acct
        if not target_acct:
            if not cfg.db_path.is_file():
                return {
                    "ok": False,
                    "code": int(ExitCode.INVALID_ARGS),
                    "action": "unquarantine",
                    "error": f"Slot not found: {conv_id}",
                }, True
            from gemini_agent.store import StateStore

            st_lookup = StateStore(cfg.db_path)
            matches = [s for s in st_lookup.list_slots() if s.conv_id == conv_id]
            if not matches:
                return {
                    "ok": False,
                    "code": int(ExitCode.INVALID_ARGS),
                    "action": "unquarantine",
                    "error": f"Slot not found: {conv_id}",
                }, True
            if len(matches) > 1:
                return {
                    "ok": False,
                    "code": int(ExitCode.INVALID_ARGS),
                    "action": "unquarantine",
                    "error": f"Multiple accounts contain {conv_id}; pass account_alias explicitly.",
                }, True
            target_acct = matches[0].account_alias

        if await client.ping(timeout_sec=1.0) is not None:
            resp = await client.call(
                "reset_quarantine",
                {"account_alias": target_acct, "conv_id": conv_id},
                auto_start=False,
            )
            out = dict(resp)
            out["action"] = "unquarantine"
            out["account_alias"] = target_acct
            out["conv_id"] = conv_id
            return out, not bool(out.get("ok"))
        if not cfg.db_path.is_file():
            return {
                "ok": False,
                "code": int(ExitCode.INVALID_ARGS),
                "action": "unquarantine",
                "error": f"Slot not found: {conv_id}",
            }, True
        from gemini_agent.store import StateStore

        st = StateStore(cfg.db_path)
        ok = st.reset_quarantined_slot(target_acct, conv_id)
        if not ok:
            return {
                "ok": False,
                "code": int(ExitCode.INVALID_ARGS),
                "action": "unquarantine",
                "account_alias": target_acct,
                "conv_id": conv_id,
                "error": f"No quarantined slot found for {conv_id} under account {target_acct}.",
            }, True
        return {
            "ok": True,
            "code": 0,
            "action": "unquarantine",
            "account_alias": target_acct,
            "conv_id": conv_id,
            "message": "Slot unquarantined and marked available.",
        }, False

    # action == "rename_slot"（严格仅受 allowPreparePool 控制，与文案保持 100% 一致）
    if not allow_rename_slot:
        return {
            "ok": False,
            "code": int(ExitCode.STRICT_BACKGROUND_BLOCKED),
            "action": "rename_slot",
            "error": RENAME_SLOT_DISABLED_MSG,
        }, True
    conv_id = _require_str(args, "conv_id").strip()
    new_name = _require_str(args, "name").strip()
    rpc_to = max(5.0, min(45.0, remaining_budget_sec))
    if await client.ping(timeout_sec=1.0) is not None:
        resp = await client.call(
            "rename_slot",
            {"conv_id": conv_id, "name": new_name, "account_alias": acct or ""},
            timeout_sec=rpc_to,
            auto_start=False,
        )
    else:
        from gemini_agent.scheduler import TaskScheduler

        sched = TaskScheduler(cfg)
        try:
            resp = await sched.rename_slot(conv_id=conv_id, name=new_name, account_alias=acct or "")
        finally:
            await sched.shutdown()
    out = dict(resp)
    out["action"] = "rename_slot"
    return out, not bool(out.get("ok"))


_STDOUT_BINARY_LOCK = threading.Lock()


def _write_stdout_utf8_json(obj: dict[str, Any]) -> None:
    """统一通过二进制标准输出流显式按 UTF-8 写出单行 JSON，彻底避免 Windows 默认代码页乱码或编码异常。"""
    raw = (json.dumps(obj, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")
    with _STDOUT_BINARY_LOCK:
        sys.stdout.buffer.write(raw)
        sys.stdout.buffer.flush()


async def execute_bridge_request(
    req: dict[str, Any],
    *,
    config: AgentConfig | None = None,
    daemon_client: DaemonClient | None = None,
    event_sink: Optional[Callable[[dict[str, Any]], None]] = None,
) -> tuple[dict[str, Any], bool]:
    """执行单次桥接工具调用，返回 (结构化载荷, is_error)。

    在 submit / submit_followup 调用被外部 SIGTERM/abort 取消（调用方已放弃接收 task_id）时，
    无论取消发生在提交竞态窗还是 wait_seconds 等待窗，均通过 submitted_ev 精准回收已落库任务，彻底杜绝无主孤儿任务。
    同时在入口处实施统一总预算封顶（默认 45s），确保冷编译 + autoPrepareSlot + wait_seconds 叠加也绝不突破 Magpie 55s ToolTimeout。
    """
    t_entry = time.monotonic()
    total_budget = max(
        5.0,
        min(50.0, float(os.environ.get("GEMINI_AGENT_BRIDGE_BUDGET_SEC", "45.0") or "45.0")),
    )

    def _remaining_budget() -> float:
        return max(0.0, total_budget - (time.monotonic() - t_entry))

    if not isinstance(req, dict):
        raise ValueError("Bridge request must be a JSON object.")
    tool_name = req.get("tool")
    if not isinstance(tool_name, str) or tool_name not in SUPPORTED_BRIDGE_TOOLS:
        raise ValueError(f"Unknown or unsupported bridge tool: {tool_name!r}")
    raw_args = req.get("arguments")
    if raw_args is None:
        args: dict[str, Any] = {}
    elif isinstance(raw_args, dict):
        args = raw_args
    else:
        raise ValueError("Parameter `arguments` must be a JSON object.")

    caller_id = normalize_caller_id(req.get("caller_id"))
    client_name = str(req.get("client_name") or "").strip()
    req_host = str(req.get("host") or "").strip()
    cfg = config or AgentConfig.load()
    client = daemon_client or DaemonClient(cfg)
    allow_prepare_pool = (
        bool(req.get("allow_prepare_pool", False))
        or os.environ.get("GEMINI_AGENT_ALLOW_PREPARE_POOL", "").strip() == "1"
    )
    auto_prepare_slot = (
        bool(req.get("auto_prepare_slot", False))
        or os.environ.get("GEMINI_AGENT_AUTO_PREPARE_SLOT", "").strip() == "1"
    )
    allow_ui_setup = allow_prepare_pool or auto_prepare_slot

    # 先执行零副作用参数预检，非法参数立即快速失败（不触发任何后台编译或守护进程拉起）
    if tool_name == "submit":
        _require_str(args, "dir")
        _require_str(args, "brief_text")
        _optional_number(args, "wait_seconds", 0.0, lo=0.0, hi=30.0)
    elif tool_name == "submit_followup":
        _require_str(args, "conv_id")
        _require_str(args, "dir")
        _require_str(args, "text")
        _optional_number(args, "wait_seconds", 0.0, lo=0.0, hi=30.0)
    elif tool_name in {"get_task", "get_result"}:
        _require_str(args, "task_id")
        if tool_name == "get_task":
            _optional_number(args, "wait_seconds", 0.0, lo=0.0, hi=30.0)
    elif tool_name == "cancel":
        raw_tid_c = str(args.get("task_id") or "").strip()
        raw_creq_c = str(args.get("client_request_id") or req.get("client_request_id") or "").strip()
        if not raw_tid_c and not raw_creq_c:
            _require_str(args, "task_id")
    elif tool_name == "prepare_pool":
        if not allow_ui_setup:
            return {
                "ok": False,
                "code": int(ExitCode.STRICT_BACKGROUND_BLOCKED),
                "error": PREPARE_POOL_DISABLED_MSG,
            }, True
        _require_str(args, "dir")
    elif tool_name == "manage_pool":
        mp_action = _require_str(args, "action").strip()
        if mp_action not in MANAGE_POOL_ACTIONS:
            raise ValueError(f"Parameter `action` must be one of {sorted(MANAGE_POOL_ACTIONS)}.")
        if args.get("dir") is not None and not isinstance(args.get("dir"), str):
            raise ValueError("Parameter `dir` must be a string when provided.")
        if args.get("account_alias") is not None and not isinstance(args.get("account_alias"), str):
            raise ValueError("Parameter `account_alias` must be a string when provided.")
        if mp_action == "unquarantine":
            _require_str(args, "conv_id")
        elif mp_action == "rename_slot":
            if not allow_prepare_pool:
                return {
                    "ok": False,
                    "code": int(ExitCode.STRICT_BACKGROUND_BLOCKED),
                    "action": "rename_slot",
                    "error": RENAME_SLOT_DISABLED_MSG,
                }, True
            _require_str(args, "conv_id")
            _require_str(args, "name")

    # 针对首次运行冷模块缓存 swiftc 编译可能超过 Magpie 55s ToolTimeout 的保护：
    # 仅对需要 AX 二进制的工具启动受 flock 单实例锁保护的后台编译；若缺少 swiftc 或编译报错则立即返回真实错误！
    needs_native_helper = tool_name in {"capabilities", "submit", "submit_followup", "prepare_pool"} or (
        tool_name == "manage_pool" and str(args.get("action") or "").strip() == "rename_slot"
    )
    if daemon_client is None and needs_native_helper:
        helper_label = "native Windows UIA helper" if sys.platform == "win32" else "native Swift AX helper"
        toolchain_hint = (
            "Ensure .NET Framework 4.8 (csc.exe) is available and retry."
            if sys.platform == "win32"
            else "Ensure Xcode Command Line Tools are installed (`xcode-select --install`) and retry."
        )
        ax = AXClient(cfg)
        if not ax.is_invocation_binary_ready():
            spawn_info = ax.spawn_background_build()
            if spawn_info.get("failed"):
                return {
                    "ok": False,
                    "code": int(ExitCode.HELPER_BUILD_OR_EXEC_ERROR),
                    "building_native_helper": False,
                    "reason": spawn_info.get("reason") or "build_failed",
                    "error": str(spawn_info.get("error") or f"Failed to compile {helper_label}."),
                }, True
            warmup_raw = float(os.environ.get("GEMINI_AGENT_BRIDGE_BUILD_WAIT_SEC", "35.0") or "35.0")
            warmup_cap = min(warmup_raw, max(0.2, _remaining_budget() - 10.0))
            deadline = time.monotonic() + max(0.2, min(45.0, warmup_cap))
            while time.monotonic() < deadline:
                if ax.is_invocation_binary_ready():
                    break
                st = ax.read_build_status()
                if st and st.get("state") == "failed":
                    return {
                        "ok": False,
                        "code": int(ExitCode.HELPER_BUILD_OR_EXEC_ERROR),
                        "building_native_helper": False,
                        "reason": st.get("reason") or "compile_failed",
                        "error": str(st.get("error") or f"Failed to compile {helper_label}."),
                    }, True
                if st and st.get("state") == "building" and st.get("process_alive") is False:
                    started_at = float(st.get("started_at") or st.get("updated_at") or 0.0)
                    if (time.time() - started_at) > 2.0 and not ax.is_invocation_binary_ready():
                        return {
                            "ok": False,
                            "code": int(ExitCode.HELPER_BUILD_OR_EXEC_ERROR),
                            "building_native_helper": False,
                            "reason": "build_process_exited",
                            "error": (
                                f"Background {helper_label} compilation exited unexpectedly without producing a binary. "
                                f"{toolchain_hint}"
                            ),
                        }, True
                await asyncio.sleep(0.25)
            if not ax.is_invocation_binary_ready():
                st_end = ax.read_build_status()
                if st_end and st_end.get("state") == "failed":
                    return {
                        "ok": False,
                        "code": int(ExitCode.HELPER_BUILD_OR_EXEC_ERROR),
                        "building_native_helper": False,
                        "reason": st_end.get("reason") or "compile_failed",
                        "error": str(st_end.get("error") or f"Failed to compile {helper_label}."),
                    }, True
                return {
                    "ok": False,
                    "code": int(ExitCode.HELPER_BUILD_OR_EXEC_ERROR),
                    "building_native_helper": True,
                    "retry_after_sec": 45,
                    "error": (
                        f"First-run {helper_label} compilation is warming up in the background (one-time build "
                        "cached inside private state_dir; subsequent calls take <1s) so this call stays under "
                        "Magpie's 55s ToolTimeout. Please retry in ~45s."
                    ),
                }, True

    if tool_name == "prepare_pool":
        project_dir = _require_str(args, "dir")
        # 严格限制单次建槽数量为 1，并按入口剩余总预算封顶超时以适配 Magpie 55s ToolTimeout
        count = _optional_int(args, "count", 1, lo=1, hi=1)
        raw_name = args.get("name")
        if raw_name is not None and not isinstance(raw_name, str):
            raise ValueError("Parameter `name` must be a string.")
        raw_host = args.get("host")
        if raw_host is not None and not isinstance(raw_host, str):
            raise ValueError("Parameter `host` must be a string.")
        prep_to = max(5.0, min(48.0, _remaining_budget()))
        resp = await client.call(
            "prepare_pool",
            {
                "project_dir": project_dir,
                "count": count,
                "name": (raw_name or "").strip(),
                "caller_id": caller_id,
                "client_name": client_name,
                "host": (raw_host or req_host).strip(),
            },
            timeout_sec=prep_to,
        )
        return resp, not bool(resp.get("ok"))

    if tool_name == "manage_pool":
        return await _handle_manage_pool(
            args,
            cfg=cfg,
            client=client,
            allow_rename_slot=allow_prepare_pool,
            remaining_budget_sec=_remaining_budget(),
        )

    server = AsyncMcpServer(cfg, daemon_client=client, caller_id=caller_id, client_name=client_name)
    plugin_opts = {
        "allow_prepare_pool": allow_prepare_pool,
        "auto_prepare_slot": auto_prepare_slot,
    }

    def _cap_wait_args(raw_call_args: dict[str, Any], reserve_headroom_sec: float = 8.0) -> dict[str, Any]:
        req_w = _optional_number(raw_call_args, "wait_seconds", 0.0, lo=0.0, hi=30.0)
        if req_w <= 0.0:
            return raw_call_args
        capped = round(max(0.0, min(req_w, _remaining_budget() - reserve_headroom_sec)), 2)
        if capped == req_w:
            return raw_call_args
        out_a = dict(raw_call_args)
        out_a["wait_seconds"] = capped
        return out_a

    if tool_name == "cancel" and not str(args.get("task_id") or "").strip():
        creq_cancel = str(args.get("client_request_id") or req.get("client_request_id") or "").strip()
        try:
            c_resp = await client.call(
                "cancel",
                {"task_id": "", "client_request_id": creq_cancel, "caller_id": caller_id},
                timeout_sec=5.0,
                auto_start=False,
            )
        except (RuntimeError, OSError, FileNotFoundError):
            return {"ok": True, "code": 0, "pre_cancelled": False, "message": "Daemon not running."}, False
        return c_resp, not bool(c_resp.get("ok"))

    async def _run_submit_with_abort_guard(call_args: dict[str, Any], *, attempt_suffix: str = "") -> tuple[dict[str, Any], bool]:
        submitted_tids: list[str] = []
        submitted_ev = asyncio.Event()
        base_creq = str(req.get("client_request_id") or "").strip() or f"breq_{uuid.uuid4().hex[:20]}"
        eff_creq = f"{base_creq}{attempt_suffix}"[:128]
        if event_sink is not None:
            try:
                event_sink({"bridge_event": "submit_started", "client_request_id": eff_creq, "caller_id": caller_id})
            except Exception:
                pass

        def _on_sub(tid: str) -> None:
            submitted_tids.append(tid)
            submitted_ev.set()
            if event_sink is not None:
                try:
                    event_sink(
                        {
                            "bridge_event": "task_submitted",
                            "task_id": tid,
                            "client_request_id": eff_creq,
                            "caller_id": caller_id,
                        }
                    )
                except Exception:
                    pass

        call_task: asyncio.Task[dict[str, Any]] = asyncio.create_task(
            server._call_tool(
                tool_name,
                _cap_wait_args(call_args),
                on_submitted=_on_sub,
                plugin_options=plugin_opts,
                client_request_id=eff_creq,
            )
        )
        try:
            res = await asyncio.shield(call_task)
        except asyncio.CancelledError:
            # 外部 abort 意味着调用方已丢弃本次请求响应（永远拿不到 task_id）：
            # 1) 立即取消本地 call_task，防止尚未发出的 submit 协程在后续 await 期间继续推进；
            # 2) 不经过 ping 往返探测，直接通过预先生成的 client_request_id 向已运行的 Daemon 登记预取消/取消！
            if not call_task.done():
                call_task.cancel()
            cancel_confirmed = False
            known_tid = submitted_tids[0] if submitted_tids else ""
            try:
                c_resp = await client.call(
                    "cancel",
                    {
                        "task_id": known_tid,
                        "client_request_id": eff_creq,
                        "caller_id": caller_id,
                    },
                    timeout_sec=3.0,
                    auto_start=False,
                )
                cancel_confirmed = bool(isinstance(c_resp, dict) and c_resp.get("ok"))
            except Exception:
                cancel_confirmed = False
            try:
                await asyncio.wait({call_task}, timeout=0.25)
            except Exception:
                pass
            late_tid = submitted_tids[0] if submitted_tids else ""
            if late_tid and late_tid != known_tid:
                try:
                    c_resp2 = await client.call(
                        "cancel",
                        {
                            "task_id": late_tid,
                            "client_request_id": eff_creq,
                            "caller_id": caller_id,
                        },
                        timeout_sec=3.0,
                        auto_start=False,
                    )
                    cancel_confirmed = bool(isinstance(c_resp2, dict) and c_resp2.get("ok"))
                    known_tid = late_tid
                except Exception:
                    pass
            if event_sink is not None:
                try:
                    event_sink(
                        {
                            "bridge_event": "abort_cancelled",
                            "task_id": known_tid,
                            "client_request_id": eff_creq,
                            "cancel_confirmed": cancel_confirmed,
                        }
                    )
                except Exception:
                    pass
            raise
        is_err = bool(res.get("isError", False))
        return _extract_payload(res, is_err), is_err

    if tool_name in {"submit", "submit_followup"}:
        payload, is_error = await _run_submit_with_abort_guard(args)
        # 若显式开启了 autoPrepareSlot=true，且新任务因已授权目录尚无槽位(no_slots)失败，在剩余总预算充足时自动建 1 槽并重试一次
        if (
            tool_name == "submit"
            and auto_prepare_slot
            and is_error
            and int(payload.get("code") or 0) == int(ExitCode.UNMOUNTED_OR_NO_SLOT)
            and payload.get("slot_status") == "no_slots"
        ):
            rem_for_prep = _remaining_budget()
            if rem_for_prep < 14.0:
                short_budget = dict(payload)
                short_budget["auto_prepare_deferred"] = True
                short_budget["error"] = (
                    str(payload.get("error") or "")
                    + " (First-run warmup consumed most of this call's 55s timeout budget; retry submit once now to auto-prepare the slot.)"
                ).strip()
                return short_budget, True
            prep_resp = await client.call(
                "prepare_pool",
                {
                    "project_dir": args["dir"],
                    "count": 1,
                    "name": "",
                    "caller_id": caller_id,
                    "client_name": client_name,
                    "host": req_host,
                },
                timeout_sec=min(30.0, rem_for_prep - 5.0),
            )
            if not prep_resp.get("ok"):
                err_out = dict(prep_resp)
                err_out["auto_prepare_attempted"] = True
                return err_out, True
            payload, is_error = await _run_submit_with_abort_guard(args, attempt_suffix="_retry1")
            created_list = prep_resp.get("created") or []
            if created_list:
                payload = dict(payload)
                payload["auto_prepared_slot"] = created_list[0]
        return payload, is_error

    eff_args = _cap_wait_args(args, reserve_headroom_sec=6.0) if tool_name == "get_task" else args
    res = await server._call_tool(tool_name, eff_args, plugin_options=plugin_opts)
    is_error = bool(res.get("isError", False))
    payload = _extract_payload(res, is_error)
    return payload, is_error


async def _run_main_async(
    req: dict[str, Any],
    cfg: AgentConfig,
    *,
    enable_stdin_abort_watch: bool = True,
) -> tuple[dict[str, Any], bool]:
    loop = asyncio.get_running_loop()
    main_task = asyncio.current_task()
    done_flag = threading.Event()

    def _on_term() -> None:
        if main_task is not None and not main_task.done():
            main_task.cancel()

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, _on_term)
        except NotImplementedError:
            pass

    if enable_stdin_abort_watch:
        def _watch_stdin_abort() -> None:
            while not done_flag.is_set():
                try:
                    raw_line = sys.stdin.buffer.readline()
                except Exception:
                    break
                if not raw_line:
                    break
                try:
                    cmd = _strict_json_loads(raw_line.decode("utf-8", errors="strict").strip())
                except Exception:
                    continue
                if isinstance(cmd, dict) and cmd.get("action") == "abort":
                    try:
                        loop.call_soon_threadsafe(_on_term)
                    except RuntimeError:
                        pass
                    break

        threading.Thread(target=_watch_stdin_abort, daemon=True, name="bridge-stdin-abort").start()

    sink = _write_stdout_utf8_json if bool(req.get("stream_events", False)) else None
    try:
        return await execute_bridge_request(req, config=cfg, event_sink=sink)
    finally:
        done_flag.set()


def main() -> int:
    try:
        first_line = sys.stdin.buffer.readline()
        if not first_line:
            raise ValueError("Empty bridge request.")
        raw = first_line.decode("utf-8", errors="strict").strip()
        if not raw:
            raise ValueError("Empty bridge request.")
        req = _strict_json_loads(raw)
        if not isinstance(req, dict):
            raise ValueError("Bridge request must be a JSON object.")
        state_override = os.environ.get("GEMINI_AGENT_STATE_DIR", "").strip() or None
        cfg = AgentConfig.load(state_override)
        payload, is_error = asyncio.run(_run_main_async(req, cfg))
        _write_stdout_utf8_json({"ok": not is_error, "is_error": is_error, "result": payload})
        return 0
    except asyncio.CancelledError:
        return 130
    except Exception as exc:
        _write_stdout_utf8_json(
            {
                "ok": False,
                "is_error": True,
                "result": {"ok": False, "code": int(ExitCode.INVALID_ARGS), "error": str(exc)},
            }
        )
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
