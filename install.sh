#!/bin/bash
# Creates the venv, then hands over to installer.py. Safe to run again, e.g. after `git pull`.
set -euo pipefail
cd "$(dirname "$0")"

[ "$(uname)" = Darwin ] || { echo "macOS only" >&2; exit 1; }
if [ ! -x .venv/bin/python ]; then
  python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))' || { echo "Python 3.11+ required" >&2; exit 1; }
  python3 -m venv .venv
fi
.venv/bin/python -m pip install -q -r requirements.txt
exec .venv/bin/python installer.py
