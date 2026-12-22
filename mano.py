"""Small wrapper around the mano-cua CLI (stdlib only)."""
import contextlib
import fcntl
import os
import re
import shutil
import signal
import subprocess
import time

# launchd's PATH has no /opt/homebrew/bin
MANO = shutil.which("mano-cua") or "/opt/homebrew/bin/mano-cua"
# One Mano-P at a time. Point other Mano-P tools at the same file to share the lock.
LOCK = os.environ.get("LH_MANO_LOCK") or os.path.expanduser("~/.manop/lock")


def available():
    return os.access(MANO, os.X_OK)


class Busy(Exception):
    """Another Mano-P run holds the lock."""


def screen_locked():
    try:
        out = subprocess.run(["ioreg", "-n", "Root", "-d1", "-a"], capture_output=True, text=True, timeout=5).stdout
        return bool(re.search(r"<key>CGSSessionScreenIsLocked</key>\s*<true/>", out))
    except Exception:
        return False


def activate(app):
    subprocess.run(["osascript", "-e", f'tell application "{app}" to activate'], capture_output=True, timeout=10)
    time.sleep(1)


@contextlib.contextmanager
def mano_lock(wait=0):
    """Hold the shared lock. wait>0: retry up to that many seconds, else raise Busy at once."""
    os.makedirs(os.path.dirname(LOCK), mode=0o700, exist_ok=True)
    f = open(LOCK, "w")
    deadline = time.time() + wait
    while True:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except BlockingIOError:
            if time.time() >= deadline:
                f.close()
                raise Busy()
            time.sleep(1)
    try:
        yield
    finally:
        fcntl.flock(f, fcntl.LOCK_UN)
        f.close()


def run_mano(task, steps, timeout=900, app=None, url=None):
    """Caller must hold mano_lock(). Returns (status, exit_code, last_action)."""
    if app:
        activate(app)
    # caffeinate -d: no display sleep/screensaver (=> no auto-lock) while the run lasts
    cmd = ["/usr/bin/caffeinate", "-dis", MANO, "run", "--local", "--minimize", "--max-steps", str(steps)]
    if url:
        cmd += ["--url", url]
    cmd.append(task)
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True)
    try:
        out, _ = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        os.killpg(p.pid, signal.SIGTERM)
        out, _ = p.communicate()
    status = (re.findall(r"Status:\s*(\S+)", out or "") or ["UNKNOWN"])[-1]
    last = (re.findall(r"Last action:\s*(.+)", out or "") or [""])[-1].strip()
    return status, p.returncode, last
