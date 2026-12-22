"""Ask the daemon to log in (or handle consent checkboxes) on the tab at <url>.
Prints only the status JSON.

  python3 request.py https://example.com/login
  python3 request.py --consent https://example.com/join/terms
Exit code: 0 ok, 2 denied, 3 manual_needed, 1 failed.  Socket: $LH_SOCK, else $LH_HOME/sock, else ~/.login-handoff/sock
"""
import json
import os
import socket
import sys
from pathlib import Path


def main():
    args = sys.argv[1:]
    urls = [a for a in args if not a.startswith("--")]
    if len(urls) != 1 or not urls[0].startswith(("https://", "http://")):
        return {"status": "failed", "step": "request", "detail": "usage: request.py [--consent] <http(s) url>"}
    kind = "consent" if "--consent" in args else "login"
    try:
        s = socket.socket(socket.AF_UNIX)
        s.settimeout(900)
        s.connect(os.environ.get("LH_SOCK") or str(Path(os.environ.get("LH_HOME") or Path.home() / ".login-handoff") / "sock"))
        s.sendall((json.dumps({"kind": kind, "tab_url": urls[0], "source": "claude"}) + "\n").encode())
        return json.loads(s.makefile().readline())
    except (OSError, ValueError) as e:
        return {"status": "failed", "step": "request", "detail": f"daemon unreachable ({type(e).__name__})"}


res = main()
print(json.dumps(res, ensure_ascii=False))
sys.exit({"ok": 0, "denied": 2, "manual_needed": 3}.get(res.get("status"), 1))
