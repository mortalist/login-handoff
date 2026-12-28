"""Second half of install.sh: files first, then (in a terminal) the guided setup.

Safe to run again. Your config, sites and the built helper are kept; the skill and the launchd
files are updated. Without a terminal it only writes files and starts nothing.
"""
import hashlib
import json
import os
import plistlib
import secrets
import subprocess
import sys
import time
from pathlib import Path
from xml.sax.saxutils import escape

import httpx

import approval

REPO = Path(__file__).resolve().parent
PY = REPO / ".venv/bin/python"
STATE = Path.home() / ".login-handoff"
CONFIG = STATE / "config.json"
BIN = STATE / "bin/devtools-port-sync"
AGENTS = Path.home() / "Library/LaunchAgents"
SKILL = Path.home() / ".claude/skills/login-handoff/SKILL.md"
PLACEHOLDER_CHAT = json.loads((REPO / "config.example.json").read_text())["telegram_chat_id"]
DAEMON, PORT_SYNC = "io.github.login-handoff.daemon", "io.github.login-handoff.port-sync"
TOKEN_ITEM = ["-s", "login-handoff-telegram", "-a", "bot"]


def write_private(path, text):
    tmp = path.with_name(path.name + ".tmp")
    tmp.unlink(missing_ok=True)
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as f:
        f.write(text)
    tmp.replace(path)


# ---------- files ----------
def render(template, esc=lambda s: s):
    text = (REPO / template).read_text(encoding="utf-8")
    for key, value in (("@PYTHON@", PY), ("@REPO@", REPO), ("@HOME@", Path.home())):
        text = text.replace(key, esc(str(value)))
    return text


def build_helper():
    """Rebuilding changes the ad-hoc signature and drops its Full Disk Access, so build only once."""
    src = REPO / "port-sync/devtools-port-sync.c"
    digest = hashlib.sha256(src.read_bytes()).hexdigest()
    mark = BIN.with_suffix(".sha256")
    if BIN.exists():
        if mark.exists() and mark.read_text().strip() != digest:
            print("Note: devtools-port-sync.c has changed since the helper was built. "
                  f"To rebuild (you will need to re-grant Full Disk Access): rm {BIN} && ./install.sh")
        return
    BIN.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["cc", "-O2", "-Wall", "-o", BIN, src], check=True)
    subprocess.run(["codesign", "-s", "-", "-f", BIN], check=True, capture_output=True)
    mark.write_text(digest)


def write_plist(label, template):
    """Environment variables you added to the old file (e.g. HF_HOME) are carried over."""
    path = AGENTS / f"{label}.plist"
    new = plistlib.loads(render(template, escape).encode())
    if path.exists():
        env = plistlib.loads(path.read_bytes()).get("EnvironmentVariables")
        if env:
            new["EnvironmentVariables"] = {**env, **new.get("EnvironmentVariables", {})}
    AGENTS.mkdir(parents=True, exist_ok=True)
    path.write_bytes(plistlib.dumps(new, sort_keys=False))


def install_skill():
    """Always installs the current version. A file that install.sh did not write is backed up first."""
    new = render("skills/login-handoff/SKILL.md")
    mark = STATE / "skill.sha256"  # what we wrote last time
    digest = lambda s: hashlib.sha256(s.encode()).hexdigest()
    old = SKILL.read_text(encoding="utf-8") if SKILL.exists() else None
    if old not in (None, new):
        if not mark.exists() or mark.read_text() != digest(old):
            backup = STATE / f"SKILL.{time.strftime('%Y%m%d-%H%M%S')}.md"
            backup.write_text(old, encoding="utf-8")
            print(f"Your previous skill file was saved as {backup}")
        print("Updated the /login-handoff skill.")
    SKILL.parent.mkdir(parents=True, exist_ok=True)
    SKILL.write_text(new, encoding="utf-8")
    mark.write_text(digest(new))


def write_files():
    STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    STATE.chmod(0o700)
    if not CONFIG.exists():
        write_private(CONFIG, (REPO / "config.example.json").read_text())
    if not (STATE / "sites.json").exists():
        write_private(STATE / "sites.json", "{}\n")
    build_helper()
    write_plist(DAEMON, "launchd/daemon.plist.template")
    write_plist(PORT_SYNC, "launchd/port-sync.plist.template")
    install_skill()


# ---------- launchd ----------
def launchctl(*args):
    return subprocess.run(["launchctl", *args], capture_output=True, text=True)


def loaded(label):
    return launchctl("print", f"gui/{os.getuid()}/{label}").returncode == 0


def unload(label):
    launchctl("bootout", f"gui/{os.getuid()}/{label}")
    for _ in range(20):  # bootout returns before the job is gone
        if not loaded(label):
            return
        time.sleep(0.5)


def load(label):
    """(Re)start with the current plist."""
    if loaded(label):
        unload(label)
    r = launchctl("bootstrap", f"gui/{os.getuid()}", str(AGENTS / f"{label}.plist"))
    if r.returncode != 0:
        sys.exit(f"launchd could not start {label}: {r.stderr.strip()}")


# ---------- guided setup ----------
def yes(question):
    return input(f"{question} [Y/n] ").strip().lower() in ("", "y", "yes")


def bot_api(token, method, **params):
    """(HTTP status, result). Never lets an error with the URL (= token) in it escape."""
    try:
        r = httpx.get(f"https://api.telegram.org/bot{token}/{method}", params=params, timeout=40)
        return r.status_code, r.json().get("result")
    except (httpx.HTTPError, ValueError):
        return 0, None


def setup_token():
    """Returns (token, bot user name). `security` itself prompts, so the token is not echoed."""
    for _ in range(3):
        try:
            token = approval.bot_token()
        except RuntimeError:
            token = None
        if token:
            code, me = bot_api(token, "getMe")
            if code == 200 and me:
                return token, me["username"]
            if code not in (401, 404):
                sys.exit("Can't reach Telegram. Check the network and run ./install.sh again.")
            print("Telegram does not accept the saved token.")
        else:
            print("Create a bot with @BotFather (https://t.me/BotFather, send /newbot).")
        print("Paste the bot token at the prompt (it stays hidden, and is asked for twice):")
        subprocess.run(["security", "add-generic-password", "-U", *TOKEN_ITEM, "-w"])
    sys.exit("No working bot token. Run ./install.sh again.")


def chat_with_code(updates, code):
    """The private chat that sent exactly `code`. Anyone can write to a bot, so the first
    message is not good enough: this person will approve logins."""
    for u in updates or []:
        m = u.get("message") or {}
        if (m.get("text") or "").strip() == code and m["chat"]["type"] == "private":
            return m["chat"]["id"]
    return None


def setup_chat_id(token, bot):
    """Only runs before the daemon does: getUpdates would otherwise take messages meant for it."""
    cfg = json.loads(CONFIG.read_text())
    if cfg.get("telegram_chat_id") not in (None, PLACEHOLDER_CHAT):
        print(f"Already connected to @{bot}.")
        return
    if loaded(DAEMON):
        unload(DAEMON)
    code = secrets.token_hex(4)
    print(f"Open https://t.me/{bot}, press Start, and send this code: {code}\nWaiting (5 minutes)…")
    offset, deadline = 0, time.time() + 300
    while time.time() < deadline:
        status, updates = bot_api(token, "getUpdates", offset=offset, timeout=20)
        if status != 200:
            time.sleep(2)
            continue
        if updates:
            offset = updates[-1]["update_id"] + 1
        chat = chat_with_code(updates, code)
        if chat:
            bot_api(token, "getUpdates", offset=offset, timeout=0)  # mark as read
            write_private(CONFIG, json.dumps({**cfg, "telegram_chat_id": chat}, indent=2, ensure_ascii=False) + "\n")
            print("Telegram is connected.")
            return
    sys.exit("The code did not arrive. Run ./install.sh again.")


def setup_model():
    cfg = json.loads(CONFIG.read_text())
    hf = next((p for p in (PY.parent / "hf", PY.parent / "huggingface-cli") if p.exists()), None)
    if not cfg.get("llm_manage", True) or not (PY.parent / "mlx_lm.server").exists():
        return
    if not hf:
        print("Warning: huggingface CLI (hf / huggingface-cli) not found; skipping automatic model download.")
        return
    model = cfg.get("llm_model", "mlx-community/Qwen3-8B-4bit")
    env = dict(os.environ)
    plist = plistlib.loads((AGENTS / f"{DAEMON}.plist").read_bytes())
    env.update(plist.get("EnvironmentVariables", {}))
    if cfg.get("hf_home"):
        env["HF_HOME"] = str(Path(cfg["hf_home"]).expanduser())
    have = subprocess.run([hf, "download", model], env={**env, "HF_HUB_OFFLINE": "1"}, capture_output=True)
    if have.returncode == 0:
        print("Already downloaded.")
        return
    if yes(f"Download the local model {model} (the default is about 4.6 GB)? Unusual login forms and consent pages need it."):
        subprocess.run([hf, "download", model], env=env)


def port_sync_problem():
    """None when Chrome's debugging address can be read, else what to do about it."""
    launchctl("kickstart", f"gui/{os.getuid()}/{PORT_SYNC}")
    code = ""
    for _ in range(6):
        time.sleep(0.5)
        out = launchctl("print", f"gui/{os.getuid()}/{PORT_SYNC}").stdout
        code = next((ln.split("=", 1)[1].strip() for ln in out.splitlines() if "last exit code" in ln), "")
        if "state = running" not in out and "(never exited)" not in code:
            break
    if code.startswith("0"):
        return None
    if code.startswith("1"):
        return ("Chrome is closed or remote debugging is off.\n"
                "  Open chrome://inspect/#remote-debugging in Chrome and turn it on.")
    return ("The helper needs Full Disk Access.\n"
            f"  System Settings > Privacy & Security > Full Disk Access > + > {BIN}\n"
            "  (in the file dialog press Cmd+Shift+G and paste the path). Give it to this file only.")


def setup_chrome():
    if not loaded(PORT_SYNC):
        load(PORT_SYNC)
    while problem := port_sync_problem():
        print(problem)
        if input("Press Enter to check again, or type s to skip: ").strip().lower() == "s":
            return
    print("Chrome's debugging address is readable.")


def guided_setup():
    print("\n[1/4] Telegram")
    token, bot = setup_token()
    setup_chat_id(token, bot)
    print("\n[2/4] Local model")
    setup_model()
    print("\n[3/4] Chrome")
    setup_chrome()
    print("\n[4/4] Daemon")
    if loaded(DAEMON) and not yes("Restart the daemon to use the new version? Chrome will ask to allow remote debugging again."):
        return
    load(DAEMON)
    print("Started. Chrome may now ask to allow remote debugging; the bot tells you when it is connected.")


def main():
    write_files()
    if sys.stdin.isatty():
        guided_setup()
    else:
        print("Files are in place. Run ./install.sh in a terminal to finish the setup and start the daemon.")
    hook = {"hooks": {"PostToolUse": [{
        "matcher": "mcp__claude-in-chrome__(read_page|get_page_text|find|navigate)",
        "hooks": [{"type": "command", "command": f"/usr/bin/python3 '{REPO}/hooks/wall_detect.py'", "timeout": 5}]}]}}
    print(f"\nOptional wall-detection hook (~/.claude/settings.json):\n{json.dumps(hook, indent=2)}")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit("\nStopped. Run ./install.sh again to continue.")
