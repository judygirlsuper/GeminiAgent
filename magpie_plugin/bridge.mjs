// Zero-dependency Node/Bun bridge for GeminiAgent Magpie plugin tools.
import { spawn } from "node:child_process"
import { dirname, resolve } from "node:path"
import { fileURLToPath } from "node:url"

const HERE = dirname(fileURLToPath(import.meta.url))
export const PACKAGE_ROOT = resolve(HERE, "..")

const DEFAULT_MAX_BYTES = 16 * 1024 * 1024

export function buildCallerId(execCtx, pluginCtx) {
  const raw = execCtx?.agent ?? pluginCtx?.agent ?? ""
  const s = typeof raw === "string" ? raw.trim() : ""
  if (!s || s === "*") return "magpie_tools"
  const clean = s.replace(/[^A-Za-z0-9._-]/g, "_").replace(/^[._-]+|[._-]+$/g, "")
  if (!clean || clean === "*") return "magpie_tools"
  return (clean.startsWith("magpie_") ? clean : `magpie_${clean}`).slice(0, 64)
}

export async function invokeBridge(tool, args, execCtx, pluginCtx) {
  if (process.platform !== "darwin") {
    return {
      ok: false,
      error: "GeminiAgent requires macOS and /Applications/Gemini.app.",
    }
  }

  const pythonBin = process.env.GEMINI_AGENT_PYTHON || "python3"
  const callerId = buildCallerId(execCtx, pluginCtx)
  const payload = JSON.stringify({
    tool,
    arguments: args && typeof args === "object" && !Array.isArray(args) ? args : {},
    caller_id: callerId,
  })

  const env = { ...process.env }
  env.PYTHONPATH = env.PYTHONPATH ? `${PACKAGE_ROOT}:${env.PYTHONPATH}` : PACKAGE_ROOT

  return await new Promise((resolvePromise, rejectPromise) => {
    const child = spawn(pythonBin, ["-m", "gemini_agent.plugin_bridge"], {
      cwd: PACKAGE_ROOT,
      env,
      stdio: ["pipe", "pipe", "pipe"],
      signal: execCtx?.abort,
    })

    const outChunks = []
    const errChunks = []
    let outLen = 0
    let errLen = 0
    let settled = false

    const finishErr = (err) => {
      if (settled) return
      settled = true
      rejectPromise(err)
    }

    child.stdout.on("data", (chunk) => {
      outLen += chunk.length
      if (outLen <= DEFAULT_MAX_BYTES) outChunks.push(chunk)
    })
    child.stderr.on("data", (chunk) => {
      errLen += chunk.length
      if (errLen <= 65536) errChunks.push(chunk)
    })
    child.on("error", (err) => {
      if (err?.name === "AbortError") {
        finishErr(new Error("GeminiAgent tool call aborted"))
      } else {
        finishErr(new Error(`Failed to launch python3 for GeminiAgent: ${err.message}`))
      }
    })
    child.on("close", (code) => {
      if (settled) return
      settled = true
      const stdout = Buffer.concat(outChunks).toString("utf8").trim()
      const stderr = Buffer.concat(errChunks).toString("utf8").trim()
      if (!stdout) {
        rejectPromise(new Error(`GeminiAgent bridge exited (${code}) without output${stderr ? `: ${stderr}` : ""}`))
        return
      }
      try {
        const envelope = JSON.parse(stdout)
        resolvePromise(envelope?.result ?? envelope)
      } catch (parseErr) {
        rejectPromise(new Error(`Invalid GeminiAgent bridge JSON: ${parseErr.message}`))
      }
    })

    child.stdin.end(payload, "utf8")
  })
}
