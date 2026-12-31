"""针对独立审计 32 项发现的 P0/P1 专项对抗回归测试套件。"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any, Optional
from unittest import mock

from gemini_agent import cli
from gemini_agent.ax_client import AXClient, DEFAULT_HELPER_BIN
from gemini_agent.config import AgentConfig, GuardrailConfig, PolicyStore
from gemini_agent.daemon import DaemonClient, SupervisorDaemon, _strict_json_loads
from gemini_agent.mcp_server import AsyncMcpServer
from gemini_agent.models import ExitCode, IsolationMode, RunPolicy, SlotState, TaskRecord, TaskState, ToolApprovalMode
from gemini_agent.observers.chatinfo_meta import inspect_app_settings_readonly
from gemini_agent.protocol import (
    UnsafePathError,
    check_result_delivered,
    expected_done_marker,
    freeze_immutable_snapshot,
    prepare_ipc_bundle,
    read_immutable_snapshot_page,
    safe_read_regular_file,
)
from gemini_agent.scheduler import TaskScheduler
from gemini_agent.setup_agent import configure_agents
from gemini_agent.store import StateStore
from gemini_agent.worktree import WorktreeError, cleanup_worktree_verified, create_worktree, export_worktree_patch, query_worktree_registration, remove_worktree

from tests.test_scheduler_daemon_mcp import FakeAXClient


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True)


class TestAuditRegressionsSync(unittest.TestCase):
    """覆盖配置权限、IPC/Worktree 防丢与防逃逸、SQLite 状态机、观测器与原生策略拦截。"""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="ga-audit-sync-", dir=("/tmp" if sys.platform == "darwin" else None)))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_01_setup_agent_never_chmods_user_home_and_corrupt_policy_protected(self) -> None:
        # #11: 写 ~/.claude.json 绝不能把用户家目录从 0755 改成 0700
        fake_home = self.tmp / "home"
        fake_home.mkdir()
        os.chmod(fake_home, 0o755)
        res = configure_agents(["claude"], home_dir=fake_home)
        self.assertTrue(res["ok"])
        self.assertEqual(os.stat(fake_home).st_mode & 0o777, 0o755)
        self.assertEqual(os.stat(fake_home / ".claude.json").st_mode & 0o777, 0o600)

        # #23: 损坏的 tool_policies.json 拒绝被 set_policy 静默覆盖
        pol_file = self.tmp / "state" / "tool_policies.json"
        pol_file.parent.mkdir(parents=True)
        pol_file.write_text("{corrupt", encoding="utf-8")
        ps = PolicyStore(pol_file)
        proj = self.tmp / "proj"
        proj.mkdir()
        self.assertEqual(ps.get_policy(str(proj)).mode, ToolApprovalMode.MANUAL)
        with self.assertRaises(ValueError):
            ps.set_policy(str(proj), ToolApprovalMode.ALLOWLIST, ["read_file"])
        self.assertEqual(pol_file.read_text(encoding="utf-8"), "{corrupt")

    def test_02_non_finite_env_and_json_overflow_rejected(self) -> None:
        # #24: 环境变量 nan/inf 必须回退默认值；JSON 1e309 必须被严格解析拒绝
        with mock.patch.dict(
            os.environ,
            {
                "GEMINI_AGENT_MIN_DISPATCH_INTERVAL_SEC": "nan",
                "GEMINI_AGENT_DEFAULT_TIMEOUT_SEC": "inf",
            },
        ):
            gr = GuardrailConfig.from_env()
            self.assertEqual(gr.min_dispatch_interval_sec, 8.0)
            self.assertEqual(gr.default_timeout_sec, 900.0)
        with self.assertRaises(ValueError):
            _strict_json_loads('{"x": 1e309}')

    def test_03_ipc_path_traversal_hardlink_fifo_and_snapshot_tampering(self) -> None:
        mount = self.tmp / "mount"
        proj = mount / "proj"
        proj.mkdir(parents=True)

        # #15: task_id 含 .. 直接拒绝，不能写出挂载根外
        with self.assertRaises(UnsafePathError):
            prepare_ipc_bundle(
                canonical_mount=str(mount),
                canonical_project=str(proj),
                work_dir=str(proj),
                task_id="../../outside",
                attempt_id="att_1",
                brief_text="hi",
                caller_id="c1",
                isolation_mode="none",
            )
        self.assertFalse((self.tmp / "outside").exists())

        bundle = prepare_ipc_bundle(
            canonical_mount=str(mount),
            canonical_project=str(proj),
            work_dir=str(proj),
            task_id="task_safe1",
            attempt_id="att_safe1",
            brief_text="hi",
            caller_id="c1",
            isolation_mode="none",
        )
        # #15: 硬链接伪造 result.md 必须被拒绝
        outside = self.tmp / "forged.md"
        outside.write_text(f"伪造结果\n{expected_done_marker('task_safe1', 'att_safe1')}\n", encoding="utf-8")
        os.link(outside, bundle.result_path)
        delivered, reason, _ = check_result_delivered(
            bundle.result_path,
            ipc_root=bundle.ipc_root,
            task_id="task_safe1",
            attempt_id="att_safe1",
        )
        self.assertFalse(delivered)
        self.assertIn("硬链接", reason)
        bundle.result_path.unlink()

        # #16: 无写端 FIFO 必须通过 O_NONBLOCK 立即失败且不阻塞
        os.mkfifo(bundle.result_path)
        t0 = time.monotonic()
        delivered_fifo, reason_fifo, _ = check_result_delivered(
            bundle.result_path,
            ipc_root=bundle.ipc_root,
            task_id="task_safe1",
            attempt_id="att_safe1",
        )
        elapsed = time.monotonic() - t0
        self.assertFalse(delivered_fifo)
        self.assertLess(elapsed, 0.5)
        self.assertIn("unsafe_result_file", reason_fifo)

        # #17: 不可变快照被篡改或替换成符号链接必须校验失败
        snaps = self.tmp / "snaps"
        res_snap, _ = freeze_immutable_snapshot(
            snapshots_root=snaps,
            task_id="task_safe1",
            attempt_id="att_safe1",
            result_text="original content",
            receipt_data={"state": "completed"},
        )
        page_ok = read_immutable_snapshot_page(res_snap, snapshots_root=snaps, kind="result")
        self.assertTrue(page_ok["integrity_verified"])
        # 覆写篡改内容
        res_snap.write_text("tampered content", encoding="utf-8")
        with self.assertRaises(UnsafePathError):
            read_immutable_snapshot_page(res_snap, snapshots_root=snaps, kind="result")
        # 替换为符号链接
        res_snap.unlink()
        os.symlink(outside, res_snap)
        with self.assertRaises(UnsafePathError):
            read_immutable_snapshot_page(res_snap, snapshots_root=snaps, kind="result")

    def test_04_worktree_three_dataloss_paths_and_symlink_root_blocked(self) -> None:
        mount = self.tmp / "mount_wt"
        repo = mount / "repo"
        repo.mkdir(parents=True)
        _git(repo, "init", "-b", "main")
        _git(repo, "config", "user.email", "test@example.com")
        _git(repo, "config", "user.name", "Test")
        (repo / ".gitignore").write_text("*.ignored\n", encoding="utf-8")
        (repo / "run.sh").write_text("#!/bin/sh\necho hi\n", encoding="utf-8")
        _git(repo, "add", ".")
        _git(repo, "commit", "-m", "init")

        # #9: 预置 .gemini-agent-worktrees 为外部符号链接必须拒绝
        ext_target = self.tmp / "ext_target"
        ext_target.mkdir()
        wt_root_link = mount / ".gemini-agent-worktrees"
        os.symlink(ext_target, wt_root_link)
        with self.assertRaises(WorktreeError):
            create_worktree(canonical_mount=str(mount), canonical_project=str(repo), task_id="task_escape")
        wt_root_link.unlink()

        # #3a: core.filemode=false 下仅修改执行位仍能完整捕获到补丁
        _git(repo, "config", "core.filemode", "false")
        sess_mode = create_worktree(canonical_mount=str(mount), canonical_project=str(repo), task_id="task_mode")
        os.chmod(Path(sess_mode.worktree_path) / "run.sh", 0o755)
        exp_mode = export_worktree_patch(sess_mode, auto_cleanup=True)
        self.assertTrue(exp_mode.ok)
        self.assertTrue(exp_mode.has_changes)
        self.assertIn(b"new mode 100755", exp_mode.patch_bytes)
        self.assertFalse(exp_mode.preserved)

        # #3b: 仅有 ignored-only 新文件必须保留工作树，绝不静默删掉
        sess_ign = create_worktree(canonical_mount=str(mount), canonical_project=str(repo), task_id="task_ign")
        ign_file = Path(sess_ign.worktree_path) / "build_out.ignored"
        ign_file.write_text("important ignored artifact", encoding="utf-8")
        exp_ign = export_worktree_patch(sess_ign, auto_cleanup=True)
        self.assertTrue(exp_ign.preserved)
        self.assertEqual(exp_ign.preserve_reason, "ignored_files_present")
        self.assertTrue(ign_file.exists())

        # #3c: 子模块 HEAD 未变但工作区脏，必须保留工作树绝不删除
        sub_src = self.tmp / "sub_src"
        sub_src.mkdir()
        _git(sub_src, "init", "-b", "main")
        _git(sub_src, "config", "user.email", "test@example.com")
        _git(sub_src, "config", "user.name", "Test")
        (sub_src / "lib.txt").write_text("v1\n", encoding="utf-8")
        _git(sub_src, "add", ".")
        _git(sub_src, "commit", "-m", "sub init")
        subprocess.run(
            ["git", "-C", str(repo), "-c", "protocol.file.allow=always", "submodule", "add", str(sub_src), "sub"],
            capture_output=True,
            text=True,
            check=True,
        )
        _git(repo, "commit", "-m", "add submodule")

        sess_sm = create_worktree(canonical_mount=str(mount), canonical_project=str(repo), task_id="task_sm")
        subprocess.run(
            ["git", "-C", sess_sm.worktree_path, "-c", "protocol.file.allow=always", "submodule", "update", "--init"],
            capture_output=True,
            text=True,
            check=True,
        )
        # 仅改子模块工作区文件，不改子模块 HEAD（submodule status 前缀为空格！）
        sm_file = Path(sess_sm.worktree_path) / "sub" / "lib.txt"
        sm_file.write_text("v2 dirty inside submodule\n", encoding="utf-8")
        exp_sm = export_worktree_patch(sess_sm, auto_cleanup=True)
        self.assertTrue(exp_sm.preserved)
        self.assertEqual(exp_sm.preserve_reason, "submodule_modified")
        self.assertTrue(sm_file.exists())

    def test_05_store_orphan_queued_ghost_lease_register_and_retired_followup(self) -> None:
        store = StateStore(self.tmp / "st" / "state.sqlite3")
        proj = self.tmp / "p"
        proj.mkdir()

        # #14a: 对已 leased/quarantined 槽位再次 register_slot 必须报错拒绝
        cid1 = "sidebar.conversation.c_11111111aaaa0001"
        store.register_slot(account_alias="u1", conv_id=cid1, canonical_mount=str(self.tmp), canonical_project=str(proj))
        s_leased, st = store.acquire_project_slot(account_alias="u1", canonical_project=str(proj), task_id="t_q", caller_id="c1", max_turns=2)
        self.assertEqual(st, "acquired")
        assert s_leased is not None
        with self.assertRaises(ValueError):
            store.register_slot(account_alias="u1", conv_id=cid1, canonical_mount=str(self.tmp), canonical_project=str(proj))

        # #13a: QUEUED 孤儿恢复应释放槽位回 available；ghost lease 应被隔离为 quarantined
        store.create_task(
            TaskRecord(
                task_id="t_q",
                attempt_id="a1",
                caller_id="c1",
                account_alias="u1",
                canonical_mount=str(self.tmp),
                canonical_project=str(proj),
                conv_id=cid1,
                lease_epoch=s_leased.lease_epoch,
                state=TaskState.QUEUED,
                created_at=time.time(),
            )
        )
        cid_ghost = "sidebar.conversation.c_22222222bbbb0002"
        store.register_slot(account_alias="u1", conv_id=cid_ghost, canonical_mount=str(self.tmp), canonical_project=str(proj))
        store.acquire_project_slot(account_alias="u1", canonical_project=str(proj), task_id="t_missing", caller_id="c1", max_turns=2)

        recovered = store.recover_orphaned_tasks_on_startup()
        self.assertIn("t_q", recovered)
        s1_after = store.get_slot("u1", cid1)
        sg_after = store.get_slot("u1", cid_ghost)
        assert s1_after is not None and sg_after is not None
        self.assertEqual(s1_after.state, SlotState.AVAILABLE)
        self.assertEqual(sg_after.state, SlotState.QUARANTINED)
        self.assertIn("ghost_lease_recovered", sg_after.quarantine_reason)

        # #14b: RETIRED 槽位禁止 followup 租用
        cid_ret = "sidebar.conversation.c_33333333cccc0003"
        store.register_slot(account_alias="u1", conv_id=cid_ret, canonical_mount=str(self.tmp), canonical_project=str(proj), state=SlotState.RETIRED)
        sf, stf = store.acquire_followup_slot(account_alias="u1", conv_id=cid_ret, canonical_project=str(proj), task_id="t_f", caller_id="c1")
        self.assertIsNone(sf)
        self.assertEqual(stf, "retired")

    def test_06_app_settings_null_row_returns_unknown_and_native_blocks_explicit_send(self) -> None:
        # #31: app-settings.store 两行分别为 NULL 和 0 必须返回 unknown_multi_row
        db = self.tmp / "app-settings.store"
        conn = sqlite3.connect(str(db))
        conn.execute("CREATE TABLE ZPERSISTENTSETTINGS (Z_PK INTEGER PRIMARY KEY, ZENABLEADVANCEDBACKUPS INTEGER, ZPREVENTSLEEPDURINGTASKS INTEGER)")
        conn.execute("INSERT INTO ZPERSISTENTSETTINGS VALUES (1, NULL, 1)")
        conn.execute("INSERT INTO ZPERSISTENTSETTINGS VALUES (2, 0, 1)")
        conn.commit()
        conn.close()
        obs = inspect_app_settings_readonly(db)
        self.assertEqual(obs["prevent_sleep_during_tasks"], True)
        self.assertEqual(obs["enable_advanced_backups"], "unknown_multi_row")

        # #19: 原生层 send 拒绝 --policy explicit-setup
        if DEFAULT_HELPER_BIN.is_file():
            res = subprocess.run(
                [str(DEFAULT_HELPER_BIN), "send", "--policy", "explicit-setup", "--conv-id", "c1", "--mount-dir", "/tmp", "--prompt", "hi"],
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(res.returncode, int(ExitCode.STRICT_BACKGROUND_BLOCKED))
            payload = json.loads(res.stdout.strip())
            self.assertEqual(payload["submission_state"], "pre_send_failed")


class TestAuditRegressionsAsync(unittest.IsolatedAsyncioTestCase):
    """覆盖 Python 3.9 真实入口、单实例锁、并发护栏、send 超时隔离、收尾异常、TOCTOU、MCP 断连/非法 id、CLI 退出码。"""

    async def asyncSetUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="ga-audit-a-", dir=("/tmp" if sys.platform == "darwin" else None)))
        self.mount = self.tmp / "mount"
        self.proj = self.mount / "proj"
        self.state_dir = self.tmp / "state"
        self.mount.mkdir()
        self.proj.mkdir()

    async def asyncTearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _make_cfg(self, *, max_concurrent: int = 2, cooldown: float = 0.0, streak: int = 3) -> AgentConfig:
        return AgentConfig(
            state_dir=self.state_dir,
            guardrails=GuardrailConfig(
                max_concurrent_tasks=max_concurrent,
                min_dispatch_interval_sec=cooldown,
                max_tasks_per_hour=50,
                max_tasks_per_day=100,
                circuit_breaker_failure_streak=streak,
            ),
            diagnostic_log_dir=self.tmp / "empty_logs",
            chatinfo_cache_root=self.tmp / "empty_cache",
            app_settings_store=self.tmp / "missing_settings.store",
            local_mcp_store=self.tmp / "missing_local_mcp.store",
            poll_interval_sec=0.05,
            ax_fallback_poll_sec=0.08,
            stop_timeout_sec=3.0,
            post_delivery_idle_wait_sec=0.4,
        )

    async def test_07_real_python39_daemon_and_mcp_subprocesses_and_single_instance_lock(self) -> None:
        # #1: 真实子进程运行 python3 -m gemini_agent.daemon 与 python3 -m gemini_agent.mcp_server
        sub_state = self.tmp / "sub_daemon_state"
        proc = subprocess.Popen(
            [sys.executable, "-m", "gemini_agent.daemon", "--state-dir", str(sub_state)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            cfg = AgentConfig.load(sub_state)
            client = DaemonClient(cfg)
            ping = None
            for _ in range(40):
                ping = await client.ping(timeout_sec=1.0)
                if ping is not None:
                    break
                await asyncio.sleep(0.1)
            self.assertIsNotNone(ping, f"Daemon 启动失败：stderr={proc.stderr.read() if proc.poll() is not None and proc.stderr else ''}")

            # #6: 同状态目录启动第二个 SupervisorDaemon 必须被 flock 拒绝
            d2 = SupervisorDaemon(cfg)
            with self.assertRaises(RuntimeError):
                await d2.start()

            # #25: Daemon 拒绝 params=[] 与 caller_id='*'
            r_arr = await client.call("ping", [], auto_start=False)  # type: ignore[arg-type]
            self.assertFalse(r_arr["ok"])
            r_star = await client.call("list_tasks", {"caller_id": "*"}, auto_start=False)
            self.assertFalse(r_star["ok"])
            self.assertEqual(r_star["code"], int(ExitCode.CALLER_FORBIDDEN))

            # 优雅停止真实 Daemon
            shut = await client.call("shutdown", {}, auto_start=False)
            self.assertTrue(shut["ok"])
            rc = proc.wait(timeout=10)
            self.assertEqual(rc, 0)
        finally:
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=5)
            if proc.stdout:
                proc.stdout.close()
            if proc.stderr:
                proc.stderr.close()

        # 真实子进程运行 python3 -m gemini_agent.mcp_server（验证 Python 3.9 写锁不跨 loop 崩溃）
        mcp_proc = subprocess.run(
            [sys.executable, "-m", "gemini_agent.mcp_server"],
            input='{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26"}}\n{"jsonrpc":"2.0","id":2,"method":"ping"}\n',
            capture_output=True,
            text=True,
            timeout=10,
            env={**os.environ, "GEMINI_AGENT_STATE_DIR": str(sub_state)},
        )
        self.assertEqual(mcp_proc.returncode, 0, mcp_proc.stderr)
        lines = [json.loads(ln) for ln in mcp_proc.stdout.splitlines() if ln.strip()]
        by_id = {x["id"]: x for x in lines}
        self.assertEqual(by_id[1]["result"]["protocolVersion"], "2025-03-26")
        self.assertEqual(by_id[2]["result"], {})

    async def test_08_send_timeout_without_submission_state_quarantines_and_finalizer_fault_safe(self) -> None:
        cfg = self._make_cfg()
        fake_ax = FakeAXClient(str(self.mount))

        # #2: 模拟 AX send 超时（rc=124、无 submission_state），必须强制按 submission_unknown 隔离槽位
        def _timeout_send(**_kwargs: Any) -> tuple[int, dict[str, Any]]:
            return int(ExitCode.TIMEOUT), {"ok": False, "code": int(ExitCode.TIMEOUT), "timeout": True, "error": "timeout"}

        fake_ax.send = _timeout_send  # type: ignore[method-assign]
        sched = TaskScheduler(cfg, ax_client=fake_ax)  # type: ignore[arg-type]
        await sched.startup()
        try:
            cid = "sidebar.conversation.c_timeout11111111"
            sched.store.register_slot(account_alias="user1", conv_id=cid, canonical_mount=str(self.mount), canonical_project=str(self.proj))
            sub = await sched.submit_task(project_dir=str(self.proj), brief_text="work", caller_id="c1")
            self.assertTrue(sub["ok"])
            rec = await sched.wait_task(sub["task_id"], caller_id="c1")
            assert rec is not None
            self.assertEqual(rec.state, TaskState.SUBMISSION_UNKNOWN)
            slot = sched.store.get_slot("user1", cid)
            assert slot is not None
            self.assertEqual(slot.state, SlotState.QUARANTINED)

            # #4: 在快照冻结阶段注入 OSError，任务仍须进入终态、槽位释放、内存字典清零
            cid2 = "sidebar.conversation.c_final22222222"
            sched.store.register_slot(account_alias="user1", conv_id=cid2, canonical_mount=str(self.mount), canonical_project=str(self.proj))
            fake_ax2 = FakeAXClient(str(self.mount))
            fake_ax2.write_delay_sec = 0.05
            sched.ax = fake_ax2  # type: ignore[assignment]
            with mock.patch("gemini_agent.scheduler.freeze_immutable_snapshot", side_effect=OSError("disk full")):
                sub2 = await sched.submit_task(project_dir=str(self.proj), brief_text="work2", caller_id="c1")
                self.assertTrue(sub2["ok"])
                rec2 = await sched.wait_task(sub2["task_id"], caller_id="c1")
                assert rec2 is not None
                self.assertTrue(rec2.state.is_terminal)
                slot2 = sched.store.get_slot("user1", cid2)
                assert slot2 is not None
                self.assertEqual(slot2.state, SlotState.AVAILABLE)
                self.assertEqual(len(sched._running_coros), 0)
                self.assertEqual(len(sched._cancel_events), 0)
        finally:
            await sched.shutdown()

    async def test_09_atomic_guardrail_concurrency_and_cooldown_race(self) -> None:
        # #5: max_concurrent=1、cooldown=60s，并发双提交必须只放行 1 笔
        cfg = self._make_cfg(max_concurrent=1, cooldown=60.0)
        fake_ax = FakeAXClient(str(self.mount))
        fake_ax.send_behavior = "hang_for_cancel"
        sched = TaskScheduler(cfg, ax_client=fake_ax)  # type: ignore[arg-type]
        await sched.startup()
        try:
            for i in range(2):
                sched.store.register_slot(
                    account_alias="user1",
                    conv_id=f"sidebar.conversation.c_race0000000000{i}",
                    canonical_mount=str(self.mount),
                    canonical_project=str(self.proj),
                )
            r1, r2 = await asyncio.gather(
                sched.submit_task(project_dir=str(self.proj), brief_text="t1", caller_id="c1"),
                sched.submit_task(project_dir=str(self.proj), brief_text="t2", caller_id="c1"),
            )
            oks = [r for r in (r1, r2) if r["ok"]]
            fails = [r for r in (r1, r2) if not r["ok"]]
            self.assertEqual(len(oks), 1)
            self.assertEqual(len(fails), 1)
            self.assertEqual(fails[0]["code"], int(ExitCode.RATE_LIMITED))
            await sched.cancel_task(oks[0]["task_id"], caller_id="c1")
        finally:
            await sched.shutdown()

    async def test_10_mcp_sync_dispatch_eof_survives_and_invalid_id_isolated(self) -> None:
        # #7 + #25: 同步 dispatch 在客户端 stdin EOF 断连后绝不取消 Daemon 任务，且数组/对象 id 不崩循环
        cfg = self._make_cfg()
        fake_ax = FakeAXClient(str(self.mount))
        fake_ax.write_delay_sec = 0.25
        sched = TaskScheduler(cfg, ax_client=fake_ax)  # type: ignore[arg-type]
        daemon = SupervisorDaemon(cfg, scheduler=sched)
        await daemon.start()
        try:
            cid = "sidebar.conversation.c_mcpeof11111111"
            sched.store.register_slot(account_alias="user1", conv_id=cid, canonical_mount=str(self.mount), canonical_project=str(self.proj))
            client = DaemonClient(cfg)
            mcp = AsyncMcpServer(cfg, daemon_client=client, caller_id="mcp_sync_1")
            reader = asyncio.StreamReader(limit=16 * 1024 * 1024)
            outputs: list[dict[str, Any]] = []

            async def _cap(obj: dict[str, Any]) -> None:
                outputs.append(obj)

            mcp._send_json = _cap  # type: ignore[method-assign]
            # 先发非法数组 id、再发同步 dispatch、再发 ping，随即立刻 EOF 断连！
            reader.feed_data(b'{"jsonrpc":"2.0","id":[1,2],"method":"ping"}\n')
            reader.feed_data(
                (json.dumps({"jsonrpc": "2.0", "id": 10, "method": "tools/call", "params": {"name": "dispatch", "arguments": {"dir": str(self.proj), "brief_text": "long sync"}}}) + "\n").encode("utf-8")
            )
            reader.feed_data(b'{"jsonrpc":"2.0","id":11,"method":"ping"}\n')
            reader.feed_eof()

            await mcp.serve_streams(reader)
            # 非法数组 id 返回 -32600，服务循环未崩，ping 正常返回
            self.assertTrue(any(o.get("error", {}).get("code") == -32600 for o in outputs))
            self.assertTrue(any(o.get("id") == 11 and o.get("result") == {} for o in outputs))
            # 验证 Daemon 中的同步 dispatch 任务绝对没有被 EOF 取消，且能完整跑完 COMPLETED！
            tasks = sched.store.list_tasks(caller_id="mcp_sync_1", include_terminal=True)
            self.assertEqual(len(tasks), 1)
            tid = tasks[0].task_id
            final_rec = await sched.wait_task(tid, caller_id="mcp_sync_1")
            assert final_rec is not None
            self.assertEqual(final_rec.state, TaskState.COMPLETED)
            self.assertFalse(any(c[0] == "stop" for c in fake_ax.calls))
        finally:
            await daemon.stop()

    async def test_11_inflight_whitelist_toctou_patch_pagination_pending_breaker_and_cli_exit(self) -> None:
        # #8: 在途任务期间替换项目目录，后续 conv_status 立即撤回旧白名单
        cfg = self._make_cfg(streak=2)
        fake_ax = FakeAXClient(str(self.mount))
        fake_ax.send_behavior = "needs_approval"
        sched = TaskScheduler(cfg, ax_client=fake_ax)  # type: ignore[arg-type]
        await sched.startup()
        try:
            sched.policy_store.set_policy(str(self.proj), ToolApprovalMode.ALLOWLIST, ["read_file"])
            cid = "sidebar.conversation.c_toctou11111111"
            sched.store.register_slot(account_alias="user1", conv_id=cid, canonical_mount=str(self.mount), canonical_project=str(self.proj))
            sub = await sched.submit_task(project_dir=str(self.proj), brief_text="check", caller_id="c1", timeout_sec=5.0)
            self.assertTrue(sub["ok"])
            await asyncio.sleep(0.15)
            # 替换项目目录（变更 inode），让原策略指纹失效；
            # 跳过可能在 rename 前已采样 live_policy 的至多 1 次在途 conv-status，确认后续所有轮询均立即撤回白名单！
            old_dir = self.mount / "proj_old"
            self.proj.rename(old_dir)
            self.proj.mkdir()
            before_n = len([c for c in fake_ax.calls if c[0] == "conv-status"])
            deadline_11 = time.monotonic() + 2.0
            while time.monotonic() < deadline_11:
                cur_later = [c[1]["allowed_tools"] for c in fake_ax.calls if c[0] == "conv-status"][before_n:]
                if len(cur_later) >= 2 and cur_later[-1] == []:
                    break
                await asyncio.sleep(0.03)
            later_cs = [c[1]["allowed_tools"] for c in fake_ax.calls if c[0] == "conv-status"][before_n:]
            self.assertGreaterEqual(len(later_cs), 2)
            # 确认撤回生效且此后所有轮询均严格为空白名单
            first_empty_idx = next((i for i, x in enumerate(later_cs) if len(x) == 0), None)
            self.assertIsNotNone(first_empty_idx)
            assert first_empty_idx is not None
            self.assertLessEqual(first_empty_idx, 1)
            self.assertTrue(all(len(x) == 0 for x in later_cs[first_empty_idx:]))
            await sched.cancel_task(sub["task_id"], caller_id="c1")

            # #29: patch 分页偏移必须生效
            snaps = cfg.snapshots_dir
            res_p, patch_p = freeze_immutable_snapshot(
                snapshots_root=snaps,
                task_id="task_patch_page",
                attempt_id="att_1",
                result_text="hello result",
                receipt_data={"state": "completed"},
                patch_bytes=b"0123456789ABCDEF",
            )
            sched.store.create_task(
                TaskRecord(
                    task_id="task_patch_page",
                    attempt_id="att_1",
                    caller_id="c1",
                    account_alias="user1",
                    canonical_mount=str(self.mount),
                    canonical_project=str(self.proj),
                    conv_id=cid,
                    state=TaskState.COMPLETED,
                    result_snapshot_path=str(res_p),
                    patch_snapshot_path=str(patch_p),
                    created_at=time.time(),
                    finished_at=time.time(),
                )
            )
            pg = sched.get_result_page("task_patch_page", caller_id="c1", offset_chars=4, max_chars=6, include_patch=True)
            self.assertTrue(pg["ok"])
            self.assertEqual(pg["patch"]["content"], "456789")
            self.assertEqual(pg["patch"]["offset_chars"], 4)

            # #32: 运行中连续 pendingSend 计入熔断器（streak=2 -> 第 2 次触发熔断）
            def _runtime_pending(*_args: Any, **_kwargs: Any) -> tuple[int, dict[str, Any]]:
                return 0, {"ok": True, "code": 0, "conv_found": True, "badge": "pendingSend", "pending_send": True}

            fake_ax.send_behavior = "hang_for_cancel"
            fake_ax.conv_status = _runtime_pending  # type: ignore[method-assign]
            for i in range(2):
                c_p = f"sidebar.conversation.c_pend0000000000{i}"
                sched.store.register_slot(account_alias="user1", conv_id=c_p, canonical_mount=str(self.mount), canonical_project=str(self.proj))
                sp = await sched.submit_task(project_dir=str(self.proj), brief_text=f"p{i}", caller_id="c1")
                self.assertTrue(sp["ok"])
                await sched.wait_task(sp["task_id"], caller_id="c1")
            self.assertTrue(sched.store.get_guardrail_state()["circuit_open"])
        finally:
            await sched.shutdown()

        # #27: CLI run 在 wait_task 失败无终态时必须返回非零退出码
        async def _fake_call(self_c: Any, method: str, params: Any = None, **_kw: Any) -> dict[str, Any]:
            if method == "submit":
                return {"ok": True, "code": 0, "task_id": "t_cli_1"}
            if method == "wait_task":
                return {"ok": False, "code": int(ExitCode.TIMEOUT), "error": "timeout"}
            return {"ok": False, "code": 1}

        with mock.patch.object(DaemonClient, "call", _fake_call):
            parsed = cli.build_parser().parse_args(["--state-dir", str(self.state_dir), "run", "--dir", str(self.proj), "--brief-text", "hi", "--json"])
            rc = await cli._run_async(parsed)
            self.assertEqual(rc, int(ExitCode.TIMEOUT))

    async def test_12_worktree_submodule_ignored_space_unregistered_escape_and_patch_cap(self) -> None:
        # #3 + #9 + 大补丁容量双端对称
        mount = self.tmp / "mount_r2"
        repo = mount / "repo"
        repo.mkdir(parents=True)
        _git(repo, "init", "-b", "main")
        _git(repo, "config", "user.email", "t@e.com")
        _git(repo, "config", "user.name", "T")
        (repo / "base.txt").write_text("v1\n", encoding="utf-8")
        _git(repo, "add", ".")
        _git(repo, "commit", "-m", "init")

        # 构造带 .gitignore 的子模块（并且挂载到含空格路径 "sub dir"！）
        sub_src = self.tmp / "sub_src_r2"
        sub_src.mkdir()
        _git(sub_src, "init", "-b", "main")
        _git(sub_src, "config", "user.email", "t@e.com")
        _git(sub_src, "config", "user.name", "T")
        (sub_src / ".gitignore").write_text("*.ignored\n", encoding="utf-8")
        (sub_src / "a.txt").write_text("sub1\n", encoding="utf-8")
        _git(sub_src, "add", ".")
        _git(sub_src, "commit", "-m", "sub init")

        subprocess.run(
            ["git", "-C", str(repo), "-c", "protocol.file.allow=always", "submodule", "add", str(sub_src), "sub dir"],
            capture_output=True,
            text=True,
            check=True,
        )
        _git(repo, "commit", "-m", "add spaced submodule")

        # 12a: 子模块内仅有 only.ignored -> 必须保留工作树，文件存活！
        sess1 = create_worktree(canonical_mount=str(mount), canonical_project=str(repo), task_id="task_sm_ign")
        subprocess.run(
            ["git", "-C", sess1.worktree_path, "-c", "protocol.file.allow=always", "submodule", "update", "--init"],
            capture_output=True,
            text=True,
            check=True,
        )
        sm_ign = Path(sess1.worktree_path) / "sub dir" / "only.ignored"
        sm_ign.write_text("secret ignored in submodule\n", encoding="utf-8")
        exp1 = export_worktree_patch(sess1, auto_cleanup=True)
        self.assertTrue(exp1.preserved)
        self.assertTrue(sm_ign.exists())

        # 12b: 未登记的内嵌 Git 仓库 -> 必须保留工作树！
        sess2 = create_worktree(canonical_mount=str(mount), canonical_project=str(repo), task_id="task_nested_git")
        nested = Path(sess2.worktree_path) / "unregistered_nested"
        nested.mkdir()
        _git(nested, "init", "-b", "main")
        (nested / "inner.txt").write_text("unregistered repo file\n", encoding="utf-8")
        exp2 = export_worktree_patch(sess2, auto_cleanup=True)
        self.assertTrue(exp2.preserved)
        self.assertTrue((nested / "inner.txt").exists())

        # 12c: #9 导出/清理前 worktree 被替换为指向外部目录的符号链接 -> 绝不能删除外部目录！
        sess3 = create_worktree(canonical_mount=str(mount), canonical_project=str(repo), task_id="task_wt_swap")
        ext_dir = self.tmp / "external_precious"
        ext_dir.mkdir()
        (ext_dir / "keep.txt").write_text("do not delete", encoding="utf-8")
        shutil.rmtree(sess3.worktree_path)
        os.symlink(ext_dir, sess3.worktree_path)
        exp3 = export_worktree_patch(sess3, auto_cleanup=True)
        self.assertFalse(exp3.ok)
        self.assertIn("worktree_path_unsafe", exp3.preserve_reason)
        self.assertTrue((ext_dir / "keep.txt").exists())

        # 12d: 大补丁容量双端对称（超过 max_patch_bytes 冻结即拒绝；合法上限内冻结与读取双通过）
        snaps = self.tmp / "snaps_cap"
        with self.assertRaises(UnsafePathError):
            freeze_immutable_snapshot(
                snapshots_root=snaps,
                task_id="task_big_patch",
                attempt_id="att_1",
                result_text="ok",
                receipt_data={"state": "completed"},
                patch_bytes=b"X" * 300,
                max_patch_bytes=200,
            )
        _, p_ok = freeze_immutable_snapshot(
            snapshots_root=snaps,
            task_id="task_ok_patch",
            attempt_id="att_1",
            result_text="ok",
            receipt_data={"state": "completed"},
            patch_bytes=b"Y" * 300,
            max_patch_bytes=400,
        )
        assert p_ok is not None
        page = read_immutable_snapshot_page(p_ok, snapshots_root=snaps, kind="patch", max_bytes=400, require_exists=True)
        self.assertEqual(page["total_chars"], 300)

    async def test_13_dirfd_blocks_intermediate_symlink_and_missing_snapshot_fails(self) -> None:
        # #15: 中间目录符号链接通过 dirfd + O_NOFOLLOW 内核级拒绝
        root = self.tmp / "ipc_root"
        root.mkdir()
        outside = self.tmp / "outside_dir"
        outside.mkdir()
        (outside / "secret.txt").write_text("TOPSECRET", encoding="utf-8")
        mid = root / "mid"
        os.symlink(outside, mid)
        with self.assertRaises(UnsafePathError):
            safe_read_regular_file(mid / "secret.txt", root_dir=root)

        # #17: 已登记快照文件被删除必须返回完整性失败而非 exists=False
        cfg = self._make_cfg()
        fake_ax = FakeAXClient(str(self.mount))
        sched = TaskScheduler(cfg, ax_client=fake_ax)  # type: ignore[arg-type]
        await sched.startup()
        try:
            res_p, _ = freeze_immutable_snapshot(
                snapshots_root=cfg.snapshots_dir,
                task_id="task_del_snap",
                attempt_id="att_1",
                result_text="frozen",
                receipt_data={"state": "completed"},
            )
            sched.store.create_task(
                TaskRecord(
                    task_id="task_del_snap",
                    attempt_id="att_1",
                    caller_id="c1",
                    account_alias="user1",
                    canonical_mount=str(self.mount),
                    canonical_project=str(self.proj),
                    conv_id="sidebar.conversation.c_snap111111111111",
                    state=TaskState.COMPLETED,
                    result_snapshot_path=str(res_p),
                    created_at=time.time(),
                    finished_at=time.time(),
                )
            )
            res_p.unlink()
            view = await sched.get_result_page_async("task_del_snap", caller_id="c1")
            self.assertFalse(view["ok"])
            self.assertIn("缺失", view["error"])
        finally:
            await sched.shutdown()

    async def test_14_daemon_lock_replaced_blocks_second_instance(self) -> None:
        # #6: 即使运行中删除并替换 daemon.lock，活 socket 探测仍阻止第二实例启动覆盖 socket
        cfg = self._make_cfg()
        d1 = SupervisorDaemon(cfg)
        await d1.start()
        try:
            # 外部删除锁文件并新建同名文件模拟替换 inode
            cfg.daemon_lock_path.unlink()
            cfg.daemon_lock_path.write_text("999999\n", encoding="utf-8")
            d2 = SupervisorDaemon(cfg)
            with self.assertRaises(RuntimeError):
                await d2.start()
            # 验证原实例 socket 依然存活可响应 ping
            client = DaemonClient(cfg)
            ping = await client.ping(timeout_sec=1.0)
            self.assertIsNotNone(ping)
        finally:
            await d1.stop()

    async def test_15_mcp_error_propagation_submit_window_cancel_devino_and_prepare_candidates(self) -> None:
        cfg = self._make_cfg()
        fake_ax = FakeAXClient(str(self.mount))
        sched = TaskScheduler(cfg, ax_client=fake_ax)  # type: ignore[arg-type]
        daemon = SupervisorDaemon(cfg, scheduler=sched)
        await daemon.start()
        try:
            client = DaemonClient(cfg)

            # #20: prepare_pool 歧义多候选 conv_id 不再盲目写入 quarantined，而是计入 skipped_ambiguous_conv_ids 避免误伤历史会话
            def _ambig_prepare(*, mount_dir: str, project_dir: str) -> tuple[int, dict[str, Any]]:
                return int(ExitCode.SLOT_UNHEALTHY_OR_QUARANTINED), {
                    "ok": False,
                    "code": int(ExitCode.SLOT_UNHEALTHY_OR_QUARANTINED),
                    "error": "出现多个新会话 ID",
                    "candidate_conv_ids": [
                        "sidebar.conversation.c_cand111111111111",
                        "sidebar.conversation.c_cand222222222222",
                    ],
                }

            fake_ax.prepare_slot = _ambig_prepare  # type: ignore[method-assign]
            prep = await sched.prepare_pool(project_dir=str(self.proj), count=1)
            self.assertFalse(prep["ok"])
            self.assertEqual(prep["quarantined_conv_ids"], [])
            self.assertEqual(
                prep["skipped_ambiguous_conv_ids"],
                [
                    "sidebar.conversation.c_cand111111111111",
                    "sidebar.conversation.c_cand222222222222",
                ],
            )
            for qcid in prep["skipped_ambiguous_conv_ids"]:
                self.assertIsNone(sched.store.get_slot("user1", qcid))

            # #8: 白名单模式下 conv-status 必须携带精确 project_dir、expected_dev_ino 与 expected_account（用事件同步替代固定等待！）
            sched.policy_store.set_policy(str(self.proj), ToolApprovalMode.ALLOWLIST, ["read_file"])
            cid_w = "sidebar.conversation.c_devino1111111111"
            sched.store.register_slot(account_alias="user1", conv_id=cid_w, canonical_mount=str(self.mount), canonical_project=str(self.proj))
            fake_ax.send_behavior = "needs_approval"
            orig_cs = fake_ax.conv_status
            seen_cs_ev = asyncio.Event()
            loop_cur = asyncio.get_running_loop()

            def _evented_cs(*a: Any, **kw: Any) -> tuple[int, dict[str, Any]]:
                out = orig_cs(*a, **kw)
                if kw.get("allowed_tools"):
                    loop_cur.call_soon_threadsafe(seen_cs_ev.set)
                return out

            fake_ax.conv_status = _evented_cs  # type: ignore[method-assign]
            sw = await sched.submit_task(project_dir=str(self.proj), brief_text="check dev ino", caller_id="c1", timeout_sec=5.0)
            self.assertTrue(sw["ok"])
            await asyncio.wait_for(seen_cs_ev.wait(), timeout=3.0)
            fake_ax.conv_status = orig_cs  # type: ignore[method-assign]
            cs_with_ino = [c[1] for c in fake_ax.calls if c[0] == "conv-status" and c[1].get("allowed_tools")]
            self.assertTrue(cs_with_ino)
            self.assertEqual(cs_with_ino[0]["project_dir"], str(self.proj.resolve()))
            self.assertEqual(cs_with_ino[0]["expected_account"], "user1")
            self.assertIn(":", cs_with_ino[0]["expected_dev_ino"])
            await sched.cancel_task(sw["task_id"], caller_id="c1")

            # #17: 同步 MCP dispatch 必须传播 get_result 快照完整性失败（绝不返回 isError=False）
            cid_t = "sidebar.conversation.c_tamper1111111111"
            sched.store.register_slot(account_alias="user1", conv_id=cid_t, canonical_mount=str(self.mount), canonical_project=str(self.proj))
            fake_ax.send_behavior = "confirm_and_write"
            fake_ax.write_delay_sec = 0.05
            mcp_t = AsyncMcpServer(cfg, daemon_client=client, caller_id="mcp_tamper")

            orig_call = client.call

            async def _corrupt_on_get_result(method: str, params: Any = None, **kw: Any) -> dict[str, Any]:
                if method == "get_result":
                    tid = params["task_id"]
                    rec = sched.store.get_task(tid, allow_all_callers=True)
                    assert rec is not None and rec.result_snapshot_path
                    Path(rec.result_snapshot_path).write_text("CORRUPTED!", encoding="utf-8")
                return await orig_call(method, params, **kw)

            mcp_t.client.call = _corrupt_on_get_result  # type: ignore[method-assign]
            resp_t = await mcp_t.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 77,
                    "method": "tools/call",
                    "params": {"name": "dispatch", "arguments": {"dir": str(self.proj), "brief_text": "tamper test"}},
                }
            )
            assert resp_t is not None
            self.assertTrue(resp_t["result"]["isError"])
            body_t = json.loads(resp_t["result"]["content"][0]["text"])
            self.assertFalse(body_t["ok"])
            self.assertIn("完整性", body_t["error"])

            # #7: submit await 窗口期间收到显式 notifications/cancelled：
            #     (a) 准入前取消绝不发出 submit（0 任务）；(b) 准入后返回途中取消必须通过 client_request_id 立即补发 Daemon cancel！
            cid_c = "sidebar.conversation.c_canwin1111111111"
            sched.store.register_slot(account_alias="user1", conv_id=cid_c, canonical_mount=str(self.mount), canonical_project=str(self.proj))
            fake_ax.send_behavior = "hang_for_cancel"

            client_pre = DaemonClient(cfg)
            orig_pre_call = client_pre.call
            pre_entered = asyncio.Event()

            async def _pre_slow_submit(method: str, params: Any = None, **kw: Any) -> dict[str, Any]:
                if method == "submit":
                    pre_entered.set()
                    await asyncio.sleep(0.25)
                return await orig_pre_call(method, params, **kw)

            client_pre.call = _pre_slow_submit  # type: ignore[method-assign]
            mcp_pre = AsyncMcpServer(cfg, daemon_client=client_pre, caller_id="mcp_cancel_pre")
            reader_pre = asyncio.StreamReader(limit=16 * 1024 * 1024)
            outs_pre: list[dict[str, Any]] = []

            async def _cap_pre(obj: dict[str, Any]) -> None:
                outs_pre.append(obj)

            mcp_pre._send_json = _cap_pre  # type: ignore[method-assign]
            reader_pre.feed_data(
                (json.dumps({"jsonrpc": "2.0", "id": 87, "method": "tools/call", "params": {"name": "dispatch", "arguments": {"dir": str(self.proj), "brief_text": "pre cancel window"}}}) + "\n").encode("utf-8")
            )
            srv_pre = asyncio.create_task(mcp_pre.serve_streams(reader_pre))
            await asyncio.wait_for(pre_entered.wait(), timeout=2.0)
            reader_pre.feed_data((json.dumps({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 87}}) + "\n").encode("utf-8"))
            await asyncio.sleep(0.2)
            reader_pre.feed_eof()
            await srv_pre
            self.assertTrue(any(o.get("id") == 87 and o.get("error", {}).get("code") == -32800 for o in outs_pre))
            self.assertEqual(sched.store.list_tasks(caller_id="mcp_cancel_pre", include_terminal=True), [])

            client_c = DaemonClient(cfg)
            orig_c_call = client_c.call
            submit_admitted = asyncio.Event()

            async def _slow_submit_return(method: str, params: Any = None, **kw: Any) -> dict[str, Any]:
                if method == "submit":
                    res_c = await orig_c_call(method, params, **kw)
                    submit_admitted.set()
                    await asyncio.sleep(0.25)
                    return res_c
                return await orig_c_call(method, params, **kw)

            client_c.call = _slow_submit_return  # type: ignore[method-assign]
            mcp_c = AsyncMcpServer(cfg, daemon_client=client_c, caller_id="mcp_cancel_win")
            reader = asyncio.StreamReader(limit=16 * 1024 * 1024)
            outs: list[dict[str, Any]] = []

            async def _cap_c(obj: dict[str, Any]) -> None:
                outs.append(obj)

            mcp_c._send_json = _cap_c  # type: ignore[method-assign]
            reader.feed_data(
                (json.dumps({"jsonrpc": "2.0", "id": 88, "method": "tools/call", "params": {"name": "dispatch", "arguments": {"dir": str(self.proj), "brief_text": "cancel window"}}}) + "\n").encode("utf-8")
            )
            srv_task = asyncio.create_task(mcp_c.serve_streams(reader))
            await asyncio.wait_for(submit_admitted.wait(), timeout=2.0)
            # 在 Daemon 已准入但 submit RPC 尚未返回 task_id 的瞬间发送显式 notifications/cancelled！
            reader.feed_data((json.dumps({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 88}}) + "\n").encode("utf-8"))
            await asyncio.sleep(0.5)
            reader.feed_eof()
            await srv_task

            self.assertTrue(any(o.get("id") == 88 and o.get("error", {}).get("code") == -32800 for o in outs))
            c_tasks = sched.store.list_tasks(caller_id="mcp_cancel_win", include_terminal=True)
            self.assertEqual(len(c_tasks), 1)
            self.assertEqual(c_tasks[0].state, TaskState.CANCELLED)
        finally:
            await daemon.stop()

    async def test_16_codex_e1_e2_e3_e8_e11_policy_perms_ipc_root_and_mcp_envelope(self) -> None:
        # 覆盖 Codex gpt-6.2-sol xhigh 独立实验发现全部边界：E1/E2/E3/E8/E11 + PolicyStore 权限 + IPC 根锚点 + MCP 信封
        cfg = self._make_cfg()
        mount_wt = self.tmp / "mount_codex"
        repo = mount_wt / "repo"
        repo.mkdir(parents=True)
        _git(repo, "init", "-b", "main")
        _git(repo, "config", "user.email", "t@e.com")
        _git(repo, "config", "user.name", "T")
        (repo / "a.txt").write_text("base\n", encoding="utf-8")
        _git(repo, "add", ".")
        _git(repo, "commit", "-m", "init")

        # E8: 暂存独有改动后，工作区恢复为基准内容 -> 必须保留工作树，绝不 0 字节清空并强删！
        sess_staged = create_worktree(canonical_mount=str(mount_wt), canonical_project=str(repo), task_id="task_staged_only")
        (Path(sess_staged.worktree_path) / "a.txt").write_text("staged only edit\n", encoding="utf-8")
        _git(Path(sess_staged.worktree_path), "add", "a.txt")
        (Path(sess_staged.worktree_path) / "a.txt").write_text("base\n", encoding="utf-8")
        exp_staged = export_worktree_patch(sess_staged, auto_cleanup=True)
        self.assertTrue(exp_staged.preserved)
        self.assertEqual(exp_staged.preserve_reason, "staged_index_differs_from_worktree")
        self.assertTrue(Path(sess_staged.worktree_path).is_dir())

        # E11: 非 UTF-8 文本补丁分页必须提供 lossless Base64 分页并明确标记预览有损
        snaps = self.tmp / "snaps_bin"
        non_utf8_patch = b"diff --git a/x b/x\n+\xff\xfe\xfd\n"
        _, p_bin = freeze_immutable_snapshot(
            snapshots_root=snaps,
            task_id="task_non_utf8",
            attempt_id="att_1",
            result_text="ok",
            receipt_data={"state": "completed"},
            patch_bytes=non_utf8_patch,
        )
        assert p_bin is not None
        import base64 as _b64
        page_bin = read_immutable_snapshot_page(
            p_bin,
            snapshots_root=snaps,
            kind="patch",
            byte_offset=0,
            max_bytes_page=1024,
            require_exists=True,
        )
        self.assertFalse(page_bin["utf8_lossless"])
        self.assertTrue(page_bin["content_is_lossy_preview"])
        self.assertEqual(_b64.b64decode(page_bin["content_base64"]), non_utf8_patch)

        # #6(Codex): PolicyStore 拒绝非 0600 策略文件并回落 manual；禁止以符号链接作为私有策略路径读取
        pol_dir = self.tmp / "pol_state"
        pol_dir.mkdir(mode=0o700)
        os.chmod(pol_dir, 0o700)
        pol_path = pol_dir / "tool_policies.json"
        ps = PolicyStore(pol_path)
        ps.set_policy(str(repo), ToolApprovalMode.ALLOWLIST, ["read_file"])
        self.assertEqual(ps.get_policy(str(repo)).mode, ToolApprovalMode.ALLOWLIST)
        os.chmod(pol_path, 0o644)  # 放宽同组/全局权限 -> get_policy 必须强制回落 manual，set_policy 拒绝覆写
        self.assertEqual(ps.get_policy(str(repo)).mode, ToolApprovalMode.MANUAL)
        with self.assertRaises(ValueError):
            ps.set_policy(str(repo), ToolApprovalMode.ALLOWLIST, ["read_file"])

        # #5(Codex): .gemini-agent-ipc 自身若被替换为符号链接，以 mount_root 为锚点读取必须直接拒绝
        b_ipc = prepare_ipc_bundle(
            canonical_mount=str(mount_wt),
            canonical_project=str(repo),
            work_dir=str(repo),
            task_id="task_ipc_anchor",
            attempt_id="att_1",
            brief_text="hi",
            caller_id="c1",
            isolation_mode="none",
        )
        ext_ipc = self.tmp / "ext_ipc"
        (ext_ipc / "task_ipc_anchor" / "att_1").mkdir(parents=True)
        (ext_ipc / "task_ipc_anchor" / "att_1" / "result.md").write_text("forged\nDONE:task_ipc_anchor:att_1\n", encoding="utf-8")
        shutil.rmtree(b_ipc.ipc_root)
        os.symlink(ext_ipc, b_ipc.ipc_root)
        delivered_ipc, reason_ipc, _ = check_result_delivered(
            b_ipc.result_path,
            ipc_root=b_ipc.mount_root or mount_wt,
            task_id="task_ipc_anchor",
            attempt_id="att_1",
            expected_root_dev_ino=b_ipc.mount_dev_ino,
        )
        self.assertFalse(delivered_ipc)
        self.assertIn("unsafe_result_file", reason_ipc)

        # 用独立干净仓库测 E1/E2/E3（避免上面 IPC 替换测试残留影响主仓干净度）
        mount_s = self.tmp / "mount_sched"
        repo_s = mount_s / "repo_s"
        repo_s.mkdir(parents=True)
        _git(repo_s, "init", "-b", "main")
        _git(repo_s, "config", "user.email", "t@e.com")
        _git(repo_s, "config", "user.name", "T")
        (repo_s / "app.py").write_text("x = 1\n", encoding="utf-8")
        _git(repo_s, "add", ".")
        _git(repo_s, "commit", "-m", "init")

        fake_ax = FakeAXClient(str(mount_s))
        sched = TaskScheduler(cfg, ax_client=fake_ax)  # type: ignore[arg-type]
        await sched.startup()
        try:
            # E1: Worktree 有改动但快照冻结抛 OSError -> 绝不先删工作树，get_result 必须返回 ok=False！
            cid_e1 = "sidebar.conversation.c_e100000000000001"
            sched.store.register_slot(account_alias="user1", conv_id=cid_e1, canonical_mount=str(mount_s), canonical_project=str(repo_s))
            orig_confirm = fake_ax.send

            def _write_wt_file_and_result(*, conv_id: str, mount_dir: str, prompt: str, **kw: Any) -> tuple[int, dict[str, Any]]:
                import re as _re
                m = _re.search(r"工作目录是\s+\S+（绝对路径\s+([^）]+)）", prompt)
                if m:
                    (Path(m.group(1)) / "new_code.py").write_text("print('keep me')\n", encoding="utf-8")
                return orig_confirm(conv_id=conv_id, mount_dir=mount_dir, prompt=prompt, **kw)

            fake_ax.send = _write_wt_file_and_result  # type: ignore[method-assign]
            fake_ax.write_delay_sec = 0.05
            with mock.patch("gemini_agent.scheduler.freeze_immutable_snapshot", side_effect=OSError("disk full")):
                sub_e1 = await sched.submit_task(project_dir=str(repo_s), brief_text="e1", caller_id="c1", isolation=IsolationMode.WORKTREE)
                self.assertTrue(sub_e1["ok"], sub_e1)
                rec_e1 = await sched.wait_task(sub_e1["task_id"], caller_id="c1")
                assert rec_e1 is not None
                self.assertTrue(rec_e1.worktree_preserved)
                self.assertTrue((Path(rec_e1.worktree_path) / "new_code.py").exists())
                res_e1 = await sched.get_result_page_async(sub_e1["task_id"], caller_id="c1")
                self.assertFalse(res_e1["ok"])
            fake_ax.send = orig_confirm  # type: ignore[method-assign]

            # E2: create_worktree 抛 TimeoutExpired -> 任务必须立刻落库 FAILED，槽位立即可再租用！
            cid_e2 = "sidebar.conversation.c_e200000000000002"
            sched.store.register_slot(account_alias="user1", conv_id=cid_e2, canonical_mount=str(mount_s), canonical_project=str(repo_s))
            with mock.patch("gemini_agent.scheduler.create_worktree", side_effect=subprocess.TimeoutExpired("git", 60)):
                sub_e2 = await sched.submit_task(project_dir=str(repo_s), brief_text="e2", caller_id="c1", isolation=IsolationMode.WORKTREE)
                self.assertFalse(sub_e2["ok"])
                self.assertEqual(sub_e2["code"], int(ExitCode.WORKTREE_ERROR))
                sl_e2 = sched.store.get_slot("user1", cid_e2)
                assert sl_e2 is not None
                self.assertEqual(sl_e2.state, SlotState.AVAILABLE)

            # E3: 发送前元数据捕获阻塞期间被取消 -> 必须中止而不调用 ax.send！
            cid_e3 = "sidebar.conversation.c_e300000000000003"
            sched.store.register_slot(account_alias="user1", conv_id=cid_e3, canonical_mount=str(mount_s), canonical_project=str(repo_s))
            send_count_before = len([c for c in fake_ax.calls if c[0] == "send"])
            meta_entered = threading.Event()
            meta_release = threading.Event()

            def _slow_capture(*_a: Any, **_kw: Any) -> dict[str, Any]:
                meta_entered.set()
                meta_release.wait(timeout=3.0)
                return {"ok": True, "matched": False, "user_uuids": [], "assistant_uuids": []}

            with mock.patch.object(sched.chat_meta, "capture_message_uuids", side_effect=_slow_capture):
                sub_e3 = await sched.submit_task(project_dir=str(repo_s), brief_text="e3", caller_id="c1", followup_conv_id=cid_e3)
                self.assertTrue(sub_e3["ok"])
                await asyncio.get_running_loop().run_in_executor(None, lambda: meta_entered.wait(2.0))
                can_task = asyncio.create_task(sched.cancel_task(sub_e3["task_id"], caller_id="c1"))
                await asyncio.sleep(0.05)
                meta_release.set()
                can_res = await can_task
                self.assertTrue(can_res["ok"])
                self.assertEqual(can_res["state"], TaskState.CANCELLED.value)
            send_count_after = len([c for c in fake_ax.calls if c[0] == "send"])
            self.assertEqual(send_count_after, send_count_before)
        finally:
            await sched.shutdown()

        # #13(Codex): MCP 严格信封校验（拒绝缺 jsonrpc、小数 id、id: null、非法 UTF-8；支持 2025-03-26 JSON-RPC batch）
        mcp = AsyncMcpServer(cfg, daemon_client=DaemonClient(cfg), caller_id="mcp_env")
        r_no_ver = await mcp.handle_message({"id": 1, "method": "ping"})
        assert r_no_ver is not None
        self.assertEqual(r_no_ver["error"]["code"], -32600)
        r_null_id = await mcp.handle_message({"jsonrpc": "2.0", "id": None, "method": "ping"})
        assert r_null_id is not None
        self.assertEqual(r_null_id["error"]["code"], -32600)
        r_float_id = await mcp.handle_message({"jsonrpc": "2.0", "id": 1.5, "method": "ping"})
        assert r_float_id is not None
        self.assertEqual(r_float_id["error"]["code"], -32600)

        reader = asyncio.StreamReader(limit=16 * 1024 * 1024)
        outs: list[Any] = []

        class _MemWriter:
            def write(self, data: bytes) -> None:
                outs.append(json.loads(data.decode("utf-8")))

            async def drain(self) -> None:
                return None

        reader.feed_data(b'{"jsonrpc":"2.0","id":1,"method":"\xff"}\n')  # 非法 UTF-8 -> -32700
        reader.feed_data(b'[{"jsonrpc":"2.0","id":2,"method":"ping"},{"jsonrpc":"2.0","method":"notifications/initialized"},{"jsonrpc":"2.0","id":3,"method":"ping"}]\n')
        reader.feed_eof()
        await mcp.serve_streams(reader, writer=_MemWriter())  # type: ignore[arg-type]
        self.assertEqual(outs[0]["error"]["code"], -32700)
        self.assertIsInstance(outs[1], list)
        self.assertEqual([x["id"] for x in outs[1]], [2, 3])

    async def test_17_round2_scheduler_and_storage_regressions(self) -> None:
        # 1. #1(Codex R2): 若 finalize_task_and_slot 主事务报 EIO，worktree 绝不能提前被删除！
        wt_proj = self.mount / "proj_r2_eio"
        wt_proj.mkdir()
        _git(wt_proj, "init")
        _git(wt_proj, "config", "user.email", "t@example.com")
        _git(wt_proj, "config", "user.name", "T")
        (wt_proj / "a.txt").write_text("base\n", encoding="utf-8")
        _git(wt_proj, "add", "a.txt")
        _git(wt_proj, "commit", "-m", "init")

        cfg = self._make_cfg()
        fake_ax = FakeAXClient(str(self.mount))
        sched = TaskScheduler(cfg, ax_client=fake_ax)  # type: ignore[arg-type]
        cid1 = "sidebar.conversation.c_r2_eio11111111"
        sched.store.register_slot(account_alias="user1", conv_id=cid1, canonical_mount=str(self.mount), canonical_project=str(wt_proj))

        orig_finalize = sched.store.finalize_task_and_slot

        def _eio_on_completed(**kw: Any) -> bool:
            tu = kw.get("task_updates") or {}
            if tu.get("state") == TaskState.COMPLETED:
                raise OSError("simulated DB EIO on finalize")
            return orig_finalize(**kw)

        sched.store.finalize_task_and_slot = _eio_on_completed  # type: ignore[method-assign]
        try:
            sub1 = await sched.submit_task(
                project_dir=str(wt_proj),
                brief_text="db eio keep wt",
                caller_id="c1",
                isolation=IsolationMode.WORKTREE,
                auto_cleanup_worktree=True,
                timeout_sec=10.0,
            )
            self.assertTrue(sub1["ok"])
            rec1 = await sched.wait_task(sub1["task_id"], caller_id="c1")
            assert rec1 is not None
            self.assertEqual(rec1.state, TaskState.FAILED)
            self.assertTrue(rec1.worktree_preserved)
            self.assertTrue(Path(rec1.worktree_path).exists())
            sl1 = sched.store.get_slot("user1", cid1)
            assert sl1 is not None
            self.assertEqual(sl1.state, SlotState.QUARANTINED)
        finally:
            sched.store.finalize_task_and_slot = orig_finalize  # type: ignore[method-assign]

        # 2. #9(Codex R2): atomic_admit_task 之后 update_task 抛异常，必须回滚释放槽位并清理新建 worktree！
        cid2 = "sidebar.conversation.c_r2_roll1111111"
        sched.store.register_slot(account_alias="user1", conv_id=cid2, canonical_mount=str(self.mount), canonical_project=str(wt_proj))
        orig_update = sched.store.update_task

        def _fail_update_wt(tid: str, **fields: Any) -> Any:
            if "worktree_path" in fields:
                raise RuntimeError("simulated update_task failure")
            return orig_update(tid, **fields)

        sched.store.update_task = _fail_update_wt  # type: ignore[method-assign]
        try:
            sub2 = await sched.submit_task(
                project_dir=str(wt_proj),
                brief_text="post admit rollback",
                caller_id="c1",
                isolation=IsolationMode.WORKTREE,
                timeout_sec=10.0,
            )
            self.assertFalse(sub2["ok"])
            sl2 = sched.store.get_slot("user1", cid2)
            assert sl2 is not None
            self.assertEqual(sl2.state, SlotState.AVAILABLE)
            self.assertEqual(sl2.active_task_id, "")
        finally:
            sched.store.update_task = orig_update  # type: ignore[method-assign]

        # 3. #10(Codex R2): 剩余预算 < 1.0s 时不得上调为 1.0s 并调用 send
        fake_ax.calls.clear()
        orig_admit = sched.store.atomic_admit_task

        def _admit_tiny_budget(*a: Any, **kw: Any) -> Any:
            sl, rec, gd, st = orig_admit(*a, **kw)
            if rec is not None:
                rec.timeout_sec = 0.4
            return sl, rec, gd, st

        sched.store.atomic_admit_task = _admit_tiny_budget  # type: ignore[method-assign]
        try:
            sub3 = await sched.submit_task(
                project_dir=str(wt_proj),
                brief_text="tiny budget",
                caller_id="c1",
                timeout_sec=5.0,
            )
            self.assertTrue(sub3["ok"])
            rec3 = await sched.wait_task(sub3["task_id"], caller_id="c1")
        finally:
            sched.store.atomic_admit_task = orig_admit  # type: ignore[method-assign]
        assert rec3 is not None
        self.assertEqual(rec3.state, TaskState.TIMED_OUT)
        self.assertFalse(any(name == "send" for name, _ in fake_ax.calls))

        # 4. #11(Codex R2): 收到 DONE 但 AX 会话仍持续活跃且 stop 失败时，必须保留 worktree 并隔离槽位！
        cid4 = "sidebar.conversation.c_r2_active11111"
        sched.store.register_slot(account_alias="user1", conv_id=cid4, canonical_mount=str(self.mount), canonical_project=str(wt_proj))
        fake_ax.keep_active_after_write = True
        fake_ax.stop_returns_true = False
        sub4 = await sched.submit_task(
            project_dir=str(wt_proj),
            brief_text="active after done",
            caller_id="c1",
            isolation=IsolationMode.WORKTREE,
            auto_cleanup_worktree=True,
            timeout_sec=10.0,
        )
        self.assertTrue(sub4["ok"])
        rec4 = await sched.wait_task(sub4["task_id"], caller_id="c1")
        assert rec4 is not None
        self.assertEqual(rec4.state, TaskState.PARTIAL)
        self.assertTrue(rec4.protocol_delivered)
        self.assertTrue(rec4.worktree_preserved)
        self.assertTrue(Path(rec4.worktree_path).exists())
        sl4 = sched.store.get_slot("user1", sub4["conv_id"])
        assert sl4 is not None
        self.assertEqual(sl4.state, SlotState.QUARANTINED)
        fake_ax.keep_active_after_write = False
        fake_ax.stop_returns_true = True

        # 5. #12(Codex R2): send 返回 pre_send_failed + ACCOUNT_AMBIGUOUS(20) 时必须隔离旧槽位！
        cid5 = "sidebar.conversation.c_r2_acct1111111"
        sched.store.register_slot(account_alias="user1", conv_id=cid5, canonical_mount=str(self.mount), canonical_project=str(wt_proj))
        orig_send = fake_ax.send
        fake_ax.send = lambda **kw: (  # type: ignore[method-assign]
            int(ExitCode.ACCOUNT_AMBIGUOUS),
            {
                "ok": False,
                "code": int(ExitCode.ACCOUNT_AMBIGUOUS),
                "submission_state": "pre_send_failed",
                "error": "账号切换触发 pre_send 拦截",
            },
        )
        try:
            sub5 = await sched.submit_task(
                project_dir=str(wt_proj),
                brief_text="acct drift",
                caller_id="c1",
                timeout_sec=10.0,
            )
            self.assertTrue(sub5["ok"])
            rec5 = await sched.wait_task(sub5["task_id"], caller_id="c1")
            assert rec5 is not None
            self.assertEqual(rec5.exit_code, int(ExitCode.ACCOUNT_AMBIGUOUS))
            sl5 = sched.store.get_slot("user1", sub5["conv_id"])
            assert sl5 is not None
            self.assertEqual(sl5.state, SlotState.QUARANTINED)
        finally:
            fake_ax.send = orig_send  # type: ignore[method-assign]
            await sched.shutdown()

    async def test_18_round2_security_worktree_and_mcp_batch_regressions(self) -> None:
        # 1. #5(Codex R2): 替换 IPC 中间目录 (.gemini-agent-ipc) 为全新同路径目录（dev:ino 变更），check_result_delivered 必须拦截！
        bundle = prepare_ipc_bundle(
            canonical_mount=str(self.mount),
            canonical_project=str(self.proj),
            work_dir=str(self.proj),
            task_id="task_chain001",
            attempt_id="att_chain001",
            brief_text="chain check",
            caller_id="c1",
            isolation_mode="none",
        )
        bundle.result_path.write_text(f"ok\n{expected_done_marker('task_chain001', 'att_chain001')}\n", encoding="utf-8")
        ok0, _m0, _t0 = check_result_delivered(
            bundle.result_path,
            ipc_root=bundle.mount_root or bundle.ipc_root,
            task_id="task_chain001",
            attempt_id="att_chain001",
            expected_root_dev_ino=bundle.mount_dev_ino,
            expected_chain_dev_inos=bundle.chain_dev_inos,
        )
        self.assertTrue(ok0)

        ipc_dir = self.mount / ".gemini-agent-ipc"
        ipc_bak = self.mount / ".gemini-agent-ipc.bak"
        ipc_dir.rename(ipc_bak)
        ipc_dir.mkdir(mode=0o700)
        (ipc_bak / "task_chain001").rename(ipc_dir / "task_chain001")
        ok1, msg1, _t1 = check_result_delivered(
            bundle.result_path,
            ipc_root=bundle.mount_root or bundle.ipc_root,
            task_id="task_chain001",
            attempt_id="att_chain001",
            expected_root_dev_ino=bundle.mount_dev_ino,
            expected_chain_dev_inos=bundle.chain_dev_inos,
        )
        self.assertFalse(ok1)
        self.assertIn("IPC 中间目录身份已被替换", msg1)

        # 2. #6(Codex R2): PolicyStore 对 0700 文件权限必须回落 MANUAL 并拒绝 set_policy 覆写
        ps_dir = self.tmp / "priv_state_r2"
        ps = PolicyStore(ps_dir)
        ps.set_policy(str(self.proj), ToolApprovalMode.ALLOWLIST, ["read_file"])
        os.chmod(ps.policy_file, 0o700)
        pol = ps.get_policy(str(self.proj))
        self.assertEqual(pol.mode, ToolApprovalMode.MANUAL)
        with self.assertRaises(ValueError):
            ps.set_policy(str(self.proj), ToolApprovalMode.ALLOWLIST, ["read_file"])

        # 3. #8(Codex R2): cleanup_worktree_verified 必须校验目录仍在 git worktree 登记列表内
        wt_repo = self.mount / "proj_r2_wt_reg"
        wt_repo.mkdir()
        _git(wt_repo, "init")
        _git(wt_repo, "config", "user.email", "t@example.com")
        _git(wt_repo, "config", "user.name", "T")
        (wt_repo / "f.txt").write_text("hi\n", encoding="utf-8")
        _git(wt_repo, "add", "f.txt")
        _git(wt_repo, "commit", "-m", "init")
        sess = create_worktree(canonical_mount=str(self.mount), canonical_project=str(wt_repo), task_id="task_wtreg1")
        exp = export_worktree_patch(sess, auto_cleanup=False)
        _git(wt_repo, "worktree", "remove", "--force", sess.worktree_path)
        Path(sess.worktree_path).mkdir(parents=True)
        (Path(sess.worktree_path) / "trap.txt").write_text("keep", encoding="utf-8")
        st_trap = os.lstat(sess.worktree_path)
        sess.worktree_dev_ino = (st_trap.st_dev, st_trap.st_ino)
        rm_ok, rm_err = cleanup_worktree_verified(sess, expected_snapshot_tree=exp.snapshot_tree)
        self.assertFalse(rm_ok)
        self.assertTrue((Path(sess.worktree_path) / "trap.txt").exists())

        # 4. #13 + 批取消(Codex R2):
        # 4a) 协商 2025-11-25 后数组批请求必须直接返回 -32600；
        # 4b) 2025-03-26 批内长阻塞请求可通过 notifications/cancelled 精准取消并级联取消后台 Daemon 任务！
        cfg = self._make_cfg()
        fake_ax = FakeAXClient(str(self.mount))
        fake_ax.send_behavior = "hang_for_cancel"
        sched = TaskScheduler(cfg, ax_client=fake_ax)  # type: ignore[arg-type]
        sched.store.register_slot(account_alias="user1", conv_id="sidebar.conversation.c_mcp_batch1", canonical_mount=str(self.mount), canonical_project=str(wt_repo))
        daemon = SupervisorDaemon(cfg, scheduler=sched)
        await daemon.start()
        try:
            client = DaemonClient(cfg)
            # 4a: 2025-11-25 拒绝批处理
            mcp_11 = AsyncMcpServer(cfg, daemon_client=client, caller_id="mcp_11")
            outs_11: list[Any] = []

            class _ListWriter:
                def __init__(self, target: list[Any]) -> None:
                    self.target = target

                def write(self, data: bytes) -> None:
                    self.target.append(json.loads(data.decode("utf-8")))

                async def drain(self) -> None:
                    return None

            r11 = asyncio.StreamReader(limit=1024 * 1024)
            r11.feed_data(b'{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-11-25"}}\n')
            r11.feed_data(b'[{"jsonrpc":"2.0","id":2,"method":"ping"}]\n')
            r11.feed_eof()
            await mcp_11.serve_streams(r11, writer=_ListWriter(outs_11))  # type: ignore[arg-type]
            self.assertEqual(outs_11[0]["result"]["protocolVersion"], "2025-11-25")
            self.assertEqual(outs_11[1]["error"]["code"], -32600)

            # 4b: 2025-03-26 批内请求被 notifications/cancelled 取消
            mcp_03 = AsyncMcpServer(cfg, daemon_client=client, caller_id="mcp_03")
            outs_03: list[Any] = []
            r03 = asyncio.StreamReader(limit=1024 * 1024)
            r03.feed_data(b'{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26"}}\n')
            batch_line = json.dumps(
                [
                    {
                        "jsonrpc": "2.0",
                        "id": "b1",
                        "method": "tools/call",
                        "params": {"name": "dispatch", "arguments": {"dir": str(wt_repo), "brief_text": "batch slow task"}},
                    },
                    {"jsonrpc": "2.0", "id": "b2", "method": "ping"},
                ]
            ).encode("utf-8") + b"\n"
            r03.feed_data(batch_line)

            async def _cancel_later() -> None:
                # 等到 Daemon 中确有活跃任务后，发送单条 notifications/cancelled 取消批内 b1
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    listed = await client.call("list_tasks", {"caller_id": "mcp_03"}, auto_start=False)
                    tasks_now = listed.get("tasks") or []
                    if tasks_now:
                        break
                    await asyncio.sleep(0.05)
                r03.feed_data(b'{"jsonrpc":"2.0","method":"notifications/cancelled","params":{"requestId":"b1"}}\n')
                r03.feed_eof()

            stopper = asyncio.create_task(_cancel_later())
            await asyncio.gather(mcp_03.serve_streams(r03, writer=_ListWriter(outs_03)), stopper)  # type: ignore[arg-type]
            batch_resp = next(x for x in outs_03 if isinstance(x, list))
            by_bid = {x["id"]: x for x in batch_resp}
            self.assertEqual(by_bid["b1"]["error"]["code"], -32800)
            self.assertEqual(by_bid["b2"]["result"], {})
            listed_after = await client.call("list_tasks", {"caller_id": "mcp_03", "include_terminal": True}, auto_start=False)
            self.assertTrue(listed_after["tasks"])
            self.assertEqual(listed_after["tasks"][0]["state"], TaskState.CANCELLED.value)
        finally:
            await daemon.stop()

    async def test_19_round3_done_unknown_rollback_cancel_and_recovery_chain(self) -> None:
        wt_proj = self.mount / "proj_r3_sched"
        wt_proj.mkdir()
        _git(wt_proj, "init")
        _git(wt_proj, "config", "user.email", "t@example.com")
        _git(wt_proj, "config", "user.name", "T")
        (wt_proj / "a.txt").write_text("base\n", encoding="utf-8")
        _git(wt_proj, "add", "a.txt")
        _git(wt_proj, "commit", "-m", "init")

        cfg = self._make_cfg()
        fake_ax = FakeAXClient(str(self.mount))
        sched = TaskScheduler(cfg, ax_client=fake_ax)  # type: ignore[arg-type]

        # 1. High #1a: DONE 到达但 conv_status 返回 badge="unknown" -> 绝不可释放槽位与删 worktree！
        cid_unk = "sidebar.conversation.c_r3_unk1111111"
        sched.store.register_slot(account_alias="user1", conv_id=cid_unk, canonical_mount=str(self.mount), canonical_project=str(wt_proj))
        orig_cs = fake_ax.conv_status
        fake_ax.conv_status = lambda *a, **kw: (  # type: ignore[method-assign]
            0,
            {
                "ok": True,
                "code": 0,
                "conv_found": True,
                "conv_selected": True,
                "badge": "unknown",
                "in_progress": False,
                "has_stop_button": False,
                "stop_button_state": "absent",
                "account_verified": True,
            },
        )
        try:
            s_unk = await sched.submit_task(
                project_dir=str(wt_proj),
                brief_text="done with unknown badge",
                caller_id="c1",
                isolation=IsolationMode.WORKTREE,
                auto_cleanup_worktree=True,
                timeout_sec=10.0,
            )
            self.assertTrue(s_unk["ok"])
            r_unk = await sched.wait_task(s_unk["task_id"], caller_id="c1")
            assert r_unk is not None
            self.assertEqual(r_unk.state, TaskState.PARTIAL)
            self.assertTrue(r_unk.worktree_preserved)
            self.assertTrue(Path(r_unk.worktree_path).exists())
            sl_unk = sched.store.get_slot("user1", s_unk["conv_id"])
            assert sl_unk is not None
            self.assertEqual(sl_unk.state, SlotState.QUARANTINED)
        finally:
            fake_ax.conv_status = orig_cs  # type: ignore[method-assign]

        # 2. High #1b: DONE 到达但 conv_selected=False / stop_button_state="unprobed" -> 必须隔离并保留 worktree！
        cid_unsel = "sidebar.conversation.c_r3_unsel11111"
        sched.store.register_slot(account_alias="user1", conv_id=cid_unsel, canonical_mount=str(self.mount), canonical_project=str(wt_proj))
        fake_ax.conv_status = lambda *a, **kw: (  # type: ignore[method-assign]
            0,
            {
                "ok": True,
                "code": 0,
                "conv_found": True,
                "conv_selected": False,
                "badge": "none",
                "in_progress": False,
                "has_stop_button": None,
                "stop_button_state": "unprobed",
                "account_verified": True,
            },
        )
        try:
            s_unsel = await sched.submit_task(
                project_dir=str(wt_proj),
                brief_text="done with unprobed stop",
                caller_id="c1",
                isolation=IsolationMode.WORKTREE,
                auto_cleanup_worktree=True,
                timeout_sec=10.0,
            )
            self.assertTrue(s_unsel["ok"])
            r_unsel = await sched.wait_task(s_unsel["task_id"], caller_id="c1")
            assert r_unsel is not None
            self.assertEqual(r_unsel.state, TaskState.PARTIAL)
            self.assertTrue(r_unsel.worktree_preserved)
            self.assertTrue(Path(r_unsel.worktree_path).exists())
            sl_unsel = sched.store.get_slot("user1", s_unsel["conv_id"])
            assert sl_unsel is not None
            self.assertEqual(sl_unsel.state, SlotState.QUARANTINED)
        finally:
            fake_ax.conv_status = orig_cs  # type: ignore[method-assign]

        # 3. Med #1a: 在 prepare_ipc_bundle 阶段取消 submit_task 协程 -> 必须释放槽位并清理已创建的 worktree！
        cid_can = "sidebar.conversation.c_r3_can1111111"
        sched.store.register_slot(account_alias="user1", conv_id=cid_can, canonical_mount=str(self.mount), canonical_project=str(wt_proj))
        entered_ipc = threading.Event()
        release_ipc = threading.Event()
        orig_prep = prepare_ipc_bundle

        def _slow_ipc(**kw: Any) -> Any:
            entered_ipc.set()
            release_ipc.wait(timeout=3.0)
            return orig_prep(**kw)

        with mock.patch("gemini_agent.scheduler.prepare_ipc_bundle", side_effect=_slow_ipc):
            submit_coro = asyncio.create_task(
                sched.submit_task(
                    project_dir=str(wt_proj),
                    brief_text="cancel during ipc",
                    caller_id="c1",
                    isolation=IsolationMode.WORKTREE,
                    timeout_sec=10.0,
                )
            )
            deadline_w = time.monotonic() + 3.0
            while not entered_ipc.is_set() and time.monotonic() < deadline_w:
                await asyncio.sleep(0.02)
            self.assertTrue(entered_ipc.is_set())
            submit_coro.cancel()
            release_ipc.set()
            with self.assertRaises(asyncio.CancelledError):
                await submit_coro

        sl_can = sched.store.get_slot("user1", cid_can)
        assert sl_can is not None
        self.assertEqual(sl_can.state, SlotState.AVAILABLE)
        self.assertEqual(sl_can.active_task_id, "")
        wt_list_after_cancel = _git(wt_proj, "worktree", "list", "--porcelain").stdout
        # 之前 2 个保留的 worktree 仍在，但取消的那个不得残留新登记
        self.assertEqual(len([ln for ln in wt_list_after_cancel.splitlines() if ln.startswith("worktree ")]), 3)

        # 4. Med #1b: 初始化 append_event 失败 + 回滚第一次 finalize 瞬时 EIO -> 重试成功释放槽位并清理 worktree！
        orig_append = sched.store.append_event
        orig_fin = sched.store.finalize_task_and_slot
        rb_fail_once = [True]

        def _fail_submitted_event(tid: str, ev_type: str, *a: Any, **kw: Any) -> None:
            if ev_type == "task_submitted":
                raise RuntimeError("simulated append_event failure")
            orig_append(tid, ev_type, *a, **kw)

        def _transient_rb_eio(**kw: Any) -> bool:
            if kw.get("event_type") == "task_init_rollback" and rb_fail_once[0]:
                rb_fail_once[0] = False
                raise OSError("transient rollback DB EIO")
            return orig_fin(**kw)

        sched.store.append_event = _fail_submitted_event  # type: ignore[method-assign]
        sched.store.finalize_task_and_slot = _transient_rb_eio  # type: ignore[method-assign]
        try:
            s_rb = await sched.submit_task(
                project_dir=str(wt_proj),
                brief_text="rollback transient eio",
                caller_id="c1",
                isolation=IsolationMode.WORKTREE,
                timeout_sec=10.0,
            )
            self.assertFalse(s_rb["ok"])
            self.assertFalse(rb_fail_once[0])
            sl_rb = sched.store.get_slot("user1", cid_can)
            assert sl_rb is not None
            self.assertEqual(sl_rb.state, SlotState.AVAILABLE)
        finally:
            sched.store.append_event = orig_append  # type: ignore[method-assign]
            sched.store.finalize_task_and_slot = orig_fin  # type: ignore[method-assign]

        # 5. Med #3: 运行中连续 2 次 conv_found=False 必须中止并隔离槽位（CONVERSATION_LOST）
        fake_ax.send_behavior = "hang_for_cancel"
        fake_ax.conv_status = lambda *a, **kw: (  # type: ignore[method-assign]
            0,
            {"ok": True, "code": 0, "conv_found": False, "badge": "unknown"},
        )
        try:
            s_lost = await sched.submit_task(
                project_dir=str(wt_proj),
                brief_text="runtime lost conv",
                caller_id="c1",
                timeout_sec=10.0,
            )
            self.assertTrue(s_lost["ok"])
            r_lost = await sched.wait_task(s_lost["task_id"], caller_id="c1")
            assert r_lost is not None
            self.assertEqual(r_lost.state, TaskState.FAILED)
            self.assertEqual(r_lost.exit_code, int(ExitCode.CONVERSATION_LOST))
            sl_lost = sched.store.get_slot("user1", s_lost["conv_id"])
            assert sl_lost is not None
            self.assertEqual(sl_lost.state, SlotState.QUARANTINED)
        finally:
            fake_ax.send_behavior = "confirm_and_write"
            fake_ax.conv_status = orig_cs  # type: ignore[method-assign]

        # 6. Med #4: startup() 孤儿崩溃恢复必须校验持久化四级 IPC 目录链；替换尝试目录后的伪造 result.md 绝不能进快照！
        b_orph = prepare_ipc_bundle(
            canonical_mount=str(self.mount),
            canonical_project=str(wt_proj),
            work_dir=str(wt_proj),
            task_id="task_r3_orphan1",
            attempt_id="att_r3_orphan1",
            brief_text="orphan brief",
            caller_id="c1",
            isolation_mode="worktree",
        )
        # 校验协议层严格长度校验（短链必须抛 UnsafePathError）
        b_orph.result_path.write_text("ok\n", encoding="utf-8")
        with self.assertRaises(UnsafePathError):
            safe_read_regular_file(
                b_orph.result_path,
                root_dir=self.mount,
                expected_chain_dev_inos=b_orph.chain_dev_inos[:2],
            )
        wt_orph = create_worktree(canonical_mount=str(self.mount), canonical_project=str(wt_proj), task_id="task_r3_orphan1")
        cid_orph = "sidebar.conversation.c_r3_orph111111"
        sched.store.register_slot(account_alias="user1", conv_id=cid_orph, canonical_mount=str(self.mount), canonical_project=str(wt_proj))
        sched.store.create_task(
            TaskRecord(
                task_id="task_r3_orphan1",
                attempt_id="att_r3_orphan1",
                caller_id="c1",
                account_alias="user1",
                canonical_mount=str(self.mount),
                canonical_project=str(wt_proj),
                conv_id=cid_orph,
                state=TaskState.RUNNING,
                isolation_mode=IsolationMode.WORKTREE,
                worktree_path=wt_orph.worktree_path,
                base_commit=wt_orph.base_commit,
                ipc_dir=str(b_orph.attempt_dir),
                metadata={
                    "ipc_chain_dev_inos": [[d, i] for d, i in b_orph.chain_dev_inos],
                    "worktree_dev_ino": list(wt_orph.worktree_dev_ino or ()),
                },
            )
        )
        # 替换 attempt_dir（同路径不同 inode），写入伪造内容
        att_bak = b_orph.attempt_dir.parent / "att_r3_orphan1.bak"
        b_orph.attempt_dir.rename(att_bak)
        b_orph.attempt_dir.mkdir(mode=0o700)
        b_orph.result_path.write_text("FORGED_ORPHAN_PAYLOAD\n", encoding="utf-8")
        await sched.startup()
        orph_after = sched.store.get_task("task_r3_orphan1", allow_all_callers=True)
        assert orph_after is not None
        self.assertTrue(orph_after.result_snapshot_path)
        snap_body = Path(orph_after.result_snapshot_path).read_text(encoding="utf-8")
        self.assertNotIn("FORGED_ORPHAN_PAYLOAD", snap_body)
        self.assertIn("ipc_chain_verify_failed", str(orph_after.metadata.get("orphan_ipc_read_skipped") or ""))
        await sched.shutdown()

    async def test_20_round3_worktree_atomic_remove_reconcile_and_mcp_batch_races(self) -> None:
        wt_repo = self.mount / "proj_r3_wt"
        wt_repo.mkdir()
        _git(wt_repo, "init")
        _git(wt_repo, "config", "user.email", "t@example.com")
        _git(wt_repo, "config", "user.name", "T")
        (wt_repo / "f.txt").write_text("v1\n", encoding="utf-8")
        _git(wt_repo, "add", "f.txt")
        _git(wt_repo, "commit", "-m", "init")

        # 1. Med #5: 在 git worktree list 查询期间目录身份被掉包 -> remove_worktree 必须拒绝删除并保全掉包目录！
        sess = create_worktree(canonical_mount=str(self.mount), canonical_project=str(wt_repo), task_id="task_r3_swap1")
        assert sess.worktree_dev_ino is not None
        # 缺省身份必须拒绝
        ok_no_id, err_no_id = remove_worktree(sess.repo_root, sess.worktree_path, canonical_mount="", expected_dev_ino=sess.worktree_dev_ino)
        self.assertFalse(ok_no_id)
        self.assertIn("missing_required_worktree_identity", err_no_id)

        swapped_sentinel = Path(sess.worktree_path) / "precious_user_file.txt"
        wt_bak = Path(sess.worktree_path + ".orig_bak")

        def _swap_during_git_list(rr: str, wp: str) -> tuple[bool, str]:
            Path(wp).rename(wt_bak)
            Path(wp).mkdir(mode=0o700)
            swapped_sentinel.write_text("DO_NOT_DELETE", encoding="utf-8")
            return True, ""

        with mock.patch("gemini_agent.worktree._is_registered_secondary_worktree", side_effect=_swap_during_git_list):
            ok_sw, err_sw = remove_worktree(
                sess.repo_root,
                sess.worktree_path,
                canonical_mount=sess.canonical_mount,
                expected_dev_ino=sess.worktree_dev_ino,
            )
        self.assertFalse(ok_sw)
        self.assertIn("path_unsafe_in_remove", err_sw)
        self.assertTrue(swapped_sentinel.exists())

        # 2. Low #1: worktree 删后 DB 回写遇瞬时 EIO 重试成功；全部 EIO 后由 startup() 自动对账修复 worktree_preserved=False！
        cfg = self._make_cfg()
        fake_ax = FakeAXClient(str(self.mount))
        sched = TaskScheduler(cfg, ax_client=fake_ax)  # type: ignore[arg-type]
        cid_rec = "sidebar.conversation.c_r3_rec1111111"
        sched.store.register_slot(account_alias="user1", conv_id=cid_rec, canonical_mount=str(self.mount), canonical_project=str(wt_repo))
        orig_upd = sched.store.update_task
        fail_wt_false = [True]

        def _always_fail_wt_false(tid: str, **fields: Any) -> Any:
            if fail_wt_false[0] and fields.get("worktree_preserved") is False:
                raise OSError("persistent EIO on post-clean update_task")
            return orig_upd(tid, **fields)

        sched.store.update_task = _always_fail_wt_false  # type: ignore[method-assign]
        try:
            s_rec = await sched.submit_task(
                project_dir=str(wt_repo),
                brief_text="reconcile post-clean eio",
                caller_id="c1",
                isolation=IsolationMode.WORKTREE,
                auto_cleanup_worktree=True,
                timeout_sec=10.0,
            )
            self.assertTrue(s_rec["ok"])
            r_rec = await sched.wait_task(s_rec["task_id"], caller_id="c1")
            assert r_rec is not None
            self.assertFalse(Path(r_rec.worktree_path).exists())
            self.assertTrue(r_rec.worktree_preserved)  # 回写全部失败时 DB 暂留 True
        finally:
            fail_wt_false[0] = False
            sched.store.update_task = orig_upd  # type: ignore[method-assign]

        st_res = await sched.startup()
        self.assertIn(s_rec["task_id"], st_res["reconciled_worktree_cleanups"])
        r_rec_after = sched.store.get_task(s_rec["task_id"], allow_all_callers=True)
        assert r_rec_after is not None
        self.assertFalse(r_rec_after.worktree_preserved)

        # 3. Med #6: MCP 批取消三个时序缺口（首次步进前取消、快速成员未提前释放 ID、批内 initialize 不阻塞后续取消行）
        fake_ax.send_behavior = "hang_for_cancel"
        daemon = SupervisorDaemon(cfg, scheduler=sched)
        await daemon.start()
        try:
            client = DaemonClient(cfg)

            class _MemOut:
                def __init__(self, target: list[Any]) -> None:
                    self.target = target

                def write(self, data: bytes) -> None:
                    self.target.append(json.loads(data.decode("utf-8")))

                async def drain(self) -> None:
                    return None

            # 3a: 同缓冲内 batch 后立即跟 notifications/cancelled（成员首次步进前取消）-> 必须收到 -32800 且无 _inflight 残留
            mcp_a = AsyncMcpServer(cfg, daemon_client=client, caller_id="mcp_r3_a")
            outs_a: list[Any] = []
            ra = asyncio.StreamReader(limit=1024 * 1024)
            ra.feed_data(
                (
                    json.dumps(
                        [
                            {
                                "jsonrpc": "2.0",
                                "id": "pre1",
                                "method": "tools/call",
                                "params": {"name": "dispatch", "arguments": {"dir": str(wt_repo), "brief_text": "prestart cancel"}},
                            },
                            {"jsonrpc": "2.0", "id": "pre2", "method": "ping"},
                        ]
                    )
                    + "\n"
                    + json.dumps({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": "pre1"}})
                    + "\n"
                ).encode("utf-8")
            )
            ra.feed_eof()
            await mcp_a.serve_streams(ra, writer=_MemOut(outs_a))  # type: ignore[arg-type]
            batch_a = next(x for x in outs_a if isinstance(x, list))
            by_a = {x["id"]: x for x in batch_a}
            self.assertEqual(by_a["pre1"]["error"]["code"], -32800)
            self.assertEqual(by_a["pre2"]["result"], {})
            self.assertEqual(len(mcp_a._inflight), 0)

            # 3b & 3c: 批内同时含 initialize(2025-03-26) + 快速 ping("f1") + 慢 dispatch("s1")：
            #   - 读循环不能被 s1 阻塞；
            #   - 在 s1 未结束前重发同 ID "f1" 必须被判 Duplicate inflight(-32600)；
            #   - 紧随其后的 notifications/cancelled("s1") 能及时取消 s1！
            mcp_b = AsyncMcpServer(cfg, daemon_client=client, caller_id="mcp_r3_b")
            outs_b: list[Any] = []
            rb = asyncio.StreamReader(limit=1024 * 1024)
            rb.feed_data(
                (
                    json.dumps(
                        [
                            {"jsonrpc": "2.0", "id": "init1", "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
                            {"jsonrpc": "2.0", "id": "f1", "method": "ping"},
                            {
                                "jsonrpc": "2.0",
                                "id": "s1",
                                "method": "tools/call",
                                "params": {"name": "dispatch", "arguments": {"dir": str(wt_repo), "brief_text": "batch slow with init"}},
                            },
                        ]
                    )
                    + "\n"
                ).encode("utf-8")
            )

            async def _drive_b() -> None:
                deadline_b = time.monotonic() + 5.0
                while time.monotonic() < deadline_b:
                    listed = await client.call("list_tasks", {"caller_id": "mcp_r3_b"}, auto_start=False)
                    if listed.get("tasks"):
                        break
                    await asyncio.sleep(0.05)
                # 此时 f1 已执行完但整批未结束：重发 id="f1" 必须被拒 -32600，随后取消 s1
                rb.feed_data(
                    (
                        json.dumps({"jsonrpc": "2.0", "id": "f1", "method": "ping"})
                        + "\n"
                        + json.dumps({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": "s1"}})
                        + "\n"
                    ).encode("utf-8")
                )
                rb.feed_eof()

            drv = asyncio.create_task(_drive_b())
            await asyncio.wait_for(
                asyncio.gather(mcp_b.serve_streams(rb, writer=_MemOut(outs_b)), drv),  # type: ignore[arg-type]
                timeout=10.0,
            )
            dup_resp = next((x for x in outs_b if isinstance(x, dict) and x.get("id") == "f1"), None)
            self.assertIsNotNone(dup_resp)
            assert dup_resp is not None
            self.assertEqual(dup_resp["error"]["code"], -32600)
            batch_b = next(x for x in outs_b if isinstance(x, list))
            by_b = {x["id"]: x for x in batch_b}
            self.assertEqual(by_b["init1"]["result"]["protocolVersion"], "2025-03-26")
            self.assertEqual(by_b["f1"]["result"], {})
            self.assertEqual(by_b["s1"]["error"]["code"], -32800)
            self.assertEqual(len(mcp_b._inflight), 0)
        finally:
            await daemon.stop()

    async def test_21_round4_strict_idle_slow_cancel_locked_wt_and_reconcile(self) -> None:
        wt_repo = self.mount / "proj_r4_all"
        wt_repo.mkdir()
        _git(wt_repo, "init")
        _git(wt_repo, "config", "user.email", "t@example.com")
        _git(wt_repo, "config", "user.name", "T")
        (wt_repo / "a.txt").write_text("base\n", encoding="utf-8")
        _git(wt_repo, "add", "a.txt")
        _git(wt_repo, "commit", "-m", "init")

        cfg = self._make_cfg()
        fake_ax = FakeAXClient(str(self.mount))
        sched = TaskScheduler(cfg, ax_client=fake_ax)  # type: ignore[arg-type]

        # 1. High #1(R4): 旧格式 conv_status（缺少 conv_selected/account_verified/stop_button_state）绝不能放行完成或删除 worktree！
        cid_leg = "sidebar.conversation.c_r4_leg1111111"
        sched.store.register_slot(account_alias="user1", conv_id=cid_leg, canonical_mount=str(self.mount), canonical_project=str(wt_repo))
        orig_cs = fake_ax.conv_status
        fake_ax.conv_status = lambda *a, **kw: (  # type: ignore[method-assign]
            0,
            {"ok": True, "code": 0, "conv_found": True, "badge": "none", "in_progress": False},
        )
        try:
            s_leg = await sched.submit_task(
                project_dir=str(wt_repo),
                brief_text="legacy conv_status must not release",
                caller_id="c1",
                isolation=IsolationMode.WORKTREE,
                auto_cleanup_worktree=True,
                timeout_sec=10.0,
            )
            self.assertTrue(s_leg["ok"])
            r_leg = await sched.wait_task(s_leg["task_id"], caller_id="c1")
            assert r_leg is not None
            self.assertEqual(r_leg.state, TaskState.PARTIAL)
            self.assertTrue(r_leg.worktree_preserved)
            self.assertTrue(Path(r_leg.worktree_path).exists())
            sl_leg = sched.store.get_slot("user1", s_leg["conv_id"])
            assert sl_leg is not None
            self.assertEqual(sl_leg.state, SlotState.QUARANTINED)
        finally:
            fake_ax.conv_status = orig_cs  # type: ignore[method-assign]

        # 2. Med #1(R4): 取消提交后 create_worktree 线程延迟 1.3s（跨过首个 1.0s wait_for 切片），必须完整等待结算并清理 worktree！
        cid_slow = "sidebar.conversation.c_r4_slow111111"
        sched.store.register_slot(account_alias="user1", conv_id=cid_slow, canonical_mount=str(self.mount), canonical_project=str(wt_repo))
        before_wt_count = len([ln for ln in _git(wt_repo, "worktree", "list", "--porcelain").stdout.splitlines() if ln.startswith("worktree ")])
        entered_wt = threading.Event()
        orig_create_wt = create_worktree

        def _slow_create_wt(**kw: Any) -> Any:
            entered_wt.set()
            time.sleep(1.3)
            return orig_create_wt(**kw)

        with mock.patch("gemini_agent.scheduler.create_worktree", side_effect=_slow_create_wt):
            sub_task = asyncio.create_task(
                sched.submit_task(
                    project_dir=str(wt_repo),
                    brief_text="slow wt cancel",
                    caller_id="c1",
                    isolation=IsolationMode.WORKTREE,
                    timeout_sec=10.0,
                )
            )
            dl = time.monotonic() + 3.0
            while not entered_wt.is_set() and time.monotonic() < dl:
                await asyncio.sleep(0.02)
            self.assertTrue(entered_wt.is_set())
            sub_task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await sub_task

        sl_slow = sched.store.get_slot("user1", cid_slow)
        assert sl_slow is not None
        self.assertEqual(sl_slow.state, SlotState.AVAILABLE)
        after_wt_count = len([ln for ln in _git(wt_repo, "worktree", "list", "--porcelain").stdout.splitlines() if ln.startswith("worktree ")])
        self.assertEqual(after_wt_count, before_wt_count)

        # 3. Med #3(R4): conv_found=False -> AX 超时(124) -> conv_found=False 不得跨超时累计触发 CONVERSATION_LOST！
        fake_ax.send_behavior = "hang_for_cancel"
        seq_responses = [
            (0, {"ok": True, "code": 0, "conv_found": False, "badge": "unknown"}),
            (int(ExitCode.TIMEOUT), {"ok": False, "code": int(ExitCode.TIMEOUT), "error": "ax timeout"}),
            (0, {"ok": True, "code": 0, "conv_found": False, "badge": "unknown"}),
            (0, {"ok": True, "code": 0, "conv_found": True, "conv_selected": True, "badge": "inProgress", "in_progress": True, "has_stop_button": True, "stop_button_state": "present", "account_verified": True}),
        ]
        seq_idx = [0]
        seq_done_ev = asyncio.Event()
        loop_cur = asyncio.get_running_loop()

        def _seq_cs(*a: Any, **kw: Any) -> tuple[int, dict[str, Any]]:
            i = seq_idx[0]
            seq_idx[0] += 1
            if i >= len(seq_responses) - 1:
                loop_cur.call_soon_threadsafe(seq_done_ev.set)
                return seq_responses[-1]
            return seq_responses[i]

        fake_ax.conv_status = _seq_cs  # type: ignore[method-assign]
        try:
            s_seq = await sched.submit_task(
                project_dir=str(wt_repo),
                brief_text="conv missing across timeout",
                caller_id="c1",
                timeout_sec=10.0,
            )
            self.assertTrue(s_seq["ok"])
            await asyncio.wait_for(seq_done_ev.wait(), timeout=5.0)
            mid_rec = sched.store.get_task(s_seq["task_id"], allow_all_callers=True)
            assert mid_rec is not None
            self.assertEqual(mid_rec.state, TaskState.RUNNING)
            await sched.cancel_task(s_seq["task_id"], caller_id="c1")
        finally:
            fake_ax.send_behavior = "confirm_and_write"
            fake_ax.conv_status = orig_cs  # type: ignore[method-assign]

        # 4. Med #5(R4): 已通过 git worktree lock 锁定的工作树必须被拒绝删除，目录与登记均保全！
        sess_lock = create_worktree(canonical_mount=str(self.mount), canonical_project=str(wt_repo), task_id="task_r4_locked")
        assert sess_lock.worktree_dev_ino is not None
        _git(wt_repo, "worktree", "lock", sess_lock.worktree_path)
        exp_lock = export_worktree_patch(sess_lock, auto_cleanup=False)
        ok_lk, err_lk = cleanup_worktree_verified(sess_lock, expected_snapshot_tree=exp_lock.snapshot_tree)
        self.assertFalse(ok_lk)
        self.assertIn("locked", err_lk)
        self.assertTrue(Path(sess_lock.worktree_path).is_dir())
        _git(wt_repo, "worktree", "unlock", sess_lock.worktree_path)
        ok_unlk, err_unlk = cleanup_worktree_verified(sess_lock, expected_snapshot_tree=exp_lock.snapshot_tree)
        self.assertTrue(ok_unlk, err_unlk)
        self.assertFalse(Path(sess_lock.worktree_path).exists())

        # 5. Low #1(R4): startup 对账遇 Git 查询失败绝不可回写 False；且分页扫描覆盖超过 200 条记录！
        snap_dummy = cfg.snapshots_dir / "dummy_res.md"
        snap_dummy.parent.mkdir(parents=True, exist_ok=True)
        snap_dummy.write_text("ok\n", encoding="utf-8")
        # 写入 205 条终态 worktree_preserved=True 记录，前 204 条目录仍在磁盘，第 205 条目录已消失
        base_ts = time.time() - 500.0
        for idx in range(205):
            tid_p = f"task_r4_page_{idx:03d}"
            wt_fake = str(wt_repo if idx < 204 else (self.mount / ".gemini-agent-worktrees" / "gone_205"))
            sched.store.create_task(
                TaskRecord(
                    task_id=tid_p,
                    attempt_id="att_1",
                    caller_id="c1",
                    account_alias="user1",
                    canonical_mount=str(self.mount),
                    canonical_project=str(wt_repo),
                    conv_id=cid_slow,
                    state=TaskState.COMPLETED,
                    isolation_mode=IsolationMode.WORKTREE,
                    worktree_path=wt_fake,
                    worktree_preserved=True,
                    result_snapshot_path=str(snap_dummy),
                    created_at=base_ts + idx * 0.01,
                )
            )
        # 5a: Git 查询失败时，第 205 条绝不可被误改 False！
        with mock.patch("gemini_agent.scheduler.query_worktree_registration", return_value=("query_failed", "simulated git error")):
            st_fail = await sched.startup()
        self.assertNotIn("task_r4_page_204", st_fail["reconciled_worktree_cleanups"])
        rec_204_a = sched.store.get_task("task_r4_page_204", allow_all_callers=True)
        assert rec_204_a is not None
        self.assertTrue(rec_204_a.worktree_preserved)

        # 5b: Git 正常确认 not_registered 时，分页扫描必须覆盖超过 200 条并修正第 205 条！
        st_ok = await sched.startup()
        self.assertIn("task_r4_page_204", st_ok["reconciled_worktree_cleanups"])
        rec_204_b = sched.store.get_task("task_r4_page_204", allow_all_callers=True)
        assert rec_204_b is not None
        self.assertFalse(rec_204_b.worktree_preserved)
        await sched.shutdown()

    async def test_22_round5_converged_newline_lock_late_db_fail_and_empty_snap_reconcile(self) -> None:
        wt_repo = self.mount / "proj_r5_conv"
        wt_repo.mkdir()
        _git(wt_repo, "init")
        _git(wt_repo, "config", "user.email", "t@example.com")
        _git(wt_repo, "config", "user.name", "T")
        (wt_repo / "a.txt").write_text("base\n", encoding="utf-8")
        _git(wt_repo, "add", "a.txt")
        _git(wt_repo, "commit", "-m", "init")

        # 1. H1(R5): 恶意兄弟工作树路径含 "\nworktree <locked_target>" 注入绝不可绕过锁检查删除已锁定工作树！
        sess_target = create_worktree(canonical_mount=str(self.mount), canonical_project=str(wt_repo), task_id="task_r5_z_locked")
        assert sess_target.worktree_dev_ino is not None
        precious = Path(sess_target.worktree_path) / "precious.txt"
        precious.write_text("KEEP_ME", encoding="utf-8")
        _git(wt_repo, "worktree", "lock", sess_target.worktree_path)

        evil_parent = self.mount / ".gemini-agent-worktrees" / f"00_evil\nworktree {sess_target.worktree_path}"
        evil_parent.parent.mkdir(parents=True, exist_ok=True)
        _git(wt_repo, "worktree", "add", "--detach", str(evil_parent), sess_target.base_commit)

        st_q, detail_q = query_worktree_registration(sess_target.repo_root, sess_target.worktree_path)
        self.assertEqual(st_q, "registered_locked", detail_q)
        ok_rm, err_rm = remove_worktree(
            sess_target.repo_root,
            sess_target.worktree_path,
            canonical_mount=sess_target.canonical_mount,
            expected_dev_ino=sess_target.worktree_dev_ino,
        )
        self.assertFalse(ok_rm)
        self.assertIn("locked", err_rm)
        self.assertTrue(precious.is_file())

        # 2. H2(R5): DB 回滚与路径落库全部失败时，超期迟到的 worktree 必须严格保留在磁盘，绝不进入自动删除！
        cfg = self._make_cfg()
        fake_ax = FakeAXClient(str(self.mount))
        sched = TaskScheduler(cfg, ax_client=fake_ax)  # type: ignore[arg-type]
        cid_late = "sidebar.conversation.c_r5_late111111"
        sched.store.register_slot(account_alias="user1", conv_id=cid_late, canonical_mount=str(self.mount), canonical_project=str(wt_repo))

        orig_create = create_worktree
        orig_fin = sched.store.finalize_task_and_slot
        orig_upd = sched.store.update_task
        late_wt_holder: list[str] = []
        entered_late = threading.Event()
        release_late = threading.Event()

        def _very_late_wt(**kw: Any) -> Any:
            entered_late.set()
            release_late.wait(timeout=3.0)
            s = orig_create(**kw)
            late_wt_holder.append(s.worktree_path)
            return s

        # 将 _settle_bg_future 超时通过快速让取消发生后 DB 回滚持续 EIO 来复现 H2
        def _fail_all_rollback(**kw: Any) -> bool:
            raise OSError("persistent rollback DB EIO")

        def _fail_all_update(*a: Any, **kw: Any) -> Any:
            raise OSError("persistent update_task DB EIO")

        sched.store.finalize_task_and_slot = _fail_all_rollback  # type: ignore[method-assign]
        sched.store.update_task = _fail_all_update  # type: ignore[method-assign]
        try:
            with mock.patch("gemini_agent.scheduler.create_worktree", side_effect=_very_late_wt):
                t_sub = asyncio.create_task(
                    sched.submit_task(
                        project_dir=str(wt_repo),
                        brief_text="late db fail",
                        caller_id="c1",
                        isolation=IsolationMode.WORKTREE,
                        timeout_sec=10.0,
                    )
                )
                dl = time.monotonic() + 2.0
                while not entered_late.is_set() and time.monotonic() < dl:
                    await asyncio.sleep(0.02)
                t_sub.cancel()
                release_late.set()
                with self.assertRaises(asyncio.CancelledError):
                    await t_sub
            self.assertEqual(len(late_wt_holder), 1)
            # 因为 db_rolled_back 为 False，迟到创建的 worktree 绝不能被自动删除！
            self.assertTrue(Path(late_wt_holder[0]).is_dir())
        finally:
            sched.store.finalize_task_and_slot = orig_fin  # type: ignore[method-assign]
            sched.store.update_task = orig_upd  # type: ignore[method-assign]

        # 3. Med-2(R5): 取消路径产生的空快照(result_snapshot_path="")记录，在目录已消失且 Git 明确 not_registered 时可被 startup() 对账清零
        sched.store.create_task(
            TaskRecord(
                task_id="task_r5_empty_snap_cancel",
                attempt_id="att_1",
                caller_id="c1",
                account_alias="user1",
                canonical_mount=str(self.mount),
                canonical_project=str(wt_repo),
                conv_id=cid_late,
                state=TaskState.CANCELLED,
                isolation_mode=IsolationMode.WORKTREE,
                worktree_path=str(self.mount / ".gemini-agent-worktrees" / "gone_cancel_wt"),
                worktree_preserved=True,
                result_snapshot_path="",
            )
        )
        st_rec = await sched.startup()
        self.assertIn("task_r5_empty_snap_cancel", st_rec["reconciled_worktree_cleanups"])
        rec_c = sched.store.get_task("task_r5_empty_snap_cancel", allow_all_callers=True)
        assert rec_c is not None
        self.assertFalse(rec_c.worktree_preserved)

        # 4. Med-3(R5): shutdown() 必须排空在途 submit_task 后再关闭线程池，不抛 RuntimeError
        cid_shut = "sidebar.conversation.c_r5_shut111111"
        sched.store.register_slot(account_alias="user1", conv_id=cid_shut, canonical_mount=str(self.mount), canonical_project=str(wt_repo))
        in_wt_ev = threading.Event()

        def _brief_wt(**kw: Any) -> Any:
            in_wt_ev.set()
            time.sleep(0.25)
            return orig_create(**kw)

        with mock.patch("gemini_agent.scheduler.create_worktree", side_effect=_brief_wt):
            inflight_sub = asyncio.create_task(
                sched.submit_task(
                    project_dir=str(wt_repo),
                    brief_text="shutdown drain",
                    caller_id="c1",
                    isolation=IsolationMode.WORKTREE,
                    timeout_sec=10.0,
                )
            )
            dl2 = time.monotonic() + 2.0
            while not in_wt_ev.is_set() and time.monotonic() < dl2:
                await asyncio.sleep(0.02)
            await sched.shutdown()
            sub_res = await inflight_sub
            self.assertIn("ok", sub_res)

    async def test_23_post_delivery_idle_grace_window_allows_natural_completion(self) -> None:
        # 实机适配回归：Gemini.app 写完 DONE 后常需数秒输出收尾气泡，宽限期内自然转空闲必须正常 COMPLETED 并释放槽位
        cfg = self._make_cfg()
        cfg.post_delivery_idle_wait_sec = 2.0
        fake_ax = FakeAXClient(str(self.mount))
        sched = TaskScheduler(cfg, ax_client=fake_ax)  # type: ignore[arg-type]
        await sched.startup()
        try:
            cid = "sidebar.conversation.c_grace_1111111"
            sched.store.register_slot(
                account_alias="user1",
                conv_id=cid,
                canonical_mount=str(self.mount),
                canonical_project=str(self.proj),
            )
            probes = [0]

            def _grace_cs(*a: Any, **kw: Any) -> tuple[int, dict[str, Any]]:
                probes[0] += 1
                if probes[0] <= 2:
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
                return 0, {
                    "ok": True,
                    "code": 0,
                    "conv_found": True,
                    "conv_selected": True,
                    "badge": "none",
                    "in_progress": False,
                    "has_stop_button": False,
                    "stop_button_state": "absent",
                    "account_verified": True,
                }

            fake_ax.conv_status = _grace_cs  # type: ignore[method-assign]
            sub = await sched.submit_task(
                project_dir=str(self.proj),
                brief_text="grace window natural idle",
                caller_id="c1",
                timeout_sec=10.0,
            )
            self.assertTrue(sub["ok"])
            rec = await sched.wait_task(sub["task_id"], caller_id="c1")
            assert rec is not None
            self.assertEqual(rec.state, TaskState.COMPLETED)
            self.assertTrue(rec.protocol_delivered)
            self.assertGreaterEqual(probes[0], 3)
            self.assertFalse(any(name == "stop" for name, _ in fake_ax.calls))
            sl = sched.store.get_slot("user1", cid)
            assert sl is not None
            self.assertEqual(sl.state, SlotState.AVAILABLE)
            self.assertEqual(sl.turns, 1)
            # 确认默认配置已放宽宽限期与停止超时，且派发短指针明确抑制聊天框复述全文
            from gemini_agent.protocol import build_dispatch_prompt

            default_cfg = AgentConfig.load(self.tmp / "default_cfg_check")
            self.assertEqual(default_cfg.post_delivery_idle_wait_sec, 60.0)
            self.assertEqual(default_cfg.stop_timeout_sec, 18.0)
            sample_bundle = prepare_ipc_bundle(
                canonical_mount=str(self.mount),
                canonical_project=str(self.proj),
                work_dir=str(self.proj),
                task_id="task_prompt_chk",
                attempt_id="att_prompt_chk",
                brief_text="check prompt",
                caller_id="c1",
                isolation_mode="none",
            )
            prompt_str = build_dispatch_prompt(
                bundle=sample_bundle,
                work_dir=str(self.proj),
                task_id="task_prompt_chk",
                attempt_id="att_prompt_chk",
            )
            self.assertIn("勿在聊天框复述报告全文", prompt_str)

            # 确认触发 stop 失败时会落盘 stop_attempt 诊断事件（保留 message/badge/stop_button_state 等上下文）
            cfg.post_delivery_idle_wait_sec = 0.0
            fake_ax.conv_status = lambda *a, **kw: (  # type: ignore[method-assign]
                0,
                {
                    "ok": True,
                    "code": 0,
                    "conv_found": True,
                    "conv_selected": True,
                    "badge": "inProgress",
                    "in_progress": True,
                    "has_stop_button": True,
                    "stop_button_state": "present",
                    "account_verified": True,
                },
            )
            fake_ax.stop = lambda *a, **kw: (  # type: ignore[method-assign]
                int(ExitCode.SUBMISSION_UNKNOWN),
                {
                    "ok": False,
                    "code": int(ExitCode.SUBMISSION_UNKNOWN),
                    "stopped": False,
                    "message": "stop_timeout",
                    "badge": "inProgress",
                    "has_stop_button": False,
                    "stop_button_state": "absent",
                    "error": "等待停止确认失败",
                },
            )
            sub_fail = await sched.submit_task(
                project_dir=str(self.proj),
                brief_text="stop detail audit event",
                caller_id="c1",
                timeout_sec=10.0,
            )
            self.assertTrue(sub_fail["ok"])
            rec_fail = await sched.wait_task(sub_fail["task_id"], caller_id="c1")
            assert rec_fail is not None
            self.assertEqual(rec_fail.state, TaskState.PARTIAL)
            evs = sched.store.list_events(sub_fail["task_id"], limit=50)
            stop_evs = [e for e in evs if e.get("event_type") == "stop_attempt"]
            self.assertEqual(len(stop_evs), 1)
            self.assertEqual(stop_evs[0]["detail"]["message"], "stop_timeout")
            self.assertEqual(stop_evs[0]["detail"]["badge"], "inProgress")
            self.assertEqual(stop_evs[0]["detail"]["stop_button_state"], "absent")
        finally:
            await sched.shutdown()


if __name__ == "__main__":
    unittest.main()
