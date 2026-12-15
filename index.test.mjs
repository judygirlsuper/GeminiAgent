// Cross-platform (macOS + Linux CI) unit tests for GeminiAgent Magpie tools plugin.
// Compatible with both `bun test` (magpie-community/plugins CI) and `node --test`.
import assert from "node:assert/strict"
import test from "node:test"
import * as mod from "./index.mjs"
import { buildCallerId, checkPlatform, invokeBridge } from "./magpie_plugin/bridge.mjs"

test("exports only plugin factory function and valid tool schemas", async () => {
  const keys = Object.keys(mod)
  assert.deepEqual(keys, ["GeminiAgentTools"])
  assert.equal(typeof mod.GeminiAgentTools, "function")

  const hooks = await mod.GeminiAgentTools({ agent: "claude" })
  assert.equal(typeof hooks.tool, "object")
  const names = Object.keys(hooks.tool)
  assert.ok(names.length >= 9)
  for (const [name, tool] of Object.entries(hooks.tool)) {
    assert.match(name, /^[A-Za-z0-9_-]{1,48}$/)
    assert.equal(typeof tool.description, "string")
    assert.ok(tool.description.length > 10)
    assert.equal(typeof tool.execute, "function")
    assert.equal(tool.args?.type, "object")
  }
  assert.match(hooks.tool.submit.description, /Never place API keys/i)
  assert.match(hooks.tool.get_task.description, /waiting_approval/i)
  assert.equal("rename_slot" in hooks.tool, false)
  assert.equal(hooks.tool.prepare_pool.args?.properties?.name?.type, "string")
})

test("prepare_pool is disabled by default to preserve strict zero-popup guarantee", async () => {
  const prev = process.env.GEMINI_AGENT_ALLOW_PREPARE_POOL
  delete process.env.GEMINI_AGENT_ALLOW_PREPARE_POOL
  try {
    const hooks = await mod.GeminiAgentTools({ agent: "codex" }, { allowPreparePool: false })
    const res = await hooks.tool.prepare_pool.execute({ dir: "/tmp/nonexistent", count: 1 }, { agent: "codex" })
    assert.equal(res.ok, false)
    assert.equal(res.code, 15)
    assert.match(res.error, /allowPreparePool=true/)
  } finally {
    if (prev !== undefined) process.env.GEMINI_AGENT_ALLOW_PREPARE_POOL = prev
  }
})

test("buildCallerId isolates callers and rejects wildcards", () => {
  assert.equal(buildCallerId({ agent: "claude" }, {}), "magpie_claude")
  assert.equal(buildCallerId({ agent: "*" }, {}), "magpie_tools")
  assert.equal(buildCallerId({}, { agent: "  " }), "magpie_tools")
  assert.equal(buildCallerId({ agent: "Cursor/Agent 1" }, {}), "magpie_Cursor_Agent_1")
})

test("non-macOS platforms fail gracefully without spawning python", async () => {
  assert.equal(checkPlatform("darwin"), null)
  const linuxErr = checkPlatform("linux")
  assert.equal(linuxErr.ok, false)
  assert.match(linuxErr.error, /macOS/)

  const res = await invokeBridge("capabilities", {}, { agent: "ci" }, {}, { platform: "linux" })
  assert.equal(res.ok, false)
  assert.match(res.error, /macOS/)
})
