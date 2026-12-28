"""Telegram approval channel. Only the configured chat_id is obeyed.

Messages the bot SENDS contain origin + account alias only — never passwords or page content.
When no stored credential exists, ask_text() asks the user to type it; the user's reply is
deleted from the chat right after it is read and is never logged.
"""
import asyncio
import secrets
import subprocess
import sys
import time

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
        self.pending = {}  # nonce -> (Future[(index, callback query)], number of options)
        self.on_command = on_command  # async (kind, url) -> None
        self.offset = 0
        self.waiting_text = None  # Future[(message_id, text)] while ask_text() waits
        self.question_id = 0  # only messages after this one can answer it
        self.started_at = time.time()
        self.http = httpx.AsyncClient(timeout=20)
        self.background = set()

    async def close(self):
        await self.http.aclose()

    def _spawn(self, coro):
        """Run a best-effort chat update without holding up the login or the polling loop."""
        async def quiet():
            try:
                await coro
            except Exception as e:
                print(f"Telegram update failed: {type(e).__name__}", file=sys.stderr)
        task = asyncio.create_task(quiet())
        self.background.add(task)
        task.add_done_callback(self.background.discard)
        return task

    async def _first(self, coro, patience=8):
        """Let a confirmation land before the next question is sent. If Telegram is slow, move on;
        it keeps running (a typed secret must still get deleted)."""
        await asyncio.wait({self._spawn(coro)}, timeout=patience)

    async def _api(self, method, **body):
        """POST one Bot API method; returns (HTTP status, result). Never raises with the URL (= token) in it."""
        try:
            r = await self.http.post(f"{self.api}/{method}", json=body)
            data = r.json()
            return r.status_code, data.get("result") if isinstance(data, dict) else None
        except (httpx.HTTPError, ValueError):
            return 0, None

    async def send(self, text, buttons=None, force_reply=False):
        """Returns the id of the sent message."""
        body = {"chat_id": self.chat_id, "text": text}
        if buttons:
            body["reply_markup"] = {"inline_keyboard": [buttons]}
        elif force_reply:
            body["reply_markup"] = {"force_reply": True}
        code = 0
        for attempt in range(4):  # network blips, 429, 5xx
            code, sent = await self._api("sendMessage", **body)
            if code == 200 and isinstance(sent, dict) and "message_id" in sent:
                return sent["message_id"]
            if code in (400, 401, 403, 404):
                break
            await asyncio.sleep(2 * (attempt + 1))
        raise RuntimeError(f"Telegram sendMessage failed (HTTP {code})")

    async def _reply(self, message_id, text):
        await self._api("sendMessage", chat_id=self.chat_id, text=text,
                        reply_parameters={"message_id": message_id, "allow_sending_without_reply": True})

    async def _delete(self, message_id):
        """Remove a typed secret from the chat; tell the user if Telegram did not do it."""
        for _ in range(3):
            if (await self._api("deleteMessage", chat_id=self.chat_id, message_id=message_id))[0] == 200:
                return True
            await asyncio.sleep(1)
        await self.send("⚠️ I couldn't delete your message. If it contains a password, please delete it yourself.")
        return False

    async def _confirm_button(self, q, note):
        await self._api("answerCallbackQuery", callback_query_id=q["id"], text=note)
        if q.get("message"):  # drop the buttons so it is clear the choice was taken
            mid = q["message"]["message_id"]
            await self._api("editMessageReplyMarkup", chat_id=self.chat_id, message_id=mid)
            await self._reply(mid, note)

    async def _confirm_text(self, message_id, label, cancelled):
        deleted = await self._delete(message_id)
        note = f"⛔ Cancelled: {label}." if cancelled else f"✅ Received: {label}. Continuing."
        if deleted and not cancelled:
            note += " (Your message was deleted.)"
        await self.send(note)

    async def _drop_unexpected(self, message_id):
        """Nothing is being asked: most likely a password sent after the timeout."""
        if await self._delete(message_id):
            await self.send("🧹 I wasn't waiting for an answer, so I deleted your message. Please start the request again if you still need it.")

    async def ask(self, text, timeout=300, options=None):
        """Inline-button question. options: [(label, value), ...]; default Approve(True)/Deny(False).
        Timeout -> False."""
        options = options or [("Approve", True), ("Deny", False)]
        nonce = secrets.token_hex(6)
        fut = asyncio.get_running_loop().create_future()
        self.pending[nonce] = (fut, len(options))
        try:
            mid = await self.send(text, [{"text": lbl, "callback_data": f"{i}:{nonce}"} for i, (lbl, _) in enumerate(options)])
            await asyncio.wait({fut}, timeout=timeout)
        finally:
            self.pending.pop(nonce, None)
        if not fut.done():
            self._spawn(self._api("editMessageReplyMarkup", chat_id=self.chat_id, message_id=mid))
            await self.send("⏱ Timed out. The request was denied.")
            return False
        idx, q = fut.result()
        label, value = options[idx]
        await self._first(self._confirm_button(q, f"{'✅' if value else '⛔'} You chose [{label}]."))
        return value

    async def ask_text(self, text, label, timeout=300):
        """Ask the user to type a value (ID / password / OTP). Returns None on timeout or /cancel.
        label ("password for example.com") names it in the confirmation, because the question itself is
        removed from the chat once it is answered or expired."""
        fut = asyncio.get_running_loop().create_future()
        question = await self.send(text + "\n(Your reply is deleted as soon as it is read. Send /cancel to stop.)", force_reply=True)
        self.waiting_text, self.question_id = fut, question
        try:
            await asyncio.wait({fut}, timeout=timeout)
        finally:
            self.waiting_text = None
            self._spawn(self._api("deleteMessage", chat_id=self.chat_id, message_id=question))  # holds no secret
        if not fut.done():
            await self.send(f"⏱ Timed out waiting for the {label}. The request was cancelled.")
            return None
        message_id, answer = fut.result()
        cancelled = answer.strip() == "/cancel"
        await self._first(self._confirm_text(message_id, label, cancelled))
        return None if cancelled else answer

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
                        self._handle(u)
                except Exception:
                    await asyncio.sleep(5)

    def _handle(self, u):
        """Must not wait for anything: a slow call here would delay the next answer."""
        if "callback_query" in u:
            q = u["callback_query"]
            if q["from"]["id"] != self.chat_id:
                return
            idx, _, nonce = q.get("data", "").partition(":")
            fut, count = self.pending.get(nonce, (None, 0))
            if fut and not fut.done() and idx.isdigit() and int(idx) < count:
                fut.set_result((int(idx), q))
            else:
                self._spawn(self._confirm_button(q, "⌛ This request has expired or was already answered."))
        elif "message" in u:
            m = u["message"]
            if m["chat"]["id"] != self.chat_id:
                return
            text, mid = m.get("text") or "", m["message_id"]
            if self.waiting_text and not self.waiting_text.done() and mid > self.question_id:
                if text.strip():
                    self.waiting_text.set_result((mid, text))
                else:  # sticker, photo …: keep waiting
                    self._spawn(self._reply(mid, "I can only read text replies. Please send it again."))
                return
            if not text.startswith("/"):
                self._spawn(self._drop_unexpected(mid))
                return
            if m.get("date") is not None and m["date"] < self.started_at - 30:
                return  # skip stale commands sent while the daemon was down
            parts = text.split()
            cmd = parts[0].split("@", 1)[0]
            if len(parts) == 2 and cmd in ("/login", "/consent"):
                self._spawn(self.on_command(cmd[1:], parts[1]))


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
