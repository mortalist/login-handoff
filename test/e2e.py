"""End-to-end on localhost: real Chrome (headless), dummy accounts, auto-approval, own state dir.
  python test/e2e.py          rule-based paths only
  python test/e2e.py --llm    also the paths that need the local model (uses $LH_LLM_CONFIG if set)
"""
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BASE = "http://127.0.0.1:8765"
CASES = [([f"{BASE}/login"], "ok", "logged in"),
         ([f"{BASE}/login-hop"], "denied", "tab moved to http://localhost:8765")]
LLM_CASES = [([f"{BASE}/signup"], "ok", "logged in"), ([f"{BASE}/login2"], "ok", "logged in"),
             (["--consent", f"{BASE}/consent"], "ok", "agreed: required")]


def main():
    cases = CASES + (LLM_CASES if "--llm" in sys.argv else [])
    with tempfile.TemporaryDirectory(dir="/tmp") as home:  # short path: unix sockets allow ~100 chars
        env = dict(os.environ, LH_HOME=home, LH_TEST_OUT=f"{home}/consent.txt")
        env.pop("LH_SOCK", None)
        Path(home, "config.json").write_text(os.environ.get("LH_LLM_CONFIG", "{}"))
        env["LH_SOCK"] = f"{home}/test.sock"
        procs = [subprocess.Popen([sys.executable, str(ROOT / "test/serve.py")], env=env),
                 subprocess.Popen([sys.executable, str(ROOT / "daemon.py"), "--test-browser", "--headless", "--no-mano"], env=env)]
        bad = 0
        try:
            for _ in range(60):
                if Path(env["LH_SOCK"]).exists():
                    break
                time.sleep(0.5)
            for args, status, detail in cases:
                out = subprocess.run([sys.executable, str(ROOT / "request.py"), *args], env=env, capture_output=True, text=True)
                res = json.loads(out.stdout)
                ok = (res["status"], res["detail"]) == (status, detail)
                bad += not ok
                print("PASS" if ok else "FAIL", args[-1], res)
            log = Path(home, "log.txt").read_text()
            leaked = "fixture-pw-1234" in log
            bad += leaked
            print("FAIL" if leaked else "PASS", "no password in the log")
            if "--llm" in sys.argv:
                got = Path(home, "consent.txt").read_text()
                ok = "required_ok=True marketing=False" in got
                bad += not ok
                print("PASS" if ok else "FAIL", "optional consent left unchecked")
        finally:
            for p in procs:
                p.terminate()
            for p in procs:
                p.wait(20)
        return bad


sys.exit(1 if main() else 0)
