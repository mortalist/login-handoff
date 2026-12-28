"""Read the secret from macOS Keychain and put it into the page. Nothing here logs values."""
import asyncio
import subprocess

from locate import VIS_JS

OTP_JS = r"""() => {
  const vis = __VIS__;
  const notOtp = /postal|zip|promo|coupon|referral|invite|discount|search|query|verify.?pass|우편|쿠폰|할인|추천|검색/i;
  // No word boundaries: otp_code, otpCode, smsCode and passcode must match too.
  const isOtp = /otp|one.?time|verif|2fa|mfa|인증|코드|code/i;
  return [...document.querySelectorAll('input')].some(i => {
    if (!['text', 'tel', 'number', 'password', ''].includes(i.type) || !vis(i)) return false;
    if (i.autocomplete === 'one-time-code') return true;
    const text = `${i.name} ${i.id} ${i.placeholder} ${i.getAttribute('aria-label')||''}`;
    return !notOtp.test(text) && isOtp.test(text);
  });
}""".replace("__VIS__", VIS_JS)
CAPTCHA_JS = r"""() => {
  const shown = el => {
    const r = el.getBoundingClientRect();
    if (r.width < 40 || r.height < 40 || r.bottom <= 0 || r.right <= 0) return false;
    for (let p = el; p; p = p.parentElement) {
      const s = getComputedStyle(p);
      if (s.visibility === 'hidden' || s.display === 'none' || parseFloat(s.opacity) === 0) return false;
    }
    return true;
  };
  return [...document.querySelectorAll('iframe')].some(f =>
    /recaptcha|hcaptcha|turnstile|captcha/i.test(f.src || '') &&
    !/[?&]size=invisible\b/i.test(f.src || '') && shown(f));
}"""
PW_COUNT_JS = r"""() => [...document.querySelectorAll('input[type=password]')].filter(__VIS__).length""".replace("__VIS__", VIS_JS)


def keychain_password(server, account):
    r = subprocess.run(["security", "find-internet-password", "-s", server, "-a", account, "-w"],
                       capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError("keychain item not found or access denied")
    return r.stdout.rstrip("\n")


AUTOFILL_JS = r"""el => { try { return el.matches(':autofill') } catch (e) {}
  try { return el.matches(':-webkit-autofill') } catch (e) { return false } }"""
# Chrome hides autofilled values from JS until a user gesture, so "filled" = value OR :autofill.
FILLED_JS = f"el => el.value.length > 0 || ({AUTOFILL_JS})(el)"


async def is_autofilled(page, idx):
    return await el(page, idx).evaluate(AUTOFILL_JS)


async def is_filled(page, idx):
    return await el(page, idx).evaluate(FILLED_JS)


def el(page, idx):
    return page.locator(f'[data-lh-idx="{idx}"]')


async def settle(page, ms=4000):
    try:
        await page.wait_for_load_state("networkidle", timeout=ms)
    except Exception:
        pass
    await asyncio.sleep(0.5)


async def do_username_step(page, plan, account):
    """account=None means the field is already filled (typed or autofilled)."""
    if account is not None:
        await el(page, plan["username_idx"]).fill(account)
    await el(page, plan["next_idx"]).click()
    await settle(page)


async def submit(page, plan):
    if plan.get("submit_idx") is not None:
        await el(page, plan["submit_idx"]).click()
    else:
        await el(page, plan["password_idx"]).press("Enter")
    await settle(page)


# Sign-up forms: a password field plus its "confirm password" twin. Only when the root (form, or
# formless page inputs) has exactly two visible password inputs and just the second is labelled as a
# confirmation (so "current / new password" forms never match). Returns [password, twin] or null; reads no values.
SIGNUP_PAIR_JS = r"""root => {
  const vis = __VIS__;
  const pws = [...root.querySelectorAll('input[type=password]')].filter(i => (root !== document || !i.form) && vis(i));
  const byText = i => (i.getAttribute('aria-labelledby') || '').split(/\s+/)
    .map(id => id && document.getElementById(id)?.innerText || '');
  const isConfirm = i => /확인|다시|재입력|confirm|repeat|re-?enter|re-?type|again/i.test(
    [i.name, i.id, i.placeholder, i.getAttribute('aria-label'), ...byText(i), ...[...(i.labels || [])].map(l => l.innerText)].join(' '));
  return pws.length === 2 && !isConfirm(pws[0]) && isConfirm(pws[1]) ? pws : null;
}""".replace("__VIS__", VIS_JS)
# Tags the twin of the located field and returns whether there is one.
CONFIRM_JS = f"""el => {{
  document.querySelectorAll('[data-lh-confirm]').forEach(e => e.removeAttribute('data-lh-confirm'));
  const pair = ({SIGNUP_PAIR_JS})(el.form || document);
  if (!pair || !pair.includes(el)) return false;
  pair.find(i => i !== el).setAttribute('data-lh-confirm', '1');
  return true;
}}"""
# Page-wide and read-only: only picks the title of the approval message.
SIGNUP_JS = f"() => [...document.forms, document].some(r => ({SIGNUP_PAIR_JS})(r))"


async def is_signup(page):
    try:
        return await page.evaluate(SIGNUP_JS)
    except Exception:
        return False


async def do_password_step(page, plan, account, secret):
    """account=None: leave the username field as is. Caller drops `secret` right after.
    Returns the pre-submit URL if this was a sign-up form (confirm field filled), else None."""
    signup_url = None
    if account is not None and plan.get("username_idx") is not None:
        await el(page, plan["username_idx"]).fill(account)
    await el(page, plan["password_idx"]).fill(secret)
    if await el(page, plan["password_idx"]).evaluate(CONFIRM_JS):
        await page.locator("[data-lh-confirm]").fill(secret)
        signup_url = page.url
    await submit(page, plan)
    return signup_url


async def insert_into_focused(page, expect_password, text):
    """Mano-P fallback: Mano-P only clicks; we check focus and insert the value via CDP."""
    t = await page.evaluate("() => document.activeElement && document.activeElement.tagName === 'INPUT' ? document.activeElement.type : null")
    if t is None or (t == "password") != expect_password:
        raise RuntimeError("focused element is not the expected field")
    await page.keyboard.insert_text(text)


def _path(url):
    return url.split("#")[0].split("?")[0].rstrip("/")


async def verify(page, signup_url=None):
    """SSO logins hop through several redirects after submit; evaluating mid-hop throws
    'Execution context was destroyed', so wait for the load and retry."""
    for attempt in range(6):
        try:
            if await page.evaluate(CAPTCHA_JS):
                return "manual_needed", "captcha"
            if await page.evaluate(OTP_JS):
                return "manual_needed", "otp"
            passwords = await page.evaluate(PW_COUNT_JS)
            if passwords:
                # Sites that send a new member to the login page (including query-switched SPA routes).
                if signup_url and page.url.split("#")[0].rstrip("/") != signup_url.split("#")[0].rstrip("/") and passwords == 1:
                    return "ok", "sign-up submitted, now on login page (login needed)"
                return "failed", "still on login page (wrong password or extra step)"
            return "ok", "logged in"
        except Exception as e:
            if attempt == 5 or not any(k in str(e) for k in ("context was destroyed", "navigat", "Target closed")):
                raise
            try:
                await page.wait_for_load_state("load", timeout=10000)
            except Exception:
                pass
            await asyncio.sleep(1)
