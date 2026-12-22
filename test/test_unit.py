"""python -m unittest discover test   (no network, no browser, no Keychain)"""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import approval  # noqa: E402
import daemon  # noqa: E402
import locate  # noqa: E402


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


class Urls(unittest.TestCase):
    def test_userinfo_rejected(self):
        self.assertTrue(daemon.is_web_url("https://example.com/login"))
        for bad in ("https://trusted.com@evil.com/", "javascript:alert(1)", "file:///etc/passwd", None):
            self.assertFalse(daemon.is_web_url(bad))


class TelegramChat(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        with mock.patch.object(approval, "bot_token", return_value="T"):
            self.t = approval.Telegram(1, mock.AsyncMock())
        self.t._call = mock.AsyncMock(return_value=200)
        self.t.send = mock.AsyncMock()

    def msg(self, text, chat=1):
        return {"message": {"chat": {"id": chat}, "message_id": 7, "text": text}}

    def methods(self):
        return [c.args[1] for c in self.t._call.call_args_list]

    async def test_reply_is_returned_and_deleted(self):
        fut = self.t.waiting_text = daemon.asyncio.get_running_loop().create_future()
        await self.t._handle(self.msg("s3cret"), None)
        self.assertEqual(fut.result(), "s3cret")
        self.assertIn("deleteMessage", self.methods())

    async def test_late_reply_is_deleted(self):
        await self.t._handle(self.msg("late-s3cret"), None)
        self.assertIn("deleteMessage", self.methods())
        self.assertNotIn("late-s3cret", str(self.t.send.call_args_list))

    async def test_failed_delete_is_reported(self):
        self.t._call.return_value = 400
        with mock.patch.object(approval.asyncio, "sleep", mock.AsyncMock()):
            await self.t._handle(self.msg("late-s3cret"), None)
        self.assertIn("지우지 못했습니다", str(self.t.send.call_args_list))

    async def test_failed_delete_does_not_claim_success(self):
        self.t._call.return_value = 400
        with mock.patch.object(approval.asyncio, "sleep", mock.AsyncMock()):
            await self.t._handle(self.msg("late-s3cret"), None)
        self.assertNotIn("메시지를 지웠습니다", str(self.t.send.call_args_list))

    def sent(self):
        return " ".join(c.kwargs.get("text", "") for c in self.t._call.call_args_list)

    async def press(self, data):
        await self.t._handle({"callback_query": {"id": "q", "from": {"id": 1}, "data": data,
                                                 "message": {"message_id": 5}}}, None)

    async def test_button_press_is_confirmed(self):
        for i, (label, value) in enumerate([("승인", True), ("거부", False)]):
            self.t._call.reset_mock()
            fut = daemon.asyncio.get_running_loop().create_future()
            self.t.pending["n"] = (fut, [("승인", True), ("거부", False)])
            await self.press(f"{i}:n")
            self.assertEqual(fut.result(), value)
            self.assertIn(f"[{label}] 확인", self.sent())
            self.assertIn("editMessageReplyMarkup", self.methods())

    async def test_expired_button_is_not_confirmed_as_approved(self):
        await self.press("0:gone")
        self.assertIn("만료", self.sent())
        self.assertNotIn("✅", self.sent())

    async def test_typed_answer_is_confirmed_without_repeating_it(self):
        self.t.waiting_text = daemon.asyncio.get_running_loop().create_future()
        await self.t._handle(self.msg("s3cret"), None)
        self.assertIn("입력을 받았습니다", self.sent())
        self.assertNotIn("s3cret", str(self.t._call.call_args_list))

    async def test_failed_confirmation_does_not_lose_the_answer(self):
        self.t._call.return_value = 0
        fut = self.t.waiting_text = daemon.asyncio.get_running_loop().create_future()
        with mock.patch.object(approval.asyncio, "sleep", mock.AsyncMock()):
            await self.t._handle(self.msg("s3cret"), None)
        self.assertEqual(fut.result(), "s3cret")
        self.assertNotIn("삭제함", self.sent())

    async def ask(self, reply, timeout=5):
        self.t.send = mock.AsyncMock(return_value=42)
        task = daemon.asyncio.create_task(self.t.ask_text("비밀번호?", label="example.com 비밀번호", timeout=timeout))
        await daemon.asyncio.sleep(0)
        if reply:
            await self.t._handle(self.msg(reply), None)
        res = await task
        gone = [c.kwargs["message_id"] for c in self.t._call.call_args_list if c.args[1] == "deleteMessage"]
        return res, gone

    async def test_question_is_removed_after_the_answer(self):
        self.assertEqual(await self.ask("s3cret"), ("s3cret", [7, 42]))
        self.assertIn("example.com 비밀번호 입력을 받았습니다", self.sent())

    async def test_question_is_removed_after_cancel_and_timeout(self):
        self.assertEqual(await self.ask("/cancel"), (None, [7, 42]))
        self.t._call.reset_mock()
        self.assertEqual(await self.ask(None, timeout=0.01), (None, [42]))

    async def test_sticker_keeps_waiting(self):
        fut = self.t.waiting_text = daemon.asyncio.get_running_loop().create_future()
        await self.t._handle(self.msg(None), None)
        self.assertFalse(fut.done())

    async def test_strangers_are_ignored(self):
        await self.t._handle(self.msg("/login https://example.com", chat=2), None)
        self.t.on_command.assert_not_called()
        self.assertEqual(self.methods(), [])


class Report(unittest.IsolatedAsyncioTestCase):
    async def test_outcome_is_reported_once(self):
        d = mock.Mock(approver=mock.Mock(send=mock.AsyncMock()))
        for step, status, sent in (("verify(rules)", "ok", True), ("verify(rules)", "failed", True),
                                   ("approval", "denied", False), ("fallback", "manual_needed", False)):
            d.approver.send.reset_mock()
            await daemon.Daemon._report(d, "https://example.com", "login", {"status": status, "step": step, "detail": "x"})
            self.assertEqual(d.approver.send.called, sent, step)


if __name__ == "__main__":
    unittest.main()
