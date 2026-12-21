"""单测：宿主前缀映射/亲和调度、跨项目隔离保护、MCP clientInfo 兜底、Grok 接入，以及超时无停止按钮与 stream_reconnect 节流修复。"""
from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

from gemini_agent.cli import build_parser
from gemini_agent.config import AgentConfig, GuardrailConfig
from gemini_agent.mcp_server import AsyncMcpServer
from gemini_agent.models import ExitCode, SlotState, TaskState
from gemini_agent.observers.diagnostic_log import DiagnosticLogObserver
from gemini_agent.scheduler import (
    TaskScheduler,
    format_default_slot_name,
    resolve_slot_prefix,
)
from gemini_agent.setup_agent import configure_agents
from gemini_agent.store import StateStore


class _StubAXForPrepare:
    def __init__(self, mount_dir: str, prepare_responses: list[tuple[int, dict[str, Any]]]) -> None:
        self.mount_dir = mount_dir
        self._responses = list(prepare_responses)
        self.seen_slot_names: list[str] = []

    def resolve_mount(self, project_dir: str) -> tuple[int, dict[str, Any]]:
        return 0, {"ok": True, "active_user_alias": "user1", "mount_dir": self.mount_dir}

    def prepare_slot(self, *, mount_dir: str, project_dir: str, slot_name: str = "") -> tuple[int, dict[str, Any]]:
        self.seen_slot_names.append(slot_name)
        return self._responses.pop(0)


class _FakeDaemonClient:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def ping(self, timeout_sec: float = 1.0) -> dict[str, Any]:
        return {"ok": True}

    async def call(self, method: str, params: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        self.calls.append((method, dict(params)))
        if method == "submit":
            return {"ok": True, "code": 0, "task_id": "task_fake_1", "conv_id": "c_1", "state": "queued"}
        return {"ok": True, "code": 0}


class _StubAXTimeoutAbsentStop:
    def __init__(self, mount_dir: str, *, clear_on_reprobe: bool) -> None:
        self.mount_dir = mount_dir
        self.clear_on_reprobe = clear_on_reprobe
        self.stop_calls = 0
        self.conv_status_calls = 0

    def resolve_mount(self, project_dir: str) -> tuple[int, dict[str, Any]]:
        return 0, {"ok": True, "active_user_alias": "user1", "mount_dir": self.mount_dir}

    def check(self) -> tuple[int, dict[str, Any]]:
        return 0, {
            "ok": True,
            "trusted": True,
            "gemini_installed": True,
            "gemini_running": True,
            "main_window_available": True,
            "sidebar_visible": True,
        }

    def send(self, **kwargs: Any) -> tuple[int, dict[str, Any]]:
        return 0, {"ok": True, "submission_state": "confirmed"}

    def conv_status(self, conv_id: str, **kwargs: Any) -> tuple[int, dict[str, Any]]:
        self.conv_status_calls += 1
        if kwargs.get("verify_idle") and self.clear_on_reprobe:
            return 0, {
                "ok": True,
                "conv_found": True,
                "conv_selected": True,
                "badge": "none",
                "in_progress": False,
                "has_stop_button": False,
                "stop_button_state": "absent",
            }
        return 0, {
            "ok": True,
            "conv_found": True,
            "conv_selected": True,
            "badge": "inProgress",
            "in_progress": True,
            "has_stop_button": False,
            "stop_button_state": "absent",
        }

    def stop(self, conv_id: str, **kwargs: Any) -> tuple[int, dict[str, Any]]:
        self.stop_calls += 1
        if self.clear_on_reprobe and self.stop_calls >= 2:
            return 0, {
                "ok": True,
                "stopped": True,
                "message": "stopped_confirmed",
                "badge": "none",
                "stop_button_state": "absent",
                "has_stop_button": False,
            }
        return int(ExitCode.SUBMISSION_UNKNOWN), {
            "ok": False,
            "stopped": False,
            "message": "stop_button_absent_while_in_progress",
            "badge": "inProgress",
            "stop_button_state": "absent",
            "has_stop_button": False,
            "error": "inProgress without stop_button",
        }


class TestSlotPrefixesAndStoreGuards(unittest.TestCase):
    def test_resolve_slot_prefix_priority_and_aliases(self) -> None:
        self.assertEqual(resolve_slot_prefix(caller_id="mcp_claude"), "[GA-CC]")
        self.assertEqual(resolve_slot_prefix(caller_id="mcp_antigravity"), "[GA-AGY]")
        self.assertEqual(resolve_slot_prefix(caller_id="mcp_codex"), "[GA-CX]")
        self.assertEqual(resolve_slot_prefix(caller_id="mcp_grok"), "[GA-GB]")
        self.assertEqual(resolve_slot_prefix(caller_id="cli"), "[GA]")
        self.assertEqual(resolve_slot_prefix(), "[GA]")

        # client_name 兜底
        self.assertEqual(resolve_slot_prefix(caller_id="mcp_1234abcd", client_name="Claude Code"), "[GA-CC]")
        self.assertEqual(resolve_slot_prefix(caller_id="mcp_1234abcd", client_name="Antigravity"), "[GA-AGY]")
        self.assertEqual(resolve_slot_prefix(caller_id="mcp_1234abcd", client_name="codex-cli"), "[GA-CX]")
        self.assertEqual(resolve_slot_prefix(caller_id="mcp_1234abcd", client_name="Grok Build"), "[GA-GB]")

        # 优先级：host_override > caller_id > client_name > [GA]
        self.assertEqual(resolve_slot_prefix(caller_id="mcp_claude", client_name="codex", host_override="gb"), "[GA-GB]")
        self.assertEqual(resolve_slot_prefix(caller_id="mcp_codex", client_name="claude", host_override=""), "[GA-CX]")
        self.assertEqual(resolve_slot_prefix(caller_id="mcp_claude", host_override="ga"), "[GA]")

    def test_format_default_slot_name_prefix_and_64_char_truncation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            long_proj = Path(td) / ("very_long_project_name_" + "x" * 70)
            long_proj.mkdir()

            name1 = format_default_slot_name(str(long_proj), index=1, prefix="[GA-CC]")
            name2 = format_default_slot_name(str(long_proj), index=2, prefix="[GA-CC]")
            self.assertTrue(name1.startswith("[GA-CC] "))
            self.assertLessEqual(len(name1), 64)
            self.assertTrue(name2.startswith("[GA-CC] "))
            self.assertTrue(name2.endswith(" #2"))
            self.assertLessEqual(len(name2), 64)

    def test_store_register_slot_blocks_cross_project_overwrite(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            store = StateStore(tmp_path / "state.db")
            proj_a = str((tmp_path / "proj_a").resolve())
            proj_b = str((tmp_path / "proj_b").resolve())
            store.register_slot(
                account_alias="user1",
                conv_id="sidebar.conversation.c_shared",
                canonical_mount=str(tmp_path.resolve()),
                canonical_project=proj_a,
                display_name="[GA-CC] proj_a",
            )

            with self.assertRaisesRegex(ValueError, "拒绝跨项目覆盖"):
                store.register_slot(
                    account_alias="user1",
                    conv_id="sidebar.conversation.c_shared",
                    canonical_mount=str(tmp_path.resolve()),
                    canonical_project=proj_b,
                    state=SlotState.QUARANTINED,
                )

            preserved = store.get_slot("user1", "sidebar.conversation.c_shared")
            self.assertIsNotNone(preserved)
            assert preserved is not None
            self.assertEqual(preserved.canonical_project, proj_a)
            self.assertEqual(preserved.state, SlotState.AVAILABLE)

            overwritten = store.register_slot(
                account_alias="user1",
                conv_id="sidebar.conversation.c_shared",
                canonical_mount=str(tmp_path.resolve()),
                canonical_project=proj_b,
                allow_overwrite_project=True,
            )
            self.assertEqual(overwritten.canonical_project, proj_b)

    def test_store_slot_prefix_affinity_and_legacy_ga_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            store = StateStore(tmp_path / "state.db")
            proj = str((tmp_path / "app").resolve())
            mount = str(tmp_path.resolve())

            store.register_slot(account_alias="u1", conv_id="c_cx", canonical_mount=mount, canonical_project=proj, display_name="[GA-CX] app")
            store.register_slot(account_alias="u1", conv_id="c_ga", canonical_mount=mount, canonical_project=proj, display_name="[GA] app")
            store.register_slot(account_alias="u1", conv_id="c_cc", canonical_mount=mount, canonical_project=proj, display_name="[GA-CC] app")

            s1, st1 = store.acquire_project_slot(account_alias="u1", canonical_project=proj, task_id="t1", caller_id="mcp_claude", max_turns=20, preferred_prefix="[GA-CC]")
            self.assertEqual(st1, "acquired")
            self.assertIsNotNone(s1)
            assert s1 is not None
            self.assertEqual(s1.conv_id, "c_cc")

            s2, st2 = store.acquire_project_slot(account_alias="u1", canonical_project=proj, task_id="t2", caller_id="mcp_claude", max_turns=20, preferred_prefix="[GA-CC]")
            self.assertEqual(st2, "acquired")
            self.assertIsNotNone(s2)
            assert s2 is not None
            self.assertEqual(s2.conv_id, "c_ga")

            s3, st3 = store.acquire_project_slot(account_alias="u1", canonical_project=proj, task_id="t3", caller_id="mcp_claude", max_turns=20, preferred_prefix="[GA-CC]")
            self.assertEqual(st3, "acquired")
            self.assertIsNotNone(s3)
            assert s3 is not None
            self.assertEqual(s3.conv_id, "c_cx")

    def test_setup_agent_and_cli_support_grok_and_host(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            res = configure_agents(["grok"], home_dir=tmp_path)
            self.assertTrue(res["ok"])
            grok_cfg = tmp_path / ".grok" / "mcp.json"
            self.assertTrue(grok_cfg.is_file())
            data = json.loads(grok_cfg.read_text(encoding="utf-8"))
            self.assertEqual(data["mcpServers"]["gemini-agent"]["env"]["GEMINI_AGENT_CALLER_ID"], "mcp_grok")

            parser = build_parser()
            ns_prep = parser.parse_args(["prepare-pool", "--project", str(tmp_path), "--host", "gb", "--caller-id", "mcp_grok"])
            self.assertEqual(ns_prep.host, "gb")
            self.assertEqual(ns_prep.caller_id, "mcp_grok")
            ns_sa = parser.parse_args(["setup-agent", "--agent", "grok", "--dry-run"])
            self.assertEqual(ns_sa.agent, ["grok"])

    def test_diagnostic_log_observer_counts_network_stall_hits(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            log_dir = Path(td) / "logs"
            log_dir.mkdir()
            log_file = log_dir / "diagnostic.log"
            log_file.write_text("init\n", encoding="utf-8")

            obs = DiagnosticLogObserver(log_dir)
            obs.prime_to_tail()

            with log_file.open("a", encoding="utf-8") as f:
                f.write("2026-12-16 Network stall watchdog triggered\n")
                f.write("2026-12-16 openResume attempt 1\n")

            sig = obs.poll()
            self.assertIn("stream_reconnect_hint", sig.hints)
            self.assertEqual(sig.metrics["reconnect_hits"], 2)
            self.assertEqual(sig.metrics["network_stall_hits"], 1)


class TestSlotPrefixesAndTimeoutAuditAsync(unittest.IsolatedAsyncioTestCase):
    async def test_prepare_pool_cross_project_and_ambiguous_guard_and_per_prefix_numbering(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            proj_a = tmp_path / "proj_a"
            proj_b = tmp_path / "proj_b"
            proj_a.mkdir()
            proj_b.mkdir()
            cfg = AgentConfig.load(str(tmp_path / "state"))
            store = StateStore(cfg.db_path)

            store.register_slot(
                account_alias="user1",
                conv_id="c_existing_a",
                canonical_mount=str(tmp_path.resolve()),
                canonical_project=str(proj_a.resolve()),
                display_name="[GA-CC] proj_a",
            )

            ax = _StubAXForPrepare(
                str(tmp_path.resolve()),
                [
                    (
                        int(ExitCode.SLOT_UNHEALTHY_OR_QUARANTINED),
                        {
                            "ok": False,
                            "code": int(ExitCode.SLOT_UNHEALTHY_OR_QUARANTINED),
                            "candidate_conv_ids": ["c_existing_a", "c_hist_unknown"],
                            "error": "ambiguous",
                        },
                    ),
                    (0, {"ok": True, "conv_id": "c_b_cc_1", "display_name": "[GA-CC] proj_b", "renamed": True}),
                    (0, {"ok": True, "conv_id": "c_b_cc_2", "display_name": "[GA-CC] proj_b #2", "renamed": True}),
                    (0, {"ok": True, "conv_id": "c_b_gb_1", "display_name": "[GA-GB] proj_b", "renamed": True}),
                ],
            )
            sched = TaskScheduler(cfg, store=store, ax_client=ax)  # type: ignore[arg-type]
            try:
                res_err = await sched.prepare_pool(project_dir=str(proj_b), count=1, caller_id="mcp_claude")
                self.assertFalse(res_err["ok"])
                self.assertEqual(res_err["quarantined_conv_ids"], [])
                self.assertEqual(res_err["skipped_cross_project_conv_ids"], ["c_existing_a"])
                self.assertEqual(res_err["skipped_ambiguous_conv_ids"], ["c_hist_unknown"])
                slot_a = store.get_slot("user1", "c_existing_a")
                self.assertIsNotNone(slot_a)
                assert slot_a is not None
                self.assertEqual(slot_a.canonical_project, str(proj_a.resolve()))
                self.assertEqual(slot_a.state, SlotState.AVAILABLE)
                self.assertIsNone(store.get_slot("user1", "c_hist_unknown"))

                res_cc = await sched.prepare_pool(project_dir=str(proj_b), count=2, caller_id="mcp_claude")
                self.assertTrue(res_cc["ok"])
                res_gb = await sched.prepare_pool(project_dir=str(proj_b), count=1, host_override="gb")
                self.assertTrue(res_gb["ok"])
                self.assertEqual(ax.seen_slot_names[-3:], ["[GA-CC] proj_b", "[GA-CC] proj_b #2", "[GA-GB] proj_b"])
            finally:
                await sched.shutdown()

    async def test_mcp_server_captures_client_info_name_and_forwards_on_submit(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            cfg = AgentConfig.load(str(tmp_path / "state"))
            fake_client = _FakeDaemonClient()
            srv = AsyncMcpServer(cfg, daemon_client=fake_client, caller_id="mcp_anon")  # type: ignore[arg-type]

            init_resp = await srv.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-03-26",
                        "clientInfo": {"name": "Grok Build", "version": "1.0.0"},
                    },
                }
            )
            self.assertIsNotNone(init_resp)
            assert init_resp is not None
            self.assertIn("result", init_resp)
            self.assertEqual(srv._client_name, "Grok Build")

            await srv._call_tool("submit", {"dir": str(tmp_path), "brief_text": "hello"})
            self.assertTrue(fake_client.calls)
            method, params = fake_client.calls[0]
            self.assertEqual(method, "submit")
            self.assertEqual(params["client_name"], "Grok Build")
            self.assertEqual(params["slot_prefix"], "[GA-GB]")

            await srv._call_tool("submit", {
                "dir": str(tmp_path), "brief_text": "hello", "slot_prefix": "[GA-CX]",
            })
            self.assertEqual(fake_client.calls[-1][1]["slot_prefix"], "[GA-CX]")
            with self.assertRaisesRegex(ValueError, "slot_prefix"):
                await srv._call_tool("submit", {
                    "dir": str(tmp_path), "brief_text": "hello", "slot_prefix": "[GA-CC] project title",
                })

    async def test_timeout_stop_absent_in_progress_diagnosis_and_reprobe_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            proj = tmp_path / "proj"
            proj.mkdir()

            # Case A: 沉降复查后仍处于 inProgress 且无 stop_button -> 精准隔离码 + 诊断事件 + reconnect 节流聚合
            cfg_a = AgentConfig.load(str(tmp_path / "state_a"))
            cfg_a.poll_interval_sec = 0.05
            cfg_a.ax_fallback_poll_sec = 60.0
            cfg_a.guardrails = GuardrailConfig(default_timeout_sec=5.0, max_timeout_sec=60.0)
            store_a = StateStore(cfg_a.db_path)
            store_a.register_slot(
                account_alias="user1",
                conv_id="c_stuck",
                canonical_mount=str(proj.resolve()),
                canonical_project=str(proj.resolve()),
                display_name="[GA-CC] proj",
            )
            ax_a = _StubAXTimeoutAbsentStop(str(proj.resolve()), clear_on_reprobe=False)
            sched_a = TaskScheduler(cfg_a, store=store_a, ax_client=ax_a)  # type: ignore[arg-type]

            log_dir_a = tmp_path / "logs_a"
            log_dir_a.mkdir()
            log_file_a = log_dir_a / "diagnostic.log"
            log_file_a.write_text("", encoding="utf-8")
            sched_a.log_observer = DiagnosticLogObserver(log_dir_a)
            sched_a.log_observer.prime_to_tail()

            orig_poll = sched_a.log_observer.poll
            poll_n = {"count": 0}

            def _burst_poll():
                poll_n["count"] += 1
                if poll_n["count"] <= 5:
                    with log_file_a.open("a", encoding="utf-8") as f:
                        f.write(f"2026-12-16 Network stall watchdog #{poll_n['count']}\n")
                return orig_poll()

            sched_a.log_observer.poll = _burst_poll  # type: ignore[method-assign]

            try:
                sub = await sched_a.submit_task(project_dir=str(proj), brief_text="test timeout", caller_id="mcp_claude", timeout_sec=5.0)
                self.assertTrue(sub["ok"])
                tid = sub["task_id"]
                rec = await sched_a.wait_task(tid, caller_id="mcp_claude", timeout_sec=12.0)
                self.assertIsNotNone(rec)
                assert rec is not None
                self.assertEqual(rec.state, TaskState.TIMED_OUT)
                slot_a = store_a.get_slot("user1", "c_stuck")
                self.assertIsNotNone(slot_a)
                assert slot_a is not None
                self.assertEqual(slot_a.state, SlotState.QUARANTINED)
                self.assertEqual(slot_a.quarantine_reason, "timeout_stop_button_absent_in_progress")

                events = store_a.list_events(tid, limit=50)
                reconn_events = [
                    e for e in events
                    if e["event_type"] == "observer_hint" and "stream_reconnect_hint" in (e["detail"].get("hints") or [])
                ]
                self.assertEqual(len(reconn_events), 1)
                stall_events = [e for e in events if e["event_type"] == "stream_stall_suspected"]
                self.assertEqual(len(stall_events), 1)
                stop_events = [e for e in events if e["event_type"] == "stop_attempt"]
                self.assertTrue(stop_events)
                self.assertEqual(stop_events[-1]["detail"].get("diagnosis"), "in_progress_without_stop_button")
            finally:
                await sched_a.shutdown()

            # Case B: 瞬时转圈在 1.5s 沉降复查后退回空闲态 -> 二次 stop 确认成功，免于误隔离
            cfg_b = AgentConfig.load(str(tmp_path / "state_b"))
            store_b = StateStore(cfg_b.db_path)
            store_b.register_slot(
                account_alias="user1",
                conv_id="c_recover",
                canonical_mount=str(proj.resolve()),
                canonical_project=str(proj.resolve()),
                display_name="[GA-CC] proj",
            )
            slot_b, st_b = store_b.acquire_project_slot(account_alias="user1", canonical_project=str(proj.resolve()), task_id="t_rec", caller_id="mcp_claude", max_turns=20)
            self.assertEqual(st_b, "acquired")
            self.assertIsNotNone(slot_b)
            assert slot_b is not None
            ax_b = _StubAXTimeoutAbsentStop(str(proj.resolve()), clear_on_reprobe=True)
            sched_b = TaskScheduler(cfg_b, store=store_b, ax_client=ax_b)  # type: ignore[arg-type]
            try:
                ok = await sched_b._stop_conversation_guarded("user1", "c_recover", "t_rec", slot_b.lease_epoch)
                self.assertTrue(ok)
                self.assertEqual(ax_b.stop_calls, 2)
                self.assertNotIn("t_rec", sched_b._last_stop_diag)
            finally:
                await sched_b.shutdown()


if __name__ == "__main__":
    unittest.main()
