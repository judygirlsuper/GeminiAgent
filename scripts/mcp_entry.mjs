#!/usr/bin/env node
// Cross-platform zero-dependency MCP stdio launcher for GeminiAgent (.mcp.json).
// Works natively on macOS, Linux/WSL (bridging to Win32), and Windows without requiring bash
// and strictly isolating cwd/PYTHONSAFEPATH to prevent workspace package shadowing.
import { spawn, spawnSync } from "node:child_process"
import { existsSync, readdirSync } from "node:fs"
import { delimiter, dirname, join, resolve } from "node:path"
import { fileURLToPath } from "node:url"

const HERE = dirname(fileURLToPath(import.meta.url))
const ROOT_DIR = resolve(HERE, "..")
const PY_CHECK_CODE = "import sys; raise SystemExit(0 if sys.version_info >= (3, 9) else 1)"

// In WSL, bridge out to native Win32 scripts/mcp_entry.cmd so GeminiAgent accesses Gemini.exe via COM UIA.
if (process.platform === "linux" && (Boolean(process.env.WSL_INTEROP) || existsSync("/proc/sys/fs/binfmt_misc/WSLInterop"))) {
  const wp = spawnSync("wslpath", ["-w", join(ROOT_DIR, "scripts", "mcp_entry.cmd")], {
    encoding: "utf8",
    timeout: 5000,
  })
  if (wp.status === 0 && wp.stdout && wp.stdout.trim()) {
    const childWsl = spawn("cmd.exe", ["/d", "/c", wp.stdout.trim(), ...process.argv.slice(2)], {
      stdio: "inherit",
    })
    childWsl.on("error", (err) => {
      process.stderr.write(`gemini-agent: failed to launch Win32 bridge via cmd.exe: ${err.message}\n`)
      process.exit(1)
    })
    childWsl.on("exit", (code, signal) => {
      if (signal) process.exit(1)
      process.exit(code ?? 0)
    })
    await new Promise(() => {})
  }
}

function probePython(cmd, prefixArgs = []) {
  try {
    const res = spawnSync(cmd, [...prefixArgs, "-c", PY_CHECK_CODE], {
      cwd: ROOT_DIR,
      env: { ...process.env, PYTHONSAFEPATH: "1" },
      stdio: "ignore",
      timeout: 5000,
      windowsHide: true,
    })
    return res.status === 0
  } catch {
    return false
  }
}

// Returns a zero-padded numeric key (MMmmmuuu) for Python >= 3.9, or "" if unusable.
const PY_KEY_CODE =
  "import sys; v=sys.version_info; ok=v>=(3,9); print('%02d%03d%03d' % (v[0], v[1], v[2])) if ok else None; raise SystemExit(0 if ok else 1)"
function probePythonVersionKey(cmd, prefixArgs = []) {
  try {
    const res = spawnSync(cmd, [...prefixArgs, "-c", PY_KEY_CODE], {
      cwd: ROOT_DIR,
      env: { ...process.env, PYTHONSAFEPATH: "1" },
      encoding: "utf8",
      timeout: 5000,
      windowsHide: true,
    })
    if (res.status !== 0) return ""
    const key = String(res.stdout || "").trim().split(/\r?\n/).pop() || ""
    return /^\d{8}$/.test(key) ? key : ""
  } catch {
    return ""
  }
}

// Directory-scanned interpreters (same four trees as scripts/mcp_entry.cmd).
function collectWinScannedPythonExes() {
  const out = []
  const scanRoots = [
    { base: process.env.LOCALAPPDATA ? join(process.env.LOCALAPPDATA, "Programs", "Python") : "", prefix: "python3" },
    { base: process.env.ProgramFiles || "", prefix: "python3" },
    { base: process.env.ProgramFiles ? join(process.env.ProgramFiles, "Python") : "", prefix: "python3" },
    { base: process.env.APPDATA ? join(process.env.APPDATA, "uv", "python") : "", prefix: "cpython-3." },
  ]
  for (const { base, prefix } of scanRoots) {
    if (!base || !existsSync(base)) continue
    try {
      for (const d of readdirSync(base)) {
        if (!d.toLowerCase().startsWith(prefix)) continue
        const exe = join(base, d, "python.exe")
        if (existsSync(exe)) out.push(exe)
      }
    } catch {}
  }
  return out
}

// Pick the numerically highest usable version across all scanned trees.
function pickHighestScannedWinPython() {
  let best = null
  let bestKey = ""
  for (const exe of collectWinScannedPythonExes()) {
    const key = probePythonVersionKey(exe)
    if (key && key > bestKey) {
      best = { cmd: exe, prefixArgs: [] }
      bestKey = key
    }
  }
  return best
}

function collectWinPythonCandidates() {
  return [
    { cmd: "python", prefixArgs: [] },
    { cmd: "py", prefixArgs: ["-3"] },
  ]
}

function resolvePythonSpec() {
  const explicit = (process.env.GEMINI_AGENT_PYTHON || "").trim()
  if (explicit) {
    return { cmd: explicit, prefixArgs: [] }
  }
  const candidates =
    process.platform === "win32"
      ? collectWinPythonCandidates()
      : [
          { cmd: "python3", prefixArgs: [] },
          { cmd: "python", prefixArgs: [] },
          { cmd: "/opt/homebrew/bin/python3", prefixArgs: [] },
          { cmd: "/usr/local/bin/python3", prefixArgs: [] },
          { cmd: "/usr/bin/python3", prefixArgs: [] },
        ]

  for (const cand of candidates) {
    if (probePython(cand.cmd, cand.prefixArgs)) {
      return cand
    }
  }
  if (process.platform === "win32") {
    return pickHighestScannedWinPython()
  }
  return null
}

const pySpec = resolvePythonSpec()
if (!pySpec) {
  process.stderr.write(
    "gemini-agent: Python 3.9+ not found (install Python 3.9+ or set GEMINI_AGENT_PYTHON to python executable)\n",
  )
  process.exit(1)
}

const env = { ...process.env }
env.PYTHONPATH = env.PYTHONPATH ? `${ROOT_DIR}${delimiter}${env.PYTHONPATH}` : ROOT_DIR
env.PYTHONSAFEPATH = "1"
env.PYTHONUTF8 = "1"
env.PYTHONIOENCODING = "utf-8"

const child = spawn(pySpec.cmd, [...pySpec.prefixArgs, "-m", "gemini_agent.mcp_server", ...process.argv.slice(2)], {
  cwd: ROOT_DIR,
  stdio: "inherit",
  env,
  windowsHide: true,
})

for (const sig of ["SIGINT", "SIGTERM"]) {
  process.on(sig, () => {
    try {
      child.kill(sig)
    } catch {}
  })
}

child.on("error", (err) => {
  process.stderr.write(`gemini-agent: failed to start Python MCP server: ${err.message}\n`)
  process.exit(1)
})

child.on("exit", (code, signal) => {
  if (signal) {
    process.exit(1)
  }
  process.exit(code ?? 0)
})
