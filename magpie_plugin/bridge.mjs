// Zero-dependency Node/Bun bridge for GeminiAgent Magpie plugin tools.
import { spawn } from "node:child_process"
import { createHash } from "node:crypto"
import { delimiter, dirname, resolve } from "node:path"
import { fileURLToPath } from "node:url"

const HERE = dirname(fileURLToPath(import.meta.url))
export const PACKAGE_ROOT = resolve(HERE, "..")

export const DEFAULT_MAX_BYTES = 16 * 1024 * 1024
export const STRICT_BACKGROUND_BLOCKED_CODE = 12
export const APP_UNAVAILABLE_CODE = 11
export const CALLER_FORBIDDEN_CODE = 24

const shellQuote = (s) => (/^[A-Za-z0-9_@%+=:,./-]+$/.test(s) ? s : `'${String(s).replace(/'/g, "'\\''")}'`)

export const PREPARE_POOL_DISABLED_RESULT = Object.freeze({
  ok: false,
  code: STRICT_BACKGROUND_BLOCKED_CODE,
  error:
    "prepare_pool is disabled by default to preserve strict zero-popup mode. " +
    "Enable plugin option allowPreparePool=true (or autoPrepareSlot=true) in Magpie, or run " +
    `\`PYTHONPATH=${shellQuote(PACKAGE_ROOT)} python3 -m gemini_agent.cli --json prepare-pool --project <dir> --count 1\` manually.`,
})

export const RENAME_SLOT_DISABLED_RESULT = Object.freeze({
  ok: false,
  code: STRICT_BACKGROUND_BLOCKED_CODE,
  action: "rename_slot",
  error:
    "manage_pool(action='rename_slot') opens the Gemini.app sidebar menu and is disabled by default " +
    "to preserve strict zero-popup mode. Enable plugin option allowPreparePool=true in Magpie, or run " +
    `\`PYTHONPATH=${shellQuote(PACKAGE_ROOT)} python3 -m gemini_agent.cli --json rename-slot --conv-id <conv_id> --name <new_name>\` manually.`,
})

export const CALLER_IDENTITY_REQUIRED_RESULT = Object.freeze({
  ok: false,
  code: CALLER_FORBIDDEN_CODE,
  error:
    "Caller identity is required (requireCallerIdentity=true), but the host did not provide an agent, " +
    "client, session, or workspace identifier. Refusing to fall back to the shared 'magpie_tools' caller ID " +
    "so tasks and results cannot mix across unidentified agents. Configure the host to pass caller identity, " +
    "set GEMINI_AGENT_CALLER_ID, or disable requireCallerIdentity if shared-caller mode is acceptable.",
})

const AGENT_IDENTITY_KEYS = ["agent", "agentName", "agentId", "client", "clientName", "caller"]
const SESSION_IDENTITY_KEYS = ["sessionID", "sessionId", "session_id"]
const WORKSPACE_IDENTITY_KEYS = ["directory", "worktree"]

function sanitizeCallerToken(raw) {
  const s = typeof raw === "string" ? raw.trim() : ""
  if (!s || s === "*") return ""
  const clean = s.replace(/[^A-Za-z0-9._-]/g, "_").replace(/^[._-]+|[._-]+$/g, "")
  if (!clean || clean === "*") return ""
  return clean
}

function firstRawValue(sources, keys) {
  for (const src of sources) {
    if (!src || typeof src !== "object") continue
    for (const key of keys) {
      const val = src[key]
      if (typeof val === "string") {
        const trimmed = val.trim()
        if (trimmed && trimmed !== "*") return trimmed
      }
    }
  }
  return ""
}

function hashIdentity(raw) {
  return createHash("sha256").update(raw).digest("hex").slice(0, 16)
}

export class GeminiAgentToolError extends Error {
  constructor(payload) {
    const details =
      payload && typeof payload === "object"
        ? payload
        : { ok: false, error: String(payload ?? "GeminiAgent tool failed") }
    const summary = typeof details.error === "string" && details.error.trim()
      ? details.error.trim()
      : "GeminiAgent tool failed"
    super(`${summary} | ${JSON.stringify(details)}`)
    this.name = "GeminiAgentToolError"
    this.code = details.code
    this.details = details
  }
}

export function checkPlatform(platform = process.platform) {
  if (platform !== "darwin" && platform !== "win32") {
    return {
      ok: false,
      code: APP_UNAVAILABLE_CODE,
      error: "GeminiAgent requires macOS (/Applications/Gemini.app) or Windows (Gemini.exe).",
    }
  }
  return null
}

export function resolveCallerIdentity(execCtx, pluginCtx, opts = {}) {
  const sources = [execCtx, pluginCtx]

  // 1. Explicit agent / client / caller identifier (preferred).
  for (const src of sources) {
    if (!src || typeof src !== "object") continue
    for (const key of AGENT_IDENTITY_KEYS) {
      const clean = sanitizeCallerToken(src[key])
      if (clean) {
        const callerId = (clean.startsWith("magpie_") ? clean : `magpie_${clean}`).slice(0, 64)
        return { callerId, source: "agent", isolated: true }
      }
    }
  }

  // 2. Session-scoped identifier (hashed so session tokens are never stored verbatim).
  const rawSession = firstRawValue(sources, SESSION_IDENTITY_KEYS)
  if (rawSession) {
    return { callerId: `magpie_sess_${hashIdentity(rawSession)}`, source: "session", isolated: true }
  }

  // 3. Workspace/directory-scoped identifier (hashed so local filesystem paths are never leaked).
  const rawWorkspace = firstRawValue(sources, WORKSPACE_IDENTITY_KEYS)
  if (rawWorkspace) {
    return { callerId: `magpie_dir_${hashIdentity(rawWorkspace)}`, source: "directory", isolated: true }
  }

  // 4. Explicit environment override when configured by the host launcher.
  if (opts?.ignoreEnv !== true) {
    const envClean = sanitizeCallerToken(process.env.GEMINI_AGENT_CALLER_ID)
    if (envClean) {
      const callerId = (envClean.startsWith("magpie_") ? envClean : `magpie_${envClean}`).slice(0, 64)
      return { callerId, source: "env", isolated: true }
    }
  }

  // 5. Fallback: shared default (explicitly marked non-isolated).
  return { callerId: "magpie_tools", source: "shared_default", isolated: false }
}

export function buildCallerId(execCtx, pluginCtx, opts = {}) {
  return resolveCallerIdentity(execCtx, pluginCtx, opts).callerId
}

export async function invokeBridge(tool, args, execCtx, pluginCtx, extra = {}) {
  const platformErr = checkPlatform(extra.platform ?? process.platform)
  if (platformErr) {
    throw new GeminiAgentToolError(platformErr)
  }
  if (execCtx?.abort?.aborted) {
    throw new Error("GeminiAgent tool call aborted")
  }

  const identity = resolveCallerIdentity(execCtx, pluginCtx, {
    ignoreEnv: extra.ignoreCallerEnv === true,
  })
  const requireCallerIdentity =
    extra.requireCallerIdentity === true || process.env.GEMINI_AGENT_REQUIRE_CALLER_ID === "1"
  if (requireCallerIdentity && !identity.isolated) {
    throw new GeminiAgentToolError(CALLER_IDENTITY_REQUIRED_RESULT)
  }

  const pythonBin = process.env.GEMINI_AGENT_PYTHON || (process.platform === "win32" ? "python" : "python3")
  const payloadObj = {
    tool,
    arguments: args && typeof args === "object" && !Array.isArray(args) ? args : {},
    caller_id: identity.callerId,
  }
  if (extra.allowPreparePool === true) {
    payloadObj.allow_prepare_pool = true
  }
  if (extra.autoPrepareSlot === true) {
    payloadObj.auto_prepare_slot = true
  }
  const payload = JSON.stringify(payloadObj)

  const env = { ...process.env }
  env.PYTHONPATH = env.PYTHONPATH ? `${PACKAGE_ROOT}${delimiter}${env.PYTHONPATH}` : PACKAGE_ROOT

  return await new Promise((resolvePromise, rejectPromise) => {
    const child = spawn(pythonBin, ["-m", "gemini_agent.plugin_bridge"], {
      cwd: PACKAGE_ROOT,
      env,
      stdio: ["pipe", "pipe", "pipe"],
    })

    const outChunks = []
    const errChunks = []
    let outLen = 0
    let errLen = 0
    let outOverflow = false
    let settled = false
    let aborted = false
    let killTimer = null

    const cleanupAbort = () => {
      if (killTimer !== null) {
        clearTimeout(killTimer)
        killTimer = null
      }
      if (execCtx?.abort && typeof execCtx.abort.removeEventListener === "function") {
        execCtx.abort.removeEventListener("abort", onAbort)
      }
    }

    const finishErr = (err) => {
      if (settled) return
      settled = true
      cleanupAbort()
      rejectPromise(err)
    }

    const finishOk = (val) => {
      if (settled) return
      settled = true
      cleanupAbort()
      resolvePromise(val)
    }

    const onAbort = () => {
      aborted = true
      try {
        // Send SIGTERM first so plugin_bridge.py can cancel any newly created daemon task before exiting.
        child.kill("SIGTERM")
      } catch {}
      killTimer = setTimeout(() => {
        try {
          child.kill("SIGKILL")
        } catch {}
        finishErr(new Error("GeminiAgent tool call aborted"))
      }, 1200)
      if (typeof killTimer.unref === "function") {
        killTimer.unref()
      }
    }

    if (execCtx?.abort && typeof execCtx.abort.addEventListener === "function") {
      execCtx.abort.addEventListener("abort", onAbort, { once: true })
    }

    child.stdout.on("data", (chunk) => {
      outLen += chunk.length
      if (outLen <= DEFAULT_MAX_BYTES) {
        outChunks.push(chunk)
      } else {
        outOverflow = true
      }
    })
    child.stderr.on("data", (chunk) => {
      errLen += chunk.length
      if (errLen <= 65536) errChunks.push(chunk)
    })
    child.on("error", (err) => {
      if (aborted || err?.name === "AbortError") {
        finishErr(new Error("GeminiAgent tool call aborted"))
      } else {
        finishErr(new Error(`Failed to launch python3 for GeminiAgent: ${err.message}`))
      }
    })
    child.on("close", (code) => {
      if (settled) return
      if (aborted) {
        finishErr(new Error("GeminiAgent tool call aborted"))
        return
      }
      if (outOverflow) {
        finishErr(new Error(`GeminiAgent bridge output exceeded ${DEFAULT_MAX_BYTES} bytes limit`))
        return
      }
      const stdout = Buffer.concat(outChunks).toString("utf8").trim()
      const stderr = Buffer.concat(errChunks).toString("utf8").trim()
      if (!stdout) {
        finishErr(new Error(`GeminiAgent bridge exited (${code}) without output${stderr ? `: ${stderr}` : ""}`))
        return
      }
      let envelope
      try {
        envelope = JSON.parse(stdout)
      } catch (parseErr) {
        finishErr(new Error(`Invalid GeminiAgent bridge JSON: ${parseErr.message}`))
        return
      }
      const result = envelope?.result ?? envelope
      const failed =
        envelope?.is_error === true ||
        envelope?.ok === false ||
        (result && typeof result === "object" && result.ok === false)
      if (failed) {
        finishErr(new GeminiAgentToolError(result))
        return
      }
      if (result && typeof result === "object" && !Array.isArray(result)) {
        const annotated = { ...result }
        if (annotated.caller_isolation === undefined) {
          annotated.caller_isolation = identity.source
        }
        if (!identity.isolated && annotated.caller_isolation_warning === undefined) {
          annotated.caller_isolation_warning =
            "Host did not provide an agent, client, session, or workspace identifier; " +
            "using shared default caller_id 'magpie_tools'. Tasks and results are NOT isolated " +
            "across unidentified agents. Enable plugin option requireCallerIdentity=true " +
            "(or GEMINI_AGENT_REQUIRE_CALLER_ID=1) to fail closed."
        }
        finishOk(annotated)
        return
      }
      finishOk(result)
    })

    child.stdin.on("error", () => {})
    child.stdin.end(payload, "utf8")
  })
}
