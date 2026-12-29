"""Windows 跨平台扩展专项回归测试（不依赖 live Gemini.exe 窗口）。"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from gemini_agent.ax_client import AXClient, resolve_working_csc
from gemini_agent.config import AgentConfig, PolicyStore
from gemini_agent.daemon import DaemonClient, SupervisorDaemon
from gemini_agent.models import ExitCode, ToolApprovalMode
from gemini_agent.observers.diagnostic_log import DiagnosticLogObserver
from gemini_agent.protocol import (
    UnsafePathError,
    check_result_delivered,
    ensure_no_symlink_components,
    expected_done_marker,
    prepare_ipc_bundle,
    safe_read_regular_file,
)
from gemini_agent.store import StateStore
from gemini_agent.win_compat import (
    IS_WINDOWS,
    exclusive_file_lock,
    is_pid_alive,
    is_reparse_point_path,
    win_get_path_dev_ino,
)
from gemini_agent.worktree import create_worktree, export_worktree_patch


@unittest.skipUnless(IS_WINDOWS, "Windows-specific tests")
class TestWindowsCompat(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="ga-win-test-"))
        self.state_dir = self.tmp / "state"
        self.mount_dir = self.tmp / "mount"
        self.proj_dir = self.mount_dir / "proj"
        self.proj_dir.mkdir(parents=True)
        self.cfg = AgentConfig.load(self.state_dir)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_csc_and_native_uia_selftest_and_resolve_mount(self) -> None:
        csc = resolve_working_csc()
        self.assertIsNotNone(csc, "Expected .NET Framework 4.8 csc.exe on Windows")
        ax = AXClient(self.cfg)
        rc, res = ax.self_test()
        self.assertEqual(rc, 0, msg=str(res))
        self.assertTrue(res.get("ok"))
        self.assertEqual(res.get("message"), "all native self-tests passed")

        # Create synthetic account_config (field 4 = "user1") & connected_folders.json v2
        acct_cfg = self.tmp / "account_config"
        acct_cfg.write_bytes(bytes([0x22, 0x05]) + b"user1")
        cf_json = self.tmp / "connected_folders.json"
        cf_json.write_text(
            json.dumps(
                {
                    "version": 2,
                    "accounts": {
                        "acct_hash_1": {
                            "userAlias": "user1",
                            "mounted": [str(self.mount_dir)],
                            "byChat": {"c_1111222233334444": [str(self.mount_dir)]},
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        env_extra = {
            "GEMINI_AGENT_ACCOUNT_CONFIG": str(acct_cfg),
            "GEMINI_AGENT_CONNECTED_FOLDERS_JSON": str(cf_json),
        }
        rc_m, data_m = ax.invoke(["resolve-mount", "--dir", str(self.proj_dir)], env_extra=env_extra)
        self.assertEqual(rc_m, 0, msg=str(data_m))
        self.assertTrue(data_m.get("ok"))
        self.assertEqual(data_m.get("account_state"), "resolved")
        self.assertEqual(data_m.get("active_user_alias"), "user1")
        self.assertEqual(data_m.get("folder_mode"), "parent")

        # Multi-account without active account_config must fail closed (code=20)
        cf_multi = self.tmp / "connected_folders_multi.json"
        cf_multi.write_text(
            json.dumps(
                {
                    "version": 2,
                    "accounts": {
                        "h1": {"userAlias": "user1", "mounted": [str(self.mount_dir)]},
                        "h2": {"userAlias": "user2", "mounted": [str(self.proj_dir)]},
                    },
                }
            ),
            encoding="utf-8",
        )
        rc_amb, data_amb = ax.invoke(
            ["resolve-mount", "--dir", str(self.proj_dir)],
            env_extra={
                "GEMINI_AGENT_ACCOUNT_CONFIG": str(self.tmp / "nonexistent_acct"),
                "GEMINI_AGENT_CONNECTED_FOLDERS_JSON": str(cf_multi),
            },
        )
        self.assertEqual(rc_amb, int(ExitCode.ACCOUNT_AMBIGUOUS), msg=str(data_amb))
        self.assertEqual(data_amb.get("account_state"), "ambiguous_or_missing")

    def test_windows_gemini_log_turn_lifecycle_observer(self) -> None:
        log_dir = self.tmp / "logs"
        log_dir.mkdir()
        log_file = log_dir / "gemini.log"
        log_file.write_text(
            "[2026-12-28T10:00:00.000Z] [INFO] [app] started\n",
            encoding="utf-8",
        )
        obs = DiagnosticLogObserver(log_dir)
        prime = obs.prime_to_tail()
        self.assertTrue(prime["available"])
        self.assertEqual(prime["file"], "gemini.log")

        # Append start + client-tool + complete events
        with log_file.open("a", encoding="utf-8") as f:
            f.write("[2026-12-28T10:01:00.000Z] [INFO] [turn_lifecycle] Received a web turn-lifecycle emit; phase and clientTools: start true\n")
            f.write("[2026-12-28T10:01:00.001Z] [INFO] [turn_lifecycle] Updated active client-tool session set; conversations: 1\n")
        sig_start = obs.poll()
        self.assertFalse(sig_start.wake_recheck)
        self.assertEqual(sig_start.metrics["stream_active_frames"], 1)
        self.assertEqual(sig_start.metrics["client_tool_hits"], 1)

        with log_file.open("a", encoding="utf-8") as f:
            f.write("[2026-12-28T10:01:15.000Z] [INFO] [turn_lifecycle] Received a web turn-lifecycle emit; phase and clientTools: complete true\n")
        sig_done = obs.poll()
        self.assertTrue(sig_done.wake_recheck)
        self.assertIn("stream_tree_completed_hint", sig_done.hints)
        self.assertEqual(sig_done.metrics["tree_completed_hits"], 1)

    def test_ntfs_junction_rejected_by_protocol(self) -> None:
        outside = self.tmp / "outside"
        outside.mkdir()
        secret = outside / "secret.txt"
        secret.write_text("top-secret", encoding="utf-8")

        bundle = prepare_ipc_bundle(
            canonical_mount=str(self.mount_dir),
            canonical_project=str(self.proj_dir),
            work_dir=str(self.proj_dir),
            task_id="task_j1",
            attempt_id="att_1",
            brief_text="hello windows",
            caller_id="test",
            isolation_mode="none",
        )
        # Normal write & read passes
        marker = expected_done_marker("task_j1", "att_1")
        bundle.result_path.write_text(f"OK body\n{marker}\n", encoding="utf-8")
        delivered, reason, _ = check_result_delivered(
            bundle.result_path,
            ipc_root=bundle.ipc_root,
            task_id="task_j1",
            attempt_id="att_1",
        )
        self.assertTrue(delivered, msg=reason)

        # Create an NTFS Directory Junction inside mount_dir pointing to outside
        junc = self.mount_dir / "evil_junction"
        mk = subprocess.run(
            ["cmd.exe", "/c", "mklink", "/J", str(junc), str(outside)],
            capture_output=True,
            text=True,
        )
        if mk.returncode == 0:
            try:
                self.assertTrue(is_reparse_point_path(junc))
                self.assertEqual(win_get_path_dev_ino(junc), "reparse")
                with self.assertRaises(UnsafePathError):
                    ensure_no_symlink_components(junc / "secret.txt", stop_at=self.mount_dir)
                with self.assertRaises(UnsafePathError):
                    safe_read_regular_file(junc / "secret.txt", root_dir=self.mount_dir)
            finally:
                subprocess.run(["cmd.exe", "/c", "rmdir", str(junc)], capture_output=True)

    def test_private_acl_store_policy_and_file_lock(self) -> None:
        self.cfg.ensure_dirs()
        store = StateStore(self.cfg.db_path)
        self.assertTrue(self.cfg.db_path.is_file())
        ps = PolicyStore(self.cfg.policy_file)
        pol = ps.set_policy(str(self.proj_dir), ToolApprovalMode.ALLOWLIST, ["read_file"])
        self.assertEqual(pol.allowed_tools, ["read_file"])
        self.assertEqual(ps.get_policy(str(self.proj_dir)).mode, ToolApprovalMode.ALLOWLIST)
        self.assertTrue(is_pid_alive(os.getpid()))

        lock_path = self.state_dir / "test.lock"
        with exclusive_file_lock(lock_path, non_blocking=True):
            with self.assertRaises(BlockingIOError):
                with exclusive_file_lock(lock_path, non_blocking=True):
                    pass

    def test_worktree_roundtrip_on_windows(self) -> None:
        subprocess.run(["git", "-C", str(self.proj_dir), "init"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.proj_dir), "config", "user.email", "t@example.com"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.proj_dir), "config", "user.name", "Tester"], check=True, capture_output=True)
        readme = self.proj_dir / "README.md"
        readme.write_text("base\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.proj_dir), "add", "README.md"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.proj_dir), "commit", "-m", "init"], check=True, capture_output=True)

        sess = create_worktree(
            canonical_mount=str(self.mount_dir),
            canonical_project=str(self.proj_dir),
            task_id="wt_win_1",
        )
        wt_path = Path(sess.worktree_path)
        (wt_path / "README.md").write_text("base\nmodified\n", encoding="utf-8")
        (wt_path / "new_file.txt").write_text("hello\n", encoding="utf-8")
        res = export_worktree_patch(sess, auto_cleanup=True)
        self.assertTrue(res.ok, msg=str(res.warnings))
        self.assertTrue(res.apply_verified)
        self.assertTrue(res.has_changes)
        self.assertFalse(res.preserved)
        self.assertFalse(wt_path.exists())
        self.assertIn(b"new_file.txt", res.patch_bytes)

    def test_daemon_loopback_token_auth(self) -> None:
        async def _run() -> None:
            daemon = SupervisorDaemon(self.cfg)
            await daemon.start()
            try:
                client = DaemonClient(self.cfg)
                pong = await client.ping()
                self.assertIsNotNone(pong)
                self.assertTrue(pong.get("ok"))

                # Direct connection with missing/bad token must be rejected with CALLER_FORBIDDEN
                ep = json.loads(self.cfg.daemon_endpoint_path.read_text(encoding="utf-8"))
                reader, writer = await asyncio.open_connection(ep["host"], ep["port"])
                try:
                    writer.write((json.dumps({"method": "ping", "params": {}, "auth_token": "wrong"}) + "\n").encode("utf-8"))
                    await writer.drain()
                    raw = await reader.readline()
                    resp = json.loads(raw.decode("utf-8"))
                    self.assertFalse(resp["ok"])
                    self.assertEqual(resp["code"], int(ExitCode.CALLER_FORBIDDEN))
                finally:
                    writer.close()
                    await writer.wait_closed()
            finally:
                await daemon.stop()

        asyncio.run(_run())

    def test_windows_mcp_stdio_subprocess_handshake(self) -> None:
        env = os.environ.copy()
        pkg_root = str(Path(__file__).resolve().parent.parent)
        env["PYTHONPATH"] = pkg_root
        env["GEMINI_AGENT_STATE_DIR"] = str(self.state_dir)
        env["GEMINI_AGENT_CALLER_ID"] = "mcp_antigravity"
        payload = (
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {},
                        "clientInfo": {"name": "smoke", "version": "1.0"},
                    },
                }
            )
            + "\n"
            + json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"})
            + "\n"
            + json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
            + "\n"
        ).encode("utf-8")

        proc = subprocess.Popen(
            [sys.executable, "-m", "gemini_agent.mcp_server"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )
        out, err = proc.communicate(input=payload, timeout=15)
        self.assertEqual(proc.returncode, 0, msg=f"stderr={err.decode('utf-8', 'replace')}")
        self.assertEqual(err.strip(), b"", msg=f"unexpected stderr: {err.decode('utf-8', 'replace')}")

        lines = [ln for ln in out.decode("utf-8").splitlines() if ln.strip()]
        self.assertEqual(len(lines), 2, msg=f"raw stdout={out.decode('utf-8', 'replace')}")
        resp1 = json.loads(lines[0])
        resp2 = json.loads(lines[1])
        self.assertEqual(resp1["id"], 1)
        self.assertEqual(resp1["result"]["serverInfo"]["name"], "gemini-agent")
        self.assertEqual(resp2["id"], 2)
        self.assertEqual(len(resp2["result"]["tools"]), 9)


if __name__ == "__main__":
    unittest.main()
