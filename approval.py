"""Telegram approval channel. Only the configured chat_id is obeyed.

Messages the bot SENDS contain origin + account alias only — never passwords or page content.
When no stored credential exists, ask_text() asks the user to type it; the user's reply is
deleted from the chat right after it is read and is never logged.
"""
import asyncio
import secrets
import subprocess
import sys

import httpx


def bot_token():
    r = subprocess.run(["security", "find-generic-password", "-s", "login-handoff-telegram", "-w"],
                       capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError("Telegram token missing in Keychain (service login-handoff-telegram)")
    return r.stdout.strip()


class Telegram:
    def __init__(self, chat_id, on_command):
        self.chat_id = int(chat_id)
        self.api = f"https://api.telegram.org/bot{bot_token()}"
        self.pending = {}  # nonce -> (Future, options)
        self.on_command = on_command  # async (kind, url) -> None
        self.offset = 0
        self.waiting_text = None  # Future[str|None] while ask_text() waits
        self.waiting_label = ""

    async def _api(self, client, method, **body):
        """POST one Bot API method; returns (HTTP status, result). Never raises with the URL (= token) in it."""
        try:
            r = await client.post(f"{self.api}/{method}", json=body)
            return r.status_code, r.json().get("result")
        except (httpx.HTTPError, ValueError):
            return 0, None

    async def _call(self, client, method, **body):
        return (await self._api(client, method, **body))[0]

    async def send(self, text, buttons=None, force_reply=False):
        """Returns the id of the sent message."""
        body = {"chat_id": self.chat_id, "text": text}
        if buttons:
            body["reply_markup"] = {"inline_keyboard": [buttons]}
        elif force_reply:
            body["reply_markup"] = {"force_reply": True}
        code = 0
        async with httpx.AsyncClient(timeout=20) as c:
            for attempt in range(4):  # network blips, 429, 5xx
                code, sent = await self._api(c, "sendMessage", **body)
                if code == 200:
                    return sent["message_id"]
                if code in (400, 401, 403, 404):
                    break
                await asyncio.sleep(2 * (attempt + 1))
        raise RuntimeError(f"Telegram sendMessage failed (HTTP {code})")

    async def _reply(self, client, message_id, text):
        """Best-effort confirmation: a failure here must never affect the login itself."""
        await self._call(client, "sendMessage", chat_id=self.chat_id, text=text,
                         reply_parameters={"message_id": message_id, "allow_sending_without_reply": True})

    async def _delete(self, client, message_id):
        """Remove a typed secret from the chat; tell the user if Telegram did not do it."""
        for _ in range(3):
            if await self._call(client, "deleteMessage", chat_id=self.chat_id, message_id=message_id) == 200:
                return True
            await asyncio.sleep(1)
        await self.send("⚠️ 답장 메시지를 지우지 못했습니다. 비밀번호가 들어 있다면 직접 삭제해 주세요.")
        return False

    async def ask(self, text, timeout=300, options=None):
        """Inline-button question. options: [(label, value), ...]; default 승인(True)/거부(False).
        Timeout -> False."""
        options = options or [("승인", True), ("거부", False)]
        nonce = secrets.token_hex(6)
        fut = asyncio.get_running_loop().create_future()
        self.pending[nonce] = (fut, options)
        await self.send(text, [{"text": lbl, "callback_data": f"{i}:{nonce}"} for i, (lbl, _) in enumerate(options)])
        try:
            return await asyncio.wait_for(fut, timeout)
        except asyncio.TimeoutError:
            await self.send("⏱ 시간 초과 — 거부로 처리했습니다.")
            return False
        finally:
            self.pending.pop(nonce, None)

    async def ask_text(self, text, label, timeout=300):
        """Ask the user to type a value (ID / password / OTP). Returns None on timeout or /cancel.
        label ("example.com 비밀번호") names it in the confirmation, because the question itself is
        removed from the chat once it is answered or expired."""
        fut = asyncio.get_running_loop().create_future()
        self.waiting_text, self.waiting_label = fut, label
        question = None
        try:
            question = await self.send(text + "\n(답장하면 읽자마자 메시지를 삭제합니다 · 취소: /cancel)", force_reply=True)
            return await asyncio.wait_for(fut, timeout)
        except asyncio.TimeoutError:
            await self.send(f"⏱ 시간 초과 — {label} 입력을 취소했습니다.")
            return None
        finally:
            self.waiting_text = None
            if question:  # best effort; it holds no secret
                async with httpx.AsyncClient(timeout=20) as c:
                    await self._call(c, "deleteMessage", chat_id=self.chat_id, message_id=question)

    async def poll_forever(self):
        async with httpx.AsyncClient(timeout=40) as c:
            while True:
                try:
                    r = await c.get(f"{self.api}/getUpdates", params={"offset": self.offset, "timeout": 30})
                    if r.status_code != 200:
                        print(f"Telegram getUpdates: HTTP {r.status_code}", file=sys.stderr)
                        await asyncio.sleep(5)
                        continue
                    for u in r.json().get("result", []):
                        self.offset = u["update_id"] + 1
                        await self._handle(u, c)
                except Exception:
                    await asyncio.sleep(5)

    async def _handle(self, u, c):
        if "callback_query" in u:
            q = u["callback_query"]
            if q["from"]["id"] != self.chat_id:
                return
            idx, _, nonce = q.get("data", "").partition(":")
            entry = self.pending.get(nonce)
            if entry and not entry[0].done() and idx.isdigit() and int(idx) < len(entry[1]):
                label, value = entry[1][int(idx)]
                entry[0].set_result(value)
                note = f"{'✅' if value else '⛔'} [{label}] 확인했습니다."
            else:
                note = "⌛ 이미 처리됐거나 만료된 요청입니다."
            await self._call(c, "answerCallbackQuery", callback_query_id=q["id"], text=note)
            if q.get("message"):  # drop the buttons so it is clear the choice was taken
                mid = q["message"]["message_id"]
                await self._call(c, "editMessageReplyMarkup", chat_id=self.chat_id, message_id=mid)
                await self._reply(c, mid, note)
        elif "message" in u:
            m = u["message"]
            if m["chat"]["id"] != self.chat_id:
                return
            text = m.get("text") or ""
            if self.waiting_text and not self.waiting_text.done():
                if not text.strip():  # sticker, photo …: keep waiting
                    await self._reply(c, m["message_id"], "글자로 된 답장만 받을 수 있습니다. 다시 보내 주세요.")
                    return
                cancelled, label = text.strip() == "/cancel", self.waiting_label
                self.waiting_text.set_result(None if cancelled else text)
                deleted = await self._delete(c, m["message_id"])
                note = f"⛔ {label} 입력을 취소했습니다." if cancelled else f"✅ {label} 입력을 받았습니다. 이어서 진행합니다."
                if deleted and not cancelled:
                    note += " (보낸 메시지는 삭제함)"
                await self._call(c, "sendMessage", chat_id=self.chat_id, text=note)
                return
            if not text.startswith("/"):
                # Nothing is being asked: most likely a password sent after the timeout.
                if await self._delete(c, m["message_id"]):
                    await self.send("🧹 기다리던 입력이 없어 메시지를 지웠습니다. 필요하면 다시 요청해 주세요.")
                return
            parts = text.split()
            if len(parts) == 2 and parts[0] in ("/login", "/consent"):
                asyncio.create_task(self.on_command(parts[0][1:], parts[1]))


class AutoApproveLocalhost:
    """Test-only approver. The daemon refuses to use it for non-localhost origins."""

    async def send(self, text, buttons=None, force_reply=False):
        print("[approval/test]", text)

    async def ask(self, text, timeout=0, options=None):
        print("[approval/test] auto-approved (first option):", text)
        return options[0][1] if options else True

    async def ask_text(self, text, label, timeout=0):
        print("[approval/test] text input not available:", text)
        return None
