"""单测：Kimi Code ([GA-KM]) / Kimi Work ([GA-KW]) 前缀与配置接入，以及 Rename this chat 弹窗防卡死与发送前防御性清理。"""
from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

from gemini_agent.ax_client import AXClient, resolve_working_swiftc
from gemini_agent.cli import build_parser
from gemini_agent.config import AgentConfig
from gemini_agent.models import ExitCode, SlotState, TaskState
from gemini_agent.scheduler import (
    TaskScheduler,
    format_default_slot_name,
    resolve_slot_prefix,
)
from gemini_agent.setup_agent import configure_agents
from gemini_agent.store import StateStore


class _StubAXModalState:
    """模拟 Gemini.app 的 AXUI 与 Rename this chat 弹窗状态机。"""

    def __init__(
        self,
        mount_dir: str,
        *,
        initial_modal_open: bool = False,
        modal_kind: str = "rename_chat",
        dismiss_succeeds: bool = True,
        rename_succeeds: bool = True,
        rename_leaves_modal_open: bool = False,
        auto_deliver_on_send: bool = False,
    ) -> None:
        self.mount_dir = mount_dir
        self.modal_open = initial_modal_open
        self.modal_kind = modal_kind
        self.dismiss_succeeds = dismiss_succeeds
        self.rename_succeeds = rename_succeeds
        self.rename_leaves_modal_open = rename_leaves_modal_open
        self.auto_deliver_on_send = auto_deliver_on_send
        self.dismiss_calls = 0
        self.send_calls = 0
        self.rename_calls = 0
        self.seen_slot_names: list[str] = []

    def resolve_mount(self, project_dir: str) -> tuple[int, dict[str, Any]]:
        return 0, {"ok": True, "active_user_alias": "user1", "mount_dir": self.mount_dir}

    def check(self) -> tuple[int, dict[str, Any]]:
        return 0, {
            "ok": True,
            "active_user_alias": "user1",
            "trusted": True,
            "gemini_installed": True,
            "gemini_running": True,
            "main_window_available": True,
            "sidebar_visible": True,
        }

    def dismiss_modal(self, **kwargs: Any) -> tuple[int, dict[str, Any]]:
        self.dismiss_calls += 1
        if not self.modal_open:
            return 0, {
                "ok": True,
                "code": 0,
                "modal_dismissed": False,
                "modal_diagnostic": "no_modal_present",
            }
        if self.dismiss_succeeds:
            self.modal_open = False
            return 0, {
                "ok": True,
                "code": 0,
                "modal_dismissed": True,
                "modal_kind": self.modal_kind,
                "modal_diagnostic": "dismissed_via_cancel_button",
            }
        return int(ExitCode.SLOT_UNHEALTHY_OR_QUARANTINED), {
            "ok": False,
            "code": int(ExitCode.SLOT_UNHEALTHY_OR_QUARANTINED),
            "modal_dismissed": False,
            "modal_kind": self.modal_kind,
            "modal_diagnostic": "modal_dismiss_failed(kind=rename_chat,remaining=1)",
            "error": "检测到残留模态弹窗但关闭失败",
        }

    def prepare_slot(self, *, mount_dir: str, project_dir: str, slot_name: str = "") -> tuple[int, dict[str, Any]]:
        self.seen_slot_names.append(slot_name)
        if not self.rename_succeeds:
            return 0, {
                "ok": True,
                "conv_id": f"c_prep_{len(self.seen_slot_names)}",
                "display_name": "New Chat",
                "renamed": False,
                "rename_warning": "rename_confirm_modal_stuck",
                "modal_dismissed": True,
                "modal_diagnostic": "rename_confirm_failed_then_dismissed: dismissed_via_cancel_button",
            }
        return 0, {
            "ok": True,
            "conv_id": f"c_prep_{len(self.seen_slot_names)}",
            "display_name": slot_name,
            "renamed": True,
        }

    def rename_slot(self, *, conv_id: str, name: str, expected_account: str = "") -> tuple[int, dict[str, Any]]:
        self.rename_calls += 1
        if self.rename_succeeds:
            self.modal_open = False
            return 0, {
                "ok": True,
                "code": 0,
                "conv_id": conv_id,
                "display_name": name,
                "renamed": True,
                "sidebar_desc": name,
            }
        if self.rename_leaves_modal_open:
            self.modal_open = True
            return int(ExitCode.SLOT_UNHEALTHY_OR_QUARANTINED), {
                "ok": False,
                "code": int(ExitCode.SLOT_UNHEALTHY_OR_QUARANTINED),
                "conv_id": conv_id,
                "renamed": False,
                "error": "rename_confirm_timeout",
                "modal_dismissed": False,
                "modal_diagnostic": "confirm_clicked_but_modal_remained",
            }
        self.modal_open = False
        return int(ExitCode.SLOT_UNHEALTHY_OR_QUARANTINED), {
            "ok": False,
            "code": int(ExitCode.SLOT_UNHEALTHY_OR_QUARANTINED),
            "conv_id": conv_id,
            "renamed": False,
            "error": "rename_confirm_failed_and_dismissed",
            "modal_dismissed": True,
            "modal_diagnostic": "dismissed_via_cancel_button",
        }

    def send(self, **kwargs: Any) -> tuple[int, dict[str, Any]]:
        self.send_calls += 1
        if self.modal_open:
            return int(ExitCode.SLOT_UNHEALTHY_OR_QUARANTINED), {
                "ok": False,
                "code": int(ExitCode.SLOT_UNHEALTHY_OR_QUARANTINED),
                "submission_state": "pre_send_failed",
                "error": "modal_blocking_send",
            }
        if self.auto_deliver_on_send:
            # 从提示词中解析 result.md 路径和 DONE 标记并落盘，模拟 Gemini 顺利交付
            prompt = str(kwargs.get("prompt") or "")
            import re

            m_done = re.search(r"DONE:(task_[A-Za-z0-9_]+):(att_[A-Za-z0-9_]+)", prompt)
            if m_done:
                tid, aid = m_done.group(1), m_done.group(2)
                res_path = Path(self.mount_dir) / ".gemini-agent-ipc" / tid / aid / "result.md"
                res_path.parent.mkdir(parents=True, exist_ok=True)
                res_path.write_text(f"OK from stub\nDONE:{tid}:{aid}\n", encoding="utf-8")
        return 0, {"ok": True, "submission_state": "confirmed"}

    def conv_status(self, conv_id: str, **kwargs: Any) -> tuple[int, dict[str, Any]]:
        return 0, {
            "ok": True,
            "conv_found": True,
            "account_verified": True,
            "active_user_alias": "user1",
            "conv_selected": True,
            "badge": "none",
            "in_progress": False,
            "has_stop_button": False,
            "stop_button_state": "absent",
        }

    def stop(self, conv_id: str, **kwargs: Any) -> tuple[int, dict[str, Any]]:
        return 0, {
            "ok": True,
            "stopped": True,
            "badge": "none",
            "stop_button_state": "absent",
            "has_stop_button": False,
        }


class TestKimiPrefixesAndConfig(unittest.TestCase):
    def test_resolve_slot_prefix_kimi_code_and_kimi_work(self) -> None:
        # Kimi Code -> [GA-KM]
        for caller in ("mcp_km", "km", "kimi-code", "kimi_code", "kimicode", "kimi", "kimi-cli", "magpie_km"):
            self.assertEqual(resolve_slot_prefix(caller_id=caller), "[GA-KM]", msg=f"caller={caller}")
        self.assertEqual(resolve_slot_prefix(caller_id="mcp_anon", client_name="Kimi Code"), "[GA-KM]")
        self.assertEqual(resolve_slot_prefix(caller_id="mcp_claude", host_override="km"), "[GA-KM]")
        self.assertEqual(resolve_slot_prefix(caller_id="mcp_claude", host_override="kimi-code"), "[GA-KM]")

        # Kimi Work -> [GA-KW] (must not be swallowed by generic "kimi")
        for caller in ("mcp_kw", "kw", "kimi-work", "kimi_work", "kimiwork", "magpie_kw"):
            self.assertEqual(resolve_slot_prefix(caller_id=caller), "[GA-KW]", msg=f"caller={caller}")
        self.assertEqual(resolve_slot_prefix(caller_id="mcp_anon", client_name="Kimi Work"), "[GA-KW]")
        self.assertEqual(resolve_slot_prefix(caller_id="mcp_km", host_override="kw"), "[GA-KW]")
        self.assertEqual(resolve_slot_prefix(caller_id="mcp_km", host_override="kimi-work"), "[GA-KW]")

    def test_format_default_slot_name_kimi_prefixes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            proj = Path(td) / "demo_repo"
            proj.mkdir()
            self.assertEqual(format_default_slot_name(str(proj), index=1, prefix="[GA-KM]"), "[GA-KM] demo_repo")
            self.assertEqual(format_default_slot_name(str(proj), index=2, prefix="[GA-KM]"), "[GA-KM] demo_repo #2")
            self.assertEqual(format_default_slot_name(str(proj), index=1, prefix="[GA-KW]"), "[GA-KW] demo_repo")

    def test_setup_agent_and_cli_support_km_and_kw(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            res = configure_agents(["km"], home_dir=tmp_path)
            self.assertTrue(res["ok"])
            km_cfg = tmp_path / ".kimi-code" / "mcp.json"
            self.assertTrue(km_cfg.is_file())
            data = json.loads(km_cfg.read_text(encoding="utf-8"))
            self.assertEqual(data["mcpServers"]["gemini-agent"]["env"]["GEMINI_AGENT_CALLER_ID"], "mcp_km")

            parser = build_parser()
            ns_sa = parser.parse_args(["setup-agent", "--agent", "km", "--dry-run"])
            self.assertEqual(ns_sa.agent, ["km"])
            ns_prep_km = parser.parse_args(["prepare-pool", "--project", str(tmp_path), "--host", "km", "--caller-id", "mcp_km"])
            self.assertEqual(ns_prep_km.host, "km")
            self.assertEqual(ns_prep_km.caller_id, "mcp_km")
            ns_prep_kw = parser.parse_args(["prepare-pool", "--project", str(tmp_path), "--host", "kw"])
            self.assertEqual(ns_prep_kw.host, "kw")

    def test_store_slot_prefix_affinity_for_kimi(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            store = StateStore(tmp_path / "state.db")
            proj = str((tmp_path / "app").resolve())
            mount = str(tmp_path.resolve())

            store.register_slot(account_alias="u1", conv_id="c_kw", canonical_mount=mount, canonical_project=proj, display_name="[GA-KW] app")
            store.register_slot(account_alias="u1", conv_id="c_ga", canonical_mount=mount, canonical_project=proj, display_name="[GA] app")
            store.register_slot(account_alias="u1", conv_id="c_km", canonical_mount=mount, canonical_project=proj, display_name="[GA-KM] app")

            s1, st1 = store.acquire_project_slot(account_alias="u1", canonical_project=proj, task_id="t1", caller_id="mcp_km", max_turns=20, preferred_prefix="[GA-KM]")
            self.assertEqual(st1, "acquired")
            assert s1 is not None
            self.assertEqual(s1.conv_id, "c_km")

            s2, st2 = store.acquire_project_slot(account_alias="u1", canonical_project=proj, task_id="t2", caller_id="mcp_kw", max_turns=20, preferred_prefix="[GA-KW]")
            self.assertEqual(st2, "acquired")
            assert s2 is not None
            self.assertEqual(s2.conv_id, "c_kw")

    def test_native_swift_self_test_includes_modal_helpers(self) -> None:
        if not resolve_working_swiftc():
            self.skipTest("swiftc unavailable in test environment")
        with tempfile.TemporaryDirectory() as td:
            cfg = AgentConfig.load(str(Path(td) / "state"))
            ax = AXClient(cfg)
            rc, data = ax.self_test()
            self.assertEqual(rc, 0, msg=f"self-test failed: {data}")
            self.assertTrue(data.get("ok"), msg=f"self-test not ok: {data}")


class TestRenameModalRecoveryAsync(unittest.IsolatedAsyncioTestCase):
    async def test_rename_slot_success_updates_display_name(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            proj = tmp_path / "proj"
            proj.mkdir()
            cfg = AgentConfig.load(str(tmp_path / "state"))
            store = StateStore(cfg.db_path)
            store.register_slot(
                account_alias="user1",
                conv_id="c_1",
                canonical_mount=str(tmp_path.resolve()),
                canonical_project=str(proj.resolve()),
                display_name="New Chat",
            )
            ax = _StubAXModalState(str(tmp_path.resolve()), rename_succeeds=True)
            sched = TaskScheduler(cfg, store=store, ax_client=ax)  # type: ignore[arg-type]
            try:
                res = await sched.rename_slot(conv_id="c_1", name="[GA-KM] proj", account_alias="user1")
                self.assertTrue(res["ok"])
                self.assertTrue(res["renamed"])
                self.assertEqual(res["display_name"], "[GA-KM] proj")
                self.assertFalse(ax.modal_open)
                self.assertEqual(ax.dismiss_calls, 0)
                slot = store.get_slot("user1", "c_1")
                assert slot is not None
                self.assertEqual(slot.display_name, "[GA-KM] proj")
            finally:
                await sched.shutdown()

    async def test_rename_slot_confirm_failure_triggers_fallback_modal_dismissal(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            proj = tmp_path / "proj"
            proj.mkdir()
            cfg = AgentConfig.load(str(tmp_path / "state"))
            store = StateStore(cfg.db_path)
            store.register_slot(
                account_alias="user1",
                conv_id="c_1",
                canonical_mount=str(tmp_path.resolve()),
                canonical_project=str(proj.resolve()),
                display_name="Old Name",
            )
            ax = _StubAXModalState(
                str(tmp_path.resolve()),
                rename_succeeds=False,
                rename_leaves_modal_open=True,
                dismiss_succeeds=True,
            )
            sched = TaskScheduler(cfg, store=store, ax_client=ax)  # type: ignore[arg-type]
            try:
                res = await sched.rename_slot(conv_id="c_1", name="[GA-KM] proj", account_alias="user1")
                self.assertFalse(res["ok"])
                self.assertFalse(res["renamed"])
                self.assertTrue(res["modal_dismissed"])
                self.assertIn("dismissed_via_cancel_button", res.get("modal_diagnostic", ""))
                self.assertEqual(ax.dismiss_calls, 1)
                self.assertFalse(ax.modal_open)
                slot = store.get_slot("user1", "c_1")
                assert slot is not None
                self.assertEqual(slot.display_name, "Old Name")
            finally:
                await sched.shutdown()

    async def test_pre_send_clears_stale_rename_modal_and_completes_task(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            proj = tmp_path / "proj"
            proj.mkdir()
            cfg = AgentConfig.load(str(tmp_path / "state"))
            cfg.poll_interval_sec = 0.05
            store = StateStore(cfg.db_path)
            store.register_slot(
                account_alias="user1",
                conv_id="c_1",
                canonical_mount=str(tmp_path.resolve()),
                canonical_project=str(proj.resolve()),
                display_name="[GA-KM] proj",
            )
            ax = _StubAXModalState(
                str(tmp_path.resolve()),
                initial_modal_open=True,
                dismiss_succeeds=True,
                auto_deliver_on_send=True,
            )
            sched = TaskScheduler(cfg, store=store, ax_client=ax)  # type: ignore[arg-type]
            try:
                sub = await sched.submit_task(project_dir=str(proj), brief_text="hello after stale modal", caller_id="mcp_km", timeout_sec=10.0)
                self.assertTrue(sub["ok"])
                rec = await sched.wait_task(sub["task_id"], caller_id="mcp_km", timeout_sec=10.0)
                assert rec is not None
                self.assertEqual(rec.state, TaskState.COMPLETED)
                self.assertEqual(ax.dismiss_calls, 1)
                self.assertEqual(ax.send_calls, 1)
                self.assertFalse(ax.modal_open)

                events = store.list_events(sub["task_id"], limit=50)
                dismiss_events = [e for e in events if e["event_type"] == "stale_modal_dismissed"]
                self.assertEqual(len(dismiss_events), 1)
                self.assertEqual(dismiss_events[0]["detail"].get("modal_kind"), "rename_chat")
            finally:
                await sched.shutdown()

    async def test_pre_send_blocks_when_stale_modal_cannot_be_dismissed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            proj = tmp_path / "proj"
            proj.mkdir()
            cfg = AgentConfig.load(str(tmp_path / "state"))
            cfg.poll_interval_sec = 0.05
            store = StateStore(cfg.db_path)
            store.register_slot(
                account_alias="user1",
                conv_id="c_1",
                canonical_mount=str(tmp_path.resolve()),
                canonical_project=str(proj.resolve()),
                display_name="[GA-KM] proj",
            )
            ax = _StubAXModalState(
                str(tmp_path.resolve()),
                initial_modal_open=True,
                dismiss_succeeds=False,
                auto_deliver_on_send=True,
            )
            sched = TaskScheduler(cfg, store=store, ax_client=ax)  # type: ignore[arg-type]
            try:
                sub = await sched.submit_task(project_dir=str(proj), brief_text="should block before send", caller_id="mcp_km", timeout_sec=10.0)
                self.assertTrue(sub["ok"])
                rec = await sched.wait_task(sub["task_id"], caller_id="mcp_km", timeout_sec=10.0)
                assert rec is not None
                self.assertEqual(rec.state, TaskState.FAILED)
                self.assertEqual(rec.exit_code, int(ExitCode.SLOT_UNHEALTHY_OR_QUARANTINED))
                self.assertEqual(ax.dismiss_calls, 1)
                self.assertEqual(ax.send_calls, 0)
                self.assertTrue(ax.modal_open)

                slot = store.get_slot("user1", "c_1")
                assert slot is not None
                self.assertEqual(slot.state, SlotState.QUARANTINED)
                self.assertEqual(slot.quarantine_reason, "pre_send_modal_blocked")

                events = store.list_events(sub["task_id"], limit=50)
                blocked_events = [e for e in events if e["event_type"] == "stale_modal_blocked"]
                self.assertEqual(len(blocked_events), 1)
            finally:
                await sched.shutdown()

    async def test_prepare_pool_kimi_prefixes_and_modal_diagnostic_propagation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            proj = tmp_path / "proj_k"
            proj.mkdir()
            cfg = AgentConfig.load(str(tmp_path / "state"))
            store = StateStore(cfg.db_path)

            ax_ok = _StubAXModalState(str(tmp_path.resolve()), rename_succeeds=True)
            sched_ok = TaskScheduler(cfg, store=store, ax_client=ax_ok)  # type: ignore[arg-type]
            try:
                r_km = await sched_ok.prepare_pool(project_dir=str(proj), count=1, caller_id="mcp_km")
                r_kw = await sched_ok.prepare_pool(project_dir=str(proj), count=1, host_override="kw")
                self.assertTrue(r_km["ok"])
                self.assertTrue(r_kw["ok"])
                self.assertEqual(ax_ok.seen_slot_names, ["[GA-KM] proj_k", "[GA-KW] proj_k"])
            finally:
                await sched_ok.shutdown()

            ax_deg = _StubAXModalState(str(tmp_path.resolve()), rename_succeeds=False)
            sched_deg = TaskScheduler(cfg, store=store, ax_client=ax_deg)  # type: ignore[arg-type]
            try:
                r_deg = await sched_deg.prepare_pool(project_dir=str(proj), count=1, caller_id="mcp_km")
                self.assertTrue(r_deg["ok"])
                entry = r_deg["created"][0]
                self.assertFalse(entry["renamed"])
                self.assertTrue(entry["modal_dismissed"])
                self.assertIn("dismissed_via_cancel_button", entry["modal_diagnostic"])
            finally:
                await sched_deg.shutdown()

    async def test_prepare_pool_incomplete_rename_modal_non_blocking_and_followup_rename_slot(self) -> None:
        """覆盖 prepare-pool --host gb 遭遇不完整弹窗（cleanup=dismissed_rename_chat_via_cancel_button / cleanup=none）时建槽不阻断，且后续 rename-slot 可修复。"""
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            proj_skills = tmp_path / "skills"
            proj_ga = tmp_path / "GeminiAgent"
            proj_skills.mkdir()
            proj_ga.mkdir()
            cfg = AgentConfig.load(str(tmp_path / "state"))
            store = StateStore(cfg.db_path)

            class _IncompleteModalAX(_StubAXModalState):
                def __init__(self, mount_dir: str) -> None:
                    super().__init__(mount_dir, rename_succeeds=True)
                    self._prep_idx = 0

                def prepare_slot(self, *, mount_dir: str, project_dir: str, slot_name: str = "") -> tuple[int, dict[str, Any]]:
                    self.seen_slot_names.append(slot_name)
                    self._prep_idx += 1
                    if self._prep_idx == 1:
                        return 0, {
                            "ok": True,
                            "conv_id": "sidebar.conversation.c_6798f09dc207d59d",
                            "display_name": "技能专属后台槽位初始化",
                            "sidebar_desc": "技能专属后台槽位初始化",
                            "renamed": False,
                            "rename_warning": "点击重命名菜单后未检测到完整的 Rename 输入弹窗（cleanup=dismissed_rename_chat_via_cancel_button）",
                            "modal_dismissed": True,
                            "modal_diagnostic": "dismissed_rename_chat_via_cancel_button",
                        }
                    return 0, {
                        "ok": True,
                        "conv_id": "sidebar.conversation.c_f70a1dc8eb45c2f6",
                        "display_name": "GeminiAgent 后台任务初始化",
                        "sidebar_desc": "GeminiAgent 后台任务初始化",
                        "renamed": False,
                        "rename_warning": "点击重命名菜单后未检测到完整的 Rename 输入弹窗（cleanup=none）",
                    }

            ax = _IncompleteModalAX(str(tmp_path.resolve()))
            sched = TaskScheduler(cfg, store=store, ax_client=ax)  # type: ignore[arg-type]
            try:
                r1 = await sched.prepare_pool(project_dir=str(proj_skills), count=1, host_override="gb")
                self.assertTrue(r1["ok"])
                c1 = r1["created"][0]
                self.assertEqual(ax.seen_slot_names[0], "[GA-GB] skills")
                self.assertFalse(c1["renamed"])
                self.assertEqual(c1["display_name"], "技能专属后台槽位初始化")
                self.assertIn("dismissed_rename_chat_via_cancel_button", c1["rename_warning"])

                r2 = await sched.prepare_pool(project_dir=str(proj_ga), count=1, host_override="gb")
                self.assertTrue(r2["ok"])
                c2 = r2["created"][0]
                self.assertEqual(ax.seen_slot_names[1], "[GA-GB] GeminiAgent")
                self.assertFalse(c2["renamed"])
                self.assertEqual(c2["display_name"], "GeminiAgent 后台任务初始化")
                self.assertIn("cleanup=none", c2["rename_warning"])

                # 随后单独 rename-slot 恢复正确前缀名
                ren1 = await sched.rename_slot(conv_id=c1["conv_id"], name="[GA-GB] skills", account_alias="user1")
                ren2 = await sched.rename_slot(conv_id=c2["conv_id"], name="[GA-GB] GeminiAgent", account_alias="user1")
                self.assertTrue(ren1["ok"] and ren1["renamed"])
                self.assertTrue(ren2["ok"] and ren2["renamed"])
                s1 = store.get_slot("user1", c1["conv_id"])
                s2 = store.get_slot("user1", c2["conv_id"])
                assert s1 is not None and s2 is not None
                self.assertEqual(s1.display_name, "[GA-GB] skills")
                self.assertEqual(s2.display_name, "[GA-GB] GeminiAgent")
            finally:
                await sched.shutdown()


if __name__ == "__main__":
    unittest.main()
