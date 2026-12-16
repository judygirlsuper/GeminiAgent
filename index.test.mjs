// Cross-platform (macOS + Linux CI) unit tests for GeminiAgent Magpie tools plugin.
// Compatible with both `bun test` (magpie-community/plugins CI) and `node --test`.
import assert from "node:assert/strict"
import { mkdtempSync, rmSync } from "node:fs"
import { tmpdir } from "node:os"
import { join } from "node:path"
import test from "node:test"
import * as mod from "./index.mjs"
import {
  CALLER_FORBIDDEN_CODE,
  GeminiAgentToolError,
  STRICT_BACKGROUND_BLOCKED_CODE,
  buildCallerId,
  checkPlatform,
  invokeBridge,
  resolveCallerIdentity,
} from "./magpie_plugin/bridge.mjs"

test("exports only plugin factory function and async-only 55s-safe tool schemas", async () => {
  const keys = Object.keys(mod)
  assert.deepEqual(keys, ["GeminiAgentTools"])
  assert.equal(typeof mod.GeminiAgentTools, "function")

  const hooks = await mod.GeminiAgentTools({ agent: "claude" })
  assert.equal(typeof hooks.tool, "object")
  const names = Object.keys(hooks.tool)
  assert.deepEqual(
    names.sort(),
    [
      "cancel",
      "capabilities",
      "get_result",
      "get_task",
      "manage_pool",
      "prepare_pool",
      "status",
      "submit",
      "submit_followup",
    ],
  )
  // Long-blocking sync wrappers must NOT be exposed to Magpie tools (55s ToolTimeout).
  assert.equal("dispatch" in hooks.tool, false)
  assert.equal("followup" in hooks.tool, false)
  assert.equal("rename_slot" in hooks.tool, false)

  for (const [name, tool] of Object.entries(hooks.tool)) {
    assert.match(name, /^[A-Za-z0-9_-]{1,48}$/)
    assert.equal(typeof tool.description, "string")
    assert.ok(tool.description.length > 10)
    assert.equal(typeof tool.execute, "function")
    assert.equal(tool.args?.type, "object")
  }
  assert.match(hooks.tool.submit.description, /Never place API keys/i)
  assert.match(hooks.tool.submit.description, /all_busy/i)
  assert.match(hooks.tool.submit.description, /host_app/i)
  assert.match(hooks.tool.submit.description, /wait_seconds/i)
  assert.equal(hooks.tool.submit.args?.properties?.wait_seconds?.type, "number")
  assert.match(hooks.tool.submit_followup.description, /reusing/i)
  assert.equal(hooks.tool.submit_followup.args?.properties?.wait_seconds?.type, "number")
  assert.match(hooks.tool.get_task.description, /waiting_approval/i)
  assert.match(hooks.tool.get_task.description, /wait_seconds/i)
  assert.equal(hooks.tool.get_task.args?.properties?.wait_seconds?.type, "number")
  assert.match(hooks.tool.get_result.description, /include_patch=true/i)
  assert.match(hooks.tool.capabilities.description, /next_steps/i)
  assert.match(hooks.tool.capabilities.description, /slots_summary/i)
  assert.match(hooks.tool.prepare_pool.description, /without looping/i)
  assert.match(hooks.tool.manage_pool.description, /reset_circuit/i)
  assert.deepEqual(hooks.tool.manage_pool.args?.properties?.action?.enum, [
    "list",
    "unquarantine",
    "reset_circuit",
    "rename_slot",
  ])
  assert.match(hooks.tool.status.description, /recent_terminal_tasks/i)
  assert.equal(hooks.tool.prepare_pool.args?.properties?.name?.type, "string")
})

test("prepare_pool and manage_pool(rename_slot) disabled throw GeminiAgentToolError with code 12 (isError: true)", async () => {
  const prev = process.env.GEMINI_AGENT_ALLOW_PREPARE_POOL
  const prevAuto = process.env.GEMINI_AGENT_AUTO_PREPARE_SLOT
  delete process.env.GEMINI_AGENT_ALLOW_PREPARE_POOL
  delete process.env.GEMINI_AGENT_AUTO_PREPARE_SLOT
  try {
    const hooks = await mod.GeminiAgentTools({ agent: "codex" }, { allowPreparePool: false, autoPrepareSlot: false })
    await assert.rejects(
      async () => {
        await hooks.tool.prepare_pool.execute({ dir: "/tmp/nonexistent", count: 1 }, { agent: "codex" })
      },
      (err) => {
        assert.ok(err instanceof GeminiAgentToolError)
        assert.equal(err.code, STRICT_BACKGROUND_BLOCKED_CODE)
        assert.equal(err.code, 12)
        assert.match(err.message, /allowPreparePool=true/)
        assert.match(err.message, /PYTHONPATH=.*python3 -m gemini_agent\.cli/)
        return true
      },
    )
    await assert.rejects(
      async () => {
        await hooks.tool.manage_pool.execute(
          { action: "rename_slot", conv_id: "sidebar.conversation.c_demo", name: "New" },
          { agent: "codex" },
        )
      },
      (err) => {
        assert.ok(err instanceof GeminiAgentToolError)
        assert.equal(err.code, 12)
        assert.match(err.message, /allowPreparePool=true/)
        return true
      },
    )
    // Even when autoPrepareSlot=true, rename_slot remains strictly gated on allowPreparePool=true.
    const hooksAutoOnly = await mod.GeminiAgentTools(
      { agent: "codex" },
      { allowPreparePool: false, autoPrepareSlot: true },
    )
    await assert.rejects(
      async () => {
        await hooksAutoOnly.tool.manage_pool.execute(
          { action: "rename_slot", conv_id: "sidebar.conversation.c_demo", name: "New" },
          { agent: "codex" },
        )
      },
      (err) => {
        assert.ok(err instanceof GeminiAgentToolError)
        assert.equal(err.code, 12)
        return true
      },
    )
  } finally {
    if (prev !== undefined) process.env.GEMINI_AGENT_ALLOW_PREPARE_POOL = prev
    if (prevAuto !== undefined) process.env.GEMINI_AGENT_AUTO_PREPARE_SLOT = prevAuto
  }
})

test("buildCallerId isolates callers and rejects wildcards", () => {
  const opts = { ignoreEnv: true }
  assert.equal(buildCallerId({ agent: "claude" }, {}, opts), "magpie_claude")
  assert.equal(buildCallerId({ agent: "*" }, {}, opts), "magpie_tools")
  assert.equal(buildCallerId({}, { agent: "  " }, opts), "magpie_tools")
  assert.equal(buildCallerId({ agent: "Cursor/Agent 1" }, {}, opts), "magpie_Cursor_Agent_1")
})

test("resolveCallerIdentity uses explicit agent/client, hashed session/directory, env, or marks shared_default non-isolated", () => {
  const opts = { ignoreEnv: true }

  // 1. Explicit agent / client / caller fields
  const byAgent = resolveCallerIdentity({ agent: "claude" }, { sessionID: "sess-1" }, opts)
  assert.deepEqual(byAgent, { callerId: "magpie_claude", source: "agent", isolated: true })

  const byClient = resolveCallerIdentity({ clientName: "Codex CLI" }, {}, opts)
  assert.deepEqual(byClient, { callerId: "magpie_Codex_CLI", source: "agent", isolated: true })

  const byPluginCaller = resolveCallerIdentity({}, { caller: "cursor" }, opts)
  assert.deepEqual(byPluginCaller, { callerId: "magpie_cursor", source: "agent", isolated: true })

  // 2. Session ID fallback (hashed, deterministic, isolates distinct sessions)
  const bySessA = resolveCallerIdentity({ sessionID: "sess-alpha" }, {}, opts)
  const bySessB = resolveCallerIdentity({ sessionId: "sess-beta" }, {}, opts)
  assert.equal(bySessA.source, "session")
  assert.equal(bySessA.isolated, true)
  assert.match(bySessA.callerId, /^magpie_sess_[a-f0-9]{16}$/)
  assert.notEqual(bySessA.callerId, bySessB.callerId)

  // 3. Directory/worktree fallback (hashed so raw local paths never leak)
  const byDir = resolveCallerIdentity({}, { directory: "/tmp/workspace-alpha" }, opts)
  assert.equal(byDir.source, "directory")
  assert.equal(byDir.isolated, true)
  assert.match(byDir.callerId, /^magpie_dir_[a-f0-9]{16}$/)
  assert.equal(byDir.callerId.includes("workspace-alpha"), false)

  // 4. Environment override when enabled
  const prevEnv = process.env.GEMINI_AGENT_CALLER_ID
  process.env.GEMINI_AGENT_CALLER_ID = "custom-runner"
  try {
    const byEnv = resolveCallerIdentity({}, {})
    assert.deepEqual(byEnv, { callerId: "magpie_custom-runner", source: "env", isolated: true })
  } finally {
    if (prevEnv === undefined) delete process.env.GEMINI_AGENT_CALLER_ID
    else process.env.GEMINI_AGENT_CALLER_ID = prevEnv
  }

  // 5. Fallback to shared default is explicitly marked non-isolated
  const fallback = resolveCallerIdentity({}, {}, opts)
  assert.deepEqual(fallback, { callerId: "magpie_tools", source: "shared_default", isolated: false })
})

test("requireCallerIdentity fails closed with code 24 for unidentified callers across all tools", async () => {
  const prevCaller = process.env.GEMINI_AGENT_CALLER_ID
  const prevReq = process.env.GEMINI_AGENT_REQUIRE_CALLER_ID
  delete process.env.GEMINI_AGENT_CALLER_ID
  delete process.env.GEMINI_AGENT_REQUIRE_CALLER_ID
  try {
    const hooks = await mod.GeminiAgentTools({}, { requireCallerIdentity: true })
    for (const [toolName, args] of [
      ["status", {}],
      ["get_result", { task_id: "t_demo" }],
      ["cancel", { task_id: "t_demo" }],
      ["submit", { dir: "/tmp/demo", brief_text: "hello" }],
    ]) {
      await assert.rejects(
        async () => {
          await hooks.tool[toolName].execute(args, {})
        },
        (err) => {
          assert.ok(err instanceof GeminiAgentToolError)
          assert.equal(err.code, CALLER_FORBIDDEN_CODE)
          assert.equal(err.code, 24)
          assert.match(err.message, /requireCallerIdentity=true/)
          return true
        },
      )
    }
  } finally {
    if (prevCaller !== undefined) process.env.GEMINI_AGENT_CALLER_ID = prevCaller
    if (prevReq !== undefined) process.env.GEMINI_AGENT_REQUIRE_CALLER_ID = prevReq
  }
})

test("bridge annotates caller_isolation and warns when falling back to shared_default", async () => {
  const tmpState = mkdtempSync(join(tmpdir(), "ga-js-iso-"))
  const prevState = process.env.GEMINI_AGENT_STATE_DIR
  process.env.GEMINI_AGENT_STATE_DIR = tmpState
  try {
    const sharedRes = await invokeBridge(
      "manage_pool",
      { action: "list" },
      {},
      {},
      { platform: "darwin", ignoreCallerEnv: true },
    )
    assert.equal(sharedRes.caller_isolation, "shared_default")
    assert.match(sharedRes.caller_isolation_warning, /NOT isolated/)

    const isolatedRes = await invokeBridge(
      "manage_pool",
      { action: "list" },
      { sessionID: "sess-isolated-1" },
      {},
      { platform: "darwin", ignoreCallerEnv: true, requireCallerIdentity: true },
    )
    assert.equal(isolatedRes.caller_isolation, "session")
    assert.equal(isolatedRes.caller_isolation_warning, undefined)
  } finally {
    if (prevState === undefined) delete process.env.GEMINI_AGENT_STATE_DIR
    else process.env.GEMINI_AGENT_STATE_DIR = prevState
    rmSync(tmpState, { recursive: true, force: true })
  }
})

test("non-macOS platforms throw GeminiAgentToolError without spawning python", async () => {
  assert.equal(checkPlatform("darwin"), null)
  const linuxErr = checkPlatform("linux")
  assert.equal(linuxErr.ok, false)
  assert.match(linuxErr.error, /macOS/)

  await assert.rejects(
    async () => {
      await invokeBridge("capabilities", {}, { agent: "ci" }, {}, { platform: "linux" })
    },
    (err) => {
      assert.ok(err instanceof GeminiAgentToolError)
      assert.match(err.message, /macOS/)
      return true
    },
  )
})

test("bridge surfaces python tool failures as thrown errors and honors AbortSignal", async () => {
  // Pre-aborted signal rejects immediately without spawning a lingering job.
  const ac = new AbortController()
  ac.abort()
  await assert.rejects(
    async () => {
      await invokeBridge("capabilities", {}, { agent: "ci", abort: ac.signal }, {}, { platform: "darwin" })
    },
    /aborted/i,
  )

  // Invalid tool argument returned by plugin_bridge.py must throw GeminiAgentToolError (so Magpie sets isError: true).
  const tmpState = mkdtempSync(join(tmpdir(), "ga-js-bridge-"))
  const prevState = process.env.GEMINI_AGENT_STATE_DIR
  process.env.GEMINI_AGENT_STATE_DIR = tmpState
  try {
    await assert.rejects(
      async () => {
        await invokeBridge("submit", { dir: "", brief_text: "" }, { agent: "ci" }, {}, { platform: "darwin" })
      },
      (err) => {
        assert.ok(err instanceof Error)
        assert.match(err.message, /dir|brief_text|ok":false/i)
        return true
      },
    )
  } finally {
    if (prevState === undefined) delete process.env.GEMINI_AGENT_STATE_DIR
    else process.env.GEMINI_AGENT_STATE_DIR = prevState
    rmSync(tmpState, { recursive: true, force: true })
  }
})
