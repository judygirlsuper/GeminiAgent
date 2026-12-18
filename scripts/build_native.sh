#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
NATIVE_DIR="$ROOT_DIR/native"
BIN_DIR="$ROOT_DIR/bin"
OUT_BIN="$BIN_DIR/gemini-agent-ax"
mkdir -p "$BIN_DIR"

TMP_BIN="$BIN_DIR/.gemini-agent-ax.tmp.$$"
cleanup() {
  rm -f "$TMP_BIN"
}
trap cleanup EXIT

STATE_ROOT="${GEMINI_AGENT_STATE_DIR:-$HOME/Library/Application Support/gemini-agent/state}"
if mkdir -p "$STATE_ROOT/swift-module-cache" 2>/dev/null; then
  MOD_CACHE="$STATE_ROOT/swift-module-cache"
else
  MOD_CACHE="$ROOT_DIR/.build/swift-module-cache"
  mkdir -p "$MOD_CACHE"
fi
chmod 0700 "$MOD_CACHE"

swiftc -O \
  -module-cache-path "$MOD_CACHE" \
  -framework Cocoa \
  -framework ApplicationServices \
  -lsqlite3 \
  "$NATIVE_DIR/Models.swift" \
  "$NATIVE_DIR/UISelectors.swift" \
  "$NATIVE_DIR/AccountAndFolders.swift" \
  "$NATIVE_DIR/AXCore.swift" \
  "$NATIVE_DIR/WindowAndSidebar.swift" \
  "$NATIVE_DIR/Submission.swift" \
  "$NATIVE_DIR/PolicyAndConfirm.swift" \
  "$NATIVE_DIR/Main.swift" \
  -o "$TMP_BIN"

chmod 0755 "$TMP_BIN"
mv -f "$TMP_BIN" "$OUT_BIN"
python3 -c '
import sys
sys.path.insert(0, sys.argv[1])
from pathlib import Path
from gemini_agent.ax_client import compute_native_source_digest
Path(sys.argv[2]).write_text(compute_native_source_digest() + "\n", encoding="utf-8")
' "$ROOT_DIR" "$BIN_DIR/gemini-agent-ax.sha256"
echo "Built $OUT_BIN"
