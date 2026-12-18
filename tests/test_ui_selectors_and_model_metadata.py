"""单测：native/UISelectors.swift 常量表收拢与可选只读界面模型名元数据写入 TaskRecord.metadata。"""
from __future__ import annotations

import re
import tempfile
import unittest
from pathlib import Path
from typing import Any

from gemini_agent.ax_client import AXClient, NATIVE_DIR, PACKAGE_ROOT, SWIFT_SOURCES, resolve_working_swiftc
from gemini_agent.config import AgentConfig
from gemini_agent.models import SlotState, TaskState
from gemini_agent.scheduler import TaskScheduler
from gemini_agent.store import StateStore


class _StubAXModelMetadata:
    """模拟 Gemini.app 的 AXClient：可配置 send() 是否返回只读 ui_model_name。"""

    def __init__(self, mount_dir: str, *, ui_model_name: Any = None, omit_model_key: bool = False) -> None:
        self.mount_dir = mount_dir
        self.ui_model_name = ui_model_name
        self.omit_model_key = omit_model_key
        self.send_calls = 0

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
        return 0, {"ok": True, "code": 0, "modal_dismissed": False}

    def send(self, **kwargs: Any) -> tuple[int, dict[str, Any]]:
        self.send_calls += 1
        prompt = str(kwargs.get("prompt") or "")
        m_done = re.search(r"DONE:(task_[A-Za-z0-9_]+):(att_[A-Za-z0-9_]+)", prompt)
        if m_done:
            tid, aid = m_done.group(1), m_done.group(2)
            res_path = Path(self.mount_dir) / ".gemini-agent-ipc" / tid / aid / "result.md"
            res_path.parent.mkdir(parents=True, exist_ok=True)
            res_path.write_text(f"OK\nDONE:{tid}:{aid}\n", encoding="utf-8")
        payload: dict[str, Any] = {"ok": True, "submission_state": "confirmed"}
        if not self.omit_model_key:
            payload["ui_model_name"] = self.ui_model_name
        return 0, payload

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


def _extract_swift_func_body(source: str, func_name: str) -> str:
    pattern = re.compile(rf"func\s+{re.escape(func_name)}\b")
    m = pattern.search(source)
    if not m:
        return ""
    start = source.find("{", m.end())
    if start == -1:
        return ""
    depth = 0
    for idx in range(start, len(source)):
        ch = source[idx]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return source[start : idx + 1]
    return ""


class TestUISelectorsTableAndWiring(unittest.TestCase):
    def test_ui_selectors_versioned_and_wired_into_build(self) -> None:
        selectors_path = NATIVE_DIR / "UISelectors.swift"
        self.assertTrue(selectors_path.is_file(), "native/UISelectors.swift must exist")
        selectors_src = selectors_path.read_text(encoding="utf-8")
        self.assertIn("enum GeminiUISelectors", selectors_src)
        self.assertRegex(selectors_src, r'static let version\s*=\s*"[^"]+"')
        self.assertRegex(selectors_src, r'static let targetAppVersion\s*=\s*"[^"]+"')

        self.assertIn("UISelectors.swift", SWIFT_SOURCES)
        build_sh = (PACKAGE_ROOT / "scripts" / "build_native.sh").read_text(encoding="utf-8")
        self.assertIn("$NATIVE_DIR/UISelectors.swift", build_sh)

    def test_named_native_functions_reference_ui_selectors(self) -> None:
        ws_src = (NATIVE_DIR / "WindowAndSidebar.swift").read_text(encoding="utf-8")
        pc_src = (NATIVE_DIR / "PolicyAndConfirm.swift").read_text(encoding="utf-8")

        ws_direct = [
            "classifySidebarBadge",
            "isComposerTextAreaMatch",
            "isStopButtonMatch",
            "isFolderButtonDescription",
            "isRemoveFolderButtonMatch",
            "isModalCancelButton",
            "isModalConfirmButton",
            "isRenameModalText",
        ]
        for fn in ws_direct:
            body = _extract_swift_func_body(ws_src, fn)
            self.assertTrue(body, msg=f"Missing func {fn} in WindowAndSidebar.swift")
            self.assertIn("GeminiUISelectors.", body, msg=f"{fn} must reference GeminiUISelectors")

        # 确认原包装函数委托给使用 GeminiUISelectors 的匹配函数
        self.assertIn("isComposerTextAreaMatch(", _extract_swift_func_body(ws_src, "findComposerTextArea"))
        self.assertIn("isFolderButtonDescription(", _extract_swift_func_body(ws_src, "findFolderButton"))
        self.assertIn("isRemoveFolderButtonMatch(", _extract_swift_func_body(ws_src, "isRemoveFolderButton"))

        pc_direct = [
            "extractToolConfirmationName",
            "isExplicitAllowOnceButton",
            "isBareAllowCandidateButton",
            "isPermanentOrSessionAllowButton",
            "startNewTaskExplicit",
        ]
        for fn in pc_direct:
            body = _extract_swift_func_body(pc_src, fn)
            self.assertTrue(body, msg=f"Missing func {fn} in PolicyAndConfirm.swift")
            self.assertIn("GeminiUISelectors.", body, msg=f"{fn} must reference GeminiUISelectors")

    def test_native_self_test_covers_ui_selectors_and_model_extractor(self) -> None:
        if not resolve_working_swiftc():
            self.skipTest("swiftc unavailable in test environment")
        with tempfile.TemporaryDirectory() as td:
            cfg = AgentConfig.load(str(Path(td) / "state"))
            ax = AXClient(cfg)
            rc, data = ax.self_test()
            self.assertEqual(rc, 0, msg=f"native self-test failed: {data}")
            self.assertTrue(data.get("ok"), msg=f"native self-test not ok: {data}")


class TestOptionalModelMetadataAsync(unittest.IsolatedAsyncioTestCase):
    async def test_ui_model_name_written_to_task_metadata_when_present(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            proj = tmp_path / "proj"
            proj.mkdir()
            cfg = AgentConfig.load(str(tmp_path / "state"))
            cfg.poll_interval_sec = 0.05
            store = StateStore(cfg.db_path)
            store.register_slot(
                account_alias="user1",
                conv_id="c_model_ok",
                canonical_mount=str(tmp_path.resolve()),
                canonical_project=str(proj.resolve()),
                display_name="[GA] proj",
            )
            ax = _StubAXModelMetadata(str(tmp_path.resolve()), ui_model_name="  Gemini 2.5 Pro  ")
            sched = TaskScheduler(cfg, store=store, ax_client=ax)  # type: ignore[arg-type]
            try:
                sub = await sched.submit_task(
                    project_dir=str(proj),
                    brief_text="check model metadata present",
                    caller_id="mcp_cc",
                    timeout_sec=10.0,
                )
                self.assertTrue(sub["ok"])
                rec = await sched.wait_task(sub["task_id"], caller_id="mcp_cc", timeout_sec=10.0)
                assert rec is not None
                self.assertEqual(rec.state, TaskState.COMPLETED)
                self.assertEqual(rec.metadata.get("ui_model_name"), "Gemini 2.5 Pro")

                view = sched.get_task_view(sub["task_id"], caller_id="mcp_cc")
                self.assertTrue(view["ok"])
                self.assertEqual(view["task"]["metadata"].get("ui_model_name"), "Gemini 2.5 Pro")

                slot = store.get_slot("user1", "c_model_ok")
                assert slot is not None
                self.assertEqual(slot.state, SlotState.AVAILABLE)
            finally:
                await sched.shutdown()

    async def test_missing_or_null_ui_model_name_leaves_empty_without_failing_or_quarantining(self) -> None:
        for omit_key, raw_val in ((True, None), (False, None), (False, "   ")):
            with tempfile.TemporaryDirectory() as td:
                tmp_path = Path(td)
                proj = tmp_path / "proj"
                proj.mkdir()
                cfg = AgentConfig.load(str(tmp_path / "state"))
                cfg.poll_interval_sec = 0.05
                store = StateStore(cfg.db_path)
                store.register_slot(
                    account_alias="user1",
                    conv_id="c_model_empty",
                    canonical_mount=str(tmp_path.resolve()),
                    canonical_project=str(proj.resolve()),
                    display_name="[GA] proj",
                )
                ax = _StubAXModelMetadata(
                    str(tmp_path.resolve()),
                    ui_model_name=raw_val,
                    omit_model_key=omit_key,
                )
                sched = TaskScheduler(cfg, store=store, ax_client=ax)  # type: ignore[arg-type]
                try:
                    sub = await sched.submit_task(
                        project_dir=str(proj),
                        brief_text="check missing model metadata is non-blocking",
                        caller_id="mcp_cc",
                        timeout_sec=10.0,
                    )
                    self.assertTrue(sub["ok"])
                    rec = await sched.wait_task(sub["task_id"], caller_id="mcp_cc", timeout_sec=10.0)
                    assert rec is not None
                    self.assertEqual(rec.state, TaskState.COMPLETED)
                    self.assertEqual(rec.exit_code, 0)
                    self.assertEqual(rec.metadata.get("ui_model_name"), "")
                    self.assertEqual(ax.send_calls, 1)

                    slot = store.get_slot("user1", "c_model_empty")
                    assert slot is not None
                    self.assertEqual(slot.state, SlotState.AVAILABLE)
                    self.assertEqual(slot.quarantine_reason, "")
                finally:
                    await sched.shutdown()


if __name__ == "__main__":
    unittest.main()
