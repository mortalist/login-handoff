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

    async def test_strangers_are_ignored(self):
        await self.t._handle(self.msg("/login https://example.com", chat=2), None)
        self.t.on_command.assert_not_called()
        self.assertEqual(self.methods(), [])


if __name__ == "__main__":
    unittest.main()
