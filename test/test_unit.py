"""python -m unittest discover test   (no network, no browser, no Keychain)"""
import asyncio
import json
import os
import plistlib
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import approval  # noqa: E402
import daemon  # noqa: E402
import fill  # noqa: E402
import installer  # noqa: E402
import locate  # noqa: E402
import mano  # noqa: E402


def el(idx, tag="input", type="text", form=0, **kw):
    base = dict(name="", id="", placeholder="", aria="", autocomplete="", label="", text="", checked=None)
    return {"idx": idx, "tag": tag, "type": type, "form": form, **base, **kw}


class Locate(unittest.TestCase):
    def test_fast_path_ignores_search_and_social_buttons(self):
        els = [el(0, type="search", form=-1), el(1, name="uid", label="아이디"), el(2, type="password"),
               el(3, "button", "button", text="카카오로 로그인"), el(4, "button", "submit", text="로그인")]
        self.assertEqual(locate.plan_fast(els), {"password_idx": 2, "username_idx": 1, "submit_idx": 4})

    def test_secret_never_goes_to_a_text_field(self):
        with self.assertRaises(ValueError):
            locate.validate({"password_idx": 0}, [el(0)])

    def test_fast_path_handles_multiple_text_inputs(self):
        els = [el(0, name="uid", label="아이디"), el(1, type="password"),
               el(2, name="captcha_text", placeholder="Security text"),
               el(3, "button", "submit", text="로그인")]
        self.assertEqual(locate.plan_fast(els), {"password_idx": 1, "username_idx": 0, "submit_idx": 3})
        ambiguous = [el(0, name="a", label="First"), el(1, name="b", label="Second"),
                     el(2, type="password"), el(3, "button", "submit", text="로그인")]
        self.assertIsNone(locate.plan_fast(ambiguous))

    def test_fast_path_formless_login_requires_explicit_submit(self):
        formless = [el(0, form=-1, name="email", label="Email"), el(1, form=-1, type="password"),
                    el(2, "button", "submit", form=-1, text="검색"),
                    el(3, "button", "button", form=-1, text="Sign in")]
        self.assertEqual(locate.plan_fast(formless), {"password_idx": 1, "username_idx": 0, "submit_idx": 3})
        no_named_submit = [el(0, form=-1, name="email", label="Email"), el(1, form=-1, type="password"),
                           el(2, "button", "submit", form=-1, text="검색")]
        self.assertIsNone(locate.plan_fast(no_named_submit))

    def test_ask_llm_handles_extra_braces(self):
        reply = 'Note: ignoring {foo} field. {"username_idx": 0, "password_idx": 1, "submit_idx": 2, "next_idx": null} trailing {bar}'
        resp = mock.Mock(raise_for_status=mock.Mock(), json=mock.Mock(return_value={"choices": [{"message": {"content": reply}}]}))
        client = mock.AsyncMock()
        client.__aenter__.return_value = client
        client.post.return_value = resp
        with mock.patch.object(locate.httpx, "AsyncClient", return_value=client):
            plan = asyncio.run(locate.ask_llm([], "http://127.0.0.1:8090/v1", "m"))
        self.assertEqual(plan, {"username_idx": 0, "password_idx": 1, "submit_idx": 2, "next_idx": None})


class Otp(unittest.TestCase):
    def test_compound_field_names_count_as_otp_but_coupon_and_postal_codes_do_not(self):
        not_otp, is_otp = (re.compile(re.search(rf"const {n} = /(.+)/i;", fill.OTP_JS)[1], re.I) for n in ("notOtp", "isOtp"))
        for name, want in (("otp", True), ("otp_code", True), ("otpCode", True), ("auth_code", True), ("smsCode", True),
                           ("passcode", True), ("login_otp", True), ("인증번호", True), ("postal_code", False),
                           ("coupon_code", False), ("verify_password", False), ("password", False), ("uid", False)):
            self.assertEqual(bool(is_otp.search(name) and not not_otp.search(name)), want, name)


class Consent(unittest.TestCase):
    box = staticmethod(lambda i, label: el(i, type="checkbox", label=label, checked=False))

    def test_labels_cover_everything_clickable(self):
        els = [self.box(0, "전체 동의"), self.box(1, "[필수] 약관"), el(2, "button", "submit", text="동의하고 계속")]
        p = locate.validate_consent({"required_idx": [1], "optional_idx": [], "all_idx": 0, "submit_idx": 2}, els)
        self.assertEqual((p["all"], p["required"], p["submit"]), (0, [1], 2))
        self.assertEqual(set(p["labels"]), {0, 1, 2})

    def test_steered_llm_cannot_click_dangerous_buttons(self):
        els = [self.box(0, "[필수] 약관"), el(1, "button", "button", text="회원 탈퇴"),
               el(2, "button", "submit", text="결제 계속"), el(3, "button", "button", text="Delete all")]
        for bad in (1, 2, 3):
            p = locate.validate_consent({"required_idx": [0], "all_idx": bad, "submit_idx": bad}, els)
            self.assertIsNone(p["all"])
            self.assertIsNone(p["submit"])

    def test_validate_consent_deduplicates_and_rejects_text_input_all(self):
        els = [self.box(0, "전체 동의"), self.box(1, "[필수] 약관"), self.box(2, "[선택] 마케팅"),
               el(3, "input", "text", placeholder="Search all"), el(4, "button", "submit", text="동의하고 계속")]
        p = locate.validate_consent(
            {"all_idx": 0, "required_idx": [0, 1, 1], "optional_idx": [1, 2, 2], "submit_idx": 4}, els)
        self.assertEqual((p["all"], p["all_is_checkbox"], p["required"], p["optional"], p["submit"]),
                         (0, True, [1], [2], 4))
        with self.assertRaises(ValueError):
            locate.validate_consent({"all_idx": 3, "required_idx": [], "optional_idx": []}, els)


class ConsentFlow(unittest.IsolatedAsyncioTestCase):
    async def run_consent(self, plan, choice="all", dom_present=True):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(daemon, "LOG", Path(tmp, "log.txt")):
            d = daemon.Daemon(mock.Mock(test_browser=True, telegram=False, no_mano=False))
            d.llm.up = mock.AsyncMock()
            d.approver = mock.Mock(send=mock.AsyncMock(), ask=mock.AsyncMock(return_value=choice))
            page = mock.Mock(url="https://example.com/consent", evaluate=mock.AsyncMock(return_value=dom_present))
            d._page_for = mock.AsyncMock(return_value=(page, None))
            with mock.patch.object(daemon.locate, "locate_consent", mock.AsyncMock(return_value=plan)):
                res = await d._run_consent("https://example.com/consent", "https://example.com", "claude")
            options = d.approver.ask.call_args.kwargs["options"]
        return res, options

    async def test_omits_required_only_when_only_all_is_available(self):
        for all_is_checkbox, optional in ((False, [1]), (True, [])):
            plan = {"required": [], "optional": optional, "all": 0, "all_is_checkbox": all_is_checkbox,
                    "submit": None, "labels": {0: "Agree to all", 1: "Marketing"}}
            _, options = await self.run_consent(plan, choice=False)
            self.assertEqual([v for _, v in options], ["all", False])

    async def test_fails_when_consent_dom_changed_while_waiting(self):
        plan = {"required": [0], "optional": [], "all": None, "all_is_checkbox": False,
                "submit": None, "labels": {0: "[Required] Terms"}}
        res, options = await self.run_consent(plan, choice="required", dom_present=False)
        self.assertEqual([v for _, v in options], ["required", "all", False])
        self.assertEqual((res["status"], res["detail"]), ("failed", "page changed while waiting for approval"))


class Urls(unittest.TestCase):
    def test_userinfo_rejected(self):
        self.assertTrue(daemon.is_web_url("https://example.com/login"))
        for bad in ("https://trusted.com@evil.com/", "javascript:alert(1)", "file:///etc/passwd", None):
            self.assertFalse(daemon.is_web_url(bad))


class TelegramChat(unittest.IsolatedAsyncioTestCase):
    """Fakes the Bot API below _api, so send/_reply/_delete are the real ones."""

    def setUp(self):
        with mock.patch.object(approval, "bot_token", return_value="T"):
            self.t = approval.Telegram(1, mock.AsyncMock())
        self.calls, self.broken, self.delay, self.next_id = [], set(), 0, 100
        self.t._api = self.api
        real_sleep = asyncio.sleep
        p = mock.patch.object(approval.asyncio, "sleep", lambda s: real_sleep(0))
        p.start()
        self.addCleanup(p.stop)
        self.sleep = real_sleep

    async def asyncTearDown(self):
        await self.t.http.aclose()

    async def api(self, method, **body):
        await self.sleep(self.delay)
        self.calls.append((method, body))
        if method in self.broken:
            return 400, None
        self.next_id += 1
        return 200, {"message_id": self.next_id}

    async def settle(self):
        while self.t.background:
            await asyncio.gather(*self.t.background)
            await self.sleep(0)  # let finished tasks leave the set

    async def until(self, cond):
        for _ in range(500):
            if cond():
                return
            await self.sleep(0.001)
        self.fail("condition not reached")

    def msg(self, text, chat=1, mid=1000):
        self.t._handle({"message": {"chat": {"id": chat}, "message_id": mid, "text": text}})

    def press(self, data):
        self.t._handle({"callback_query": {"id": "q", "from": {"id": 1}, "data": data, "message": {"message_id": 5}}})

    def texts(self):
        return [b["text"] for m, b in self.calls if m == "sendMessage"]

    def deleted(self):
        return [b["message_id"] for m, b in self.calls if m == "deleteMessage"]

    async def ask_text(self, reply, label="password for example.com", timeout=5):
        task = asyncio.create_task(self.t.ask_text("Question?", label=label, timeout=timeout))
        await self.until(lambda: self.t.waiting_text or task.done())
        question = self.t.question_id
        if reply is not None:
            self.msg(reply)
        res = await task
        return res, question

    async def test_button_press_is_confirmed(self):
        for i, (label, value) in enumerate([("Approve", True), ("Deny", False)]):
            self.calls.clear()
            task = asyncio.create_task(self.t.ask("Login?"))
            await self.until(lambda: self.calls)
            self.press(f"{i}:{next(iter(self.t.pending))}")
            self.assertEqual(await task, value)
            self.assertIn(f"You chose [{label}]", self.texts()[-1])
            self.assertIn("editMessageReplyMarkup", [m for m, _ in self.calls])

    async def test_expired_button_is_not_confirmed_as_approved(self):
        self.press("0:gone")
        await self.settle()
        self.assertIn("expired", self.texts()[-1])
        self.assertNotIn("✅", self.texts()[-1])

    async def test_answer_is_confirmed_and_chat_cleaned(self):
        res, question = await self.ask_text("s3cret")
        await self.settle()
        self.assertEqual(res, "s3cret")
        self.assertCountEqual(self.deleted(), [question, 1000])
        self.assertIn("Received: password for example.com", self.texts()[-1])
        self.assertNotIn("s3cret", str(self.calls))

    async def test_question_is_removed_after_cancel_and_timeout(self):
        for reply, timeout in (("/cancel", 5), (None, 0.01)):
            self.calls.clear()
            res, question = await self.ask_text(reply, timeout=timeout)
            await self.settle()
            self.assertIsNone(res)
            self.assertIn(question, self.deleted())

    async def test_confirmation_comes_before_the_next_question(self):
        self.delay = 0.01
        task = asyncio.create_task(self.t.ask("Approve?"))
        await self.until(lambda: self.calls)

        async def flow():
            await task
            await self.t.ask_text("ID?", label="ID")
            await self.t.ask_text("Password?", label="password")
        run = asyncio.create_task(flow())
        self.press(f"0:{next(iter(self.t.pending))}")
        await self.until(lambda: self.t.waiting_text)
        first = self.t.waiting_text
        self.msg("me", mid=1000)
        await self.until(lambda: self.t.waiting_text not in (None, first))
        self.msg("pw", mid=1001)
        await run
        expected = ["Approve?", "✅ You chose", "ID?", "✅ Received: ID", "Password?", "✅ Received: password"]
        self.assertEqual(len(self.texts()), len(expected))
        for got, start in zip(self.texts(), expected):
            self.assertTrue(got.startswith(start), got)

    async def test_message_older_than_the_question_is_not_the_answer(self):
        task = asyncio.create_task(self.t.ask_text("Password?", label="password"))
        await self.until(lambda: self.t.waiting_text)
        self.msg("typed too early", mid=self.t.question_id - 1)
        self.assertFalse(self.t.waiting_text.done())
        self.msg("s3cret")
        self.assertEqual(await task, "s3cret")
        await self.settle()
        self.assertEqual(len(self.deleted()), 3)

    async def test_telegram_outage_after_the_answer_does_not_lose_it(self):
        task = asyncio.create_task(self.t.ask_text("Question?", label="password"))
        await self.until(lambda: self.t.waiting_text)
        self.broken = {"deleteMessage", "sendMessage"}
        self.msg("s3cret")
        with mock.patch("sys.stderr"):
            self.assertEqual(await task, "s3cret")
            await self.settle()

    async def test_slow_confirmation_does_not_block_and_still_deletes(self):
        done = []

        async def slow():
            await self.sleep(0.05)
            done.append(1)
        await self.t._first(slow(), patience=0.001)
        self.assertEqual(done, [])
        await self.settle()
        self.assertEqual(done, [1])

    async def test_failed_delete_is_reported_and_not_claimed(self):
        self.broken = {"deleteMessage"}
        await self.ask_text("s3cret")
        await self.settle()
        self.assertIn("couldn't delete", " ".join(self.texts()))
        self.assertNotIn("was deleted", " ".join(self.texts()))

    async def test_late_reply_is_deleted(self):
        self.msg("late-s3cret")
        await self.settle()
        self.assertEqual(self.deleted(), [1000])
        self.assertNotIn("late-s3cret", str(self.calls))

    async def test_sticker_keeps_waiting(self):
        task = asyncio.create_task(self.t.ask_text("Question?", label="password"))
        await self.until(lambda: self.t.waiting_text)
        self.msg(None)
        self.assertFalse(self.t.waiting_text.done())
        self.msg("ok")
        self.assertEqual(await task, "ok")

    async def test_failed_question_leaves_nothing_pending(self):
        self.broken = {"sendMessage"}
        with self.assertRaises(RuntimeError):
            await self.t.ask("Approve?")
        with self.assertRaises(RuntimeError):
            await self.t.ask_text("Question?", label="password")
        self.assertEqual((self.t.pending, self.t.waiting_text), ({}, None))

    async def test_strangers_are_ignored(self):
        self.msg("/login https://example.com", chat=2)
        await self.settle()
        self.t.on_command.assert_not_called()
        self.assertEqual(self.calls, [])

    async def test_command_with_bot_mention_is_tracked_and_run(self):
        gate = asyncio.Event()

        async def slow_cmd(kind, url):
            await gate.wait()

        self.t.on_command = mock.AsyncMock(side_effect=slow_cmd)
        self.msg("/login@my_bot https://example.com")
        self.assertEqual(len(self.t.background), 1)
        gate.set()
        await self.settle()
        self.t.on_command.assert_awaited_once_with("login", "https://example.com")

    async def test_stale_command_is_ignored_but_stale_text_is_deleted(self):
        old_ts = int(self.t.started_at) - 120
        self.t._handle({"message": {"chat": {"id": 1}, "message_id": 1001, "date": old_ts, "text": "/login https://example.com"}})
        self.t._handle({"message": {"chat": {"id": 1}, "message_id": 1002, "date": old_ts, "text": "old-secret"}})
        await self.settle()
        self.t.on_command.assert_not_called()
        self.assertEqual(self.deleted(), [1002])

    async def test_ask_timeout_removes_inline_buttons(self):
        res = await self.t.ask("Approve?", timeout=0.01)
        await self.settle()
        self.assertFalse(res)
        self.assertIn("editMessageReplyMarkup", [m for m, _ in self.calls])


class Language(unittest.TestCase):
    def test_bot_and_skill_text_is_english(self):
        """Korean belongs only in page matching (locate.py, fill.py), not in what people or Claude read."""
        for name in ("approval.py", "daemon.py", "skills/login-handoff/SKILL.md"):
            src = (Path(daemon.__file__).parent / name).read_text(encoding="utf-8")
            self.assertNotRegex(src, "[가-힣]", name)


class WallHook(unittest.TestCase):
    def run_hook(self, text, url="https://example.com/login"):
        with tempfile.TemporaryDirectory() as home:
            out = subprocess.run([sys.executable, str(Path(daemon.__file__).parent / "hooks/wall_detect.py")],
                                 input=json.dumps({"session_id": "t", "tool_input": {"url": url}, "tool_response": text}),
                                 env={**os.environ, "LH_HOME": home}, capture_output=True, text=True).stdout
        return json.loads(out)["hookSpecificOutput"]["additionalContext"] if out else ""

    def test_korean_and_english_walls_give_an_english_hint(self):
        for text, what in (("아이디 비밀번호 로그인", "a login or password step"), ("Password. Sign in", "a login or password step"),
                           ("[필수] 이용약관 동의", "consent checkboxes")):
            hint = self.run_hook(text)
            self.assertIn(what, hint)
            self.assertNotRegex(hint, "[가-힣]")

    def test_ordinary_page_gives_no_hint(self):
        self.assertEqual(self.run_hook("Weather today: sunny"), "")

    def test_distant_password_and_login_words_give_no_hint(self):
        article = "Always use a strong password manager. " + ("x " * 600) + "Users often forget their login date."
        self.assertEqual(self.run_hook(article), "")

    def test_password_field_counts_however_far_the_login_word_is(self):
        page = 'heading "로그인"\n' + ("x " * 600) + 'textbox "비밀번호" type="password"'
        self.assertIn("a login or password step", self.run_hook(page))

    def test_hook_quotes_req_and_rejects_userinfo_url(self):
        import shlex
        req_path = Path(daemon.__file__).parent / "request.py"
        with tempfile.TemporaryDirectory() as home:
            s = daemon.socket.socket(daemon.socket.AF_UNIX)
            sock_path = Path(home, "sock")
            s.bind(str(sock_path))
            s.listen(1)
            try:
                out = subprocess.run([sys.executable, str(Path(daemon.__file__).parent / "hooks/wall_detect.py")],
                                     input=json.dumps({"session_id": "t", "tool_input": {"url": "https://a.com@evil.com/"},
                                                       "tool_response": "Password. Sign in"}),
                                     env={**os.environ, "LH_HOME": home}, capture_output=True, text=True).stdout
            finally:
                s.close()
        hint = json.loads(out)["hookSpecificOutput"]["additionalContext"]
        self.assertIn(f"python3 {shlex.quote(str(req_path))} <URL of the current tab>", hint)
        self.assertNotIn("evil.com", hint)


class PortSyncHelper(unittest.TestCase):
    def test_builds_cleanly_and_handles_valid_missing_malformed_and_symlink(self):
        with tempfile.TemporaryDirectory() as tmp:
            binary = Path(tmp, "devtools-port-sync")
            src = Path(daemon.__file__).parent / "port-sync/devtools-port-sync.c"
            cc = subprocess.run(["cc", "-O2", "-Wall", "-o", str(binary), str(src)], capture_output=True, text=True)
            self.assertEqual(cc.returncode, 0, cc.stderr)
            self.assertEqual(cc.stderr, "")

            home = Path(tmp, "home")
            active = home / "Library/Application Support/Google/Chrome/DevToolsActivePort"
            state = home / ".login-handoff"
            cdp_ws = state / "cdp_ws"
            active.parent.mkdir(parents=True)
            env = {"HOME": str(home)}

            # Valid DevToolsActivePort -> writes ws URL with 0600 mode
            active.write_text("9222\n/devtools/browser/abc-123\n")
            r = subprocess.run([str(binary)], env=env)
            self.assertEqual(r.returncode, 0)
            self.assertEqual(cdp_ws.read_text(), "ws://127.0.0.1:9222/devtools/browser/abc-123\n")
            self.assertEqual(cdp_ws.stat().st_mode & 0o777, 0o600)

            # Malformed file -> exit 1 and drops stale cdp_ws
            active.write_text("notaport\n/devtools/browser/abc-123\n")
            self.assertEqual(subprocess.run([str(binary)], env=env).returncode, 1)
            self.assertFalse(cdp_ws.exists())

            # Missing file -> exit 1 and drops stale cdp_ws
            cdp_ws.write_text("stale\n")
            active.unlink()
            self.assertEqual(subprocess.run([str(binary)], env=env).returncode, 1)
            self.assertFalse(cdp_ws.exists())

            # Symlink at cdp_ws.tmp -> refused (non-zero) and target untouched
            target = Path(tmp, "target.txt")
            target.write_text("keep")
            (state / "cdp_ws.tmp").symlink_to(target)
            active.write_text("9222\n/devtools/browser/abc-123\n")
            self.assertNotEqual(subprocess.run([str(binary)], env=env).returncode, 0)
            self.assertEqual(target.read_text(), "keep")


class StopsBeforeTyping(unittest.IsolatedAsyncioTestCase):
    """A refusal or a missing answer ends the request as "denied" and nothing reaches the page."""

    async def run_flow(self, mano_path=False, tab="https://example.com/login", secret="s3cret", stay=True):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(daemon, "LOG", Path(tmp, "log.txt")):
            d = daemon.Daemon(mock.Mock(test_browser=True, telegram=False, no_mano=False))
            d.approver = mock.Mock(send=mock.AsyncMock(), ask=mock.AsyncMock(side_effect=[True, stay]),
                                   ask_text=mock.AsyncMock(side_effect=["me", secret]))
            page = mock.Mock(url=tab, evaluate=mock.AsyncMock(return_value=1))
            d._page_for = mock.AsyncMock(return_value=(page, None))
            d._locate = mock.AsyncMock(side_effect=ValueError("no form") if mano_path else None,
                                       return_value=({"username_idx": 0, "password_idx": 1}, "rules"))
            no = mock.AsyncMock(return_value=False)
            with mock.patch.multiple(daemon.fill, is_signup=no, is_filled=no, is_autofilled=no,
                                     do_password_step=mock.AsyncMock(), insert_into_focused=mock.AsyncMock()), \
                    mock.patch.multiple(daemon.mano, available=lambda: True, screen_locked=lambda: False,
                                        click_field=mock.AsyncMock(return_value=True)):
                res = await d.handle("https://example.com/login", "claude")
                typed = [c.args[-1] for f in (daemon.fill.do_password_step, daemon.fill.insert_into_focused)
                         for c in f.call_args_list]
            await asyncio.gather(*d.reports)
        return res, typed

    async def test_no_password_given(self):
        for mano_path in (False, True):
            res, typed = await self.run_flow(mano_path, secret=None)
            self.assertEqual((res["status"], res["step"], res["detail"]), ("denied", "telegram_input", "no password given"))
            self.assertNotIn("s3cret", typed)

    async def test_refused_origin(self):
        for mano_path in (False, True):
            res, typed = await self.run_flow(mano_path, tab="https://sso.example.net/", stay=False)
            self.assertEqual((res["status"], res["step"], res["detail"]),
                             ("denied", "origin_change", "tab moved to https://sso.example.net"))
            self.assertEqual(typed, [])


class ManoClick(unittest.TestCase):
    def click(self, code, locked=False):
        with tempfile.TemporaryDirectory() as tmp:
            stub = Path(tmp, "mano-cua")
            stub.write_text(f'#!/bin/sh\necho "$@" > "{tmp}/args"\nexit {code}\n')
            stub.chmod(0o755)
            with mock.patch.multiple(mano, MANO=str(stub), LOCK=f"{tmp}/lock", screen_locked=lambda: locked), \
                    mock.patch.object(mano.subprocess, "run"), mock.patch.object(mano.time, "sleep"):
                res = mano._click("click it")
            return res, Path(tmp, "args").read_text() if Path(tmp, "args").exists() else ""

    def test_result_follows_the_exit_code(self):
        self.assertEqual(self.click(0), (True, "run --local --minimize --max-steps 5 click it\n"))
        self.assertFalse(self.click(1)[0])

    def test_locked_screen_runs_nothing(self):
        self.assertEqual(self.click(0, locked=True), (False, ""))

    def test_stop_event_terminates_running_process(self):
        import threading
        import time
        with tempfile.TemporaryDirectory() as tmp:
            stub = Path(tmp, "mano-cua")
            stub.write_text("#!/bin/sh\nsleep 30\n")
            stub.chmod(0o755)
            stop = threading.Event()
            timer = threading.Timer(0.15, stop.set)
            timer.start()
            t0 = time.monotonic()
            try:
                with mock.patch.multiple(mano, MANO=str(stub), LOCK=f"{tmp}/lock", screen_locked=lambda: False), \
                        mock.patch.object(mano.subprocess, "run"), mock.patch.object(mano.time, "sleep"):
                    res = mano._click("click it", stop=stop)
            finally:
                timer.cancel()
            self.assertFalse(res)
            self.assertLess(time.monotonic() - t0, 5)


class LoginAndAttach(unittest.IsolatedAsyncioTestCase):
    async def test_failed_autofill_overwrites_username_on_fallback(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(daemon, "LOG", Path(tmp, "log.txt")):
            d = daemon.Daemon(mock.Mock(test_browser=True, telegram=False, no_mano=False))
            d.approver = mock.Mock(send=mock.AsyncMock(), ask=mock.AsyncMock(return_value=True),
                                   ask_text=mock.AsyncMock(side_effect=["correct-id", "pw"]))
            page = mock.Mock(url="https://example.com/login", evaluate=mock.AsyncMock(return_value=True))
            d._page_for = mock.AsyncMock(return_value=(page, None))
            d._locate = mock.AsyncMock(return_value=({"username_idx": 0, "password_idx": 1}, "rules"))
            pw_step = mock.AsyncMock(return_value=None)
            with mock.patch.multiple(daemon.fill, is_signup=mock.AsyncMock(return_value=False),
                                     is_autofilled=mock.AsyncMock(return_value=True),
                                     is_filled=mock.AsyncMock(return_value=True),
                                     submit=mock.AsyncMock(),
                                     verify=mock.AsyncMock(side_effect=[("failed", "still on login"), ("ok", "logged in")]),
                                     do_password_step=pw_step):
                res = await d._run("https://example.com/login", "https://example.com", "claude")
            self.assertEqual(res["status"], "ok")
            self.assertEqual(pw_step.call_args.args[2], "correct-id")

    async def test_missing_keychain_falls_back_to_telegram_when_enabled(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(daemon, "LOG", Path(tmp, "log.txt")):
            d = daemon.Daemon(mock.Mock(test_browser=True, telegram=False, no_mano=False))
            d.args.test_browser = False
            d.sites = {"https://example.com": {"keychain_server": "example.com", "account": "me"}}
            d.cfg = {"telegram_secret_input": True}
            d.approver = mock.Mock(send=mock.AsyncMock(), ask_text=mock.AsyncMock(return_value="typed-pw"))
            flow = daemon.Flow(d, "https://example.com")
            with mock.patch.object(daemon.fill, "keychain_password", side_effect=RuntimeError("missing")):
                self.assertEqual(await flow.secret(), "typed-pw")
            d.cfg = {"telegram_secret_input": False}
            d.approver.ask_text.reset_mock()
            with mock.patch.object(daemon.fill, "keychain_password", side_effect=RuntimeError("missing")):
                with self.assertRaises(daemon.Stopped):
                    await flow.secret()
            d.approver.ask_text.assert_not_called()
            d.approver.send.assert_called_once()

    async def test_finish_attach_survives_telegram_send_failure(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(daemon, "LOG", Path(tmp, "log.txt")):
            d = daemon.Daemon(mock.Mock(test_browser=True, telegram=False, no_mano=False))
            d.approver.send = mock.AsyncMock(side_effect=RuntimeError("telegram down"))
            browser = mock.Mock(contexts=[mock.Mock()])
            conn = asyncio.create_task(asyncio.sleep(0, result=browser))
            ctx = await d._finish_attach(conn)
            self.assertIs(ctx, browser.contexts[0])
            self.assertIs(d.browser, browser)

    async def test_empty_socket_probe_closes_without_error_json(self):
        d = daemon.Daemon(mock.Mock(test_browser=True, telegram=False, no_mano=False))
        reader = mock.Mock(readline=mock.AsyncMock(return_value=b""))
        writer = mock.Mock(write=mock.Mock(), drain=mock.AsyncMock(), close=mock.Mock())
        await d.on_socket(reader, writer)
        writer.write.assert_not_called()
        writer.close.assert_called_once()


class Installer(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = self.home = Path(tmp.name)
        state = self.state = home / ".login-handoff"
        for p in (mock.patch.multiple(installer, STATE=state, CONFIG=state / "config.json", BIN=state / "bin/helper",
                                      AGENTS=home / "agents", SKILL=home / "skills/SKILL.md", build_helper=mock.Mock()),
                  mock.patch("builtins.print")):
            p.start()
            self.addCleanup(p.stop)

    def backups(self):
        return list(self.state.glob("SKILL.*.md"))

    def test_rerun_updates_the_skill_without_a_backup(self):
        installer.write_files()
        with mock.patch.object(installer, "render", return_value="new version"):
            installer.install_skill()
        self.assertEqual(installer.SKILL.read_text(), "new version")
        self.assertEqual(self.backups(), [])

    def test_a_skill_file_we_did_not_write_is_backed_up(self):
        installer.write_files()
        installer.SKILL.write_text("my edits")
        installer.install_skill()
        self.assertIn("/login-handoff", installer.SKILL.read_text())
        self.assertEqual([b.read_text() for b in self.backups()], ["my edits"])

    def test_rerun_keeps_config_and_plist_environment(self):
        installer.write_files()
        self.assertEqual(installer.CONFIG.stat().st_mode & 0o777, 0o600)
        installer.CONFIG.write_text('{"telegram_chat_id": 5}')
        plist = installer.AGENTS / f"{installer.DAEMON}.plist"
        old = plistlib.loads(plist.read_bytes())
        plist.write_bytes(plistlib.dumps({**old, "EnvironmentVariables": {"HF_HOME": "/x"}, "ProgramArguments": ["old"]}))
        installer.write_files()
        self.assertEqual(installer.CONFIG.read_text(), '{"telegram_chat_id": 5}')
        self.assertEqual(plistlib.loads(plist.read_bytes()), {**old, "EnvironmentVariables": {"HF_HOME": "/x"}})

    def test_only_a_private_chat_with_the_exact_code_is_accepted(self):
        def msg(text, id, type="private"):
            return {"update_id": id, "message": {"text": text, "chat": {"id": id, "type": type}}}
        noise = [msg("/start", 1), msg("abcd1234x", 2), msg("abcd1234", 3, "group"), {"update_id": 4, "callback_query": {}}]
        self.assertIsNone(installer.chat_with_code(noise, "abcd1234"))
        self.assertEqual(installer.chat_with_code(noise + [msg(" abcd1234 ", 7)], "abcd1234"), 7)

    def test_chat_id_is_saved_and_other_settings_kept(self):
        installer.write_files()
        installer.write_private(installer.CONFIG, json.dumps({"telegram_chat_id": installer.PLACEHOLDER_CHAT, "auto_allow": False}))
        update = [{"update_id": 9, "message": {"text": "c0de", "chat": {"id": 42, "type": "private"}}}]
        with mock.patch.object(installer, "bot_api", return_value=(200, update)) as api, \
                mock.patch.object(installer, "loaded", return_value=False), \
                mock.patch.object(installer.secrets, "token_hex", return_value="c0de"):
            installer.setup_chat_id("T", "bot")
            self.assertEqual(json.loads(installer.CONFIG.read_text()), {"telegram_chat_id": 42, "auto_allow": False})
            self.assertEqual(installer.CONFIG.stat().st_mode & 0o777, 0o600)
            self.assertEqual(api.call_args.kwargs["offset"], 10)
            api.reset_mock()
            installer.setup_chat_id("T", "bot")  # already set: must not poll again
            api.assert_not_called()

    def test_port_sync_problem_waits_past_never_exited(self):
        outputs = [
            "state = running\nlast exit code = (never exited)\n",
            "state = not running\nlast exit code = 0\n",
        ]
        results = [mock.Mock(stdout="")] + [mock.Mock(stdout=o) for o in outputs]
        with mock.patch.object(installer, "launchctl", side_effect=results), \
                mock.patch.object(installer.time, "sleep"):
            self.assertIsNone(installer.port_sync_problem())


class HelperBuild(unittest.TestCase):
    def test_build_helper_warns_on_source_change_without_rebuilding(self):
        with tempfile.TemporaryDirectory() as tmp:
            bin_path = Path(tmp, "bin/helper")
            bin_path.parent.mkdir(parents=True)
            bin_path.write_bytes(b"existing-binary")
            bin_path.with_suffix(".sha256").write_text("old-hash")
            with mock.patch.object(installer, "BIN", bin_path), \
                    mock.patch.object(installer.subprocess, "run") as run, \
                    mock.patch("builtins.print") as out:
                installer.build_helper()
            run.assert_not_called()
            self.assertEqual(bin_path.read_bytes(), b"existing-binary")
            self.assertIn("devtools-port-sync.c has changed", " ".join(str(a) for c in out.call_args_list for a in c.args))


class Report(unittest.IsolatedAsyncioTestCase):
    async def test_outcome_is_reported_once(self):
        d = mock.Mock(approver=mock.Mock(send=mock.AsyncMock()))
        for step, status, sent in (("verify(rules)", "ok", True), ("verify(rules)", "failed", True),
                                   ("approval", "denied", False), ("fallback", "manual_needed", False)):
            d.approver.send.reset_mock()
            await daemon.Daemon._report(d, "https://example.com", "login", {"status": status, "step": step, "detail": "x"})
            self.assertEqual(d.approver.send.called, sent, step)

    async def test_caller_gets_the_result_while_telegram_hangs(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(daemon, "LOG", Path(tmp, "log.txt")):
            args = mock.Mock(test_browser=True, telegram=False)
            d = daemon.Daemon(args)
            d._run = mock.AsyncMock(return_value={"status": "ok", "step": "verify(rules)", "detail": "logged in"})
            hang = asyncio.Event()
            d.approver.send = mock.AsyncMock(side_effect=hang.wait)
            res = await asyncio.wait_for(d.handle("http://127.0.0.1/login", "claude"), 1)
            self.assertEqual(res["status"], "ok")
            await asyncio.sleep(0)
            d.approver.send.assert_called_once()
            hang.set()
            await asyncio.gather(*d.reports)


if __name__ == "__main__":
    unittest.main()
