"""Optional fallback: Mano-P (mano-cua, a local screen-control model) CLICKS things for us.
It never receives secrets. Everything works without it, minus the auto-click of Chrome's allow
dialog and the last-resort field search."""
import asyncio

import mano

available = mano.available
screen_locked = mano.screen_locked


def _run_locked(task, steps):
    """Blocking: lock-screen check + shared lock + Mano-P. True if Mano-P finished cleanly."""
    if mano.screen_locked():
        return False
    try:
        with mano.mano_lock(wait=30):
            _, code, _ = mano.run_mano(task, steps, timeout=600, app="Google Chrome")
            return code == 0
    except mano.Busy:
        return False


async def click_field(page, field):
    """field: 'username' or 'password'. Returns True if Mano-P finished."""
    await page.bring_to_front()  # switches the tab; run_mano activates the window
    what = {"username": "user ID / email", "password": "password"}[field]
    task = (f"In the Google Chrome window, click once on the {what} input box of the login form. "
            "Do not type anything. Then finish.")
    return await asyncio.to_thread(_run_locked, task, 5)


async def click_chrome_allow():
    """Click [허용/Allow] once on Chrome's remote-debugging consent dialog. Called right after the
    daemon itself started a CDP connection. Returns True if Mano-P finished."""
    task = ("Google Chrome is showing a dialog titled 'Allow remote debugging?'. "
            "Click its Allow (허용) button once, then finish. "
            "Do not click Cancel, Settings or anything else.")
    return await asyncio.to_thread(_run_locked, task, 5)
