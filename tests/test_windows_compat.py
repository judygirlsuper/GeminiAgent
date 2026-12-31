"""Windows 跨平台扩展专项回归测试（覆盖 NTFS DACL、句柄共享钉住、Junction 防逃逸、硬链接锁、双向身份证明、流控与协作取消，不依赖真实 Gemini.exe 窗口）。"""
from __future__ import annotations

import asyncio
import ctypes
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

try:
    import tomllib  # Python 3.11+
except ModuleNotFoundError:  # pragma: no cover - Python 3.9/3.10 discovery compatibility
    tomllib = None  # type: ignore[assignment]

from gemini_agent.ax_client import AXClient, compute_native_source_digest, resolve_working_csc
from gemini_agent.config import (
    AgentConfig,
    GuardrailConfig,
    PolicyStore,
    atomic_write_bytes,
    ensure_private_dir,
    format_cli_command,
    quote_powershell_literal,
)
from gemini_agent.daemon import DaemonClient, SupervisorDaemon
from gemini_agent.mcp_server import AsyncMcpServer, _WinStdinFlowGate
from gemini_agent.models import ExitCode, IsolationMode, SlotState, TaskState, ToolApprovalMode
from gemini_agent.observers.diagnostic_log import DiagnosticLogObserver
from gemini_agent.protocol import (
    UnsafePathError,
    check_result_delivered,
    ensure_no_symlink_components,
    expected_done_marker,
    prepare_ipc_bundle,
    safe_read_regular_file,
)
from gemini_agent.scheduler import TaskScheduler
from gemini_agent.store import StateStore
from gemini_agent.win_compat import (
    IS_WINDOWS,
    exclusive_file_lock,
    is_pid_alive,
    is_reparse_point_path,
    win_get_path_dev_ino,
)
from gemini_agent.worktree import (
    WorktreeExportResult,
    cleanup_worktree_verified,
    create_worktree,
    export_worktree_patch,
)
from tests.test_scheduler_daemon_mcp import FakeAXClient

if IS_WINDOWS:
    from ctypes import wintypes
    from gemini_agent.win_compat import (
        CREATE_NEW,
        FILE_ATTRIBUTE_NORMAL,
        FILE_ATTRIBUTE_READONLY,
        FILE_SHARE_DELETE,
        FILE_SHARE_READ,
        FILE_SHARE_WRITE,
        GENERIC_READ,
        GENERIC_WRITE,
        INVALID_HANDLE_VALUE,
        OPEN_EXISTING,
        SDDL_REVISION_1,
        SECURITY_ATTRIBUTES,
        advapi32,
        ensure_win_private_dir,
        get_current_user_sid,
        kernel32,
        verify_win_private_path,
        win_inspect_handle,
        win_open_pinned_dir_chain,
        win_read_private_file_bytes,
    )

REPO_ROOT = Path(__file__).resolve().parent.parent


def _find_git_bash() -> str | None:
    candidates = [
        shutil.which("bash"),
        r"C:\Program Files\Git\bin\bash.exe",
        r"D:\Program Files\Git\bin\bash.exe",
    ]
    for cand in candidates:
        if not cand or not os.path.isfile(cand):
            continue
        # Avoid WSL System32\bash.exe stub when testing MSYS/Git Bash entry script
        if "system32" in cand.lower():
            continue
        return cand
    return None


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

    def _create_junction_or_skip(self, link_path: Path, target_path: Path) -> None:
        mk = subprocess.run(
            ["cmd.exe", "/c", "mklink", "/J", str(link_path), str(target_path)],
            capture_output=True,
            text=True,
        )
        if mk.returncode != 0:
            self.skipTest(f"mklink /J unavailable in current sandbox/environment: {(mk.stderr or mk.stdout).strip()}")

    def _write_permissive_file(self, target: Path, data: bytes, *, is_dir: bool = False) -> None:
        """Create a file or directory born with an explicit Builtin\\Users (BU) read ACE via SECURITY_ATTRIBUTES."""
        sid = get_current_user_sid()
        if is_dir:
            sddl = f"D:P(A;OICI;FA;;;{sid})(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICI;FR;;;BU)"
        else:
            sddl = f"D:P(A;;FA;;;{sid})(A;;FA;;;SY)(A;;FA;;;BA)(A;;FR;;;BU)"
        sd_ptr = wintypes.LPVOID()
        if not advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            sddl, SDDL_REVISION_1, ctypes.byref(sd_ptr), None
        ):
            raise OSError("ConvertStringSecurityDescriptorToSecurityDescriptorW failed")
        try:
            sa = SECURITY_ATTRIBUTES()
            sa.nLength = ctypes.sizeof(SECURITY_ATTRIBUTES)
            sa.lpSecurityDescriptor = sd_ptr
            sa.bInheritHandle = False
            if is_dir:
                if target.exists():
                    shutil.rmtree(target)
                ok = kernel32.CreateDirectoryW(str(target), ctypes.byref(sa))
                self.assertTrue(bool(ok))
            else:
                if target.exists():
                    target.unlink()
                h = kernel32.CreateFileW(
                    str(target),
                    GENERIC_WRITE,
                    0,
                    ctypes.byref(sa),
                    CREATE_NEW,
                    FILE_ATTRIBUTE_NORMAL,
                    None,
                )
                self.assertNotEqual(h, INVALID_HANDLE_VALUE)
                try:
                    written = wintypes.DWORD(0)
                    ok = kernel32.WriteFile(h, data, len(data), ctypes.byref(written), None)
                    self.assertTrue(bool(ok))
                finally:
                    kernel32.CloseHandle(h)
        finally:
            kernel32.LocalFree(sd_ptr)

    def test_csc_native_selftest_binary_integrity_and_policy_guards(self) -> None:
        csc = resolve_working_csc()
        self.assertIsNotNone(csc, "Expected .NET Framework 4.8 csc.exe on Windows")
        ax = AXClient(self.cfg)
        rc, res = ax.self_test()
        self.assertEqual(rc, 0, msg=str(res))
        self.assertTrue(res.get("ok"))
        self.assertEqual(res.get("message"), "all native self-tests passed")

        # Verify compiled helper binary and .sha256 live in private state_dir with Protected DACL, immutable digest-keyed path, and 2-line hash binding (H4, M12 / #16)
        built_bin = self.state_dir / "bin" / "gemini-agent-uia.exe"
        digest_file = built_bin.with_suffix(".sha256")
        self.assertTrue(ax.is_binary_ready())
        ver_bin = ax._versioned_binary_path(compute_native_source_digest())
        self.assertTrue(ver_bin.is_file())
        self.assertRegex(ver_bin.name, r"^gemini-agent-uia-[0-9a-f]{16}\.exe$")
        verify_win_private_path(ver_bin, is_dir=False, require_protected=True)
        verify_win_private_path(built_bin, is_dir=False)
        verify_win_private_path(digest_file, is_dir=False)
        digest_lines = [ln.strip() for ln in digest_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertEqual(len(digest_lines), 2)

        # Replacing cached binary with a permissive Builtin\Users-readable binary must cause is_binary_ready() to reject it (H4)
        orig_bin_bytes = built_bin.read_bytes()
        self._write_permissive_file(built_bin, orig_bin_bytes)
        self.assertFalse(ax.is_binary_ready(), "Permissive ACL on cached helper binary must be rejected")
        # ensure_binary() must rebuild/re-secure cleanly with SE_DACL_PROTECTED
        ax.ensure_binary()
        self.assertTrue(ax.is_binary_ready())
        verify_win_private_path(built_bin, is_dir=False, require_protected=True)
        verify_win_private_path(digest_file, is_dir=False, require_protected=True)

        # Corrupting binary SHA-256 line in .sha256 must force cache miss (M12)
        atomic_write_bytes(digest_file, f"{digest_lines[0]}\n{'0' * 64}\n".encode("utf-8"), mode=0o600, private_parent=True)
        self.assertFalse(ax.is_binary_ready(), "Mismatched binary SHA-256 must invalidate cache")
        ax.ensure_binary()
        self.assertTrue(ax.is_binary_ready())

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

        # rename-slot must enforce --expected-account before touching UI (H17)
        rc_ren, data_ren = ax.invoke(
            [
                "rename-slot",
                "--policy",
                "explicit-setup",
                "--conv-id",
                "c_1111222233334444",
                "--name",
                "[GA] New",
                "--expected-account",
                "other_user",
            ],
            env_extra=env_extra,
        )
        self.assertEqual(rc_ren, int(ExitCode.ACCOUNT_AMBIGUOUS), msg=str(data_ren))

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

    def test_windows_gemini_log_observer_not_shadowed_by_stale_diagnostic_log(self) -> None:
        log_dir = self.tmp / "logs"
        log_dir.mkdir()
        stale_diag = log_dir / "diagnostic-old.log"
        stale_diag.write_text("old macos style diagnostic log\n", encoding="utf-8")
        old_ts = time.time() - 3600.0
        os.utime(stale_diag, (old_ts, old_ts))

        log_file = log_dir / "gemini.log"
        log_file.write_text("[2026-12-28T10:00:00.000Z] [INFO] [app] started\n", encoding="utf-8")
        obs = DiagnosticLogObserver(log_dir)
        prime = obs.prime_to_tail()
        self.assertTrue(prime["available"])
        self.assertEqual(prime["file"], "gemini.log", "Stale diagnostic*.log must not shadow newer gemini.log")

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

    def test_pinned_dir_chain_blocks_cross_process_rename_and_protects_ipc_acl(self) -> None:
        # 1) While win_open_pinned_dir_chain holds handles open, another process attempting to rename
        #    the pinned intermediate directory MUST fail with WinError 32 / PermissionError (H2)!
        with win_open_pinned_dir_chain(
            self.mount_dir,
            (".gemini-agent-ipc", "task_pinned", "att_1"),
            create_missing=True,
            private_from_idx=1,
        ) as (pinned_dir, _chain):
            self.assertTrue(pinned_dir.is_dir())
            target_mid = self.mount_dir / ".gemini-agent-ipc" / "task_pinned"
            moved_mid = self.mount_dir / ".gemini-agent-ipc" / "task_pinned_renamed"
            rename_attempt = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    "import os, sys\ntry:\n    os.rename(sys.argv[1], sys.argv[2])\n    sys.exit(0)\nexcept PermissionError:\n    sys.exit(42)\n",
                    str(target_mid),
                    str(moved_mid),
                ],
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(
                rename_attempt.returncode,
                42,
                msg=f"Expected cross-process rename of pinned directory to fail with PermissionError, got rc={rename_attempt.returncode}",
            )

        # 2) Prepare IPC bundle inside a permissive shared mount directory -> IPC root & files MUST still get Protected DACL (H3)
        shared_mount = self.tmp / "permissive_shared_mount"
        self._write_permissive_file(shared_mount, b"", is_dir=True)
        shared_proj = shared_mount / "proj"
        shared_proj.mkdir()

        bundle = prepare_ipc_bundle(
            canonical_mount=str(shared_mount),
            canonical_project=str(shared_proj),
            work_dir=str(shared_proj),
            task_id="task_j1",
            attempt_id="att_1",
            brief_text="hello windows private ipc",
            caller_id="test",
            isolation_mode="none",
        )
        verify_win_private_path(bundle.ipc_root, is_dir=True, require_protected=True)
        verify_win_private_path(bundle.brief_path, is_dir=False, require_protected=True)
        verify_win_private_path(bundle.request_path, is_dir=False, require_protected=True)

        marker = expected_done_marker("task_j1", "att_1")
        bundle.result_path.write_text(f"OK body\n{marker}\n", encoding="utf-8")
        # Test exact scheduler full-chain signature (ipc_root=shared_mount, chain_dev_inos from mount root down to attempt_dir) (H3 / #2)
        delivered, reason, _ = check_result_delivered(
            bundle.result_path,
            ipc_root=shared_mount,
            task_id="task_j1",
            attempt_id="att_1",
            expected_root_dev_ino=bundle.chain_dev_inos[0],
            expected_chain_dev_inos=bundle.chain_dev_inos,
        )
        self.assertTrue(delivered, msg=reason)

        # Forging a permissive Builtin\Users-readable result.md must be rejected by check_result_delivered AND safe_read_regular_file(require_private=True) (H3 / #2)
        self._write_permissive_file(bundle.result_path, f"Permissive forged body\n{marker}\n".encode("utf-8"))
        delivered_perm, reason_perm, _ = check_result_delivered(
            bundle.result_path,
            ipc_root=shared_mount,
            task_id="task_j1",
            attempt_id="att_1",
            expected_root_dev_ino=bundle.chain_dev_inos[0],
            expected_chain_dev_inos=bundle.chain_dev_inos,
        )
        self.assertFalse(delivered_perm)
        self.assertIn("unsafe_result_file", reason_perm)
        with self.assertRaises(UnsafePathError):
            safe_read_regular_file(
                bundle.result_path,
                root_dir=shared_mount,
                expected_root_dev_ino=bundle.chain_dev_inos[0],
                expected_chain_dev_inos=bundle.chain_dev_inos,
                require_private=True,
            )

    def test_ntfs_junction_raw_state_dir_and_ipc_swap_blocked(self) -> None:
        outside = self.tmp / "outside"
        outside.mkdir()
        secret = outside / "secret.txt"
        secret.write_text("top-secret", encoding="utf-8")

        state_junc = self.tmp / "state_junction"
        self._create_junction_or_skip(state_junc, outside)
        try:
            self.assertTrue(is_reparse_point_path(state_junc))
            self.assertEqual(win_get_path_dev_ino(state_junc), "reparse")
            with self.assertRaises(PermissionError):
                AgentConfig.load(state_junc)
            with self.assertRaises(PermissionError):
                AgentConfig.load(state_junc / "nested_state")
            with self.assertRaises(PermissionError):
                ensure_win_private_dir(state_junc)
            with self.assertRaises(UnsafePathError):
                ensure_no_symlink_components(state_junc / "secret.txt", stop_at=self.tmp)
            with self.assertRaises(UnsafePathError):
                safe_read_regular_file(state_junc / "secret.txt", root_dir=self.tmp)
        finally:
            subprocess.run(["cmd.exe", "/c", "rmdir", str(state_junc)], capture_output=True)

        bundle = prepare_ipc_bundle(
            canonical_mount=str(self.mount_dir),
            canonical_project=str(self.proj_dir),
            work_dir=str(self.proj_dir),
            task_id="task_jswap",
            attempt_id="att_1",
            brief_text="swap test",
            caller_id="test",
            isolation_mode="none",
        )
        marker = expected_done_marker("task_jswap", "att_1")
        fake_att = outside / "att_1"
        fake_att.mkdir(exist_ok=True)
        (fake_att / "result.md").write_text(f"Forged body\n{marker}\n", encoding="utf-8")
        real_task_dir = bundle.ipc_root / "task_jswap"
        shutil.rmtree(real_task_dir)
        self._create_junction_or_skip(real_task_dir, outside)
        try:
            delivered_swap, reason_swap, content_swap = check_result_delivered(
                bundle.result_path,
                ipc_root=bundle.ipc_root,
                task_id="task_jswap",
                attempt_id="att_1",
                expected_root_dev_ino=bundle.chain_dev_inos[1],
                expected_chain_dev_inos=bundle.chain_dev_inos[1:],
            )
            self.assertFalse(delivered_swap)
            self.assertIn("unsafe_result_file", reason_swap)
            self.assertEqual(content_swap, "")
        finally:
            subprocess.run(["cmd.exe", "/c", "rmdir", str(real_task_dir)], capture_output=True)

    def test_private_dacl_hardlink_lock_cross_process_lock_and_powershell_quoting(self) -> None:
        self.cfg.ensure_dirs()
        verify_win_private_path(self.state_dir, is_dir=True, require_protected=True)

        store = StateStore(self.cfg.db_path)
        verify_win_private_path(self.cfg.db_path, is_dir=False)

        # Reserved slot must NOT be overwritten by register_slot (H9)
        store.register_slot(
            account_alias="user1",
            conv_id="c_aaaa111122223333",
            canonical_mount=str(self.mount_dir),
            canonical_project=str(self.proj_dir),
            state=SlotState.RESERVED,
        )
        with store._write_tx() as conn:
            conn.execute(
                "UPDATE slots SET reserved_until = ? WHERE account_alias = ? AND conv_id = ?",
                (time.time() + 600.0, "user1", "c_aaaa111122223333"),
            )
        with self.assertRaises(ValueError):
            store.register_slot(
                account_alias="user1",
                conv_id="c_aaaa111122223333",
                canonical_mount=str(self.mount_dir),
                canonical_project=str(self.proj_dir),
                state=SlotState.AVAILABLE,
            )

        # PolicyStore must verify file DACL and reject permissive Builtin\Users ACEs (H4)
        ps = PolicyStore(self.cfg.policy_file)
        pol = ps.set_policy(str(self.proj_dir), ToolApprovalMode.ALLOWLIST, ["read_file"])
        self.assertEqual(pol.allowed_tools, ["read_file"])
        verify_win_private_path(self.cfg.policy_file, is_dir=False, require_protected=True)

        pol_bytes = self.cfg.policy_file.read_bytes()
        self._write_permissive_file(self.cfg.policy_file, pol_bytes)
        with self.assertRaises(PermissionError):
            verify_win_private_path(self.cfg.policy_file, is_dir=False)
        self.assertEqual(
            ps.get_policy(str(self.proj_dir)).mode,
            ToolApprovalMode.MANUAL,
            "Permissive policy file must fail closed to MANUAL",
        )
        with self.assertRaises(ValueError):
            ps.set_policy(str(self.proj_dir), ToolApprovalMode.ALLOWLIST, ["read_file"])

        # Hardlink on daemon.lock must be refused BEFORE truncating the linked victim file (H6)
        fresh_state = self.tmp / "hardlink_state"
        ensure_private_dir(fresh_state, 0o700)
        victim = fresh_state / "victim.txt"
        victim.write_text("DO_NOT_TRUNCATE_ME", encoding="utf-8")
        lock_target = fresh_state / "daemon.lock"
        hl_cfg = AgentConfig.load(fresh_state)
        hl_daemon = SupervisorDaemon(hl_cfg)
        try:
            os.link(str(victim), str(lock_target))
            linked_real = True
        except PermissionError:
            # Restricted-token sandbox blocks CreateHardLinkW; test handle nlink=2 refusal directly without silent pass
            linked_real = False
            shutil.copyfile(str(victim), str(lock_target))

        if linked_real:
            with self.assertRaises(PermissionError):
                asyncio.run(hl_daemon.start())
            self.assertEqual(victim.read_text(encoding="utf-8"), "DO_NOT_TRUNCATE_ME")
        else:
            orig_inspect = win_inspect_handle

            def _sim_hardlink_inspect(h: int) -> dict[str, object]:
                st = dict(orig_inspect(h))
                st["nlink"] = 2
                return st

            with mock.patch("gemini_agent.win_compat.win_inspect_handle", side_effect=_sim_hardlink_inspect):
                with self.assertRaises(PermissionError):
                    asyncio.run(hl_daemon.start())
            self.assertEqual(lock_target.read_text(encoding="utf-8"), "DO_NOT_TRUNCATE_ME")

        # Cross-process LockFileEx contention (L4)
        lock_path = self.state_dir / "cross_proc.lock"
        with exclusive_file_lock(lock_path, non_blocking=True):
            child = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    (
                        "import sys; from pathlib import Path; "
                        "from gemini_agent.win_compat import exclusive_file_lock\n"
                        "try:\n"
                        "    with exclusive_file_lock(Path(sys.argv[1]), non_blocking=True):\n"
                        "        sys.exit(0)\n"
                        "except BlockingIOError:\n"
                        "    sys.exit(55)\n"
                    ),
                    str(lock_path),
                ],
                env={**os.environ, "PYTHONPATH": str(REPO_ROOT)},
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(child.returncode, 55, msg=f"stderr={child.stderr}")

        # atomic_write_bytes(mode=0o600, private_parent=False) must protect target file without altering parent ACL (M11)
        shared_cfg_dir = self.tmp / "shared_host_cfg"
        self._write_permissive_file(shared_cfg_dir, b"", is_dir=True)
        host_cfg_file = shared_cfg_dir / "mcp_config.json"
        atomic_write_bytes(host_cfg_file, b'{"secret":"token"}\n', mode=0o600, private_parent=False)
        verify_win_private_path(host_cfg_file, is_dir=False, require_protected=True)
        with self.assertRaises(PermissionError):
            # Parent dir must remain non-private (untouched)
            verify_win_private_path(shared_cfg_dir, is_dir=True)

        # PowerShell single-quote AND Unicode curly single-quote literal escaping (M10 / #15)
        tricky = "D:\\Work & Lab; $env:USERNAME\\O'Reilly\u2018Left\u2019Right\u201aLow\u201bHigh"
        quoted = quote_powershell_literal(tricky)
        self.assertEqual(
            quoted,
            "'D:\\Work & Lab; $env:USERNAME\\O''Reilly\u2018\u2018Left\u2019\u2019Right\u201a\u201aLow\u201b\u201bHigh'",
        )
        ps_check = subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-Command",
                f"[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; Write-Output {quoted}",
            ],
            capture_output=True,
            timeout=10,
        )
        self.assertEqual(ps_check.returncode, 0)
        self.assertEqual(ps_check.stdout.decode("utf-8").rstrip("\r\n"), tricky)
        cmd_str = format_cli_command("prepare-pool", "--project", tricky)
        self.assertIn(quoted, cmd_str)
        self.assertTrue(is_pid_alive(os.getpid()))

    def test_worktree_roundtrip_and_staging_recovery_on_windows(self) -> None:
        subprocess.run(["git", "-C", str(self.proj_dir), "init"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.proj_dir), "config", "user.email", "t@example.com"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.proj_dir), "config", "user.name", "Tester"], check=True, capture_output=True)
        readme = self.proj_dir / "README.md"
        readme.write_text("base\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.proj_dir), "add", "README.md"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.proj_dir), "commit", "-m", "init"], check=True, capture_output=True)

        # 1) Normal worktree export + handle-pinned cleanup roundtrip
        sess1 = create_worktree(
            canonical_mount=str(self.mount_dir),
            canonical_project=str(self.proj_dir),
            task_id="wt_win_ok",
        )
        wt1 = Path(sess1.worktree_path)
        (wt1 / "README.md").write_text("base\nmodified\n", encoding="utf-8")
        (wt1 / "new_file.txt").write_text("hello\n", encoding="utf-8")
        res1 = export_worktree_patch(sess1, auto_cleanup=True)
        self.assertTrue(res1.ok, msg=str(res1.warnings))
        self.assertFalse(res1.preserved)
        self.assertFalse(wt1.exists())
        self.assertIn(b"new_file.txt", res1.patch_bytes)

        # 2a) Pre-stage lock (without FILE_SHARE_DELETE) blocks staging rename cleanly and preserves original worktree_path (M4)
        sess2 = create_worktree(
            canonical_mount=str(self.mount_dir),
            canonical_project=str(self.proj_dir),
            task_id="wt_win_locked_pre",
        )
        wt2 = Path(sess2.worktree_path)
        exp2 = export_worktree_patch(sess2, auto_cleanup=False)
        h_lock_pre = kernel32.CreateFileW(
            str(wt2 / "README.md"),
            GENERIC_READ,
            FILE_SHARE_READ,
            None,
            OPEN_EXISTING,
            0,
            None,
        )
        self.assertNotEqual(h_lock_pre, INVALID_HANDLE_VALUE)
        try:
            ok_rm_pre, _ = cleanup_worktree_verified(sess2, expected_snapshot_tree=exp2.snapshot_tree)
            self.assertFalse(ok_rm_pre)
            self.assertEqual(Path(sess2.worktree_path), wt2)
            self.assertTrue(wt2.is_dir())
        finally:
            kernel32.CloseHandle(h_lock_pre)

        # 2b) Post-stage partial deletion failure (after MoveFileExW renamed wt3 -> .removing-* and deleted first file,
        #     second readonly multi-link file aborts deletion) MUST update sess3.worktree_path to .removing-* on disk (M4)!
        sess3 = create_worktree(
            canonical_mount=str(self.mount_dir),
            canonical_project=str(self.proj_dir),
            task_id="wt_win_locked_post",
        )
        wt3 = Path(sess3.worktree_path)
        (wt3 / "aaa_deletable.txt").write_text("deleted first\n", encoding="utf-8")
        ro_file = wt3 / "zzz_readonly_multilink.txt"
        ro_file.write_text("blocks partial delete\n", encoding="utf-8")
        exp3 = export_worktree_patch(sess3, auto_cleanup=False)
        kernel32.SetFileAttributesW(str(ro_file), FILE_ATTRIBUTE_READONLY)
        orig_inspect = win_inspect_handle

        def _inspect_with_ro_multilink(h: int) -> dict[str, object]:
            st = dict(orig_inspect(h))
            if st.get("is_readonly") and not st.get("is_dir"):
                st["nlink"] = 2
            return st

        try:
            with mock.patch("gemini_agent.win_compat.win_inspect_handle", side_effect=_inspect_with_ro_multilink):
                ok_rm_post, rm_err_post = cleanup_worktree_verified(sess3, expected_snapshot_tree=exp3.snapshot_tree)
            self.assertFalse(ok_rm_post)
            rem_path = Path(sess3.worktree_path)
            self.assertTrue(rem_path.exists(), f"Expected remaining staging path to exist on disk: {rem_path} (err={rm_err_post})")
            self.assertIn(".removing-", rem_path.name)
            self.assertFalse((rem_path / "aaa_deletable.txt").exists())
            self.assertTrue((rem_path / "zzz_readonly_multilink.txt").is_file())
            kernel32.SetFileAttributesW(str(rem_path / "zzz_readonly_multilink.txt"), FILE_ATTRIBUTE_NORMAL)
        finally:
            if ro_file.exists():
                kernel32.SetFileAttributesW(str(ro_file), FILE_ATTRIBUTE_NORMAL)

    def test_worktree_inner_junction_unlinked_without_following(self) -> None:
        subprocess.run(["git", "-C", str(self.proj_dir), "init"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.proj_dir), "config", "user.email", "t@example.com"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.proj_dir), "config", "user.name", "Tester"], check=True, capture_output=True)
        readme = self.proj_dir / "README.md"
        readme.write_text("base\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.proj_dir), "add", "README.md"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.proj_dir), "commit", "-m", "init"], check=True, capture_output=True)

        outside_dir = self.tmp / "external_precious"
        outside_dir.mkdir()
        precious_file = outside_dir / "keep_me.txt"
        precious_file.write_text("external data must survive", encoding="utf-8")
        kernel32.SetFileAttributesW(str(precious_file), FILE_ATTRIBUTE_READONLY)

        try:
            sess = create_worktree(
                canonical_mount=str(self.mount_dir),
                canonical_project=str(self.proj_dir),
                task_id="wt_win_junc",
            )
            wt_path = Path(sess.worktree_path)
            sub_dir = wt_path / "nested"
            sub_dir.mkdir()
            self._create_junction_or_skip(sub_dir / "escape_junc", outside_dir)
            exp_no_clean = export_worktree_patch(sess, auto_cleanup=False)
            ok_rm, rm_err = cleanup_worktree_verified(sess, expected_snapshot_tree=exp_no_clean.snapshot_tree)
            self.assertTrue(ok_rm, msg=rm_err)
            self.assertFalse(wt_path.exists())
            self.assertTrue(precious_file.is_file(), "External file behind inner junction was deleted!")
            self.assertEqual(precious_file.read_text(encoding="utf-8"), "external data must survive")
        finally:
            kernel32.SetFileAttributesW(str(precious_file), FILE_ATTRIBUTE_NORMAL)

    def test_daemon_mutual_identity_proof_and_unauth_connection_isolation(self) -> None:
        async def _run() -> None:
            # 1) Rogue listener reusing port from stale daemon.endpoint.json must NEVER receive bearer token or brief_text (H7)
            self.cfg.ensure_dirs()
            rogue_received: list[bytes] = []

            async def _rogue_handler(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
                try:
                    line = await asyncio.wait_for(r.readline(), timeout=2.0)
                    rogue_received.append(line)
                    w.write(b'{"ok":true,"pid":1234,"server_nonce":"badnonce12345678","server_proof":"forged"}\n')
                    await w.drain()
                    line2 = await asyncio.wait_for(r.readline(), timeout=0.4)
                    if line2:
                        rogue_received.append(line2)
                except Exception:
                    pass
                finally:
                    w.close()
                    await w.wait_closed()

            rogue_srv = await asyncio.start_server(_rogue_handler, host="127.0.0.1", port=0)
            rogue_port = int(rogue_srv.sockets[0].getsockname()[1])
            fake_token = "a" * 64
            try:
                atomic_write_bytes(
                    self.cfg.daemon_endpoint_path,
                    json.dumps(
                        {
                            "host": "127.0.0.1",
                            "port": rogue_port,
                            "token": fake_token,
                            "pid": os.getpid(),  # alive PID, simulating PID reuse or stale endpoint
                            "protocol_version": 2,
                        }
                    ).encode("utf-8"),
                    mode=0o600,
                    private_parent=True,
                )
                client = DaemonClient(self.cfg)
                self.assertIsNone(await client.ping(timeout_sec=1.5))
                with self.assertRaises(RuntimeError):
                    await client.call(
                        "submit",
                        {"project_dir": str(self.proj_dir), "brief_text": "SUPER_SENSITIVE_BRIEF_PAYLOAD"},
                        timeout_sec=2.0,
                        auto_start=False,
                    )
                joined = b"".join(rogue_received).decode("utf-8", errors="replace")
                self.assertGreaterEqual(len(rogue_received), 1, "Expected client to actually connect and send __hello__")
                self.assertIn("__hello__", joined)
                self.assertNotIn(fake_token, joined, "Bearer token leaked to unverified server!")
                self.assertNotIn("SUPER_SENSITIVE_BRIEF_PAYLOAD", joined, "Task brief leaked to unverified server!")
            finally:
                rogue_srv.close()
                await rogue_srv.wait_closed()
                if self.cfg.daemon_endpoint_path.exists():
                    self.cfg.daemon_endpoint_path.unlink()

            # 2) Dead PID in endpoint file must immediately invalidate _read_win_endpoint() without connecting
            atomic_write_bytes(
                self.cfg.daemon_endpoint_path,
                json.dumps({"host": "127.0.0.1", "port": 65530, "token": fake_token, "pid": 99999999}).encode("utf-8"),
                mode=0o600,
                private_parent=True,
            )
            self.assertIsNone(DaemonClient(self.cfg)._read_win_endpoint())
            self.cfg.daemon_endpoint_path.unlink()

            # 3) Real daemon: mutual handshake succeeds, unauthenticated socket doesn't block _is_idle(), and bad token closes socket immediately (M5)
            daemon = SupervisorDaemon(self.cfg)
            await daemon.start()
            try:
                client = DaemonClient(self.cfg)
                pong = await client.ping()
                self.assertIsNotNone(pong)
                assert pong is not None
                self.assertTrue(pong.get("ok"))
                self.assertEqual(pong.get("pid"), os.getpid())

                ep = json.loads(self.cfg.daemon_endpoint_path.read_text(encoding="utf-8"))
                idle_r, idle_w = await asyncio.open_connection(ep["host"], ep["port"])
                try:
                    await asyncio.sleep(0.05)
                    self.assertEqual(daemon._active_rpc_clients, 0)
                    self.assertTrue(daemon._is_idle(), "Unauthenticated connection must not keep daemon non-idle")

                    idle_w.write((json.dumps({"method": "ping", "params": {}, "auth_token": "wrong"}) + "\n").encode("utf-8"))
                    await idle_w.drain()
                    raw = await idle_r.readline()
                    resp = json.loads(raw.decode("utf-8"))
                    self.assertFalse(resp["ok"])
                    self.assertEqual(resp["code"], int(ExitCode.CALLER_FORBIDDEN))
                    eof_after_bad_auth = await asyncio.wait_for(idle_r.readline(), timeout=1.5)
                    self.assertEqual(eof_after_bad_auth, b"", "Daemon must close socket immediately after failed auth")
                finally:
                    idle_w.close()
                    try:
                        await idle_w.wait_closed()
                    except Exception:
                        pass
            finally:
                await daemon.stop()
                self.assertFalse(self.cfg.daemon_endpoint_path.exists())

        asyncio.run(_run())

    def test_windows_mcp_stdio_flow_control_oversize_recovery_and_entry_script(self) -> None:
        # 1) Unit test bounded flow gate + oversized frame draining without corrupting the next JSON-RPC line (M6)
        async def _run_stream_test() -> None:
            srv = AsyncMcpServer(self.cfg)
            sent: list[dict[str, object]] = []

            async def _capture_send(obj: object) -> None:
                if isinstance(obj, dict):
                    sent.append(obj)

            srv._send_json = _capture_send  # type: ignore[method-assign]
            reader = asyncio.StreamReader(limit=4096)
            gate = _WinStdinFlowGate(high_water=8192, low_water=4096)
            loop = asyncio.get_running_loop()

            oversized_line = b'{"jsonrpc":"2.0","id":1,"pad":"' + (b"X" * 18000) + b'"}\n'
            valid_ping = b'{"jsonrpc":"2.0","id":77,"method":"ping","params":{}}\n'
            stream_bytes = oversized_line + valid_ping

            def _feeder() -> None:
                idx = 0
                while idx < len(stream_bytes):
                    chunk = stream_bytes[idx : idx + 3000]
                    idx += len(chunk)
                    if not gate.acquire_for_chunk(len(chunk)):
                        break
                    loop.call_soon_threadsafe(reader.feed_data, chunk)
                loop.call_soon_threadsafe(reader.feed_eof)

            t = threading.Thread(target=_feeder, daemon=True)
            t.start()
            try:
                await srv.serve_streams(
                    reader,
                    writer=None,
                    on_consume_bytes=gate.release,
                    max_line_bytes=4096,
                )
            finally:
                gate.close()
                t.join(timeout=3.0)

            self.assertEqual(gate.buffered_bytes, 0)
            self.assertEqual(len(sent), 2, msg=str(sent))
            self.assertEqual(sent[0].get("error", {}).get("code"), -32700)  # type: ignore[union-attr]
            self.assertEqual(sent[1].get("id"), 77)
            self.assertEqual(sent[1].get("result"), {})

        asyncio.run(_run_stream_test())

        # 2) Subprocess MCP stdio handshake
        env = os.environ.copy()
        env["PYTHONPATH"] = str(REPO_ROOT)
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
        self.assertEqual(len(lines), 2)

        # 3) Cross-platform .mcp.json (node scripts/mcp_entry.mjs), scripts/mcp_entry.cmd, AND Git Bash scripts/mcp_entry.sh launch verification (M9 / #5, #13, #14, #17)
        #    Run from a hostile cwd containing a decoy gemini_agent/ package AND without GEMINI_AGENT_PYTHON/PYTHONPATH
        #    to prove both CWD shadowing resistance and Windows Python auto-discovery!
        hostile_cwd = self.tmp / "hostile_cwd"
        (hostile_cwd / "gemini_agent").mkdir(parents=True)
        (hostile_cwd / "gemini_agent" / "__init__.py").write_text(
            "raise RuntimeError('CWD_SHADOW_EXECUTED')\n", encoding="utf-8"
        )
        mcp_cfg = json.loads((REPO_ROOT / ".mcp.json").read_text(encoding="utf-8"))
        srv_spec = mcp_cfg["mcpServers"]["gemini-agent"]
        resolved_args = [str(a).replace("${CLAUDE_PLUGIN_ROOT}", str(REPO_ROOT)) for a in srv_spec["args"]]
        mcp_env_auto = {
            k: v for k, v in env.items() if k not in ("GEMINI_AGENT_PYTHON", "PYTHONPATH")
        }
        proc_mcp_json = subprocess.run(
            [srv_spec["command"], *resolved_args],
            cwd=str(hostile_cwd),
            input=payload,
            capture_output=True,
            timeout=15,
            env=mcp_env_auto,
        )
        self.assertEqual(proc_mcp_json.returncode, 0, msg=proc_mcp_json.stderr.decode("utf-8", "replace"))
        mj_lines = [json.loads(ln) for ln in proc_mcp_json.stdout.decode("utf-8").splitlines() if ln.strip()]
        self.assertEqual(len(mj_lines), 2)
        self.assertEqual(mj_lines[0]["result"]["serverInfo"]["name"], "gemini-agent")

        proc_cmd = subprocess.run(
            ["cmd.exe", "/d", "/c", str(REPO_ROOT / "scripts" / "mcp_entry.cmd")],
            cwd=str(hostile_cwd),
            input=payload,
            capture_output=True,
            timeout=15,
            env=mcp_env_auto,
        )
        self.assertEqual(proc_cmd.returncode, 0, msg=proc_cmd.stderr.decode("utf-8", "replace"))
        cmd_lines = [json.loads(ln) for ln in proc_cmd.stdout.decode("utf-8").splitlines() if ln.strip()]
        self.assertEqual(len(cmd_lines), 2)
        self.assertEqual(cmd_lines[0]["result"]["serverInfo"]["name"], "gemini-agent")

        git_bash = _find_git_bash()
        if git_bash is not None:
            proc_sh = subprocess.run(
                [git_bash, str(REPO_ROOT / "scripts" / "mcp_entry.sh")],
                cwd=str(hostile_cwd),
                input=payload,
                capture_output=True,
                timeout=15,
                env=mcp_env_auto,
            )
            stderr_sh = proc_sh.stderr.decode("utf-8", "replace")
            if "BaseNamedObjects\\msys-" not in stderr_sh:
                self.assertEqual(proc_sh.returncode, 0, msg=stderr_sh)
                sh_lines = [json.loads(ln) for ln in proc_sh.stdout.decode("utf-8").splitlines() if ln.strip()]
                self.assertEqual(len(sh_lines), 2)
                self.assertEqual(sh_lines[0]["result"]["serverInfo"]["name"], "gemini-agent")

        # 4) Verify extended \\?\ prefix paths work with ensure_win_private_dir and win_read_private_file_bytes (#15)
        ext_dir = self.tmp / "ext_priv_state"
        ensure_win_private_dir(Path("\\\\?\\" + str(ext_dir)))
        ext_file = ext_dir / "token.txt"
        atomic_write_bytes(ext_file, b"extended-ok", mode=0o600, private_parent=True)
        self.assertEqual(win_read_private_file_bytes(Path("\\\\?\\" + str(ext_file))), b"extended-ok")

    def test_packaging_manifests_utf8_bridge_and_cooperative_abort_on_windows(self) -> None:
        # 1) Packaging manifests include native_win/*.cs (M9, N2 / #18)
        pkg = json.loads((REPO_ROOT / "package.json").read_text(encoding="utf-8"))
        self.assertIn("native_win", pkg["files"])
        if tomllib is not None:
            pyproj = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
            find_inc = pyproj["tool"]["setuptools"]["packages"]["find"]["include"]
            self.assertIn("native_win*", find_inc)
            self.assertIn("*.cs", pyproj["tool"]["setuptools"]["package-data"]["native_win"])

        node = shutil.which("node") or r"C:\Program Files\nodejs\node.exe"
        if not os.path.isfile(node):
            self.skipTest("Node.js not installed")

        # 2) Spin up a real SupervisorDaemon with a slow FakeAXClient in a background event-loop thread,
        #    then invoke Node bridge.mjs with non-ASCII UTF-8 brief/dir AND trigger AbortController mid-wait
        #    to verify both UTF-8 pipe integrity (M7) and Windows cooperative task cancellation (M8)!
        unicode_proj = self.mount_dir / "中文项目_测试"
        unicode_proj.mkdir()

        bridge_cfg = AgentConfig(
            state_dir=self.tmp / "bridge_state",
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
            stop_timeout_sec=3.0,
        )
        # Pre-warm native helper binary in bridge_cfg.state_dir so submit runs immediately without cold csc.exe warmup
        AXClient(bridge_cfg).ensure_binary()
        fake_ax = FakeAXClient(str(self.mount_dir))
        # Confirm send without background writer thread so task stays RUNNING cleanly until cooperative abort
        utf8_send_flag = self.tmp / "utf8_send_entered.flag"

        def _flag_and_confirm_send(**_kw: object) -> tuple[int, dict[str, object]]:
            utf8_send_flag.write_text("sent", encoding="utf-8")
            return 0, {"ok": True, "code": 0, "submission_state": "confirmed"}

        fake_ax.send = _flag_and_confirm_send  # type: ignore[method-assign]
        sched = TaskScheduler(bridge_cfg, ax_client=fake_ax)  # type: ignore[arg-type]
        sched.store.register_slot(
            account_alias="user1",
            conv_id="c_88889999aaaabbbb",
            canonical_mount=str(self.mount_dir),
            canonical_project=str(unicode_proj),
        )
        daemon = SupervisorDaemon(bridge_cfg, scheduler=sched)

        ready_ev = threading.Event()
        stop_req_ev = threading.Event()
        loop_err: list[BaseException] = []

        def _daemon_thread() -> None:
            async def _serve() -> None:
                await daemon.start()
                ready_ev.set()
                try:
                    while not stop_req_ev.is_set():
                        await asyncio.sleep(0.05)
                finally:
                    await daemon.stop()

            try:
                asyncio.run(_serve())
            except BaseException as exc:
                loop_err.append(exc)
                ready_ev.set()

        dt = threading.Thread(target=_daemon_thread, daemon=True)
        dt.start()
        self.assertTrue(ready_ev.wait(timeout=10.0))
        self.assertEqual(loop_err, [])

        try:
            node_script = """
import { existsSync } from "node:fs";
import { invokeBridge } from "./magpie_plugin/bridge.mjs";
const dir = process.env.TEST_UNICODE_PROJ;
const flagFile = process.env.TEST_UTF8_SENT_FLAG;
const ac = new AbortController();
const t = setInterval(() => {
  if (existsSync(flagFile)) {
    clearInterval(t);
    setTimeout(() => ac.abort(), 150);
  }
}, 25);
let abortedOk = false;
try {
  await invokeBridge(
    "submit",
    { dir, brief_text: "请验证中文 UTF-8 管道与 Windows 协作取消 🚀", wait_seconds: 25 },
    { agent: "claude", abort: ac.signal },
    {},
    { platform: "win32" },
  );
} catch (err) {
  if (/aborted/i.test(String(err?.message || err))) {
    abortedOk = true;
  } else {
    throw err;
  }
} finally {
  clearInterval(t);
}
if (!abortedOk) throw new Error("Expected invokeBridge to reject on abort");
const st = await invokeBridge("status", { all: true }, { agent: "claude" }, {}, { platform: "win32" });
console.log(JSON.stringify(st));
"""
            # Deliberately pass a hostile PYTHONIOENCODING=cp1252 in parent env so bridge.mjs UTF-8 override is proven (M7)
            node_env = os.environ.copy()
            node_env["GEMINI_AGENT_PYTHON"] = sys.executable
            node_env["GEMINI_AGENT_STATE_DIR"] = str(bridge_cfg.state_dir)
            node_env["PYTHONIOENCODING"] = "cp1252"
            node_env["TEST_UNICODE_PROJ"] = str(unicode_proj)
            node_env["TEST_UTF8_SENT_FLAG"] = str(utf8_send_flag)

            res_node = subprocess.run(
                [node, "--input-type=module", "-e", node_script],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=20,
                env=node_env,
            )
            self.assertEqual(res_node.returncode, 0, msg=f"stderr={res_node.stderr}\nstdout={res_node.stdout}")

            tasks = sched.store.list_tasks(
                caller_id="magpie_claude",
                allow_all_callers=False,
                include_terminal=True,
                limit=5,
            )
            self.assertEqual(len(tasks), 1, "Expected UTF-8 submit to create 1 task before abort")
            self.assertEqual(
                tasks[0].state,
                TaskState.CANCELLED,
                f"Expected cooperative abort on Windows to cancel submitted task, got state={tasks[0].state}",
            )
            # Verify brief.md on disk preserved exact UTF-8 Chinese + emoji
            brief_file = Path(tasks[0].ipc_dir) / "brief.md"
            self.assertIn("请验证中文 UTF-8 管道与 Windows 协作取消 🚀", brief_file.read_text(encoding="utf-8"))
        finally:
            stop_req_ev.set()
            dt.join(timeout=10.0)

    def test_round2_inflight_submit_precancel_waiting_approval_quarantine_and_legacy_daemon_upgrade(self) -> None:
        # 1) Pre-send WAITING_APPROVAL (code=17) must quarantine slot instead of releasing it back to AVAILABLE (#11),
        #    and post-delivery idle check must treat conv-status "error" as non-idle (#6)
        async def _run_scheduler_guards() -> None:
            g_cfg = AgentConfig(
                state_dir=self.tmp / "guard_state",
                guardrails=GuardrailConfig(min_dispatch_interval_sec=0.0),
                diagnostic_log_dir=self.tmp / "empty_logs",
                chatinfo_cache_root=self.tmp / "empty_cache",
                app_settings_store=self.tmp / "missing_settings.store",
                local_mcp_store=self.tmp / "missing_local_mcp.store",
                poll_interval_sec=0.05,
                ax_fallback_poll_sec=0.1,
                stop_timeout_sec=1.0,
            )
            fake_ax = FakeAXClient(str(self.mount_dir))
            fake_ax.send = lambda **_kw: (  # type: ignore[method-assign]
                int(ExitCode.WAITING_APPROVAL),
                {
                    "ok": False,
                    "code": int(ExitCode.WAITING_APPROVAL),
                    "submission_state": "pre_send_failed",
                    "error": "Pending tool confirmation before send",
                },
            )
            sched = TaskScheduler(g_cfg, ax_client=fake_ax)  # type: ignore[arg-type]
            sched.store.register_slot(
                account_alias="user1",
                conv_id="c_waitappr11112222",
                canonical_mount=str(self.mount_dir),
                canonical_project=str(self.proj_dir),
            )
            sub = await sched.submit_task(
                project_dir=str(self.proj_dir),
                brief_text="check waiting approval quarantine",
                caller_id="guard_caller",
            )
            self.assertTrue(sub["ok"], msg=str(sub))
            done_task = await sched.wait_task(sub["task_id"], caller_id="guard_caller", timeout_sec=5.0)
            self.assertIsNotNone(done_task)
            assert done_task is not None
            self.assertEqual(done_task.state, TaskState.FAILED)
            self.assertEqual(done_task.exit_code, int(ExitCode.WAITING_APPROVAL))
            slot_after = sched.store.get_slot("user1", "c_waitappr11112222")
            self.assertIsNotNone(slot_after)
            assert slot_after is not None
            self.assertEqual(slot_after.state, SlotState.QUARANTINED, "WAITING_APPROVAL pre-send failure must quarantine slot")

            # _verify_post_delivery_idle must reject conv_status with non-empty error even when stop button is absent (#6)
            sched.store.register_slot(
                account_alias="user1",
                conv_id="c_idleerr11112222",
                canonical_mount=str(self.mount_dir),
                canonical_project=str(self.proj_dir),
            )
            idle_slot, idle_rec, _gd, idle_st = sched.store.atomic_admit_task(
                task_id="task_idle_err_check",
                attempt_id="att_idle_err",
                caller_id="guard_caller",
                account_alias="user1",
                canonical_mount=str(self.mount_dir),
                canonical_project=str(self.proj_dir),
                followup_conv_id="c_idleerr11112222",
                isolation_mode=IsolationMode.NONE,
                tool_approval_mode=ToolApprovalMode.MANUAL,
                timeout_sec=30.0,
                reserve_sec=30.0,
                guardrails=g_cfg.guardrails,
            )
            self.assertIsNotNone(idle_slot, msg=str(idle_st))
            self.assertIsNotNone(idle_rec, msg=str(idle_st))
            assert idle_slot is not None and idle_rec is not None
            fake_ax.conv_status = lambda *_a, **_kw: (  # type: ignore[method-assign]
                0,
                {
                    "ok": True,
                    "code": 0,
                    "conv_found": True,
                    "conv_selected": True,
                    "account_verified": True,
                    "active_user_alias": "user1",
                    "has_stop_button": False,
                    "stop_button_state": "absent",
                    "in_progress": False,
                    "needs_attention": False,
                    "pending_send": False,
                    "badge": "none",
                    "error": "UIA tree scan incomplete while checking for tool confirmations.",
                },
            )
            idle_ok, idle_diag = await sched._verify_post_delivery_idle(
                "user1",
                idle_slot.conv_id,
                idle_rec.task_id,
                idle_slot.lease_epoch,
                project_dir=str(self.proj_dir),
                deadline_mono=time.monotonic() + 0.55,
            )
            self.assertFalse(idle_ok)
            self.assertIn("post_delivery_status_error:UIA tree scan incomplete", idle_diag)
            sched.store.finalize_task_and_slot(
                task_id=idle_rec.task_id,
                account_alias="user1",
                conv_id=idle_slot.conv_id,
                expected_epoch=idle_slot.lease_epoch,
                task_updates={"state": TaskState.FAILED, "exit_code": int(ExitCode.TIMEOUT), "finished_at": time.time()},
                increment_turns=False,
                max_turns=g_cfg.guardrails.slot_max_turns,
            )

            # Init rollback must persist the actual remaining .removing-* worktree path (#13 / M4)
            rb_proj = self.mount_dir / "rb_proj"
            rb_proj.mkdir()
            subprocess.run(["git", "-C", str(rb_proj), "init"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(rb_proj), "config", "user.email", "t@example.com"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(rb_proj), "config", "user.name", "Tester"], check=True, capture_output=True)
            (rb_proj / "README.md").write_text("rb\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(rb_proj), "add", "README.md"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(rb_proj), "commit", "-m", "init"], check=True, capture_output=True)
            sched.store.register_slot(
                account_alias="user1",
                conv_id="c_rbwt111122223333",
                canonical_mount=str(self.mount_dir),
                canonical_project=str(rb_proj),
            )

            def _sim_partial_export(wt_sess: object, auto_cleanup: bool = True) -> WorktreeExportResult:
                orig_wt = Path(getattr(wt_sess, "worktree_path"))
                rem_wt = orig_wt.parent / f".removing-{orig_wt.name}-partial"
                rem_wt.mkdir(parents=True, exist_ok=True)
                setattr(wt_sess, "worktree_path", str(rem_wt))
                return WorktreeExportResult(
                    ok=False,
                    base_commit=str(getattr(wt_sess, "base_commit", "")),
                    head_commit=str(getattr(wt_sess, "base_commit", "")),
                    has_changes=False,
                    patch_bytes=b"",
                    preserved=True,
                    preserve_reason="partial_remove_simulated",
                    warnings=["partial_remove_simulated"],
                    remaining_worktree_path=str(rem_wt),
                )

            with (
                mock.patch("gemini_agent.scheduler.prepare_ipc_bundle", side_effect=RuntimeError("simulated ipc init failure")),
                mock.patch("gemini_agent.scheduler.export_worktree_patch", side_effect=_sim_partial_export),
            ):
                rb_res = await sched.submit_task(
                    project_dir=str(rb_proj),
                    brief_text="rollback path test",
                    caller_id="guard_caller",
                    isolation=IsolationMode.WORKTREE,
                )
            self.assertFalse(rb_res["ok"])
            rb_tasks = [
                t
                for t in sched.store.list_tasks(
                    caller_id="guard_caller",
                    allow_all_callers=False,
                    include_terminal=True,
                    limit=5,
                )
                if t.canonical_project == str(rb_proj)
            ]
            self.assertEqual(len(rb_tasks), 1)
            rb_task = rb_tasks[0]
            self.assertIn(".removing-", rb_task.worktree_path)
            self.assertTrue(rb_task.worktree_preserved)

            # Cancel occurring during dismiss_modal wait MUST prevent ax.send from ever being called (#2)
            dm_proj = self.mount_dir / "dm_cancel_proj"
            dm_proj.mkdir()
            sched.store.register_slot(
                account_alias="user1",
                conv_id="c_dmcancel11112222",
                canonical_mount=str(self.mount_dir),
                canonical_project=str(dm_proj),
            )
            dm_send_calls: list[dict[str, object]] = []
            dm_cancel_target: list[str] = []

            def _cancel_during_dismiss(**_kw: object) -> tuple[int, dict[str, object]]:
                if dm_cancel_target:
                    ev = sched._cancel_events.get(dm_cancel_target[0])
                    if ev is not None:
                        ev.set()
                return 0, {"ok": True, "code": 0, "modal_dismissed": False}

            fake_ax.dismiss_modal = _cancel_during_dismiss  # type: ignore[method-assign]
            fake_ax.send = lambda **kw: (dm_send_calls.append(dict(kw)) or (0, {"ok": True, "code": 0, "submission_state": "confirmed"}))  # type: ignore[method-assign]
            dm_sub = await sched.submit_task(
                project_dir=str(dm_proj),
                brief_text="cancel during dismiss_modal",
                caller_id="guard_caller",
            )
            self.assertTrue(dm_sub["ok"], msg=str(dm_sub))
            dm_cancel_target.append(dm_sub["task_id"])
            dm_done = await sched.wait_task(dm_sub["task_id"], caller_id="guard_caller", timeout_sec=5.0)
            self.assertIsNotNone(dm_done)
            assert dm_done is not None
            self.assertEqual(dm_done.state, TaskState.CANCELLED)
            self.assertEqual(dm_send_calls, [], "Task cancelled during dismiss_modal must never call ax.send")

        asyncio.run(_run_scheduler_guards())

        # 2) Incompatible/legacy v1 daemon endpoint MUST NEVER receive auth_token or shutdown over an unverified socket (#1)
        async def _run_legacy_upgrade() -> None:
            leg_cfg = AgentConfig.load(self.tmp / "legacy_daemon_state")
            leg_cfg.ensure_dirs()
            legacy_received: list[bytes] = []
            legacy_token = "b" * 64

            async def _legacy_v1_handler(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
                try:
                    raw = await asyncio.wait_for(r.readline(), timeout=1.0)
                    if raw:
                        legacy_received.append(raw)
                except Exception:
                    pass
                finally:
                    w.close()
                    await w.wait_closed()

            leg_srv = await asyncio.start_server(_legacy_v1_handler, host="127.0.0.1", port=0)
            leg_port = int(leg_srv.sockets[0].getsockname()[1])
            ep_payload = json.dumps(
                {"host": "127.0.0.1", "port": leg_port, "token": legacy_token, "pid": os.getpid()}
            ).encode("utf-8")
            try:
                # Subcase A: daemon.lock NOT held -> stale endpoint cleaned with ZERO TCP traffic
                atomic_write_bytes(leg_cfg.daemon_endpoint_path, ep_payload, mode=0o600, private_parent=True)
                dclient = DaemonClient(leg_cfg)
                ep = dclient._read_win_endpoint()
                self.assertIsNotNone(ep)
                assert ep is not None
                self.assertIsNone(ep.get("protocol_version"))
                self.assertIsNone(await dclient.ping(timeout_sec=1.0))
                await dclient._handle_incompatible_win_endpoint(ep)
                self.assertFalse(leg_cfg.daemon_endpoint_path.exists())
                self.assertEqual(legacy_received, [], "Must NEVER send auth_token or shutdown to unverified legacy listener!")

                # Subcase B: daemon.lock IS held -> raise Incompatible diagnostic with ZERO TCP traffic
                atomic_write_bytes(leg_cfg.daemon_endpoint_path, ep_payload, mode=0o600, private_parent=True)
                with exclusive_file_lock(leg_cfg.daemon_lock_path, non_blocking=True):
                    with self.assertRaises(RuntimeError) as ctx:
                        await dclient._handle_incompatible_win_endpoint(ep)
                self.assertIn("Incompatible GeminiAgent daemon", str(ctx.exception))
                self.assertEqual(legacy_received, [], "Must NEVER send auth_token or shutdown when daemon.lock is held!")
            finally:
                leg_srv.close()
                await leg_srv.wait_closed()

        asyncio.run(_run_legacy_upgrade())

        # 3) Pre-cancel in-flight submit via client_request_id when prepare_ipc_bundle is in progress (#2, #9, #17):
        #    Node polls until entered_slow_ipc.flag is created before firing abort, proving the race path was truly hit!
        node = shutil.which("node") or r"C:\Program Files\nodejs\node.exe"
        if not os.path.isfile(node):
            self.skipTest("Node.js not installed")

        race_cfg = AgentConfig(
            state_dir=self.tmp / "inflight_race_state",
            guardrails=GuardrailConfig(min_dispatch_interval_sec=0.0),
            diagnostic_log_dir=self.tmp / "empty_logs",
            chatinfo_cache_root=self.tmp / "empty_cache",
            app_settings_store=self.tmp / "missing_settings.store",
            local_mcp_store=self.tmp / "missing_local_mcp.store",
            poll_interval_sec=0.05,
            ax_fallback_poll_sec=0.1,
            stop_timeout_sec=2.0,
        )
        AXClient(race_cfg).ensure_binary()
        send_calls: list[dict[str, object]] = []
        race_ax = FakeAXClient(str(self.mount_dir))

        def _counting_send(**kw: object) -> tuple[int, dict[str, object]]:
            send_calls.append(dict(kw))
            return 0, {"ok": True, "code": 0, "submission_state": "confirmed"}

        race_ax.send = _counting_send  # type: ignore[method-assign]
        race_sched = TaskScheduler(race_cfg, ax_client=race_ax)  # type: ignore[arg-type]
        race_sched.store.register_slot(
            account_alias="user1",
            conv_id="c_raceprecancel111",
            canonical_mount=str(self.mount_dir),
            canonical_project=str(self.proj_dir),
        )
        race_daemon = SupervisorDaemon(race_cfg, scheduler=race_sched)

        entered_flag = self.tmp / "entered_slow_ipc.flag"
        orig_prepare = prepare_ipc_bundle

        def _slow_prepare_ipc(**kw: object) -> object:
            entered_flag.write_text("entered", encoding="utf-8")
            time.sleep(1.25)  # Exceeds 0.8s so submit RPC is still in-flight when abort fires
            return orig_prepare(**kw)  # type: ignore[arg-type]

        ready_ev = threading.Event()
        stop_ev = threading.Event()

        def _run_race_daemon() -> None:
            async def _serve() -> None:
                await race_daemon.start()
                ready_ev.set()
                try:
                    while not stop_ev.is_set():
                        await asyncio.sleep(0.05)
                finally:
                    await race_daemon.stop()

            asyncio.run(_serve())

        with mock.patch("gemini_agent.scheduler.prepare_ipc_bundle", side_effect=_slow_prepare_ipc):
            rt = threading.Thread(target=_run_race_daemon, daemon=True)
            rt.start()
            self.assertTrue(ready_ev.wait(timeout=10.0))
            try:
                race_node_script = """
import { existsSync } from "node:fs";
import { invokeBridge } from "./magpie_plugin/bridge.mjs";
const dir = process.env.TEST_RACE_PROJ;
const flagFile = process.env.TEST_ENTERED_FLAG;
const ac = new AbortController();
const pollTimer = setInterval(() => {
  if (existsSync(flagFile)) {
    clearInterval(pollTimer);
    ac.abort();
  }
}, 25);
let gotAbort = false;
try {
  await invokeBridge(
    "submit",
    { dir, brief_text: "in-flight pre-cancel race test", wait_seconds: 25 },
    { agent: "claude", abort: ac.signal },
    {},
    { platform: "win32" },
  );
} catch (err) {
  if (/aborted/i.test(String(err?.message || err))) gotAbort = true;
  else throw err;
} finally {
  clearInterval(pollTimer);
}
if (!gotAbort) throw new Error("Expected abort error");
"""
                r_env = os.environ.copy()
                r_env["GEMINI_AGENT_PYTHON"] = sys.executable
                r_env["GEMINI_AGENT_STATE_DIR"] = str(race_cfg.state_dir)
                r_env["TEST_RACE_PROJ"] = str(self.proj_dir)
                r_env["TEST_ENTERED_FLAG"] = str(entered_flag)
                res_race = subprocess.run(
                    [node, "--input-type=module", "-e", race_node_script],
                    cwd=str(REPO_ROOT),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    timeout=20,
                    env=r_env,
                )
                self.assertEqual(res_race.returncode, 0, msg=f"stderr={res_race.stderr}")
                self.assertTrue(entered_flag.is_file(), "Expected abort to fire while submit was actually inside slow prepare_ipc_bundle")
                # Wait briefly for daemon's slow prepare_ipc_bundle thread to finish and observe pre-cancellation
                time.sleep(1.5)
                self.assertEqual(len(send_calls), 0, "Pre-cancelled in-flight submit must NEVER dispatch prompt to Gemini!")
                active_tasks = race_sched.store.list_tasks(
                    caller_id="magpie_claude",
                    allow_all_callers=False,
                    include_terminal=False,
                    limit=5,
                )
                self.assertEqual(active_tasks, [], f"Expected 0 active orphan tasks, got {active_tasks}")
                slot_now = race_sched.store.get_slot("user1", "c_raceprecancel111")
                assert slot_now is not None
                self.assertEqual(slot_now.state, SlotState.AVAILABLE, "Pre-cancelled submit must release lease cleanly")
            finally:
                stop_ev.set()
                rt.join(timeout=10.0)

    def test_round4_volume_guid_rejection_cmd_ver_sort_binary_probe_and_reconcile(self) -> None:
        # 1) Reject \\?\Volume{GUID}\... and \\.\... device paths in ensure_win_private_dir (#10)
        with self.assertRaises(PermissionError):
            ensure_win_private_dir(Path(r"\\?\Volume{01234567-89ab-cdef-0123-456789abcdef}\state"))
        with self.assertRaises(PermissionError):
            ensure_win_private_dir(Path(r"\\.\PhysicalDrive0"))

        # 2) AXClient.is_invocation_binary_ready() stays ready when versioned binary is valid even if shared unversioned exe is absent (#9)
        v_cfg = AgentConfig(state_dir=self.tmp / "ver_only_bin_state")
        v_ax = AXClient(v_cfg)
        ver_exe = v_ax.ensure_invocation_binary()
        self.assertTrue(ver_exe.is_file())
        v_ax._target_binary_path().unlink(missing_ok=True)
        self.assertFalse(v_ax.is_binary_ready())
        self.assertTrue(v_ax.is_invocation_binary_ready())
        self.assertEqual(v_ax.spawn_background_build(), {"started": False, "ready": True})

        # 3) _handle_incompatible_win_endpoint always locks daemon.lock (even if missing) and never deletes a newly written v2 endpoint (#2)
        async def _check_lock_first_ep() -> None:
            lf_cfg = AgentConfig.load(self.tmp / "lock_first_ep_state")
            lf_cfg.ensure_dirs()
            self.assertFalse(lf_cfg.daemon_lock_path.exists())
            v2_payload = json.dumps(
                {
                    "protocol_version": 2,
                    "host": "127.0.0.1",
                    "port": 54321,
                    "token": "c" * 64,
                    "pid": os.getpid(),
                    "state_dir": str(lf_cfg.state_dir),
                }
            ).encode("utf-8")
            atomic_write_bytes(lf_cfg.daemon_endpoint_path, v2_payload, mode=0o600, private_parent=True)
            dclient = DaemonClient(lf_cfg)
            await dclient._handle_incompatible_win_endpoint(
                {"host": "127.0.0.1", "port": 9, "token": "d" * 64, "pid": os.getpid()}
            )
            self.assertTrue(lf_cfg.daemon_lock_path.exists(), "Must create/lock daemon.lock rather than unlinking locklessly")
            self.assertTrue(lf_cfg.daemon_endpoint_path.is_file(), "Must NOT delete an upgraded v2 endpoint after acquiring daemon.lock")

        asyncio.run(_check_lock_first_ep())

        # 4) Startup worktree reconciliation checks original registered Git path (never clears preserved while Git still registers original path)
        #    and refuses to claim .removing-* directories when worktree_dev_ino is missing (#7)
        async def _check_worktree_reconcile() -> None:
            rec_repo = self.mount_dir / "rec_wt_repo"
            rec_repo.mkdir()
            subprocess.run(["git", "-C", str(rec_repo), "init"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(rec_repo), "config", "user.email", "t@example.com"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(rec_repo), "config", "user.name", "Tester"], check=True, capture_output=True)
            (rec_repo / "README.md").write_text("hello\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(rec_repo), "add", "README.md"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(rec_repo), "commit", "-m", "init"], check=True, capture_output=True)

            wt_sess = create_worktree(
                canonical_mount=str(self.mount_dir),
                canonical_project=str(rec_repo),
                task_id="task_rec_wt_01",
                allow_dirty_base=False,
            )
            orig_wt = Path(wt_sess.worktree_path)
            staged_wt = orig_wt.parent / f".removing-{orig_wt.name}-deadbeef"
            os.replace(str(orig_wt), str(staged_wt))

            rec_cfg = AgentConfig(
                state_dir=self.tmp / "rec_wt_state",
                guardrails=GuardrailConfig(min_dispatch_interval_sec=0.0),
                diagnostic_log_dir=self.tmp / "empty_logs",
                chatinfo_cache_root=self.tmp / "empty_cache",
                app_settings_store=self.tmp / "missing_settings.store",
                local_mcp_store=self.tmp / "missing_local_mcp.store",
            )
            fake_ax = FakeAXClient(str(self.mount_dir))
            rec_sched = TaskScheduler(rec_cfg, ax_client=fake_ax)  # type: ignore[arg-type]
            rec_sched.store.register_slot(
                account_alias="user1",
                conv_id="c_recwt11112222333",
                canonical_mount=str(self.mount_dir),
                canonical_project=str(rec_repo),
            )
            sl, tk, _gd, _st = rec_sched.store.atomic_admit_task(
                task_id="task_rec_wt_01",
                attempt_id="att_rec_wt_01",
                caller_id="rec_caller",
                account_alias="user1",
                canonical_mount=str(self.mount_dir),
                canonical_project=str(rec_repo),
                isolation_mode=IsolationMode.WORKTREE,
                tool_approval_mode=ToolApprovalMode.MANUAL,
                timeout_sec=30.0,
                reserve_sec=0.0,
                guardrails=rec_cfg.guardrails,
            )
            assert sl is not None and tk is not None
            # Subcheck A: When worktree_dev_ino is None, startup MUST NOT blindly claim staged_wt
            rec_sched.store.finalize_task_and_slot(
                task_id=tk.task_id,
                account_alias="user1",
                conv_id=sl.conv_id,
                expected_epoch=sl.lease_epoch,
                task_updates={
                    "state": TaskState.FAILED,
                    "exit_code": int(ExitCode.INTERNAL_ERROR),
                    "finished_at": time.time(),
                    "worktree_path": str(orig_wt),
                    "worktree_preserved": True,
                    "metadata": {"worktree_dev_ino": None, "worktree_registered_path": str(orig_wt)},
                },
            )
            await rec_sched.startup()
            t_after_no_ino = rec_sched.store.get_task(tk.task_id, allow_all_callers=True)
            assert t_after_no_ino is not None
            self.assertEqual(t_after_no_ino.worktree_path, str(orig_wt), "Must not claim .removing-* without worktree_dev_ino")
            self.assertTrue(t_after_no_ino.worktree_preserved, "Original path still registered in Git -> must stay preserved")

            # Subcheck B: Once staged_wt is persisted (and then deleted from disk), startup MUST check orig_wt registration in Git!
            shutil.rmtree(staged_wt)
            rec_sched.store.update_task(
                tk.task_id,
                worktree_path=str(staged_wt),
                worktree_preserved=True,
                metadata={"worktree_dev_ino": list(wt_sess.worktree_dev_ino or ()), "worktree_registered_path": str(orig_wt)},
            )
            await rec_sched.startup()
            t_still_reg = rec_sched.store.get_task(tk.task_id, allow_all_callers=True)
            assert t_still_reg is not None
            self.assertTrue(t_still_reg.worktree_preserved, "Git worktree registration not pruned yet -> must keep worktree_preserved=True")

            # Subcheck C: After git worktree prune removes registration, startup reconciles worktree_preserved=False cleanly
            subprocess.run(["git", "-C", str(rec_repo), "worktree", "prune"], check=True, capture_output=True)
            await rec_sched.startup()
            t_pruned = rec_sched.store.get_task(tk.task_id, allow_all_callers=True)
            assert t_pruned is not None
            self.assertFalse(t_pruned.worktree_preserved)
            self.assertEqual(t_pruned.worktree_path, "")
            await rec_sched.shutdown()

        asyncio.run(_check_worktree_reconcile())

        # 5) scripts/mcp_entry.cmd numeric version comparison picks Python312 (3.12.15) over Python39 (3.9.18), even with spaces in ProgramFiles (#8)
        csc = resolve_working_csc()
        self.assertIsNotNone(csc)
        assert csc is not None
        fake_local = self.tmp / "fake_localappdata"
        py39_dir = fake_local / "Programs" / "Python" / "Python39"
        py39_dir.mkdir(parents=True)
        fake_pf = self.tmp / "Fake Program Files (x86)"
        py312_dir = fake_pf / "Python312"
        py312_dir.mkdir(parents=True)
        fake_appdata = self.tmp / "fake_appdata"
        fake_appdata.mkdir(parents=True)

        stub_template = """
using System;
class FakePy {{
    static int Main(string[] args) {{
        for (int i = 0; i < args.Length; i++) {{
            if (args[i] == "-c") {{
                Console.WriteLine("{ver_key}");
                return 0;
            }}
            if (args[i] == "-m") {{
                Console.WriteLine("{tag}");
                return 0;
            }}
        }}
        return 1;
    }}
}}
"""
        for out_exe, ver_key, tag in [
            (py39_dir / "python.exe", "03009018", "SELECTED_PY39"),
            (py312_dir / "python.exe", "03012015", "SELECTED_PY312"),
        ]:
            cs_file = out_exe.with_suffix(".cs")
            cs_file.write_text(stub_template.format(ver_key=ver_key, tag=tag), encoding="utf-8")
            subprocess.run(
                [csc, "/nologo", "/target:exe", f"/out:{out_exe}", str(cs_file)],
                check=True,
                capture_output=True,
            )

        sys_root = os.environ.get("SystemRoot", r"C:\Windows")
        cmd_env = {
            "SystemRoot": sys_root,
            "COMSPEC": os.path.join(sys_root, "System32", "cmd.exe"),
            "PATH": os.path.join(sys_root, "System32"),
            "LOCALAPPDATA": str(fake_local),
            "ProgramFiles": str(fake_pf),
            "APPDATA": str(fake_appdata),
            "TEMP": str(self.tmp),
            "TMP": str(self.tmp),
        }
        proc_ver = subprocess.run(
            ["cmd.exe", "/d", "/c", str(REPO_ROOT / "scripts" / "mcp_entry.cmd")],
            cwd=str(self.tmp),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=15,
            env=cmd_env,
        )
        self.assertEqual(proc_ver.returncode, 0, msg=f"stderr={proc_ver.stderr}\nstdout={proc_ver.stdout}")
        self.assertEqual(proc_ver.stdout.strip(), "SELECTED_PY312")

        # 5b) Production launcher scripts/mcp_entry.mjs must pick the numerically highest interpreter across trees
        #     and also scan %ProgramFiles%\Python\Python3* (Grok-Build review finding).
        node_bin = shutil.which("node") or r"C:\Program Files\nodejs\node.exe"
        if os.path.isfile(node_bin):
            mjs_env = dict(cmd_env)
            mjs_env["PATH"] = os.path.join(sys_root, "System32")
            proc_mjs = subprocess.run(
                [node_bin, str(REPO_ROOT / "scripts" / "mcp_entry.mjs")],
                cwd=str(self.tmp),
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=30,
                env=mjs_env,
            )
            self.assertEqual(proc_mjs.returncode, 0, msg=f"stderr={proc_mjs.stderr}\nstdout={proc_mjs.stdout}")
            self.assertEqual(proc_mjs.stdout.strip(), "SELECTED_PY312")

            only_pf = self.tmp / "Only PF Python"
            nested_py = only_pf / "Python" / "Python312"
            nested_py.mkdir(parents=True)
            shutil.copy2(str(py312_dir / "python.exe"), str(nested_py / "python.exe"))
            mjs_env2 = dict(mjs_env)
            mjs_env2["LOCALAPPDATA"] = str(self.tmp / "no_local")
            mjs_env2["ProgramFiles"] = str(only_pf)
            proc_mjs2 = subprocess.run(
                [node_bin, str(REPO_ROOT / "scripts" / "mcp_entry.mjs")],
                cwd=str(self.tmp),
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=30,
                env=mjs_env2,
            )
            self.assertEqual(proc_mjs2.returncode, 0, msg=f"stderr={proc_mjs2.stderr}\nstdout={proc_mjs2.stdout}")
            self.assertEqual(proc_mjs2.stdout.strip(), "SELECTED_PY312")

        # 6) execute_bridge_request & AsyncMcpServer immediate abort without ping delay (#1, #11):
        #    pre-admission abort creates 0 tasks; post-admission in-flight return abort cancels via client_request_id!
        async def _check_immediate_abort_windows() -> None:
            from gemini_agent.plugin_bridge import execute_bridge_request

            ab_cfg = AgentConfig(
                state_dir=self.tmp / "imm_abort_state",
                guardrails=GuardrailConfig(min_dispatch_interval_sec=0.0),
                diagnostic_log_dir=self.tmp / "empty_logs",
                chatinfo_cache_root=self.tmp / "empty_cache",
                app_settings_store=self.tmp / "missing_settings.store",
                local_mcp_store=self.tmp / "missing_local_mcp.store",
                poll_interval_sec=0.05,
            )
            fake_ab_ax = FakeAXClient(str(self.mount_dir))
            fake_ab_ax.send_behavior = "hang_for_cancel"
            ab_sched = TaskScheduler(ab_cfg, ax_client=fake_ab_ax)  # type: ignore[arg-type]
            ab_sched.store.register_slot(
                account_alias="user1",
                conv_id="c_immabort11112222",
                canonical_mount=str(self.mount_dir),
                canonical_project=str(self.proj_dir),
            )
            ab_daemon = SupervisorDaemon(ab_cfg, scheduler=ab_sched)
            await ab_daemon.start()
            try:
                ab_client = DaemonClient(ab_cfg)
                orig_ab_call = ab_client.call
                ping_calls_during_abort = 0
                orig_ab_ping = ab_client.ping

                async def _spy_ping(*a: object, **kw: object) -> object:
                    nonlocal ping_calls_during_abort
                    ping_calls_during_abort += 1
                    return await orig_ab_ping(*a, **kw)  # type: ignore[arg-type]

                # (a) Pre-admission abort -> 0 tasks created, 0 ping round-trips
                pre_entered = asyncio.Event()

                async def _pre_delay_call(method: str, params: object = None, **kw: object) -> dict[str, object]:
                    if method == "submit":
                        pre_entered.set()
                        await asyncio.sleep(0.25)
                    return await orig_ab_call(method, params, **kw)  # type: ignore[arg-type]

                with (
                    mock.patch.object(ab_client, "ping", side_effect=_spy_ping),
                    mock.patch.object(ab_client, "call", side_effect=_pre_delay_call),
                ):
                    t_pre = asyncio.create_task(
                        execute_bridge_request(
                            {
                                "tool": "submit",
                                "arguments": {"dir": str(self.proj_dir), "brief_text": "pre abort", "wait_seconds": 25},
                                "caller_id": "win_pre_abort",
                            },
                            config=ab_cfg,
                            daemon_client=ab_client,
                        )
                    )
                    await asyncio.wait_for(pre_entered.wait(), timeout=2.0)
                    ping_calls_during_abort = 0
                    t_pre.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await t_pre
                self.assertEqual(ping_calls_during_abort, 0, "Abort path must NOT waste an RPC round-trip on client.ping!")
                self.assertEqual(ab_sched.store.list_tasks(caller_id="magpie_win_pre_abort", include_terminal=True), [])

                # (b) Post-admission in-flight return abort -> 1 CANCELLED task via client_request_id, 0 ping round-trips
                admitted_ev = asyncio.Event()

                async def _post_delay_call(method: str, params: object = None, **kw: object) -> dict[str, object]:
                    if method == "submit":
                        res_s = await orig_ab_call(method, params, **kw)  # type: ignore[arg-type]
                        admitted_ev.set()
                        await asyncio.sleep(0.25)
                        return res_s
                    return await orig_ab_call(method, params, **kw)  # type: ignore[arg-type]

                with (
                    mock.patch.object(ab_client, "ping", side_effect=_spy_ping),
                    mock.patch.object(ab_client, "call", side_effect=_post_delay_call),
                ):
                    t_post = asyncio.create_task(
                        execute_bridge_request(
                            {
                                "tool": "submit",
                                "arguments": {"dir": str(self.proj_dir), "brief_text": "post abort", "wait_seconds": 25},
                                "caller_id": "win_post_abort",
                            },
                            config=ab_cfg,
                            daemon_client=ab_client,
                        )
                    )
                    await asyncio.wait_for(admitted_ev.wait(), timeout=2.0)
                    ping_calls_during_abort = 0
                    t_post.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await t_post
                self.assertEqual(ping_calls_during_abort, 0, "Post-admit abort must NOT call client.ping!")
                post_tasks = ab_sched.store.list_tasks(caller_id="magpie_win_post_abort", include_terminal=True)
                self.assertEqual(len(post_tasks), 1)
                self.assertEqual(post_tasks[0].state, TaskState.CANCELLED)
            finally:
                await ab_daemon.stop()

        asyncio.run(_check_immediate_abort_windows())

    def test_round5_codex_toml_idempotency_account_failclosed_and_hidden_window_checklist(self) -> None:
        from gemini_agent.mcp_server import build_capabilities_checklist
        from gemini_agent.setup_agent import configure_agents

        # 1) Idempotent re-run of setup-agent --agent all must keep Windows backslashes valid in Codex TOML
        #    and inject UTF-8 / safe-path env vars
        fake_home = self.tmp / "setup_home"
        fake_home.mkdir()
        r1 = configure_agents(["all"], home_dir=fake_home)
        self.assertTrue(r1["ok"], msg=str(r1))
        r2 = configure_agents(["all"], home_dir=fake_home)
        self.assertTrue(r2["ok"], msg=str(r2))
        codex_toml = fake_home / ".codex" / "config.toml"
        self.assertTrue(tomllib is not None)
        assert tomllib is not None
        parsed = tomllib.loads(codex_toml.read_text(encoding="utf-8"))
        srv = parsed["mcp_servers"]["gemini-agent"]
        self.assertEqual(srv["env"]["PYTHONSAFEPATH"], "1")
        self.assertEqual(srv["env"]["PYTHONUTF8"], "1")
        self.assertEqual(srv["env"]["PYTHONIOENCODING"], "utf-8")
        self.assertEqual(srv["env"]["GEMINI_AGENT_CALLER_ID"], "mcp_codex")

        # 2) Native resolve-mount fails closed when account_config exists but is empty/malformed,
        #    and returns single_account_verified only when account_config is genuinely absent
        helper_exe = AXClient(AgentConfig(state_dir=self.tmp / "r5_bin_state")).ensure_invocation_binary()
        cf_json = self.tmp / "cf_single.json"
        cf_json.write_text(
            json.dumps(
                {
                    "version": 2,
                    "accounts": {
                        "k1": {
                            "userAlias": "user1",
                            "mounted": [str(self.mount_dir)],
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        bad_acct_cfg = self.tmp / "bad_account_config"
        bad_acct_cfg.write_bytes(b"\xff\xff\xff")
        base_env = os.environ.copy()
        base_env["GEMINI_AGENT_USER_ALIAS"] = ""
        base_env["GEMINI_AGENT_CONNECTED_FOLDERS_JSON"] = str(cf_json)

        env_bad = dict(base_env)
        env_bad["GEMINI_AGENT_ACCOUNT_CONFIG"] = str(bad_acct_cfg)
        res_bad = subprocess.run(
            [str(helper_exe), "resolve-mount", "--dir", str(self.proj_dir)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=15,
            env=env_bad,
        )
        self.assertEqual(res_bad.returncode, int(ExitCode.ACCOUNT_AMBIGUOUS), msg=res_bad.stdout)
        body_bad = json.loads(res_bad.stdout.strip())
        self.assertEqual(body_bad["account_state"], "ambiguous_or_missing")

        missing_acct_cfg = self.tmp / "nonexistent_account_config"
        env_miss = dict(base_env)
        env_miss["GEMINI_AGENT_ACCOUNT_CONFIG"] = str(missing_acct_cfg)
        res_miss = subprocess.run(
            [str(helper_exe), "resolve-mount", "--dir", str(self.proj_dir)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=15,
            env=env_miss,
        )
        self.assertEqual(res_miss.returncode, 0, msg=res_miss.stdout)
        body_miss = json.loads(res_miss.stdout.strip())
        self.assertEqual(body_miss["account_state"], "single_account_verified")

        # 3) Hidden/minimized main window must NOT emit misleading "Expand the left sidebar" guidance
        ck_hidden = build_capabilities_checklist(
            {
                "sqlite": {"ok": True},
                "swiftc": {"ok": True},
                "ax_helper": {
                    "ok": True,
                    "trusted": True,
                    "gemini_installed": True,
                    "gemini_running": True,
                    "main_window_available": False,
                    "sidebar_visible": False,
                    "account_state": "resolved",
                    "connected_folders": [str(self.mount_dir)],
                },
            },
            {"circuit_open": False},
        )
        self.assertFalse(ck_hidden["ready"])
        self.assertEqual(ck_hidden["checks"]["gemini_app"], "no_main_window")
        self.assertEqual(ck_hidden["checks"]["sidebar"], "unknown")
        self.assertTrue(any("Restore the Gemini main window" in s for s in ck_hidden["next_steps"]))
        self.assertFalse(any("Expand the left sidebar" in s for s in ck_hidden["next_steps"]))


if __name__ == "__main__":
    unittest.main()
