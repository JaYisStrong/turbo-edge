#!/usr/bin/env bash
# Unload and remove only the two turbo-edge launchd agents.
set -euo pipefail

AGENTS_DIR="$HOME/Library/LaunchAgents"
DOMAIN="gui/$(id -u)"
for label in "com.jay.turbo-edge.bot" "com.jay.turbo-edge.ui"; do
  launchctl bootout "$DOMAIN/$label" 2>/dev/null || true
  rm -f "$AGENTS_DIR/$label.plist"
done
echo "Unloaded and removed turbo-edge launch agents"
