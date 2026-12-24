#!/usr/bin/env bash
set -euo pipefail

# Deterministic macOS launchd plist generator for Drift v2 Alpaca Paper cycles.
# IMPORTANT: Do NOT run with --apply while the 4 T3 Code schedules are active,
# or two schedulers will fire simultaneously (even with flock protection).

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OUT_DIR="${REPO_ROOT}/paper_state/launchd"
APPLY=0
if [[ "${1:-}" == "--apply" ]]; then
  APPLY=1
elif [[ -n "${1:-}" ]]; then
  echo "Usage: $0 [--apply]" >&2
  exit 2
fi

mkdir -p "$OUT_DIR"

write_plist() {
  local label="$1"
  local hour="$2"
  local minute="$3"
  local mode="$4"
  local out_path="${OUT_DIR}/${label}.plist"
  cat >"$out_path" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>${label}</string>
  <key>ProgramArguments</key>
  <array>
    <string>/bin/bash</string>
    <string>${REPO_ROOT}/scripts/run_paper_cycle.sh</string>
    <string>${mode}</string>
  </array>
  <key>WorkingDirectory</key>
  <string>${REPO_ROOT}</string>
  <key>StartCalendarInterval</key>
  <array>
    <dict><key>Weekday</key><integer>1</integer><key>Hour</key><integer>${hour}</integer><key>Minute</key><integer>${minute}</integer></dict>
    <dict><key>Weekday</key><integer>2</integer><key>Hour</key><integer>${hour}</integer><key>Minute</key><integer>${minute}</integer></dict>
    <dict><key>Weekday</key><integer>3</integer><key>Hour</key><integer>${hour}</integer><key>Minute</key><integer>${minute}</integer></dict>
    <dict><key>Weekday</key><integer>4</integer><key>Hour</key><integer>${hour}</integer><key>Minute</key><integer>${minute}</integer></dict>
    <dict><key>Weekday</key><integer>5</integer><key>Hour</key><integer>${hour}</integer><key>Minute</key><integer>${minute}</integer></dict>
  </array>
  <key>StandardOutPath</key>
  <string>${REPO_ROOT}/paper_state/${label}.out.log</string>
  <key>StandardErrorPath</key>
  <string>${REPO_ROOT}/paper_state/${label}.err.log</string>
</dict>
</plist>
EOF
  echo "Generated ${out_path}"
}

write_plist "com.drift-v2.paper-morning" 6 35 "--execute"
write_plist "com.drift-v2.paper-close" 12 55 "--execute"

if [[ "$APPLY" -eq 1 ]]; then
  echo "Installing plists into ~/Library/LaunchAgents (ensure T3 schedules are disabled first)..."
  mkdir -p "${HOME}/Library/LaunchAgents"
  for f in "${OUT_DIR}"/com.drift-v2.paper-*.plist; do
    dest="${HOME}/Library/LaunchAgents/$(basename "$f")"
    cp "$f" "$dest"
    launchctl unload "$dest" 2>/dev/null || true
    launchctl load "$dest"
    echo "Loaded ${dest}"
  done
else
  echo "Dry-run only (not loaded). Disable T3 schedules before passing --apply."
fi
