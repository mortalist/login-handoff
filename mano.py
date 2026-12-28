"""Optional: Mano-P (mano-cua, a local screen-control model) CLICKS things for us.
It never receives secrets. Everything works without it, minus the auto-click of Chrome's allow
dialog and the last-resort field search."""
import asyncio
import contextlib
import fcntl
import os
import re
import shutil
import signal
import subprocess
import threading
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


def _click(task, stop=None):
    """Blocking: lock-screen check + shared lock + Mano-P on Chrome. True if Mano-P finished cleanly."""
    if (stop and stop.is_set()) or screen_locked():
        return False
    try:
        with mano_lock(wait=30):
            if stop and stop.is_set():
                return False
            subprocess.run(["osascript", "-e", 'tell application "Google Chrome" to activate'], capture_output=True, timeout=10)
            time.sleep(1)
            if stop and stop.is_set():
                return False
            # caffeinate -d: no display sleep/screensaver (=> no auto-lock) while the run lasts
            p = subprocess.Popen(["/usr/bin/caffeinate", "-dis", MANO, "run", "--local", "--minimize", "--max-steps", "5", task],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
            deadline = time.monotonic() + 600
            while True:
                if (stop and stop.is_set()) or time.monotonic() >= deadline:
                    os.killpg(p.pid, signal.SIGTERM)
                    p.wait()
                    return False
                try:
                    return p.wait(timeout=0.2) == 0
                except subprocess.TimeoutExpired:
                    continue
    except Busy:
        return False


async def click_field(page, field):
    """field: 'username' or 'password'. Returns True if Mano-P finished."""
    await page.bring_to_front()  # switches the tab; _click activates the window
    what = {"username": "user ID / email", "password": "password"}[field]
    task = (f"In the Google Chrome window, click once on the {what} input box of the login form. "
            "Do not type anything. Then finish.")
    return await asyncio.to_thread(_click, task)


async def click_chrome_allow(stop=None):
    """Click [허용/Allow] once on Chrome's remote-debugging consent dialog. Called right after the
    daemon itself started a CDP connection. Returns True if Mano-P finished."""
    task = ("Google Chrome is showing a dialog titled 'Allow remote debugging?'. "
            "Click its Allow (허용) button once, then finish. "
            "Do not click Cancel, Settings or anything else.")
    return await asyncio.to_thread(_click, task, stop)
