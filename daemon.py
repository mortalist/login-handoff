"""login-handoff daemon.

Callers (Claude via request.py, or the user via Telegram /login <url>) can only ASK.
The user approves on Telegram; this process then logs in using, in order:
Chrome autofill (just press login) -> Keychain entry -> value typed by the user on Telegram.
Callers get back {status, step, detail} — never values, DOM contents or screenshots.
If the tab moves to another origin mid-flow (SSO hop, redirect), nothing more is typed until the
user approves the new origin on Telegram.

Usage:
  daemon.py                    # production: attach to the user's Chrome, Telegram approval
  daemon.py --test-browser     # test: launch own Chrome window, auto-approve localhost ONLY
  daemon.py --test-browser --force-llm-fail   # exercise the Mano-P fallback
  daemon.py --test-browser --telegram         # test pages, but approve on Telegram
State dir: $LH_HOME, else ~/.login-handoff.  Socket: $LH_SOCK, else <state dir>/sock or test.sock.
"""
import argparse
import asyncio
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from playwright.async_api import async_playwright

import fill
import locate
import mano
from approval import AutoApproveLocalhost, Telegram

HOME = Path(os.environ.get("LH_HOME") or Path.home() / ".login-handoff")
LOG = HOME / "log.txt"
HERE = Path(__file__).resolve().parent
PORT_SYNC_LABEL = "io.github.login-handoff.port-sync"
LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}
CHECKED_JS = "e => !!(e.checked || e.getAttribute('aria-checked') === 'true')"


def log(**kw):
    kw["ts"] = time.strftime("%Y-%m-%d %H:%M:%S")
    with LOG.open("a") as f:
        f.write(json.dumps(kw, ensure_ascii=False) + "\n")


def origin_of(url):
    p = urlsplit(url)
    return f"{p.scheme}://{p.netloc}"


def is_web_url(url):
    if not isinstance(url, str):
        return False
    p = urlsplit(url)
    # No user:pass@ part: "https://trusted.com@evil.com" would read as trusted.com on Telegram.
    return p.scheme in ("http", "https") and bool(p.netloc) and "@" not in p.netloc


def sock_alive(path):
    try:
        s = socket.socket(socket.AF_UNIX)
        s.settimeout(0.5)
        s.connect(str(path))
        s.close()
        return True
    except OSError:
        return False


class LLM:
    """Starts mlx_lm.server on demand and stops it when idle (frees ~5 GB of RAM)."""

    def __init__(self, cfg):
        self.base = cfg.get("llm_base_url", "http://127.0.0.1:8090/v1")
        self.model = cfg.get("llm_model", "mlx-community/Qwen3-8B-4bit")
        self.manage = cfg.get("llm_manage", True)  # False when pointing at Magnitude/Ollama etc.
        self.idle = cfg.get("llm_idle_sec", 600)
        beside = Path(sys.executable).parent / "mlx_lm.server"  # same venv as this daemon
        self.server = str(beside) if beside.exists() else shutil.which("mlx_lm.server")
        self.hf_home = cfg.get("hf_home")
        self.proc = None
        self.last = 0

    async def up(self):
        if await self._healthy():
            self.last = time.time()
            return
        if not self.manage:
            raise RuntimeError("LLM endpoint down")
        if not self.server:
            raise RuntimeError("mlx_lm.server not installed")
        port = urlsplit(self.base).port or 8090
        env = dict(os.environ, HF_HUB_OFFLINE="1")  # the model is downloaded once at install time
        if self.hf_home:
            env["HF_HOME"] = str(Path(self.hf_home).expanduser())
        self.proc = subprocess.Popen(
            [self.server, "--model", self.model, "--host", "127.0.0.1", "--port", str(port)],
            env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            for _ in range(120):
                await asyncio.sleep(1)
                if await self._healthy():
                    self.last = time.time()
                    return
        except BaseException:
            self.stop()
            raise
        self.stop()
        raise RuntimeError("LLM server did not start")

    async def _healthy(self):
        try:
            async with httpx.AsyncClient(timeout=3) as c:
                return (await c.get(f"{self.base}/models")).status_code == 200
        except Exception:
            return False

    def stop(self):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
        self.proc = None

    async def reaper(self):
        while True:
            await asyncio.sleep(60)
            if self.proc and self.proc.poll() is None and time.time() - self.last > self.idle:
                self.proc.terminate()
                await asyncio.to_thread(self.proc.wait)  # no zombie
                self.proc = None


class Stopped(Exception):
    """The user said no or gave no answer: end the request as "denied"."""

    def __init__(self, step, detail):
        super().__init__(detail)
        self.step, self.detail = step, detail


class Flow:
    """Per-request state: the origin the user approved and the credential sources for it."""

    def __init__(self, daemon, origin):
        self.d = daemon
        self.set_origin(origin)

    def set_origin(self, origin):
        self.origin = origin
        self.site = self.d.sites.get(origin)  # optional: Keychain entry for this exact origin
        self.cache = {}

    async def account(self):
        """The login ID. Raises Stopped if the user gives none."""
        if self.site:
            return self.site["account"]
        if "account" not in self.cache:
            self.cache["account"] = await self.d.approver.ask_text(
                f"🆔 {self.origin}\nReply with your login ID or email.", label=f"login ID for {urlsplit(self.origin).netloc}")
        if not self.cache["account"]:
            raise Stopped("telegram_input", "no id given")
        return self.cache["account"]

    async def secret(self):
        """The password. Raises Stopped if there is none."""
        value = await self._secret()
        if not value:
            raise Stopped("telegram_input", "no password given")
        return value

    async def _secret(self):
        if self.site and self.d.args.test_browser and "test_password" in self.site:
            return self.site["test_password"]  # fixture for the localhost test pages only
        if self.site:
            try:
                return fill.keychain_password(self.site["keychain_server"], self.site["account"])
            except RuntimeError:
                log(origin=self.origin, step="keychain", status="missing")
                if not self.d.cfg.get("telegram_secret_input", True):
                    await self.d.approver.send("🔑 Stopped: saved Keychain password not found, and typing it on Telegram is turned off.")
                    return None
                return await self.d.approver.ask_text(
                    f"🔑 {self.origin}\nSaved Keychain password was not found. Reply with your password.",
                    label=f"password for {urlsplit(self.origin).netloc}")
        if not self.d.cfg.get("telegram_secret_input", True):
            await self.d.approver.send("🔑 Stopped: no saved password, and typing it on Telegram is turned off.")
            return None
        return await self.d.approver.ask_text(f"🔑 {self.origin}\nReply with your password.", label=f"password for {urlsplit(self.origin).netloc}")

    async def check_origin(self, page):
        """Before anything is typed or submitted: is the tab still on the approved origin?
        If it moved (SSO, redirect), ask the user once for the new origin; Stopped if they refuse."""
        now = origin_of(page.url)
        if now == self.origin:
            return
        ok = await self.d.approver.ask(
            f"↪️ The login tab moved to another site.\nApproved site: {self.origin}\nCurrent site: {now}\n"
            "Continue on the current site?", options=[("Stop", False), ("Continue here", True)])
        log(step="origin_change", status="approved" if ok else "stopped", detail=f"{self.origin} -> {now}")
        if not ok:
            raise Stopped("origin_change", f"tab moved to {now}")
        self.set_origin(now)


class Daemon:
    def __init__(self, args):
        self.args = args
        self.sock = Path(os.environ.get("LH_SOCK") or HOME / ("test.sock" if args.test_browser else "sock"))
        self.cfg = json.loads((HOME / "config.json").read_text()) if (HOME / "config.json").exists() else {}
        sites_file = HERE / "test" / "sites.test.json" if args.test_browser else HOME / "sites.json"
        self.sites = json.loads(sites_file.read_text()) if sites_file.exists() else {}
        self.llm = LLM(self.cfg)
        self.lock = asyncio.Lock()
        self.attach_lock = asyncio.Lock()
        self.reports = set()
        self.browser = None
        self.ctx = None
        self.failed_ws = None  # ws URL whose attach failed/was cancelled: keepalive won't retry it
        if args.test_browser and not args.telegram:
            self.approver = AutoApproveLocalhost()
        else:
            chat_id = self.cfg.get("telegram_chat_id")
            if not chat_id or chat_id == 123456789:
                raise RuntimeError("telegram_chat_id not configured in ~/.login-handoff/config.json; run ./install.sh")
            self.approver = Telegram(chat_id, self.on_telegram_login)

    async def on_telegram_login(self, kind, url):
        if not is_web_url(url):
            await self.approver.send("Usage: /login https://… or /consent https://…")
            return
        await self.handle(url, source="telegram", kind=kind)  # reports the result itself

    # ---------- browser ----------
    @staticmethod
    def _read_ws():
        """devtools-port-sync (the only binary with Full Disk Access, run by launchd) copies
        DevToolsActivePort to ~/.login-handoff/cdp_ws; kick it first. Blocking: call via to_thread."""
        subprocess.run(["launchctl", "kickstart", f"gui/{os.getuid()}/{PORT_SYNC_LABEL}"],
                       capture_output=True)
        time.sleep(0.5)
        f = HOME / "cdp_ws"
        return f.read_text().strip() if f.exists() else None

    async def cdp_endpoint(self):
        ws = await asyncio.to_thread(self._read_ws)
        if not ws:
            raise RuntimeError("no cdp_ws (Chrome closed, remote debugging off, or no Full Disk Access)")
        return ws

    async def ensure_attached(self):
        """Keep ONE CDP connection to the user's Chrome. Chrome 158 shows an allow dialog for every
        new connection; Mano-P presses Allow and the user gets a Telegram notice."""
        if self.browser and self.browser.is_connected():
            return self.ctx
        if self.args.test_browser:
            self.browser = await self.pw.chromium.launch(channel="chrome", headless=self.args.headless)
            self.ctx = await self.browser.new_context()
            return self.ctx
        async with self.attach_lock:
            if self.browser and self.browser.is_connected():
                return self.ctx
            ws = await self.cdp_endpoint()
            conn = asyncio.create_task(self.pw.chromium.connect_over_cdp(ws, timeout=240000))
            try:
                ctx = await self._finish_attach(conn)
            except BaseException:
                conn.cancel()  # never leave a dangling connection (= a leftover Chrome dialog)
                self.failed_ws = ws
                raise
            self.failed_ws = None
            return ctx

    async def _notify(self, text):
        """Best-effort Telegram notice: never fail an active Chrome attach."""
        try:
            await self.approver.send(text)
        except Exception as e:
            log(step="notify", status="failed", detail=type(e).__name__)

    async def _finish_attach(self, conn):
        done, _ = await asyncio.wait({conn}, timeout=4)
        if not done:  # waiting on Chrome's allow dialog
            await self._press_allow(conn)
        browser = await conn
        if not browser.contexts:
            await browser.close()
            raise RuntimeError("Chrome has no browser context")
        self.browser, self.ctx = browser, browser.contexts[0]
        log(step="attach", status="ok")
        await self._notify("✅ Connected to Chrome. Ready for login requests.")
        return self.ctx

    async def _press_allow(self, conn):
        """Mano-P presses Allow on Chrome's dialog without asking: the dialog comes from our
        own connection attempt. The user is only told about it. Needs mano-cua and "auto_allow"."""
        if not (self.cfg.get("auto_allow", True) and mano.available()):
            await self._notify("🔌 Chrome is asking to allow remote debugging. Please press Allow within 4 minutes.")
            return
        if mano.screen_locked():
            await self._notify("🔒 The Mac is locked, so Mano-P can't press Allow in Chrome. "
                               "Please unlock it and press Allow within 4 minutes.")
            return
        await self._notify("🖱 Chrome is asking to allow remote debugging. Mano-P is pressing Allow…")
        for _ in range(2):
            stop = threading.Event()
            click = asyncio.create_task(mano.click_chrome_allow(stop))
            click.add_done_callback(lambda t: t.cancelled() or t.exception())  # keep errors quiet
            try:
                await asyncio.wait({conn, click}, return_when=asyncio.FIRST_COMPLETED)
                done, _ = await asyncio.wait({conn}, timeout=5)
                if done:
                    return
            finally:
                stop.set()
        await self._notify("⚠️ Mano-P couldn't press Allow. Please press it in Chrome within 4 minutes.")

    async def keepalive(self):
        """Connect at startup and re-check every 5 minutes, so the allow dialog shows up while the
        user is likely at the Mac — not later in the middle of a remote request.
        Every attempt makes Chrome show ANOTHER allow dialog, so after a
        failure it does not retry the same Chrome session; a new ws URL (Chrome restart) or a real
        request triggers the next attempt. Telegram warning: once per failure streak."""
        warned, first = False, True
        while True:
            if not first:
                await asyncio.sleep(300)
            first = False
            if self.browser and self.browser.is_connected():
                warned = False
                continue
            ws = await asyncio.to_thread(self._read_ws)
            if not ws or ws == self.failed_ws:
                continue  # Chrome closed / debugging off, or this session already failed: stay quiet
            try:
                await self.ensure_attached()
                warned = False
            except Exception as e:
                log(step="attach", status="failed", detail=f"{type(e).__name__}: {e}"[:120])
                if not warned:
                    await self.approver.send("⚠️ Couldn't connect to Chrome. I'll try again when Chrome restarts or a login request comes in.")
                    warned = True

    async def _page_for(self, url):
        """Attach and find the tab. Returns (page, None) or (None, failure_result)."""
        try:
            ctx = await self.ensure_attached()
        except Exception:
            self.browser = None
            return None, {"status": "failed", "step": "attach", "detail": "cannot attach to Chrome (remote debugging off, or devtools-port-sync has no Full Disk Access)"}
        origin = origin_of(url)
        cands = [p for p in ctx.pages if origin_of(p.url) == origin]
        exact = [p for p in cands if p.url == url]
        if exact:
            return exact[0], None
        if self.args.test_browser:  # test pages: always a fresh tab at the exact URL
            p = await ctx.new_page()
            await p.goto(url)
            return p, None
        same_path = [p for p in cands if fill._path(p.url) == fill._path(url)]
        if same_path:
            return same_path[-1], None
        if cands:
            return cands[-1], None  # most recently opened tab of that site
        return None, {"status": "failed", "step": "attach", "detail": "no tab with that origin"}

    # ---------- main flow ----------
    async def handle(self, url, source, kind="login"):
        origin = origin_of(url)
        if isinstance(self.approver, AutoApproveLocalhost) and urlsplit(url).hostname not in LOCAL_HOSTS:
            return {"status": "failed", "step": "request", "detail": "test mode is localhost-only"}
        async with self.lock:
            try:
                res = await (self._run_consent(url, origin, source) if kind == "consent"
                             else self._run(url, origin, source))
            except Stopped as e:
                res = {"status": "denied", "step": e.step, "detail": e.detail}
            except Exception as e:  # Playwright timeouts, strict-mode errors, closed tabs …
                # first line only: Playwright call logs below it may echo locator details
                res = {"status": "failed", "step": "flow", "detail": f"{type(e).__name__}: {str(e).splitlines()[0][:100] if str(e) else ''}"}
        log(origin=origin, source=source, kind=kind, **res)
        report = asyncio.create_task(self._report(origin, kind, res))  # the caller must not wait for Telegram
        self.reports.add(report)
        report.add_done_callback(self.reports.discard)
        return res

    async def _report(self, origin, kind, res):
        """Tell the user how it ended, whoever asked. Silent when Telegram already said so."""
        if res["step"] in ("approval", "telegram_input", "fallback"):
            return
        what = "Consent" if kind == "consent" else "Login"
        head = {"ok": f"✅ {what} complete", "manual_needed": "🙋 This step needs you",
                "denied": f"⛔ {what} stopped"}.get(res["status"], f"❌ {what} failed")
        try:
            await self.approver.send(f"{head}\nSite: {origin}\nResult: {res['detail']}")
        except Exception as e:  # the result still goes back to the caller
            log(step="report", status="failed", detail=type(e).__name__)

    async def _locate(self, page):
        """Rule-based fast path first (no LLM, ~0s); the local LLM only for unusual forms."""
        plan = await locate.locate_fast(page)
        if plan:
            return plan, "rules"
        if self.args.force_llm_fail:
            raise RuntimeError("forced")
        await self.llm.up()
        return await locate.locate(page, self.llm.base, self.llm.model), "llm"

    async def _run(self, url, origin, source):
        page, fail = await self._page_for(url)
        if fail:
            return fail
        flow = Flow(self, origin)
        alias = flow.site.get("alias", flow.site["account"]) if flow.site else "none saved (Chrome autofill, or you type it here)"
        title = "📝 Approve sign-up?" if await fill.is_signup(page) else "🔐 Approve login?"
        if not await self.approver.ask(f"{title}\nSite: {origin}\nAccount: {alias}\nRequested by: {source}"):
            return {"status": "denied", "step": "approval", "detail": "user denied or timeout"}
        autofill_tried = False
        for step in range(4):
            try:
                plan, by = await self._locate(page)
            except Exception as e:
                log(origin=origin, step=f"locate{step}", status="llm_failed", detail=f"{type(e).__name__}: {e}"[:120])
                return await self._mano_path(page, flow)
            await flow.check_origin(page)
            uidx, pidx = plan.get("username_idx"), plan.get("password_idx")
            if pidx is None:  # two-step login: id first
                acct = None if await fill.is_filled(page, uidx) else await flow.account()
                await flow.check_origin(page)
                if not await page.evaluate('(i) => !!document.querySelector(`[data-lh-idx="${i}"]`)', plan["next_idx"]):
                    continue
                await fill.do_username_step(page, plan, acct)
                continue
            # 1) Chrome autofill: just press the login button
            if not autofill_tried and await fill.is_autofilled(page, pidx):
                autofill_tried = True
                await fill.submit(page, plan)
                status, detail = await fill.verify(page)
                if status != "failed":
                    return {"status": status, "step": f"verify(autofill,{by})", "detail": detail}
                log(origin=origin, step="autofill", status="not_accepted")
                continue  # page reloaded; locate again and use the next source
            # 2) Keychain / 3) Telegram input
            acct = None
            if uidx is not None and (autofill_tried or not await fill.is_filled(page, uidx)):
                acct = await flow.account()
            s = await flow.secret()
            try:
                await flow.check_origin(page)  # the Telegram wait can be long; re-check before typing
                if not await page.evaluate('(i) => !!document.querySelector(`[data-lh-idx="${i}"]`)', pidx):
                    plan, by = await self._locate(page)
                    if plan.get("password_idx") is None:
                        continue
                    await flow.check_origin(page)
                signup_url = await fill.do_password_step(page, plan, acct, s)
            finally:
                s = None
            status, detail = await fill.verify(page, signup_url)
            return {"status": status, "step": f"verify({by})", "detail": detail}
        return {"status": "failed", "step": "locate", "detail": "no password field after 4 steps"}

    async def _run_consent(self, url, origin, source):
        """Terms/privacy checkboxes. User picks required only / all / deny on Telegram."""
        page, fail = await self._page_for(url)
        if fail:
            return fail
        try:
            await self.llm.up()
            plan = await locate.locate_consent(page, self.llm.base, self.llm.model)
        except Exception as e:
            log(origin=origin, step="consent_locate", status="llm_failed", detail=f"{type(e).__name__}: {e}"[:120])
            return await self._manual("no consent checkboxes found")
        lines = [f"📋 Agree to these terms?\nSite: {origin}\nRequested by: {source}", "", "Required:"]
        lines += [f" • {plan['labels'][i]}" for i in plan["required"]] or [" • (only an \"agree to all\" option was found)"]
        if plan["optional"]:
            lines += ["Optional:"] + [f" • {plan['labels'][i]}" for i in plan["optional"]]
        if plan["all"] is not None:
            lines += [f"Agree-to-all option: {plan['labels'][plan['all']]}"]
        lines += [f"Button pressed at the end: {plan['labels'][plan['submit']]}" if plan["submit"] is not None
                  else "Button pressed at the end: none (checkboxes only)"]
        can_required = bool(plan["required"]) or (plan.get("all_is_checkbox") and bool(plan["optional"]))
        options = ([("Required only", "required")] if can_required else []) + [("Agree to all", "all"), ("Deny", False)]
        choice = await self.approver.ask("\n".join(lines), options=options)
        if not choice:
            return {"status": "denied", "step": "approval", "detail": "user denied or timeout"}
        if origin_of(page.url) != origin:  # the tab moved while we waited for the answer
            raise Stopped("origin_change", f"tab moved to {origin_of(page.url)}")
        if choice == "all" and plan["all"] is not None:
            targets = [plan["all"]]
        elif choice == "all":
            targets = plan["required"] + plan["optional"]
        else:
            targets = plan["required"] or ([plan["all"]] if plan["all"] is not None else [])
        untick = plan["optional"] if choice == "required" else []
        for i in dict.fromkeys(targets + untick):
            if not await page.evaluate('(idx) => !!document.querySelector(`[data-lh-idx="${idx}"]`)', i):
                return {"status": "failed", "step": "verify(consent)", "detail": "page changed while waiting for approval"}
        for i in targets:
            if not await fill.el(page, i).evaluate(CHECKED_JS):
                await fill.el(page, i).evaluate("e => e.click()")  # works for visually-hidden inputs too
        if untick:  # 'all'-only pages may also tick optional boxes; untick them
            if not plan["required"]:
                await asyncio.sleep(0.15)  # let async frameworks propagate agree-to-all state
            for i in untick:
                if await fill.el(page, i).evaluate(CHECKED_JS):
                    await fill.el(page, i).evaluate("e => e.click()")
        before = page.url
        if plan["submit"] is not None:
            await fill.el(page, plan["submit"]).click()
            await fill.settle(page)
            still = await page.evaluate(locate.CONSENT_PRESENT_JS)
            if page.url == before and still:
                return {"status": "failed", "step": "verify(consent)", "detail": "page did not advance"}
        return {"status": "ok", "step": "verify(consent)", "detail": f"agreed: {choice}"}

    async def _mano_path(self, page, flow):
        if self.args.no_mano or not mano.available():
            return await self._manual("login form not found (Mano-P fallback not available)")
        if mano.screen_locked():
            return await self._manual("LLM failed and screen is locked (Mano-P skipped)")
        try:
            pw_visible = await page.evaluate(fill.PW_COUNT_JS)
            if not await mano.click_field(page, "username"):
                return await self._manual("Mano-P could not click username")
            acct = await flow.account()
            await flow.check_origin(page)
            await fill.insert_into_focused(page, False, acct)
            if not pw_visible:  # two-step: submit the id and look again
                await page.keyboard.press("Enter")
                await fill.settle(page)
            if not await mano.click_field(page, "password"):
                return await self._manual("Mano-P could not click password")
            s = await flow.secret()
            await flow.check_origin(page)
            try:
                await fill.insert_into_focused(page, True, s)
            finally:
                s = None
            await page.keyboard.press("Enter")
            await fill.settle(page)
            status, detail = await fill.verify(page)
            return {"status": status, "step": "verify(mano)", "detail": detail}
        except Stopped:
            raise
        except Exception as e:
            return await self._manual(f"Mano-P path error: {type(e).__name__}")

    async def _manual(self, why):
        await self.approver.send(f"🙋 This step needs you: {why}")
        return {"status": "manual_needed", "step": "fallback", "detail": why}

    # ---------- servers ----------
    async def on_socket(self, reader, writer):
        try:
            try:
                raw = await asyncio.wait_for(reader.readline(), 10)
                if not raw:  # liveness probe connected and closed without sending a request
                    return
                req = json.loads(raw)
                if req.get("kind") not in ("login", "consent") or not is_web_url(req.get("tab_url")):
                    res = {"status": "failed", "step": "request", "detail": "bad request"}
                else:
                    res = await self.handle(req["tab_url"], source=req.get("source", "claude"), kind=req["kind"])
            except Exception as e:
                res = {"status": "failed", "step": "daemon", "detail": type(e).__name__}
            try:
                writer.write((json.dumps(res) + "\n").encode())
                await writer.drain()
            except ConnectionError:
                pass  # caller gone, or just a liveness probe
        finally:
            writer.close()

    async def main(self):
        HOME.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.umask(0o077)
        if sock_alive(self.sock):  # e.g. `/login-handoff start` while launchd's copy runs
            print("login-handoff already running on", self.sock, file=sys.stderr)
            return
        self.pw = await async_playwright().start()
        self.sock.unlink(missing_ok=True)
        server = await asyncio.start_unix_server(self.on_socket, path=str(self.sock))
        os.chmod(self.sock, 0o600)
        tasks = [server.serve_forever(), self.llm.reaper()]
        if not self.args.test_browser:
            tasks.append(self.keepalive())
        if isinstance(self.approver, Telegram):
            tasks.append(self.approver.poll_forever())
        print("login-handoff ready:", self.sock, "(test mode)" if self.args.test_browser else "")
        me = asyncio.current_task()
        asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, me.cancel)  # launchctl stop
        try:
            await asyncio.gather(*tasks)
        except asyncio.CancelledError:
            pass
        finally:
            server.close()
            await server.wait_closed()
            close = getattr(self.approver, "close", None)
            if close:
                await close()
            await self.pw.stop()
            self.llm.stop()
            self.sock.unlink(missing_ok=True)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--test-browser", action="store_true")
    ap.add_argument("--headless", action="store_true", help="with --test-browser: no visible window")
    ap.add_argument("--force-llm-fail", action="store_true")
    ap.add_argument("--no-mano", action="store_true")
    ap.add_argument("--telegram", action="store_true", help="with --test-browser: real Telegram approval")
    asyncio.run(Daemon(ap.parse_args()).main())
