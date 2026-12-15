"""Magpie 双栖插件（Tools 插件入口 + Library/Claude 插件清单 + 跨目录桥接）专项回归测试。"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from gemini_agent import ax_client
from gemini_agent.config import AgentConfig, GuardrailConfig
from gemini_agent.daemon import DaemonClient, SupervisorDaemon
from gemini_agent.models import ExitCode, TaskState
from gemini_agent.plugin_bridge import SUPPORTED_BRIDGE_TOOLS, execute_bridge_request, normalize_caller_id
from gemini_agent.scheduler import TaskScheduler

from tests.test_scheduler_daemon_mcp import FakeAXClient

REPO_ROOT = Path(__file__).resolve().parent.parent


class TestMagpiePluginPackagingSync(unittest.TestCase):
    def test_manifests_and_files_whitelist_complete_and_sanitized(self) -> None:
        pkg = json.loads((REPO_ROOT / "package.json").read_text(encoding="utf-8"))
        self.assertEqual(pkg["type"], "module")
        self.assertEqual(pkg["main"], "./index.mjs")
        self.assertEqual(pkg["exports"]["."], "./index.mjs")
        self.assertTrue(pkg["magpie"]["icon"].startswith("data:image/svg+xml;base64,"))
        for req_entry in ("index.mjs", "magpie_plugin", "gemini_agent", "native", "scripts", "skills", "agents", ".claude-plugin", ".mcp.json", "LICENSE"):
            self.assertIn(req_entry, pkg["files"])
            self.assertTrue((REPO_ROOT / req_entry).exists(), f"missing {req_entry}")

        c_plugin = json.loads((REPO_ROOT / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(c_plugin["name"], "gemini-agent")
        c_market = json.loads((REPO_ROOT / ".claude-plugin" / "marketplace.json").read_text(encoding="utf-8"))
        self.assertEqual(c_market["plugins"][0]["source"], "./")
        mcp_json = json.loads((REPO_ROOT / ".mcp.json").read_text(encoding="utf-8"))
        self.assertIn("${CLAUDE_PLUGIN_ROOT}/scripts/mcp_entry.sh", mcp_json["mcpServers"]["gemini-agent"]["args"])
        self.assertTrue(os.access(REPO_ROOT / "scripts" / "mcp_entry.sh", os.X_OK))

        # 确保可分发清单、技能与子代理定义绝不含本机私人用户名或本地私有路径
        for rel in (
            "package.json",
            "index.mjs",
            "magpie_plugin/bridge.mjs",
            ".claude-plugin/plugin.json",
            ".claude-plugin/marketplace.json",
            ".mcp.json",
            "scripts/mcp_entry.sh",
            "skills/gemini-app-subagent/SKILL.md",
            "agents/gemini-worker.md",
        ):
            txt = (REPO_ROOT / rel).read_text(encoding="utf-8")
            self.assertNotIn("/Users/", txt, f"Found /Users/ path in {rel}")
            self.assertNotIn("gmail.com", txt.lower(), f"Found personal email domain in {rel}")

    def test_mcp_entry_shell_starts_and_replies_jsonrpc_from_any_cwd(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="ga-entry-test-", dir="/tmp"))
        try:
            proc = subprocess.run(
                ["bash", str(REPO_ROOT / "scripts" / "mcp_entry.sh")],
                cwd=str(tmp),
                input='{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26"}}\n{"jsonrpc":"2.0","id":2,"method":"ping"}\n',
                capture_output=True,
                text=True,
                timeout=10,
                env={
                    "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                    "HOME": str(tmp),
                    "GEMINI_AGENT_STATE_DIR": str(tmp / "state"),
                    "GEMINI_AGENT_PYTHON": sys.executable,
                },
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            lines = [json.loads(ln) for ln in proc.stdout.splitlines() if ln.strip()]
            by_id = {x["id"]: x for x in lines}
            self.assertEqual(by_id[1]["result"]["serverInfo"]["name"], "gemini-agent")
            self.assertEqual(by_id[2]["result"], {})
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_js_plugin_contract_via_node_if_available(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        script = r"""
import * as mod from "./index.mjs";
const keys = Object.keys(mod);
if (keys.length !== 1 || typeof mod.GeminiAgentTools !== "function") {
  throw new Error("unexpected exports: " + JSON.stringify(keys));
}
const hooks = await mod.GeminiAgentTools({ agent: "codex" });
if (!hooks || typeof hooks.tool !== "object") throw new Error("missing tool map");
const names = Object.keys(hooks.tool);
if (!names.length) throw new Error("empty tool map");
for (const [n, t] of Object.entries(hooks.tool)) {
  if (!/^[A-Za-z0-9_-]{1,48}$/.test(n)) throw new Error("bad tool name: " + n);
  if (typeof t.execute !== "function") throw new Error("missing execute on " + n);
  if (typeof t.description !== "string" || !t.description) throw new Error("missing description on " + n);
  if (!t.args || t.args.type !== "object") throw new Error("bad args schema on " + n);
}
console.log(JSON.stringify({ ok: true, tools: names }));
"""
        res = subprocess.run(
            [node, "--input-type=module", "-e", script],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        data = json.loads(res.stdout.strip())
        self.assertTrue(data["ok"])
        self.assertEqual(set(data["tools"]), set(SUPPORTED_BRIDGE_TOOLS))


class TestMagpiePluginBridgeAsync(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="ga-bridge-", dir="/tmp"))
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

    async def test_normalize_caller_id_and_bridge_roundtrip_with_isolation(self) -> None:
        self.assertEqual(normalize_caller_id("claude"), "magpie_claude")
        self.assertEqual(normalize_caller_id("*"), "magpie_tools")
        self.assertEqual(normalize_caller_id("   "), "magpie_tools")
        self.assertEqual(normalize_caller_id("Cursor/Agent 1"), "magpie_Cursor_Agent_1")

        cid = "sidebar.conversation.c_ffffffff66666666"
        self.scheduler.store.register_slot(
            account_alias="user1",
            conv_id=cid,
            canonical_mount=str(self.mount),
            canonical_project=str(self.proj),
        )

        cap_res, cap_err = await execute_bridge_request(
            {"tool": "capabilities", "arguments": {}, "caller_id": "claude"},
            config=self.cfg,
            daemon_client=self.client,
        )
        self.assertFalse(cap_err)
        self.assertTrue(cap_res["ok"])
        self.assertEqual(cap_res["caller_id"], "magpie_claude")

        sub_res, sub_err = await execute_bridge_request(
            {"tool": "submit", "arguments": {"dir": str(self.proj), "brief_text": "hello magpie"}, "caller_id": "claude"},
            config=self.cfg,
            daemon_client=self.client,
        )
        self.assertFalse(sub_err)
        self.assertTrue(sub_res["ok"])
        tid = sub_res["task_id"]

        # 跨调用者隔离：codex 不能读取 claude 提交的任务
        forbid_res, forbid_err = await execute_bridge_request(
            {"tool": "get_task", "arguments": {"task_id": tid}, "caller_id": "codex"},
            config=self.cfg,
            daemon_client=self.client,
        )
        self.assertTrue(forbid_err)
        self.assertEqual(forbid_res["code"], int(ExitCode.CALLER_FORBIDDEN))

        # 等待 claude 的任务完成并读结果快照
        rec = await self.scheduler.wait_task(tid, caller_id="magpie_claude")
        assert rec is not None
        self.assertEqual(rec.state, TaskState.COMPLETED)

        res_payload, res_err = await execute_bridge_request(
            {"tool": "get_result", "arguments": {"task_id": tid}, "caller_id": "claude"},
            config=self.cfg,
            daemon_client=self.client,
        )
        self.assertFalse(res_err)
        self.assertTrue(res_payload["ok"])
        self.assertIn(tid, res_payload["result"]["content"])

        with self.assertRaises(ValueError):
            await execute_bridge_request({"tool": "unknown_tool", "arguments": {}}, config=self.cfg, daemon_client=self.client)

        # prepare_pool 默认禁用（双端守门），需显式 allow_prepare_pool=True 才放行
        pp_denied, pp_denied_err = await execute_bridge_request(
            {"tool": "prepare_pool", "arguments": {"dir": str(self.proj), "count": 1}, "caller_id": "claude"},
            config=self.cfg,
            daemon_client=self.client,
        )
        self.assertTrue(pp_denied_err)
        self.assertFalse(pp_denied["ok"])
        self.assertEqual(pp_denied["code"], int(ExitCode.STRICT_BACKGROUND_BLOCKED))

        pp_ok, pp_ok_err = await execute_bridge_request(
            {
                "tool": "prepare_pool",
                "arguments": {"dir": str(self.proj), "count": 1},
                "caller_id": "claude",
                "allow_prepare_pool": True,
            },
            config=self.cfg,
            daemon_client=self.client,
        )
        self.assertFalse(pp_ok_err)
        self.assertTrue(pp_ok["ok"])

    def test_ax_client_readonly_stale_binary_falls_back_to_private_state_bin(self) -> None:
        ro_pkg = self.tmp / "ro_pkg"
        ro_bin_dir = ro_pkg / "bin"
        ro_bin_dir.mkdir(parents=True)
        stale_bin = ro_bin_dir / "gemini-agent-ax"
        stale_bin.write_bytes(b"stale-binary")
        stale_bin.with_suffix(".sha256").write_text("0000000000000000\n", encoding="utf-8")
        os.chmod(stale_bin, 0o555)
        os.chmod(stale_bin.with_suffix(".sha256"), 0o444)
        os.chmod(ro_bin_dir, 0o555)
        os.chmod(ro_pkg, 0o555)

        try:
            fallback_bin = self.cfg.state_dir / "bin" / "gemini-agent-ax"

            def _fake_swiftc(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
                out_idx = cmd.index("-o") + 1
                Path(cmd[out_idx]).write_bytes(b"compiled-ok")
                return subprocess.CompletedProcess(cmd, 0, "", "")

            with (
                mock.patch.object(ax_client, "DEFAULT_HELPER_BIN", stale_bin),
                mock.patch.object(ax_client, "compute_native_source_digest", return_value="freshdigest1234"),
                mock.patch.object(ax_client, "_matches_host_arch", return_value=True),
                mock.patch.object(ax_client, "_is_quarantined", return_value=False),
                mock.patch.object(shutil, "which", return_value="/usr/bin/swiftc"),
                mock.patch.object(subprocess, "run", side_effect=_fake_swiftc),
            ):
                client = ax_client.AXClient(self.cfg)
                built = client.ensure_binary()
                self.assertEqual(built, fallback_bin)
                self.assertTrue(fallback_bin.is_file())
                self.assertEqual(os.stat(fallback_bin.parent).st_mode & 0o777, 0o700)
                # 二次调用命中已编译缓存，不再触发 swiftc
                built2 = client.ensure_binary()
                self.assertEqual(built2, fallback_bin)
        finally:
            os.chmod(ro_pkg, 0o755)
            os.chmod(ro_bin_dir, 0o755)
            os.chmod(stale_bin, 0o644)
            os.chmod(stale_bin.with_suffix(".sha256"), 0o644)


if __name__ == "__main__":
    unittest.main()
