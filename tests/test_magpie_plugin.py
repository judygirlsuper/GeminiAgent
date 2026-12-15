"""Magpie 插件（55s 异步契约 + 私有 state_dir 编译 + 只读免拉起常驻 + 空闲自动退出 + 可选 setup_agent 解耦）回归测试。"""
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
from unittest import mock

from gemini_agent import ax_client, cli
from gemini_agent.config import AgentConfig, GuardrailConfig
from gemini_agent.daemon import DaemonClient, SupervisorDaemon
from gemini_agent.mcp_server import AsyncMcpServer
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
        for req_entry in ("index.mjs", "magpie_plugin", "gemini_agent", "native", "README.md", "LICENSE"):
            self.assertIn(req_entry, pkg["files"])
            self.assertTrue((REPO_ROOT / req_entry).exists(), f"missing {req_entry}")

        # npm / Magpie tools 包严禁夹带其他 Agent 配置修改器或非 Magpie 打包膨胀物
        self.assertIn("!gemini_agent/setup_agent.py", pkg["files"])
        for bloat in (".claude-plugin", ".mcp.json", "skills", "agents", "scripts", "pyproject.toml"):
            self.assertNotIn(bloat, pkg["files"])

        # 主仓若保留 Claude / Library 插件清单（供 GitHub Library 导入），继续核验其完整性与零隐私泄露
        if (REPO_ROOT / ".claude-plugin" / "plugin.json").is_file():
            c_plugin = json.loads((REPO_ROOT / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
            self.assertEqual(c_plugin["name"], "gemini-agent")
            c_market = json.loads((REPO_ROOT / ".claude-plugin" / "marketplace.json").read_text(encoding="utf-8"))
            self.assertEqual(c_market["plugins"][0]["source"], "./")
            mcp_json = json.loads((REPO_ROOT / ".mcp.json").read_text(encoding="utf-8"))
            self.assertIn("${CLAUDE_PLUGIN_ROOT}/scripts/mcp_entry.sh", mcp_json["mcpServers"]["gemini-agent"]["args"])
            self.assertTrue(os.access(REPO_ROOT / "scripts" / "mcp_entry.sh", os.X_OK))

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
            target = REPO_ROOT / rel
            if target.is_file():
                txt = target.read_text(encoding="utf-8")
                self.assertNotIn("/Users/", txt, f"Found /Users/ path in {rel}")
                self.assertNotIn("gmail.com", txt.lower(), f"Found personal email domain in {rel}")

    def test_cli_works_cleanly_when_setup_agent_module_is_absent(self) -> None:
        with mock.patch.object(cli, "_configure_agents", None):
            parser = cli.build_parser()
            ns = parser.parse_args(["doctor", "--json"])
            self.assertEqual(ns.command, "doctor")
            with self.assertRaises(SystemExit):
                parser.parse_args(["setup-agent", "--agent", "claude"])

    def test_mcp_entry_shell_starts_and_replies_jsonrpc_from_any_cwd(self) -> None:
        entry_sh = REPO_ROOT / "scripts" / "mcp_entry.sh"
        if not entry_sh.is_file():
            self.skipTest("scripts/mcp_entry.sh not present in trimmed package")
        tmp = Path(tempfile.mkdtemp(prefix="ga-entry-test-", dir="/tmp"))
        try:
            proc = subprocess.run(
                ["bash", str(entry_sh)],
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
        self.assertNotIn("dispatch", data["tools"])
        self.assertNotIn("followup", data["tools"])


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

        # 超过 55s 风险的同步工具 dispatch / followup 已在 Magpie 桥接层硬拒
        for blocked_sync in ("dispatch", "followup", "unknown_tool"):
            with self.assertRaises(ValueError):
                await execute_bridge_request({"tool": blocked_sync, "arguments": {}}, config=self.cfg, daemon_client=self.client)

        # prepare_pool 默认禁用（双端守门，统一错误码 12），需显式 allow_prepare_pool=True 才放行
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

    def test_ax_client_compiles_strictly_inside_private_state_dir(self) -> None:
        writable_pkg_bin = self.tmp / "writable_pkg" / "bin" / "gemini-agent-ax"
        writable_pkg_bin.parent.mkdir(parents=True)
        expected_bin = self.cfg.state_dir / "bin" / "gemini-agent-ax"
        expected_cache = self.cfg.state_dir / "swift-module-cache"
        captured_cmds: list[list[str]] = []

        def _fake_swiftc(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
            captured_cmds.append(list(cmd))
            out_idx = cmd.index("-o") + 1
            Path(cmd[out_idx]).write_bytes(b"compiled-ok")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with (
            mock.patch.object(ax_client, "DEFAULT_HELPER_BIN", writable_pkg_bin),
            mock.patch.object(ax_client, "compute_native_source_digest", return_value="freshdigest1234"),
            mock.patch.object(ax_client, "_matches_host_arch", return_value=True),
            mock.patch.object(ax_client, "_is_quarantined", return_value=False),
            mock.patch.object(shutil, "which", return_value="/usr/bin/swiftc"),
            mock.patch.object(subprocess, "run", side_effect=_fake_swiftc),
        ):
            client = ax_client.AXClient(self.cfg)
            built = client.ensure_binary()
            self.assertEqual(built, expected_bin)
            self.assertFalse(writable_pkg_bin.exists(), "must never write binary into package directory")
            self.assertTrue(expected_bin.is_file())
            self.assertEqual(os.stat(expected_bin.parent).st_mode & 0o777, 0o700)
            self.assertEqual(os.stat(expected_cache).st_mode & 0o777, 0o700)

            self.assertEqual(len(captured_cmds), 1)
            cache_idx = captured_cmds[0].index("-module-cache-path") + 1
            self.assertEqual(Path(captured_cmds[0][cache_idx]), expected_cache)

            # 二次调用命中 state_dir 缓存，不重复调用 swiftc
            built2 = client.ensure_binary()
            self.assertEqual(built2, expected_bin)
            self.assertEqual(len(captured_cmds), 1)

    async def test_capabilities_never_spawns_daemon_and_daemon_exits_on_idle(self) -> None:
        # 1) 在全新未启动 Daemon 的 state_dir 上调用所有只读工具（status / get_task / get_result / capabilities），
        #    绝不能拉起常驻 daemon.sock；且 capabilities 返回 slots_summary 与 slots_by_state
        fresh_state = self.tmp / "fresh_no_daemon_state"
        fresh_cfg = AgentConfig(
            state_dir=fresh_state,
            guardrails=self.cfg.guardrails,
            diagnostic_log_dir=self.tmp / "empty_logs",
            chatinfo_cache_root=self.tmp / "empty_cache",
            app_settings_store=self.tmp / "missing_settings.store",
            local_mcp_store=self.tmp / "missing_local_mcp.store",
            daemon_idle_timeout_sec=0.25,
        )
        fake_ax = FakeAXClient(str(self.mount))
        mcp = AsyncMcpServer(fresh_cfg, caller_id="mcp_probe")

        st_empty = await mcp._call_tool("status", {"all": True})
        self.assertFalse(st_empty["isError"])
        self.assertEqual(json.loads(st_empty["content"][0]["text"])["tasks"], [])
        self.assertFalse(fresh_cfg.socket_path.exists(), "status must not spawn persistent daemon")

        gt_miss = await mcp._call_tool("get_task", {"task_id": "task_nonexistent"})
        self.assertTrue(gt_miss["isError"])
        self.assertFalse(fresh_cfg.socket_path.exists(), "get_task must not spawn persistent daemon")

        gr_miss = await mcp._call_tool("get_result", {"task_id": "task_nonexistent"})
        self.assertTrue(gr_miss["isError"])
        self.assertFalse(fresh_cfg.socket_path.exists(), "get_result must not spawn persistent daemon")

        # 写入 2 个槽位（1 个 available、1 个 quarantined），验证无 Daemon 时 capabilities 仍只读返回槽位池概要
        from gemini_agent.models import SlotState
        from gemini_agent.store import StateStore

        ro_store = StateStore(fresh_cfg.db_path)
        ro_store.register_slot(
            account_alias="user1",
            conv_id="sidebar.conversation.c_slot_ok_1",
            canonical_mount=str(self.mount),
            canonical_project=str(self.proj),
            state=SlotState.AVAILABLE,
            display_name="[GA] proj",
        )
        ro_store.register_slot(
            account_alias="user1",
            conv_id="sidebar.conversation.c_slot_bad_2",
            canonical_mount=str(self.mount),
            canonical_project=str(self.proj),
            state=SlotState.QUARANTINED,
            display_name="[GA] proj #2",
        )
        with ro_store._write_tx() as conn:
            conn.execute(
                "UPDATE slots SET quarantine_reason = ? WHERE account_alias = ? AND conv_id = ?",
                ("stop_timeout", "user1", "sidebar.conversation.c_slot_bad_2"),
            )

        with mock.patch("gemini_agent.scheduler.AXClient", return_value=fake_ax):
            res = await mcp._call_tool("capabilities", {})
            self.assertFalse(res["isError"])
            body = json.loads(res["content"][0]["text"])
            self.assertTrue(body["ok"])
            doc = body["doctor"]
            self.assertEqual(doc["slots_count"], 2)
            self.assertEqual(doc["slots_by_state"], {"available": 1, "quarantined": 1})
            by_cid = {s["conv_id"]: s for s in doc["slots_summary"]}
            self.assertEqual(by_cid["sidebar.conversation.c_slot_ok_1"]["display_name"], "[GA] proj")
            self.assertEqual(by_cid["sidebar.conversation.c_slot_bad_2"]["quarantine_reason"], "stop_timeout")
            self.assertFalse(fresh_cfg.socket_path.exists(), "capabilities must not spawn persistent daemon")

        # 验证报错提示中附带的 CLI 命令自动包含动态 PYTHONPATH 且包含 python3 -m gemini_agent.cli
        no_slot_proj = self.mount / "empty_proj"
        no_slot_proj.mkdir()
        sub_no_slot = await self.client.call(
            "submit",
            {"project_dir": str(no_slot_proj), "brief_text": "probe", "caller_id": "agentA"},
            auto_start=False,
        )
        self.assertFalse(sub_no_slot["ok"])
        self.assertIn("PYTHONPATH=", sub_no_slot["error"])
        self.assertIn("python3 -m gemini_agent.cli", sub_no_slot["error"])
        self.assertIn("allowPreparePool=true", sub_no_slot["error"])

        from gemini_agent.plugin_bridge import PREPARE_POOL_DISABLED_MSG
        self.assertIn("PYTHONPATH=", PREPARE_POOL_DISABLED_MSG)
        self.assertIn("python3 -m gemini_agent.cli", PREPARE_POOL_DISABLED_MSG)

        # 1.5) Daemon 未运行时 submit 若在预检阶段失败（如缺少辅助功能权限 / no_slots），绝不能拉起常驻守护进程，也不得入队虚假 queued 任务
        untrusted_ax = FakeAXClient(str(self.mount))
        untrusted_ax.check = lambda: (  # type: ignore[method-assign]
            int(ExitCode.MISSING_ACCESSIBILITY),
            {"ok": False, "code": int(ExitCode.MISSING_ACCESSIBILITY), "trusted": False, "host_app": "Magpie.app", "error": "缺少 macOS 辅助功能权限"},
        )
        with mock.patch("gemini_agent.ax_client.AXClient", return_value=untrusted_ax):
            sub_untrusted = await mcp._call_tool("submit", {"dir": str(self.proj), "brief_text": "check"})
            self.assertTrue(sub_untrusted["isError"])
            body_u = json.loads(sub_untrusted["content"][0]["text"])
            self.assertEqual(body_u["code"], int(ExitCode.MISSING_ACCESSIBILITY))
            self.assertEqual(body_u["host_app"], "Magpie.app")
            self.assertFalse(fresh_cfg.socket_path.exists(), "failed submit preflight must not spawn daemon")

        with mock.patch("gemini_agent.ax_client.AXClient", return_value=fake_ax):
            sub_noslot = await mcp._call_tool("submit", {"dir": str(no_slot_proj), "brief_text": "check"})
            self.assertTrue(sub_noslot["isError"])
            body_ns = json.loads(sub_noslot["content"][0]["text"])
            self.assertEqual(body_ns["code"], int(ExitCode.UNMOUNTED_OR_NO_SLOT))
            self.assertEqual(body_ns["slot_status"], "no_slots")
            self.assertFalse(fresh_cfg.socket_path.exists(), "no_slots preflight must not spawn daemon")

        # 1.6) status(all=false) 无活动任务时附带 recent_terminal_tasks
        with ro_store._write_tx() as conn:
            conn.execute(
                """
                INSERT INTO tasks (
                    task_id, attempt_id, caller_id, account_alias, canonical_mount, canonical_project,
                    conv_id, state, exit_code, error, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                ("task_recent_fail_1", "att_1", "mcp_probe", "user1", str(self.mount), str(self.proj), "c1", TaskState.FAILED.value, 10, "fast_fail", 9999999999.0),
            )
        st_recent = await mcp._call_tool("status", {"all": False})
        self.assertFalse(st_recent["isError"])
        body_sr = json.loads(st_recent["content"][0]["text"])
        self.assertEqual(body_sr["tasks"], [])
        self.assertEqual(len(body_sr["recent_terminal_tasks"]), 1)
        self.assertEqual(body_sr["recent_terminal_tasks"][0]["task_id"], "task_recent_fail_1")
        self.assertEqual(body_sr["recent_terminal_tasks"][0]["exit_code"], 10)

        # 2) Daemon 启动后无活跃任务满 daemon_idle_timeout_sec 自动优雅退出并清理 socket
        idle_sched = TaskScheduler(fresh_cfg, ax_client=fake_ax)  # type: ignore[arg-type]
        idle_daemon = SupervisorDaemon(fresh_cfg, scheduler=idle_sched)
        serve_task = asyncio.create_task(idle_daemon.serve_forever())
        try:
            for _ in range(30):
                if fresh_cfg.socket_path.exists():
                    break
                await asyncio.sleep(0.02)
            self.assertTrue(fresh_cfg.socket_path.exists())
            await asyncio.wait_for(serve_task, timeout=2.5)
            self.assertFalse(fresh_cfg.socket_path.exists())
        finally:
            if not serve_task.done():
                await idle_daemon.stop()
                serve_task.cancel()

    async def test_cold_build_missing_swiftc_and_compile_error_fail_fast(self) -> None:
        """缺少 swiftc 或后台编译报错时必须毫秒级返回真实错误，绝不傻等 35s 谎报仍在编译。"""
        cold_state = self.tmp / "cold_build_fail_state"
        cold_cfg = AgentConfig(
            state_dir=cold_state,
            guardrails=self.cfg.guardrails,
            diagnostic_log_dir=self.tmp / "empty_logs",
            chatinfo_cache_root=self.tmp / "empty_cache",
            app_settings_store=self.tmp / "missing_settings.store",
            local_mcp_store=self.tmp / "missing_local_mcp.store",
        )
        t0 = asyncio.get_running_loop().time()
        with mock.patch.object(shutil, "which", return_value=None):
            payload, is_err = await execute_bridge_request(
                {"tool": "capabilities", "arguments": {}, "caller_id": "claude"},
                config=cold_cfg,
            )
        elapsed = asyncio.get_running_loop().time() - t0
        self.assertTrue(is_err)
        self.assertEqual(payload["code"], int(ExitCode.HELPER_BUILD_OR_EXEC_ERROR))
        self.assertEqual(payload["reason"], "missing_swiftc")
        self.assertFalse(payload["building_native_helper"])
        self.assertIn("xcode-select --install", payload["error"])
        self.assertLess(elapsed, 3.0)

        # 模拟后台编译异步写入 failed 状态，轮询循环立即中止并透出真实编译错误
        cold_state2 = self.tmp / "cold_build_err_state"
        cold_cfg2 = AgentConfig(
            state_dir=cold_state2,
            guardrails=self.cfg.guardrails,
            diagnostic_log_dir=self.tmp / "empty_logs",
            chatinfo_cache_root=self.tmp / "empty_cache",
            app_settings_store=self.tmp / "missing_settings.store",
            local_mcp_store=self.tmp / "missing_local_mcp.store",
        )
        ax2 = ax_client.AXClient(cold_cfg2)

        def _fake_spawn_then_fail(_self: ax_client.AXClient) -> dict[str, object]:
            _self._write_build_status("failed", reason="compile_failed", error="swiftc: mock SDK error")
            return {"started": True, "ready": False, "pid": os.getpid()}

        t1 = asyncio.get_running_loop().time()
        with mock.patch.object(ax_client.AXClient, "spawn_background_build", _fake_spawn_then_fail):
            payload2, is_err2 = await execute_bridge_request(
                {"tool": "capabilities", "arguments": {}, "caller_id": "claude"},
                config=cold_cfg2,
            )
        elapsed2 = asyncio.get_running_loop().time() - t1
        self.assertTrue(is_err2)
        self.assertEqual(payload2["reason"], "compile_failed")
        self.assertIn("mock SDK error", payload2["error"])
        self.assertLess(elapsed2, 3.0)
        self.assertIsNotNone(ax2.read_build_status())

    async def test_wait_seconds_inline_completion_and_async_fallback(self) -> None:
        """submit(wait_seconds) 短任务一步直返结果；长任务满窗口优雅降级异步；get_task(wait_seconds) 支持长轮询。"""
        cid = "sidebar.conversation.c_waitdemo11111111"
        self.scheduler.store.register_slot(
            account_alias="user1",
            conv_id=cid,
            canonical_mount=str(self.mount),
            canonical_project=str(self.proj),
            display_name="[GA] proj",
        )

        # 1) 短任务：wait_seconds=5 内完成，一步拿到 completed + 内联 result
        sub_inline, err_inline = await execute_bridge_request(
            {
                "tool": "submit",
                "arguments": {"dir": str(self.proj), "brief_text": "fast inline", "wait_seconds": 5},
                "caller_id": "claude",
            },
            config=self.cfg,
            daemon_client=self.client,
        )
        self.assertFalse(err_inline, sub_inline)
        self.assertTrue(sub_inline["ok"])
        self.assertTrue(sub_inline["completed"])
        self.assertEqual(sub_inline["state"], TaskState.COMPLETED.value)
        self.assertIn(sub_inline["task_id"], sub_inline["result"]["content"])

        # 2) 长任务：write_delay_sec=0.8 时 wait_seconds=0.2 满窗口仍运行，优雅返回 ok=True, completed=False, task_id
        prev_delay = self.fake_ax.write_delay_sec
        self.fake_ax.write_delay_sec = 0.8
        try:
            sub_slow, err_slow = await execute_bridge_request(
                {
                    "tool": "submit",
                    "arguments": {"dir": str(self.proj), "brief_text": "slow task", "wait_seconds": 0.2},
                    "caller_id": "claude",
                },
                config=self.cfg,
                daemon_client=self.client,
            )
            self.assertFalse(err_slow, sub_slow)
            self.assertTrue(sub_slow["ok"])
            self.assertFalse(sub_slow["completed"])
            tid_slow = sub_slow["task_id"]
            self.assertTrue(tid_slow)

            # 用 get_task(wait_seconds=5) 长轮询等到完成并标记 result_ready=True
            gt_done, err_gt = await execute_bridge_request(
                {"tool": "get_task", "arguments": {"task_id": tid_slow, "wait_seconds": 5}, "caller_id": "claude"},
                config=self.cfg,
                daemon_client=self.client,
            )
            self.assertFalse(err_gt, gt_done)
            self.assertEqual(gt_done["task"]["state"], TaskState.COMPLETED.value)
            self.assertTrue(gt_done["result_ready"])
        finally:
            self.fake_ax.write_delay_sec = prev_delay

    async def test_auto_prepare_slot_and_manage_pool_and_checklist(self) -> None:
        """验证 autoPrepareSlot 自动补槽直通、manage_pool 全维护动作与 capabilities 行动体检卡。"""
        # 1) capabilities 返回顶层 ready / checks / next_steps / plugin_options
        cap, cap_err = await execute_bridge_request(
            {
                "tool": "capabilities",
                "arguments": {},
                "caller_id": "claude",
                "allow_prepare_pool": True,
                "auto_prepare_slot": False,
            },
            config=self.cfg,
            daemon_client=self.client,
        )
        self.assertFalse(cap_err)
        self.assertIn("ready", cap)
        self.assertIn("checks", cap)
        self.assertIn("next_steps", cap)
        self.assertTrue(cap["plugin_options"]["allow_prepare_pool"])
        self.assertFalse(cap["plugin_options"]["auto_prepare_slot"])

        # 2) autoPrepareSlot=True 对已授权但无槽的新项目自动建 1 槽并一次提交成功
        fresh_proj = self.mount / "auto_prep_proj"
        fresh_proj.mkdir()
        sub_auto, err_auto = await execute_bridge_request(
            {
                "tool": "submit",
                "arguments": {"dir": str(fresh_proj), "brief_text": "auto slot test", "wait_seconds": 5},
                "caller_id": "claude",
                "auto_prepare_slot": True,
            },
            config=self.cfg,
            daemon_client=self.client,
        )
        self.assertFalse(err_auto, sub_auto)
        self.assertTrue(sub_auto["ok"])
        self.assertTrue(sub_auto["completed"])
        self.assertIn("auto_prepared_slot", sub_auto)
        auto_cid = sub_auto["auto_prepared_slot"]["conv_id"]

        # 3) manage_pool: list -> unquarantine -> reset_circuit -> rename_slot (gated)
        lst, lst_err = await execute_bridge_request(
            {"tool": "manage_pool", "arguments": {"action": "list", "dir": str(fresh_proj)}, "caller_id": "claude"},
            config=self.cfg,
            daemon_client=self.client,
        )
        self.assertFalse(lst_err)
        self.assertEqual(lst["slots_count"], 1)
        self.assertEqual(lst["slots"][0]["conv_id"], auto_cid)

        # 将槽位设为隔离态并打开熔断器，验证 manage_pool 均可直接恢复
        from gemini_agent.models import SlotState

        with self.scheduler.store._write_tx() as conn:
            conn.execute(
                "UPDATE slots SET state = ?, quarantine_reason = ? WHERE account_alias = ? AND conv_id = ?",
                (SlotState.QUARANTINED.value, "manual_test", "user1", auto_cid),
            )
        self.scheduler.store.record_guardrail_outcome(success=False, failure_kind="test", streak_limit=1, force_open=True)
        self.assertTrue(self.scheduler.store.get_guardrail_state()["circuit_open"])

        unq, unq_err = await execute_bridge_request(
            {"tool": "manage_pool", "arguments": {"action": "unquarantine", "conv_id": auto_cid}, "caller_id": "claude"},
            config=self.cfg,
            daemon_client=self.client,
        )
        self.assertFalse(unq_err, unq)
        self.assertEqual(self.scheduler.store.get_slot("user1", auto_cid).state, SlotState.AVAILABLE)  # type: ignore[union-attr]

        rst, rst_err = await execute_bridge_request(
            {"tool": "manage_pool", "arguments": {"action": "reset_circuit"}, "caller_id": "claude"},
            config=self.cfg,
            daemon_client=self.client,
        )
        self.assertFalse(rst_err, rst)
        self.assertFalse(self.scheduler.store.get_guardrail_state()["circuit_open"])

        # rename_slot 默认拒绝 (code=12)
        ren_deny, ren_deny_err = await execute_bridge_request(
            {
                "tool": "manage_pool",
                "arguments": {"action": "rename_slot", "conv_id": auto_cid, "name": "[GA] renamed"},
                "caller_id": "claude",
            },
            config=self.cfg,
            daemon_client=self.client,
        )
        self.assertTrue(ren_deny_err)
        self.assertEqual(ren_deny["code"], int(ExitCode.STRICT_BACKGROUND_BLOCKED))

    async def test_stopped_daemon_followup_preflight_and_cancel_do_not_spawn_daemon(self) -> None:
        """守护进程未运行时：submit_followup 缺/坏 conv_id 与 cancel 查不存在任务均绝不拉起常驻进程。"""
        no_daemon_state = self.tmp / "stopped_daemon_preflight"
        nd_cfg = AgentConfig(
            state_dir=no_daemon_state,
            guardrails=self.cfg.guardrails,
            diagnostic_log_dir=self.tmp / "empty_logs",
            chatinfo_cache_root=self.tmp / "empty_cache",
            app_settings_store=self.tmp / "missing_settings.store",
            local_mcp_store=self.tmp / "missing_local_mcp.store",
        )
        mcp = AsyncMcpServer(nd_cfg, caller_id="magpie_claude")
        with mock.patch("gemini_agent.ax_client.AXClient", return_value=self.fake_ax):
            fu_err = await mcp._call_tool(
                "submit_followup",
                {"conv_id": "sidebar.conversation.c_missing", "dir": str(self.proj), "text": "follow up"},
            )
            self.assertTrue(fu_err["isError"])
            body = json.loads(fu_err["content"][0]["text"])
            self.assertEqual(body["slot_status"], "not_found")
            self.assertFalse(nd_cfg.socket_path.exists(), "invalid followup must not spawn daemon")

        c_miss = await mcp._call_tool("cancel", {"task_id": "task_does_not_exist"})
        self.assertTrue(c_miss["isError"])
        self.assertFalse(nd_cfg.socket_path.exists(), "cancel on missing task must not spawn daemon")

        # 无守护进程时 manage_pool(list/reset_circuit) 也不拉起守护进程
        mp_list, mp_err = await execute_bridge_request(
            {"tool": "manage_pool", "arguments": {"action": "list"}, "caller_id": "claude"},
            config=nd_cfg,
            daemon_client=DaemonClient(nd_cfg),
        )
        self.assertFalse(mp_err)
        self.assertEqual(mp_list["slots_count"], 0)
        self.assertFalse(nd_cfg.socket_path.exists(), "manage_pool list must not spawn daemon")


if __name__ == "__main__":
    unittest.main()
