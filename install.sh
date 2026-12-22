#!/bin/bash
# Prepares everything that needs no secrets: venv, port-sync binary, launchd plists, skill.
# Existing config, binary and skill files are kept. Nothing is started; next steps are printed.
set -euo pipefail
cd "$(dirname "$0")"
REPO="$PWD"; STATE="$HOME/.login-handoff"; AGENTS="$HOME/Library/LaunchAgents"
PY="$REPO/.venv/bin/python"

[ "$(uname)" = Darwin ] || { echo "macOS only" >&2; exit 1; }
if [ ! -x "$PY" ]; then
  python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))' || { echo "Python 3.11+ required" >&2; exit 1; }
  python3 -m venv .venv
fi
"$PY" -m pip install -q -r requirements.txt

mkdir -p "$STATE/bin" "$AGENTS"; chmod 700 "$STATE"
[ -e "$STATE/config.json" ] || install -m 600 config.example.json "$STATE/config.json"
[ -e "$STATE/sites.json" ] || (umask 077; echo '{}' > "$STATE/sites.json")

# Rebuilding changes the ad-hoc signature and drops its Full Disk Access, so build only once.
BIN="$STATE/bin/devtools-port-sync"
if [ ! -e "$BIN" ]; then
  cc -O2 -Wall -o "$BIN" port-sync/devtools-port-sync.c
  codesign -s - -f "$BIN" 2>/dev/null
fi

render() {  # template, destination, xml|text
  "$PY" - "$1" "$2" "$3" "$PY" "$REPO" "$HOME" <<'PYEOF'
import sys
from pathlib import Path
from xml.sax.saxutils import escape
src, dst, kind, py, repo, home = sys.argv[1:]
s = Path(src).read_text(encoding="utf-8")
for key, val in (("@PYTHON@", py), ("@REPO@", repo), ("@HOME@", home)):
    s = s.replace(key, escape(val) if kind == "xml" else val)
Path(dst).write_text(s, encoding="utf-8")
PYEOF
}
render launchd/daemon.plist.template "$AGENTS/io.github.login-handoff.daemon.plist" xml
render launchd/port-sync.plist.template "$AGENTS/io.github.login-handoff.port-sync.plist" xml
SKILL="$HOME/.claude/skills/login-handoff/SKILL.md"
if [ -e "$SKILL" ]; then echo "kept existing $SKILL"
else mkdir -p "$(dirname "$SKILL")"; render skills/login-handoff/SKILL.md "$SKILL" text; fi

cat <<EOF

Installed. Continue with "Setup" step 2 in README.md, then start it:
  launchctl bootstrap gui/$(id -u) "$AGENTS/io.github.login-handoff.port-sync.plist"
  launchctl bootstrap gui/$(id -u) "$AGENTS/io.github.login-handoff.daemon.plist"

Optional wall-detection hook (~/.claude/settings.json):
  {"hooks": {"PostToolUse": [{
    "matcher": "mcp__claude-in-chrome__(read_page|get_page_text|find|navigate)",
    "hooks": [{"type": "command", "command": "/usr/bin/python3 '$REPO/hooks/wall_detect.py'", "timeout": 5}]}]}}
EOF
