"""调度器、独立托管 Daemon、异步并发 MCP Server（含 >64KiB 大消息、断连存活与错误分类）与 setup-agent 回归测试。"""
from __future__ import annotations

import asyncio
import json
import shutil
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any, Optional

from gemini_agent.config import AgentConfig, GuardrailConfig
from gemini_agent.daemon import DaemonClient, SupervisorDaemon
from gemini_agent.mcp_server import AsyncMcpServer
from gemini_agent.models import ExitCode, RunPolicy, SlotState, TaskState, ToolApprovalMode
from gemini_agent.protocol import expected_done_marker
from gemini_agent.scheduler import TaskScheduler
from gemini_agent.setup_agent import configure_agents


class FakeAXClient:
    """可控的纯内存假 AX 客户端，用于高保真测试状态机、隔离、取消、人工审批与零弹窗约束。"""

    def __init__(self, mount_dir: str, account_alias: str = "user1"):
        self.mount_dir = str(Path(mount_dir).resolve())
        self.account_alias = account_alias
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.send_behavior: str = "confirm_and_write"  # confirm_and_write | submission_unknown | pending_send | draft_protected | hang_for_cancel | needs_approval
        self.stop_returns_true: bool = True
        self.write_delay_sec: float = 0.08
        self.keep_active_after_write: bool = False
        self._completed_convs: set[str] = set()
        self._last_task_info: dict[str, tuple[str, str, Path]] = {}
        self._slot_seq: int = 0
        self.prepare_rename_warning: str = ""
        self.prepare_fallback_desc: str = ""
        self.rename_should_fail: bool = False

    def check(self) -> tuple[int, dict[str, Any]]:
        self.calls.append(("check", {}))
        return 0, {
            "ok": True,
            "code": 0,
            "trusted": True,
            "gemini_installed": True,
            "gemini_running": True,
            "main_window_available": True,
            "sidebar_visible": True,
            "account_state": "resolved",
            "active_user_alias": self.account_alias,
            "connected_folders": [self.mount_dir],
        }

    def resolve_mount(self, project_dir: str) -> tuple[int, dict[str, Any]]:
        self.calls.append(("resolve-mount", {"dir": project_dir}))
        return 0, {
            "ok": True,
            "code": 0,
            "account_state": "resolved",
            "active_user_alias": self.account_alias,
            "folder_mode": "parent",
            "mount_dir": self.mount_dir,
            "target_dir": project_dir,
        }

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
        self.calls.append(
            (
                "send",
                {
                    "conv_id": conv_id,
                    "policy": policy.value,
                    "expected_account": expected_account,
                    "prompt_len": len(prompt),
                    "prompt": prompt,
                },
            )
        )
        assert policy == RunPolicy.STRICT_BACKGROUND, "正常发送必须严格为 strict-background"
        self._completed_convs.discard(conv_id)

        if self.send_behavior == "submission_unknown":
            return int(ExitCode.SUBMISSION_UNKNOWN), {
                "ok": False,
                "code": int(ExitCode.SUBMISSION_UNKNOWN),
                "submission_state": "submission_unknown",
                "error": "模拟发送后未确认",
            }
        if self.send_behavior == "pending_send":
            return int(ExitCode.SUBMISSION_UNKNOWN), {
                "ok": False,
                "code": int(ExitCode.SUBMISSION_UNKNOWN),
                "submission_state": "pending_send",
                "pending_send": True,
                "error": "模拟离线待发送",
            }
        if self.send_behavior == "draft_protected":
            return int(ExitCode.STRICT_BACKGROUND_BLOCKED), {
                "ok": False,
                "code": int(ExitCode.STRICT_BACKGROUND_BLOCKED),
                "submission_state": "failed",
                "draft_protected": True,
                "draft_len": 15,
                "error": "检测到用户未发送草稿",
            }

        # 解析提示词里的结束标记 DONE:<task_id>:<attempt_id>
        import re
        m = re.search(r"DONE:(task_[A-Za-z0-9_]+):(att_[A-Za-z0-9_]+)", prompt)
        if m and self.send_behavior == "confirm_and_write":
            tid, aid = m.group(1), m.group(2)
            res_path = Path(mount_dir) / ".gemini-agent-ipc" / tid / aid / "result.md"
            delay = self.write_delay_sec

            def _writer() -> None:
                time.sleep(delay)
                res_path.write_text(
                    f"已完成任务 {tid}\n{expected_done_marker(tid, aid)}\n",
                    encoding="utf-8",
                )
                self._completed_convs.add(conv_id)

            threading.Thread(target=_writer, daemon=True).start()

        return 0, {"ok": True, "code": 0, "submission_state": "confirmed", "conv_id": conv_id}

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
        self.calls.append(
            (
                "conv-status",
                {
                    "conv_id": conv_id,
                    "allowed_tools": list(allowed_tools or []),
                    "project_dir": project_dir,
                    "expected_dev_ino": expected_dev_ino,
                    "expected_account": expected_account,
                    "verify_idle": verify_idle,
                },
            )
        )
        if self.send_behavior == "needs_approval":
            if allowed_tools and "read_file" in allowed_tools:
                return 0, {
                    "ok": True,
                    "code": 0,
                    "conv_found": True,
                    "conv_selected": True,
                    "badge": "inProgress",
                    "in_progress": True,
                    "has_stop_button": True,
                    "stop_button_state": "present",
                    "account_verified": True,
                    "tool_allowed": "read_file",
                }
            return 0, {
                "ok": True,
                "code": 0,
                "conv_found": True,
                "conv_selected": True,
                "badge": "needsAttention",
                "needs_attention": True,
                "has_stop_button": False,
                "stop_button_state": "absent",
                "account_verified": True,
                "waiting_tool_name": "read_file",
            }
        if conv_id in self._completed_convs and not self.keep_active_after_write:
            return 0, {
                "ok": True,
                "code": 0,
                "conv_found": True,
                "conv_selected": True,
                "badge": "unread",
                "in_progress": False,
                "needs_attention": False,
                "pending_send": False,
                "failed_badge": False,
                "has_stop_button": False,
                "stop_button_state": "absent",
                "account_verified": True,
            }
        return 0, {
            "ok": True,
            "code": 0,
            "conv_found": True,
            "conv_selected": True,
            "badge": "inProgress",
            "in_progress": True,
            "has_stop_button": True,
            "stop_button_state": "present",
            "account_verified": True,
        }

    def stop(
        self,
        conv_id: str,
        *,
        policy: RunPolicy = RunPolicy.STRICT_BACKGROUND,
        expected_account: str = "",
        wait_sec: float = 10.0,
    ) -> tuple[int, dict[str, Any]]:
        self.calls.append(("stop", {"conv_id": conv_id, "expected_account": expected_account}))
        return (0 if self.stop_returns_true else int(ExitCode.SEND_FAILED)), {
            "ok": self.stop_returns_true,
            "code": 0 if self.stop_returns_true else int(ExitCode.SEND_FAILED),
            "stopped": self.stop_returns_true,
        }

    def prepare_slot(
        self,
        *,
        mount_dir: str,
        project_dir: str,
        slot_name: str = "",
    ) -> tuple[int, dict[str, Any]]:
        self._slot_seq += 1
        cid = (
            "sidebar.conversation.c_9999999999999999"
            if self._slot_seq == 1
            else f"sidebar.conversation.c_999999999999{self._slot_seq:04d}"
        )
        self.calls.append(
            ("prepare-slot", {"mount_dir": mount_dir, "project_dir": project_dir, "slot_name": slot_name})
        )
        if self.prepare_rename_warning:
            return 0, {
                "ok": True,
                "code": 0,
                "conv_id": cid,
                "display_name": self.prepare_fallback_desc,
                "sidebar_desc": self.prepare_fallback_desc,
                "renamed": False,
                "rename_warning": self.prepare_rename_warning,
            }
        applied = slot_name or f"[GA] {Path(project_dir).name or 'project'}"
        return 0, {
            "ok": True,
            "code": 0,
            "conv_id": cid,
            "display_name": applied,
            "sidebar_desc": applied,
            "renamed": True,
        }

    def rename_slot(
        self,
        *,
        conv_id: str,
        name: str,
        expected_account: str = "",
    ) -> tuple[int, dict[str, Any]]:
        self.calls.append(
            ("rename-slot", {"conv_id": conv_id, "name": name, "expected_account": expected_account})
        )
        if self.rename_should_fail:
            return int(ExitCode.SLOT_UNHEALTHY_OR_QUARANTINED), {
                "ok": False,
                "code": int(ExitCode.SLOT_UNHEALTHY_OR_QUARANTINED),
                "conv_id": conv_id,
                "renamed": False,
                "error": "模拟 Rename 弹窗未出现",
            }
        return 0, {
            "ok": True,
            "code": 0,
            "conv_id": conv_id,
            "display_name": name,
            "sidebar_desc": name,
            "renamed": True,
        }


class TestSchedulerDaemonMcp(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="ga-e2e-", dir=("/tmp" if sys.platform == "darwin" else None)))
        self.mount = self.tmp / "mount"
        self.proj = self.mount / "proj"
        self.state_dir = self.tmp / "state"
        self.mount.mkdir()
        self.proj.mkdir()
        self.cfg = AgentConfig(
            state_dir=self.state_dir,
            guardrails=GuardrailConfig(
                max_concurrent_tasks=2,
                min_dispatch_interval_sec=0.0,
                max_tasks_per_hour=50,
                max_tasks_per_day=100,
                circuit_breaker_failure_streak=3,
            ),
            diagnostic_log_dir=self.tmp / "empty_logs",
            chatinfo_cache_root=self.tmp / "empty_cache",
            app_settings_store=self.tmp / "missing_settings.store",
            local_mcp_store=self.tmp / "missing_local_mcp.store",
            poll_interval_sec=0.05,
            ax_fallback_poll_sec=0.1,
            stop_timeout_sec=5.0,
        )
        self.fake_ax = FakeAXClient(str(self.mount))
        self.scheduler = TaskScheduler(self.cfg, ax_client=self.fake_ax)  # type: ignore[arg-type]
        self.daemon = SupervisorDaemon(self.cfg, scheduler=self.scheduler)
        await self.daemon.start()
        self.client = DaemonClient(self.cfg)

    async def asyncTearDown(self) -> None:
        await self.daemon.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    async def test_strict_background_no_slots_never_calls_prepare_slot(self) -> None:
        resp = await self.client.call(
            "submit",
            {"project_dir": str(self.proj), "brief_text": "hello", "caller_id": "agentA"},
            auto_start=False,
        )
        self.assertFalse(resp["ok"])
        self.assertEqual(resp["code"], int(ExitCode.UNMOUNTED_OR_NO_SLOT))
        self.assertFalse(any(c[0] == "prepare-slot" for c in self.fake_ax.calls))

    async def test_prefixed_submissions_share_one_new_slot_and_skip_other_prefixes(self) -> None:
        self.scheduler.store.register_slot(
            account_alias="user1",
            conv_id="sidebar.conversation.c_aaaaaaaa11111111",
            canonical_mount=str(self.mount),
            canonical_project=str(self.proj),
            display_name="[GA-AGY] proj",
        )
        params = {
            "project_dir": str(self.proj), "brief_text": "hello",
            "caller_id": "mcp_claude", "slot_prefix": "GA-CX", "reserve_sec": 60,
        }
        submissions = await asyncio.gather(*(
            self.client.call("submit", params, auto_start=False) for _ in range(2)
        ))
        self.assertEqual(sum(r["ok"] for r in submissions), 1)
        accepted = next(r for r in submissions if r["ok"])
        self.assertEqual(accepted["slot_name"], "[GA-CX] proj")
        prep_calls = [args for action, args in self.fake_ax.calls if action == "prepare-slot"]
        self.assertEqual([args["slot_name"] for args in prep_calls], ["[GA-CX] proj"])
        await self.client.call("wait_task", {
            "task_id": accepted["task_id"], "caller_id": "mcp_claude", "timeout_sec": 5,
        })
        self.assertTrue(all(
            args["conv_id"] == accepted["conv_id"] for action, args in self.fake_ax.calls if action == "send"
        ))

    async def test_submission_unknown_quarantines_slot_and_never_retries(self) -> None:
        cid = "sidebar.conversation.c_aaaaaaaa11111111"
        self.scheduler.store.register_slot(
            account_alias="user1",
            conv_id=cid,
            canonical_mount=str(self.mount),
            canonical_project=str(self.proj),
        )
        self.fake_ax.send_behavior = "submission_unknown"
        sub = await self.client.call(
            "submit",
            {"project_dir": str(self.proj), "brief_text": "do work", "caller_id": "agentA"},
            auto_start=False,
        )
        self.assertTrue(sub["ok"])
        waited = await self.client.call(
            "wait_task",
            {"task_id": sub["task_id"], "caller_id": "agentA"},
            auto_start=False,
        )
        self.assertEqual(waited["task"]["state"], TaskState.SUBMISSION_UNKNOWN.value)
        # 绝不二次盲重发：send 只调用了 1 次
        send_calls = [c for c in self.fake_ax.calls if c[0] == "send"]
        self.assertEqual(len(send_calls), 1)
        # 槽位必须进入 quarantined
        slot = self.scheduler.store.get_slot("user1", cid)
        assert slot is not None
        self.assertEqual(slot.state, SlotState.QUARANTINED)

    async def test_cancel_and_unverified_stop_quarantines(self) -> None:
        cid = "sidebar.conversation.c_bbbbbbbb22222222"
        self.scheduler.store.register_slot(
            account_alias="user1",
            conv_id=cid,
            canonical_mount=str(self.mount),
            canonical_project=str(self.proj),
        )
        self.fake_ax.send_behavior = "hang_for_cancel"
        self.fake_ax.stop_returns_true = False
        sub = await self.client.call(
            "submit",
            {"project_dir": str(self.proj), "brief_text": "long task", "caller_id": "agentA"},
            auto_start=False,
        )
        await asyncio.sleep(0.15)
        # Caller B 跨调用者取消必须被拒绝
        forbid = await self.client.call("cancel", {"task_id": sub["task_id"], "caller_id": "agentB"}, auto_start=False)
        self.assertFalse(forbid["ok"])
        self.assertEqual(forbid["code"], int(ExitCode.CALLER_FORBIDDEN))

        # Caller A 取消：由于模拟 stop 未确认，必须隔离槽位且有限时间返回不自锁
        can = await self.client.call("cancel", {"task_id": sub["task_id"], "caller_id": "agentA"}, auto_start=False)
        self.assertTrue(can["ok"])
        self.assertEqual(can["state"], TaskState.CANCELLED.value)
        slot = self.scheduler.store.get_slot("user1", cid)
        assert slot is not None
        self.assertEqual(slot.state, SlotState.QUARANTINED)

    async def test_manual_approval_default_and_private_allowlist(self) -> None:
        cid = "sidebar.conversation.c_cccccccc33333333"
        self.scheduler.store.register_slot(
            account_alias="user1",
            conv_id=cid,
            canonical_mount=str(self.mount),
            canonical_project=str(self.proj),
        )
        self.fake_ax.send_behavior = "needs_approval"
        sub = await self.client.call(
            "submit",
            {"project_dir": str(self.proj), "brief_text": "check", "caller_id": "agentA", "timeout_sec": 5.0},
            auto_start=False,
        )
        await asyncio.sleep(0.25)
        view = await self.client.call("get_task", {"task_id": sub["task_id"], "caller_id": "agentA"}, auto_start=False)
        self.assertEqual(view["task"]["state"], TaskState.WAITING_APPROVAL.value)
        self.assertEqual(view["task"]["waiting_tool_name"], "read_file")
        # 确认默认 manual 模式下给 Swift 传入的 allowed_tools 为空列表
        cs_calls = [c[1]["allowed_tools"] for c in self.fake_ax.calls if c[0] == "conv-status"]
        self.assertTrue(cs_calls and all(len(x) == 0 for x in cs_calls))
        await self.client.call("cancel", {"task_id": sub["task_id"], "caller_id": "agentA"}, auto_start=False)

    async def test_async_mcp_large_payload_error_isolation_and_disconnect_survival(self) -> None:
        cid = "sidebar.conversation.c_dddddddd44444444"
        self.scheduler.store.register_slot(
            account_alias="user1",
            conv_id=cid,
            canonical_mount=str(self.mount),
            canonical_project=str(self.proj),
        )
        self.fake_ax.send_behavior = "confirm_and_write"
        self.fake_ax.write_delay_sec = 0.25

        # 构造 > 80 KiB 的超大 brief_text，验证突破 Python 3.9 64 KiB StreamReader 上限
        big_brief = "长任务书内容\n" + ("A" * 85000)

        mcp = AsyncMcpServer(self.cfg, daemon_client=self.client, caller_id="mcp_client_1")
        reader = asyncio.StreamReader(limit=16 * 1024 * 1024)
        outputs: list[dict[str, Any]] = []

        async def _capture_send(obj: dict[str, Any]) -> None:
            outputs.append(obj)

        mcp._send_json = _capture_send  # type: ignore[method-assign]

        # 同时喂入：initialize、非法 NaN JSON、数组请求、缺参工具调用、通知（不得回包）、85KB submit、以及紧随其后的 ping
        lines = [
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}}),
            '{"jsonrpc":"2.0","id":2,"method":"ping","params":{"x":NaN}}',
            "[1,2,3]",
            json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "submit", "arguments": {"dir": str(self.proj)}}}),
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
            json.dumps({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "submit", "arguments": {"dir": str(self.proj), "brief_text": big_brief}}}),
            json.dumps({"jsonrpc": "2.0", "id": 5, "method": "ping"}),
        ]
        for ln in lines:
            reader.feed_data((ln + "\n").encode("utf-8"))
        # 立即喂 EOF 模拟 MCP 客户端断开 stdio！验证 Daemon 里的后台任务不受影响继续完成！
        reader.feed_eof()

        await mcp.serve_streams(reader)
        # 确认每个带 id 请求都有响应，通知无响应，且无进程崩溃
        by_id = {o.get("id"): o for o in outputs if o.get("id") is not None}
        self.assertEqual(by_id[1]["result"]["protocolVersion"], "2025-11-25")
        self.assertTrue(by_id[3]["result"]["isError"])  # 缺 brief_text 返回工具级 isError=True
        self.assertEqual(by_id[5]["result"], {})  # 异常后 ping 依然正常响应
        submit_payload = json.loads(by_id[4]["result"]["content"][0]["text"])
        self.assertTrue(submit_payload["ok"])
        tid = submit_payload["task_id"]

        # 模拟新 MCP 客户端重连（原 stdio 已断开），验证 Daemon 托管的任务完整跑完并可分页取快照
        waited = await self.client.call("wait_task", {"task_id": tid, "caller_id": "mcp_client_1"}, auto_start=False)
        self.assertTrue(waited["ok"])
        self.assertEqual(waited["task"]["state"], TaskState.COMPLETED.value)
        mcp2 = AsyncMcpServer(self.cfg, daemon_client=self.client, caller_id="mcp_client_1")
        res_msg = await mcp2.handle_message(
            {"jsonrpc": "2.0", "id": 99, "method": "tools/call", "params": {"name": "get_result", "arguments": {"task_id": tid, "offset_chars": 0, "max_chars": 1000}}}
        )
        assert res_msg is not None
        res_payload = json.loads(res_msg["result"]["content"][0]["text"])
        self.assertTrue(res_payload["ok"])
        self.assertEqual(res_payload["state"], TaskState.COMPLETED.value)
        self.assertIn(tid, res_payload["result"]["content"])

    def test_setup_agent_safe_merge_corrupt_protection_and_rollback(self) -> None:
        fake_home = self.tmp / "fake_home"
        (fake_home / ".gemini" / "config").mkdir(parents=True)
        (fake_home / ".codex").mkdir(parents=True)

        # 损坏的 JSON 绝不覆盖清零
        bad_json = fake_home / ".gemini" / "config" / "mcp_config.json"
        bad_json.write_text("{broken json", encoding="utf-8")
        r_bad = configure_agents(["antigravity"], home_dir=fake_home)
        self.assertFalse(r_bad["ok"])
        self.assertEqual(bad_json.read_text(encoding="utf-8"), "{broken json")

        # 正常 JSON 与 TOML 的 dry-run -> upsert -> 幂等 -> uninstall 回滚
        bad_json.write_text('{"mcpServers": {"other": {"command": "x"}}}\n', encoding="utf-8")
        toml_path = fake_home / ".codex" / "config.toml"
        toml_path.write_text('model = "gpt-6.3-astra"\n', encoding="utf-8")

        r_dry = configure_agents(["antigravity", "codex"], home_dir=fake_home, dry_run=True)
        self.assertTrue(r_dry["ok"])
        self.assertNotIn("gemini-agent", toml_path.read_text(encoding="utf-8"))

        r_up = configure_agents(["antigravity", "codex"], home_dir=fake_home)
        self.assertTrue(r_up["ok"])
        # 保留已有配置且幂等重复写入不翻倍
        r_up2 = configure_agents(["antigravity", "codex"], home_dir=fake_home)
        self.assertTrue(r_up2["ok"])
        self.assertEqual(toml_path.read_text(encoding="utf-8").count("BEGIN gemini-agent"), 1)
        self.assertIn('GEMINI_AGENT_CALLER_ID = "mcp_codex"', toml_path.read_text(encoding="utf-8"))
        cfg_ag = json.loads(bad_json.read_text(encoding="utf-8"))["mcpServers"]
        self.assertIn("other", cfg_ag)
        self.assertEqual(cfg_ag["gemini-agent"]["env"]["GEMINI_AGENT_CALLER_ID"], "mcp_antigravity")

        r_un = configure_agents(["antigravity", "codex"], home_dir=fake_home, uninstall=True)
        self.assertTrue(r_un["ok"])
        self.assertNotIn("gemini-agent", toml_path.read_text(encoding="utf-8"))
        self.assertIn('model = "gpt-6.3-astra"', toml_path.read_text(encoding="utf-8"))
        self.assertNotIn("gemini-agent", json.loads(bad_json.read_text(encoding="utf-8"))["mcpServers"])

    async def test_custom_local_mcp_auto_propagated_to_dispatch_prompt_and_doctor(self) -> None:
        import sqlite3

        mcp_store = self.tmp / "custom-local-mcp-servers.store"
        conn = sqlite3.connect(str(mcp_store))
        conn.execute("CREATE TABLE ZPERSISTENTCUSTOMLOCALMCPSERVER (Z_PK INTEGER PRIMARY KEY, ZISBUNDLED INTEGER, ZNAME VARCHAR)")
        conn.execute("INSERT INTO ZPERSISTENTCUSTOMLOCALMCPSERVER VALUES (1, 0, 'sample-ssh-mcp')")
        conn.execute("INSERT INTO ZPERSISTENTCUSTOMLOCALMCPSERVER VALUES (2, 1, 'BundledTool')")
        conn.commit()
        conn.close()
        self.cfg.local_mcp_store = mcp_store

        doc = await self.scheduler.doctor()
        self.assertEqual(doc["observers"]["local_mcp_servers"]["status"], "observed")
        self.assertEqual(doc["observers"]["local_mcp_servers"]["custom_names"], ["sample-ssh-mcp"])

        cid = "sidebar.conversation.c_eeeeeeee55555555"
        self.scheduler.store.register_slot(
            account_alias="user1",
            conv_id=cid,
            canonical_mount=str(self.mount),
            canonical_project=str(self.proj),
        )
        # 故意在任务书中仅写裸名称 sample-ssh-mcp（不加 @）并开启 quality_gate
        sub = await self.client.call(
            "submit",
            {
                "project_dir": str(self.proj),
                "brief_text": "请使用 sample-ssh-mcp 连接到目标主机检查日志。",
                "caller_id": "agentA",
                "enable_quality_gate": True,
            },
            auto_start=False,
        )
        self.assertTrue(sub["ok"])
        tid = sub["task_id"]
        waited = await self.client.call("wait_task", {"task_id": tid, "caller_id": "agentA"}, auto_start=False)
        # 开启 quality_gate 且 FakeAXClient 仅写入简短结果时，协议已交付但质量门禁生效降级为 PARTIAL
        self.assertEqual(waited["task"]["state"], TaskState.PARTIAL.value)
        self.assertTrue(waited["task"]["protocol_delivered"])
        self.assertFalse(waited["task"]["quality_passed"])

        send_calls = [c[1] for c in self.fake_ax.calls if c[0] == "send"]
        self.assertEqual(len(send_calls), 1)
        sent_prompt = send_calls[0]["prompt"]
        self.assertTrue(sent_prompt.startswith("@sample-ssh-mcp 【独立新任务】"), sent_prompt)
        self.assertIn("本次已开启质量门禁", sent_prompt)

        evs = self.scheduler.store.list_events(tid, limit=50)
        pre_evs = [e for e in evs if e.get("event_type") == "pre_dispatch_meta"]
        self.assertEqual(len(pre_evs), 1)
        self.assertEqual(pre_evs[0]["detail"]["prompt_mentions"], ["sample-ssh-mcp"])

    def test_store_migrates_legacy_slots_table_adding_display_name(self) -> None:
        import sqlite3
        from gemini_agent.store import StateStore

        legacy_db = self.tmp / "legacy_state.db"
        conn = sqlite3.connect(str(legacy_db))
        conn.executescript(
            """
            CREATE TABLE slots (
                account_alias TEXT NOT NULL,
                conv_id TEXT NOT NULL,
                canonical_mount TEXT NOT NULL,
                canonical_project TEXT NOT NULL,
                state TEXT NOT NULL,
                turns INTEGER NOT NULL DEFAULT 0,
                lease_epoch INTEGER NOT NULL DEFAULT 0,
                active_task_id TEXT NOT NULL DEFAULT '',
                owner_caller_id TEXT NOT NULL DEFAULT '',
                reserved_until REAL NOT NULL DEFAULT 0.0,
                quarantine_reason TEXT NOT NULL DEFAULT '',
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                PRIMARY KEY (account_alias, conv_id)
            );
            INSERT INTO slots VALUES (
                'user1', 'sidebar.conversation.c_legacy0001',
                '/tmp/m', '/tmp/m/demo', 'available',
                0, 1, '', '', 0.0, '', 100.0, 100.0
            );
            """
        )
        conn.commit()
        conn.close()

        store = StateStore(legacy_db)
        slot = store.get_slot("user1", "sidebar.conversation.c_legacy0001")
        self.assertIsNotNone(slot)
        assert slot is not None
        self.assertEqual(slot.display_name, "")

        updated = store.update_slot_display_name("user1", "sidebar.conversation.c_legacy0001", "[GA] demo")
        self.assertIsNotNone(updated)
        assert updated is not None
        self.assertEqual(updated.display_name, "[GA] demo")

    async def test_slot_naming_prepare_pool_defaults_custom_and_fallback(self) -> None:
        from gemini_agent.scheduler import format_default_slot_name, sanitize_slot_name

        self.assertEqual(sanitize_slot_name("  [GA]   demo\n\tapp "), "[GA] demo app")
        self.assertEqual(len(sanitize_slot_name("x" * 80)), 64)
        self.assertEqual(format_default_slot_name(str(self.proj), index=1), "[GA] proj")
        self.assertEqual(format_default_slot_name(str(self.proj), index=2), "[GA] proj #2")

        # 1) 首次默认命名 -> [GA] proj
        r1 = await self.client.call("prepare_pool", {"project_dir": str(self.proj), "count": 1}, auto_start=False)
        self.assertTrue(r1["ok"])
        self.assertEqual(r1["created"][0]["display_name"], "[GA] proj")
        self.assertTrue(r1["created"][0]["renamed"])

        # 2) 再次默认建槽 -> 自动编号 [GA] proj #2
        r2 = await self.client.call("prepare_pool", {"project_dir": str(self.proj), "count": 1}, auto_start=False)
        self.assertTrue(r2["ok"])
        self.assertEqual(r2["created"][0]["display_name"], "[GA] proj #2")

        # 3) 自定义名称批量建 2 个槽位 -> [GA] Audit 与 [GA] Audit #2
        r3 = await self.client.call(
            "prepare_pool",
            {"project_dir": str(self.proj), "count": 2, "name": "[GA] Audit"},
            auto_start=False,
        )
        self.assertTrue(r3["ok"])
        self.assertEqual([c["display_name"] for c in r3["created"]], ["[GA] Audit", "[GA] Audit #2"])

        # 4) 原生重命名 UI 改版降级失败时不阻断建槽，如实记录侧边栏标题与告警
        self.fake_ax.prepare_rename_warning = "未找到 Rename 弹窗"
        self.fake_ax.prepare_fallback_desc = "Fallback Auto Title"
        r4 = await self.client.call("prepare_pool", {"project_dir": str(self.proj), "count": 1}, auto_start=False)
        self.assertTrue(r4["ok"])
        self.assertEqual(r4["created"][0]["display_name"], "Fallback Auto Title")
        self.assertFalse(r4["created"][0]["renamed"])
        self.assertIn("Rename", r4["created"][0]["rename_warning"])

    async def test_rename_slot_updates_db_rejects_leased_and_never_exposed_to_mcp(self) -> None:
        import subprocess
        from gemini_agent.ax_client import DEFAULT_HELPER_BIN
        from gemini_agent.cli import build_parser
        from gemini_agent.mcp_server import TOOLS
        from gemini_agent.plugin_bridge import SUPPORTED_BRIDGE_TOOLS

        # 1) 严禁将 rename_slot 暴露给 MCP 或 Magpie LLM 工具面
        self.assertNotIn("rename_slot", {t["name"] for t in TOOLS})
        self.assertNotIn("rename_slot", SUPPORTED_BRIDGE_TOOLS)

        # 2) CLI 参数解析支持 prepare-pool --name 与 rename-slot
        parser = build_parser()
        ns_prep = parser.parse_args(["prepare-pool", "--project", str(self.proj), "--name", "[GA] Custom"])
        self.assertEqual(ns_prep.name, "[GA] Custom")
        ns_ren = parser.parse_args(["rename-slot", "--conv-id", "sidebar.conversation.c_1", "--name", "[GA] Renamed", "--account", "user1"])
        self.assertEqual(ns_ren.conv_id, "sidebar.conversation.c_1")
        self.assertEqual(ns_ren.name, "[GA] Renamed")
        self.assertEqual(ns_ren.account, "user1")

        # 3) 空闲槽位重命名成功并落库
        cid = "sidebar.conversation.c_ren0000000000001"
        self.scheduler.store.register_slot(
            account_alias="user1",
            conv_id=cid,
            canonical_mount=str(self.mount),
            canonical_project=str(self.proj),
            display_name="[GA] OldName",
        )
        res_ok = await self.client.call(
            "rename_slot",
            {"conv_id": cid, "name": "[GA] NewName"},
            auto_start=False,
        )
        self.assertTrue(res_ok["ok"])
        self.assertTrue(res_ok["renamed"])
        self.assertEqual(res_ok["display_name"], "[GA] NewName")
        ps = await self.client.call("pool_status", {"project_dir": str(self.proj)}, auto_start=False)
        self.assertEqual(ps["slots"][0]["display_name"], "[GA] NewName")

        # 4) 拒绝重命名正在执行任务（leased）的在途槽位，且不触发 AX rename-slot
        slot_leased, _ = self.scheduler.store.acquire_project_slot(
            account_alias="user1",
            canonical_project=str(self.proj),
            task_id="task_busy_1",
            caller_id="agentA",
            max_turns=10,
        )
        self.assertIsNotNone(slot_leased)
        before_ren_calls = len([c for c in self.fake_ax.calls if c[0] == "rename-slot"])
        res_busy = await self.client.call(
            "rename_slot",
            {"conv_id": cid, "name": "[GA] ShouldReject"},
            auto_start=False,
        )
        self.assertFalse(res_busy["ok"])
        self.assertEqual(res_busy["code"], int(ExitCode.RATE_LIMITED))
        after_ren_calls = len([c for c in self.fake_ax.calls if c[0] == "rename-slot"])
        self.assertEqual(before_ren_calls, after_ren_calls)

        # 5) 原生二进制 strict-background 硬拒 rename-slot（返回 code=12）
        if DEFAULT_HELPER_BIN.is_file():
            proc = subprocess.run(
                [
                    str(DEFAULT_HELPER_BIN),
                    "rename-slot",
                    "--policy",
                    "strict-background",
                    "--conv-id",
                    "sidebar.conversation.c_dummy",
                    "--name",
                    "[GA] Test",
                ],
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(proc.returncode, int(ExitCode.STRICT_BACKGROUND_BLOCKED))
            body = json.loads(proc.stdout.strip())
            self.assertFalse(body["ok"])
            self.assertEqual(body["code"], int(ExitCode.STRICT_BACKGROUND_BLOCKED))

    async def test_submit_and_waiting_approval_propagate_slot_name(self) -> None:
        cid = "sidebar.conversation.c_appr000000000001"
        self.scheduler.store.register_slot(
            account_alias="user1",
            conv_id=cid,
            canonical_mount=str(self.mount),
            canonical_project=str(self.proj),
            display_name="[GA] MyDemo",
        )
        self.fake_ax.send_behavior = "needs_approval"
        sub = await self.client.call(
            "submit",
            {
                "project_dir": str(self.proj),
                "brief_text": "检查构建配置",
                "caller_id": "agentA",
            },
            auto_start=False,
        )
        self.assertTrue(sub["ok"])
        self.assertEqual(sub["slot_name"], "[GA] MyDemo")
        tid = sub["task_id"]

        view: dict[str, Any] = {}
        for _ in range(30):
            view = await self.client.call("get_task", {"task_id": tid, "caller_id": "agentA"}, auto_start=False)
            if view.get("task", {}).get("state") == TaskState.WAITING_APPROVAL.value:
                break
            await asyncio.sleep(0.05)
        self.assertEqual(view["task"]["state"], TaskState.WAITING_APPROVAL.value)
        self.assertEqual(view["slot_name"], "[GA] MyDemo")
        self.assertEqual(view["task"]["slot_name"], "[GA] MyDemo")
        self.assertIn("[GA] MyDemo", view.get("approval_hint", ""))
        self.assertIn("read_file", view.get("approval_hint", ""))

        # 清理挂起任务
        await self.client.call("cancel", {"task_id": tid, "caller_id": "agentA"}, auto_start=False)


if __name__ == "__main__":
    unittest.main()
