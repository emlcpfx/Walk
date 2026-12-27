#!/bin/zsh
set -eu
umask 077
cd "${0:A:h}/.."
root="${WALK_MAC_ROOT:-$HOME/Library/Application Support/WalkLocal}"
[[ -s "$root/password" && -s "$root/phone.key" && -x .venv/bin/python ]] || { print "Pair the phone and install bridge dependencies first."; exit 1; }
label="${WALK_MAC_LABEL:-org.walkbridge.app.local}"
plist="$HOME/Library/LaunchAgents/$label.plist"
mkdir -p "$HOME/Library/LaunchAgents"
export WALK_MAC_ADDRESS="${WALK_MAC_ADDRESS:-$(ipconfig getifaddr en0)}"
export WALK_MAC_PORT="${WALK_MAC_PORT:-18770}"
[[ -n "$WALK_MAC_ADDRESS" ]] || { print "Set WALK_MAC_ADDRESS to the Mac's LAN address."; exit 1; }
export WALK_CODEX_CLI="$(command -v codex)"
.venv/bin/python - "$label" "$plist" "$root" <<'PY'
import os,sys,plistlib
from pathlib import Path
label,plist,root=sys.argv[1:]
env={k:os.environ[k] for k in ("PATH","WALK_MAC_ADDRESS","WALK_MAC_PORT","WALK_MAC_ROOT","WALK_CODEX_CLI","WALK_WORKSPACES_ROOT","WALK_KOKORO_PYTHON","HF_HUB_OFFLINE") if k in os.environ}
with open(plist,"wb") as f:
    plistlib.dump(dict(Label=label, WorkingDirectory=os.getcwd(), RunAtLoad=True, Umask=0o077,
        ProgramArguments=[str(Path.cwd()/".venv/bin/python"),"-m","walk_bridge.mac_mobile"],
        EnvironmentVariables=env,StandardErrorPath=root+"/bridge.log"), f)
PY
domain="gui/$(id -u)"
if launchctl print "$domain/$label" >/dev/null 2>&1; then
  launchctl bootout "$domain/$label"
  for i in {1..50}; do
    launchctl print "$domain/$label" >/dev/null 2>&1 || break
    sleep 0.2
  done
fi
launchctl bootstrap "$domain" "$plist"
