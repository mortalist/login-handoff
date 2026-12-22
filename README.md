<p align="center">
  <img src="assets/handshake.jpg" alt="A human hand and a robot hand shaking hands" width="100%">
</p>

# login-handoff

**Human-in-the-loop login handoff for browser AI agents (macOS).**

Claude in Chrome does not type passwords or accept terms for you, so a task stops at the first login wall.
With login-handoff, Claude *asks*, you approve on Telegram, and a local daemon does that one step in the same Chrome tab.
Claude gets back only `{status, step, detail}` and carries on.

It is not a login bypass. Every request needs your tap, and it does not solve CAPTCHAs or OTPs; it hands those back to you.

[한국어 요약](#한국어-요약)

```
Claude ──request.py <url>──▶ daemon ──"Approve login to https://…?"──▶ your Telegram
                               │  ◀──────────── Approve ───────────────┘
                               ├─ find the fields: rules → local LLM → Mano-P (optional)
                               ├─ fill: Chrome autofill → Keychain → typed on Telegram
Claude ◀──{"status":"ok"}──────┘  same tab, logged in
```

## What it does

- **Login**, including two-step forms (ID → Next → password) and simple sign-up forms with a "confirm password" field. The approval message says which one it is.
- **Consent checkboxes** (`--consent`). You pick *required only*, *all* or *deny*, and see the label of every element it may click.
- **Confirmations**. The bot replies when it takes your button press or typed answer (without repeating it), removes its own question from the chat, and reports how the request ended.
- **Origin guard**. If the tab moves to another site (SSO, redirect), nothing is typed until you approve the new origin.
- **Validated LLM output**. Ordinary forms are found by rules. For unusual ones a local Qwen3-8B sees element metadata (labels, names, button text), never values, and answers with indexes. Code then checks them: a password only goes into `type=password`, and consent clicks only go to consent-looking elements.
- **Wall-detection hook** (optional). Tells Claude Code that the tool exists when a page looks like a login or consent wall.

## Security model: read this first

This keeps secrets **out of the model's context** and puts a **human approval** in front of every login. It is **not OS-level isolation**.

- **Same macOS user.** Claude Code's shell runs as you, and so does the daemon. An agent that ignored its instructions could edit this code, use the Chrome debugging endpoint, or read Keychain items that the `security` tool may read. The skill forbids this; the OS does not prevent it.
- **After login, the agent uses your session.** That is the point of the tool. Approve only sites where you are fine with that.
- **Telegram is trusted.** If no credential is stored, the bot asks you to type it. Bot chats are not end-to-end encrypted, so the password passes through Telegram's servers. The daemon deletes your reply right after reading it, also deletes replies that arrive too late, and tells you if a deletion fails. If you don't accept that premise, set `"telegram_secret_input": false`.
- **Remote debugging is on.** Chrome shows an "Allow remote debugging?" dialog for each new connection. With Mano-P installed, the daemon has it pressed automatically whenever it connects, and tells you on Telegram. If another program opened the same dialog at that moment, that one could be pressed instead. Set `"auto_allow": false` to press it yourself.
- **Keychain items** are read with `/usr/bin/security`. An item created with that tool can by default be read through it by any process running as you. Chrome autofill avoids storing a second copy.
- The log and the replies to Claude contain origins and statuses, not values.

Use it for your own accounts only, and check that the site's terms allow automated login. I would not use it for banking.

## Requirements

- macOS, Google Chrome, Python 3.11+, Xcode command line tools
- A Telegram bot of your own
- Apple Silicon and about 5 GB of free RAM for the local LLM, or any OpenAI-compatible endpoint (`llm_base_url` with `"llm_manage": false`). An endpoint on another machine would receive the page's form labels.
- Optional: [Mano-P](https://github.com/Mininglamp-AI/mano-skill) (`mano-cua`), a local screen-control model. Without it you press Chrome's allow dialog yourself.

## Setup

Run `./install.sh` in a terminal. It writes the files, then walks you through the rest and starts the daemon:

1. **Telegram.** Create a bot with [@BotFather](https://t.me/BotFather) and paste its token (hidden, stored in Keychain). Then send the bot the one-time code shown in the terminal, so that only your chat can approve requests.
2. **Local model.** Say yes to the download (about 4.6 GB).
3. **Chrome.** Turn on remote debugging at `chrome://inspect/#remote-debugging`, and give **only** `~/.login-handoff/bin/devtools-port-sync` Full Disk Access (System Settings → Privacy & Security). It is a small C program that copies Chrome's debugging address, so Python doesn't need that permission. The installer checks both and tells you what is missing.

If you stop halfway, run it again; it skips what is done. Started without a terminal (for example by an agent), it only writes the files.

**Updating:** `git pull && ./install.sh`. This also updates the skill. If you edited the installed skill file, your version is saved in `~/.login-handoff/` first. Your config, sites and the built helper are kept.

**Optional**
- *Wall-detection hook:* add the JSON that `install.sh` prints to `~/.claude/settings.json`.
- *Mano-P:* the Python that runs the daemon needs Accessibility permission. This applies to every script run by that Python.
- *Keychain:* add the site to `~/.login-handoff/sites.json` (see `sites.example.json`), then:
  ```bash
  security add-internet-password -s www.example.com -a me@example.com -w
  ```

Never let an agent call the bot's `getUpdates`: it could show a password you typed.

## Usage

- In Claude Code: `/login-handoff <url>`, `/login-handoff consent <url>`, `/login-handoff start|stop|status`
- From a shell: `python3 request.py [--consent] <url>`. Exit codes: 0 ok, 2 denied, 3 manual step needed, 1 failed.
- On Telegram: `/login <url>`, `/consent <url>`

The tab must already be open in Chrome.

## Tests

```bash
.venv/bin/python -m unittest discover test   # unit tests
.venv/bin/python test/e2e.py                 # headless Chrome against a localhost page, dummy accounts
.venv/bin/python test/e2e.py --llm           # also the paths that use the local model
```

## Known limits

- "ok" means the page left the login form. It is not proof that the login worked.
- OTP detection goes by field names, so a coupon or postal *code* field can trigger it.
- Sign-up is recognised only when both password fields are on the same page.
- `request.py` gives up after 15 minutes, but the daemon finishes the request it is working on.

## 한국어 요약

Claude in Chrome이 로그인이나 약관 동의에서 막히면, Claude는 요청만 하고 사용자가 Telegram에서 승인하면 로컬 데몬이 같은 탭에서 그 단계만 대신 처리합니다. Claude는 결과 상태만 받습니다.

- 비밀번호는 Chrome 자동완성 → Keychain → Telegram 답장 순서로 찾습니다. OTP와 CAPTCHA는 사용자에게 넘깁니다.
- **Telegram을 신뢰한다는 전제**로 만든 도구입니다. 답장은 읽자마자 지우지만 Telegram 서버를 거칩니다. 원하지 않으면 `telegram_secret_input`을 `false`로 두세요.
- 모델의 컨텍스트에 비밀값이 들어가지 않게 하고 사람의 승인을 거치게 하는 도구이며, OS 수준의 격리는 아닙니다.
- Mano-P가 있으면 Chrome의 "원격 디버깅 허용" 창을 자동으로 누르고 Telegram으로 알립니다.
- 본인 계정에만 쓰고, 사이트 약관을 확인하세요.

## License

MIT. No warranty.
