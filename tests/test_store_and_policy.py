"""SQLite WAL 租约一致性、反刷量护栏与私有目录白名单策略测试。"""
from __future__ import annotations

import os
import tempfile
import time
import unittest
from pathlib import Path

from gemini_agent.config import GuardrailConfig, PolicyStore, compute_project_fingerprint
from gemini_agent.models import ExitCode, SlotState, TaskRecord, TaskState, ToolApprovalMode
from gemini_agent.store import StateStore, check_sqlite_version


class TestStoreAndPolicy(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="ga-store-test-"))
        self.proj_a = self.tmp / "proj_a"
        self.proj_b = self.tmp / "proj_b"
        self.proj_a.mkdir()
        self.proj_b.mkdir()
        self.store = StateStore(self.tmp / "state" / "state.sqlite3")

    def tearDown(self) -> None:
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_sqlite_version_and_private_permissions(self) -> None:
        ok, ver = check_sqlite_version()
        self.assertTrue(ok, f"SQLite version too old: {ver}")
        if os.name == "posix":
            mode = os.stat(self.tmp / "state").st_mode & 0o777
            self.assertEqual(mode, 0o700)
            db_mode = os.stat(self.tmp / "state" / "state.sqlite3").st_mode & 0o777
            self.assertEqual(db_mode, 0o600)

    def test_single_lease_per_slot_and_project_isolation(self) -> None:
        self.store.register_slot(
            account_alias="user1",
            conv_id="sidebar.conversation.c_1111111111111111",
            canonical_mount=str(self.tmp),
            canonical_project=str(self.proj_a),
        )
        # 项目 B 不能借用项目 A 的槽位，且必须精确区分 no_slots
        slot_b, st_b = self.store.acquire_project_slot(
            account_alias="user1",
            canonical_project=str(self.proj_b),
            task_id="t_b",
            caller_id="c1",
            max_turns=10,
        )
        self.assertIsNone(slot_b)
        self.assertEqual(st_b, "no_slots")

        # 项目 A 第 1 次租用成功，第 2 次明确报 all_busy（绝不一槽多租）
        s1, st1 = self.store.acquire_project_slot(
            account_alias="user1",
            canonical_project=str(self.proj_a),
            task_id="t_1",
            caller_id="c1",
            max_turns=10,
        )
        self.assertEqual(st1, "acquired")
        assert s1 is not None
        self.assertEqual(s1.lease_epoch, 2)

        s2, st2 = self.store.acquire_project_slot(
            account_alias="user1",
            canonical_project=str(self.proj_a),
            task_id="t_2",
            caller_id="c1",
            max_turns=10,
        )
        self.assertIsNone(s2)
        self.assertEqual(st2, "all_busy")

        # 错误代次拒绝释放
        self.assertFalse(
            self.store.release_slot(
                account_alias="user1",
                conv_id=s1.conv_id,
                task_id="t_1",
                expected_epoch=s1.lease_epoch - 1,
            )
        )
        self.assertTrue(self.store.verify_lease("user1", s1.conv_id, "t_1", s1.lease_epoch))

        # 正确代次释放并达到 max_turns=1 后自动 retired
        self.assertTrue(
            self.store.release_slot(
                account_alias="user1",
                conv_id=s1.conv_id,
                task_id="t_1",
                expected_epoch=s1.lease_epoch,
                increment_turns=True,
                max_turns=1,
            )
        )
        s3, st3 = self.store.acquire_project_slot(
            account_alias="user1",
            canonical_project=str(self.proj_a),
            task_id="t_3",
            caller_id="c1",
            max_turns=1,
        )
        self.assertIsNone(s3)
        self.assertEqual(st3, "all_retired_or_quarantined")

    def test_quarantine_persists_and_orphan_recovery_isolates_slot(self) -> None:
        cid = "sidebar.conversation.c_2222222222222222"
        self.store.register_slot(
            account_alias="user1",
            conv_id=cid,
            canonical_mount=str(self.tmp),
            canonical_project=str(self.proj_a),
        )
        slot, _ = self.store.acquire_project_slot(
            account_alias="user1",
            canonical_project=str(self.proj_a),
            task_id="t_run",
            caller_id="c1",
            max_turns=10,
        )
        assert slot is not None
        self.store.create_task(
            TaskRecord(
                task_id="t_run",
                attempt_id="a1",
                caller_id="c1",
                account_alias="user1",
                canonical_mount=str(self.tmp),
                canonical_project=str(self.proj_a),
                conv_id=cid,
                lease_epoch=slot.lease_epoch,
                state=TaskState.RUNNING,
                created_at=time.time(),
            )
        )
        recovered = self.store.recover_orphaned_tasks_on_startup()
        self.assertEqual(recovered, ["t_run"])
        s_after = self.store.get_slot("user1", cid)
        assert s_after is not None
        self.assertEqual(s_after.state, SlotState.QUARANTINED)

        # 人工解除隔离后恢复 available
        self.assertTrue(self.store.reset_quarantined_slot("user1", cid))
        s_reset = self.store.get_slot("user1", cid)
        assert s_reset is not None
        self.assertEqual(s_reset.state, SlotState.AVAILABLE)

    def test_guardrails_concurrency_cooldown_quota_and_circuit_breaker(self) -> None:
        gr = GuardrailConfig(
            max_concurrent_tasks=2,
            min_dispatch_interval_sec=10.0,
            max_tasks_per_hour=3,
            max_tasks_per_day=5,
            circuit_breaker_failure_streak=2,
        )
        now = 1_700_000_000.0
        self.assertTrue(self.store.check_guardrails(gr, now=now).allowed)

        # 冷却间隔拦截
        self.store.mark_dispatch_started(now=now)
        dec = self.store.check_guardrails(gr, now=now + 3.0)
        self.assertFalse(dec.allowed)
        self.assertEqual(dec.exit_code, ExitCode.RATE_LIMITED)
        self.assertAlmostEqual(dec.retry_after_sec, 7.0, delta=0.1)

        # 并发上限 2 拦截
        for i in range(2):
            self.store.create_task(
                TaskRecord(
                    task_id=f"act_{i}",
                    attempt_id="a1",
                    caller_id="c1",
                    account_alias="u",
                    canonical_mount=str(self.tmp),
                    canonical_project=str(self.proj_a),
                    state=TaskState.RUNNING,
                    created_at=now,
                    started_at=now,
                )
            )
        dec2 = self.store.check_guardrails(gr, now=now + 20.0)
        self.assertFalse(dec2.allowed)
        self.assertIn("concurrency limit", dec2.reason.lower())

        # 连续 2 次同类失败触发熔断
        self.store.record_guardrail_outcome(success=False, failure_kind="badge_failed", streak_limit=2, now=now + 20)
        res = self.store.record_guardrail_outcome(success=False, failure_kind="badge_failed", streak_limit=2, now=now + 25)
        self.assertTrue(res["circuit_open"])
        dec3 = self.store.check_guardrails(gr, now=now + 30.0)
        self.assertFalse(dec3.allowed)
        self.assertEqual(dec3.exit_code, ExitCode.CIRCUIT_OPEN)

        # 手动重置熔断器
        self.store.reset_circuit_breaker()
        self.assertFalse(self.store.get_guardrail_state()["circuit_open"])

    def test_private_policy_store_rejects_unsafe_and_directory_swap(self) -> None:
        ps = PolicyStore(self.tmp / "state" / "tool_policies.json")
        # 默认为全人工确认
        self.assertEqual(ps.get_policy(str(self.proj_a)).mode, ToolApprovalMode.MANUAL)
        # 拒绝将危险工具放进默认白名单
        with self.assertRaises(ValueError):
            ps.set_policy(str(self.proj_a), ToolApprovalMode.ALLOWLIST, ["start_process"])
        # 允许安全只读工具
        pol = ps.set_policy(str(self.proj_a), ToolApprovalMode.ALLOWLIST, ["read_file", "grep_search"])
        self.assertEqual(pol.allowed_tools, ["grep_search", "read_file"])
        self.assertEqual(ps.get_policy(str(self.proj_a)).mode, ToolApprovalMode.ALLOWLIST)

        # 模拟目录被替换（inode 变更）-> 自动失效回退 manual，防止继承旧授权
        backup_dir = self.tmp / "proj_a_old"
        self.proj_a.rename(backup_dir)
        self.proj_a.mkdir()
        self.assertNotEqual(pol.fingerprint, compute_project_fingerprint(str(self.proj_a)))
        self.assertEqual(ps.get_policy(str(self.proj_a)).mode, ToolApprovalMode.MANUAL)


if __name__ == "__main__":
    unittest.main()
