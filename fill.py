"""Read the secret from macOS Keychain and put it into the page. Nothing here logs values."""
import asyncio
import subprocess

OTP_JS = r"""() => [...document.querySelectorAll('input')].some(i =>
  i.offsetParent && (i.autocomplete === 'one-time-code' ||
  /otp|one.?time|verif|2fa|인증|코드|code/i.test(`${i.name} ${i.id} ${i.placeholder} ${i.getAttribute('aria-label')||''}`)))"""
CAPTCHA_JS = r"""() => [...document.querySelectorAll('iframe')].some(f =>
  /recaptcha|hcaptcha|turnstile|captcha/i.test(f.src || ''))"""
PW_VISIBLE_JS = r"""() => [...document.querySelectorAll('input[type=password]')].some(i => i.offsetParent)"""

PW_COUNT_JS = r"""() => [...document.querySelectorAll('input[type=password]')].filter(i => i.offsetParent).length"""


def keychain_password(server, account):
    r = subprocess.run(["security", "find-internet-password", "-s", server, "-a", account, "-w"],
                       capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError("keychain item not found or access denied")
    return r.stdout.rstrip("\n")


AUTOFILL_JS = r"""el => { try { return el.matches(':autofill') } catch (e) {}
  try { return el.matches(':-webkit-autofill') } catch (e) { return false } }"""
# Chrome hides autofilled values from JS until a user gesture, so "filled" = value OR :autofill.
FILLED_JS = r"""el => el.value.length > 0 || (() => { try { return el.matches(':autofill') } catch (e) {
  try { return el.matches(':-webkit-autofill') } catch (e2) { return false } } })()"""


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


# Sign-up forms: the "confirm password" twin of the located field. Only when the form has exactly two
# visible password inputs and just the second is labelled as a confirmation (so "current / new
# password" forms never match). Tags the twin and returns whether there is one; reads no values.
CONFIRM_JS = r"""el => {
  document.querySelectorAll('[data-lh-confirm]').forEach(e => e.removeAttribute('data-lh-confirm'));
  if (!el.form) return false;
  const pws = [...el.form.querySelectorAll('input[type=password]')].filter(i => i.offsetParent);
  const isConfirm = i => /확인|다시|재입력|confirm|repeat|re-?enter|re-?type|again/i.test(
    [i.name, i.id, i.placeholder, i.getAttribute('aria-label'), ...[...(i.labels || [])].map(l => l.innerText)].join(' '));
  if (pws.length !== 2 || !pws.includes(el) || isConfirm(pws[0]) || !isConfirm(pws[1])) return false;
  pws.find(i => i !== el).setAttribute('data-lh-confirm', '1');
  return true;
}"""


# Same rule as CONFIRM_JS, page-wide and read-only: only picks the title of the approval message.
SIGNUP_JS = r"""() => [...document.forms].some(f => {
  const pws = [...f.querySelectorAll('input[type=password]')].filter(i => i.offsetParent);
  const isConfirm = i => /확인|다시|재입력|confirm|repeat|re-?enter|re-?type|again/i.test(
    [i.name, i.id, i.placeholder, i.getAttribute('aria-label'), ...[...(i.labels || [])].map(l => l.innerText)].join(' '));
  return pws.length === 2 && !isConfirm(pws[0]) && isConfirm(pws[1]);
})"""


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
            if await page.evaluate(PW_VISIBLE_JS):
                # Sites that send a new member to the login page.
                if signup_url and _path(page.url) != _path(signup_url) and await page.evaluate(PW_COUNT_JS) == 1:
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
