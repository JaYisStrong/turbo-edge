#!/usr/bin/env bash
# Install turbo-edge launchd agents into ~/Library/LaunchAgents (explicit external write).
set -euo pipefail

ROOT="/Users/johnpaulculala/projects/turbo-edge"
VENV_PY="$ROOT/.venv/bin/python"
AGENTS_DIR="$HOME/Library/LaunchAgents"
BOT_LABEL="com.jay.turbo-edge.bot"
UI_LABEL="com.jay.turbo-edge.ui"
BOT_SRC="$ROOT/ops/launchd/$BOT_LABEL.plist"
UI_SRC="$ROOT/ops/launchd/$UI_LABEL.plist"

if [[ ! -x "$VENV_PY" ]]; then
  echo "missing venv interpreter: $VENV_PY" >&2
  echo "create it with: python3.12 -m venv .venv && .venv/bin/python -m pip install -e '.[dev]'" >&2
  exit 1
fi

plutil -lint "$BOT_SRC" "$UI_SRC"
mkdir -p "$ROOT/data" "$ROOT/logs" "$ROOT/data/locks" "$AGENTS_DIR"
cp "$BOT_SRC" "$AGENTS_DIR/$BOT_LABEL.plist"
cp "$UI_SRC" "$AGENTS_DIR/$UI_LABEL.plist"
plutil -lint "$AGENTS_DIR/$BOT_LABEL.plist" "$AGENTS_DIR/$UI_LABEL.plist"

# Initialize the paper DB idempotently before starting the agents.
"$VENV_PY" -m turbo_edge init-db --db "$ROOT/data/turbo_edge.db"

DOMAIN="gui/$(id -u)"
for label in "$BOT_LABEL" "$UI_LABEL"; do
  launchctl bootout "$DOMAIN/$label" 2>/dev/null || true
  launchctl bootstrap "$DOMAIN" "$AGENTS_DIR/$label.plist"
done

echo "Installed and bootstrapped $BOT_LABEL and $UI_LABEL"
echo "Dashboard: http://127.0.0.1:8502"
