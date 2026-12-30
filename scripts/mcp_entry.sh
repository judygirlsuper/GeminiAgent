#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
UNAME_S="$(uname -s 2>/dev/null || echo "")"

case "${UNAME_S}" in
  MINGW*|MSYS*|CYGWIN*)
    if command -v cygpath >/dev/null 2>&1; then
      WIN_ROOT="$(cygpath -w "${ROOT_DIR}")"
    else
      WIN_ROOT="${ROOT_DIR}"
    fi
    if [ -n "${PYTHONPATH:-}" ]; then
      export PYTHONPATH="${WIN_ROOT};${PYTHONPATH}"
    else
      export PYTHONPATH="${WIN_ROOT}"
    fi
    export PYTHONSAFEPATH=1
    export PYTHONUTF8=1
    export PYTHONIOENCODING="utf-8"

    resolve_win_python() {
      if [ -n "${GEMINI_AGENT_PYTHON:-}" ]; then
        printf '%s\n' "${GEMINI_AGENT_PYTHON}"
        return 0
      fi
      local cand
      for cand in python python3; do
        if command -v "${cand}" >/dev/null 2>&1; then
          if (cd "${ROOT_DIR}" && "${cand}" -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 9) else 1)") >/dev/null 2>&1; then
            printf '%s\n' "${cand}"
            return 0
          fi
        fi
      done
      if command -v py >/dev/null 2>&1; then
        if (cd "${ROOT_DIR}" && py -3 -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 9) else 1)") >/dev/null 2>&1; then
          printf '%s\n' "__PY_LAUNCHER__"
          return 0
        fi
      fi
      local sorted_cands
      sorted_cands="$(
        for cand in \
          "${LOCALAPPDATA:-}/Programs/Python"/Python3*/python.exe \
          "${PROGRAMFILES:-}"/Python3*/python.exe \
          "${PROGRAMFILES:-}/Python"/Python3*/python.exe \
          "${APPDATA:-}/uv/python"/cpython-3.*-windows-*/python.exe; do
          [ -f "${cand}" ] && printf '%s\n' "${cand}"
        done | (sort -V -r 2>/dev/null || sort -r)
      )"
      while IFS= read -r cand; do
        [ -n "${cand}" ] || continue
        if (cd "${ROOT_DIR}" && "${cand}" -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 9) else 1)") >/dev/null 2>&1; then
          printf '%s\n' "${cand}"
          return 0
        fi
      done <<< "${sorted_cands}"
      return 1
    }

    WIN_PY="$(resolve_win_python || true)"
    if [ -z "${WIN_PY}" ]; then
      echo "gemini-agent: Python 3.9+ not found on Windows (set GEMINI_AGENT_PYTHON to python.exe)" >&2
      exit 1
    fi
    cd "${ROOT_DIR}"
    if [ "${WIN_PY}" = "__PY_LAUNCHER__" ]; then
      exec py -3 -m gemini_agent.mcp_server "$@"
    else
      exec "${WIN_PY}" -m gemini_agent.mcp_server "$@"
    fi
    ;;
  *)
    # Detect Windows Subsystem for Linux (C:\Windows\System32\bash.exe): bridge out to native Win32 cmd.exe
    # so GeminiAgent executes with native Windows Python & COM UIA access to Gemini.exe instead of Linux VM python3.
    if [ -n "${WSL_INTEROP:-}" ] || [ -f /proc/sys/fs/binfmt_misc/WSLInterop ]; then
      if command -v wslpath >/dev/null 2>&1 && command -v cmd.exe >/dev/null 2>&1; then
        WIN_CMD_SCRIPT="$(wslpath -w "${ROOT_DIR}/scripts/mcp_entry.cmd")"
        exec cmd.exe /d /c "${WIN_CMD_SCRIPT}" "$@"
      fi
    fi
    if [ -n "${PYTHONPATH:-}" ]; then
      export PYTHONPATH="${ROOT_DIR}:${PYTHONPATH}"
    else
      export PYTHONPATH="${ROOT_DIR}"
    fi
    export PYTHONSAFEPATH=1
    cd "${ROOT_DIR}"
    PYTHON_BIN="${GEMINI_AGENT_PYTHON:-python3}"
    exec "$PYTHON_BIN" -m gemini_agent.mcp_server "$@"
    ;;
esac
