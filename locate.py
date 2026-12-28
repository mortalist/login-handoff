"""Find login-form elements with a local LLM.

The LLM sees only element metadata (tag/type/name/label/button text), never
field values or secrets. It returns indexes; code validates them.
"""
import json
import re

import httpx

# Shared visibility check (reused in fill.py so detection and verification agree).
VIS_JS = r"""(el => {
  const r = el.getBoundingClientRect(), s = getComputedStyle(el);
  return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none' && parseFloat(s.opacity) > 0;
})"""

# Tags every candidate with data-lh-idx and returns metadata. No .value is read.
EXTRACT_JS = r"""
() => {
  // Drop tags from an earlier pass, or a stale [data-lh-idx="3"] would match two elements.
  document.querySelectorAll('[data-lh-idx]').forEach(e => e.removeAttribute('data-lh-idx'));
  const vis = __VIS__;
  const labelledBy = el => (el.getAttribute('aria-labelledby') || '').split(/\s+/)
    .map(id => id && document.getElementById(id)).filter(Boolean);
  const labelOf = el => {
    const by = labelledBy(el).map(l => l.innerText).join(' ').trim();
    if (by) return by;
    if (el.id) { const l = document.querySelector(`label[for="${CSS.escape(el.id)}"]`); if (l) return l.innerText; }
    const p = el.closest('label'); return p ? p.innerText : '';
  };
  const cut = s => (s || '').replace(/\s+/g, ' ').trim().slice(0, 60);
  // Custom-styled checkboxes often hide the real <input>; keep them if their label is visible.
  const lblVisible = el => {
    const l = el.closest('label') || (el.id && document.querySelector(`label[for="${CSS.escape(el.id)}"]`));
    return (l && vis(l)) || labelledBy(el).some(vis);
  };
  const els = [...document.querySelectorAll(
    'input:not([type=hidden]), button, [role=button], [role=checkbox], a[role=button], input[type=submit], ' +
    'a[href^="#"], a[href^="javascript"], a[onclick]')]
    .filter(el => vis(el) || (el.type === 'checkbox' && lblVisible(el)));
  // Inputs first, then buttons, links last: link-heavy portals pushed the form past the cap.
  const rank = el => el.tagName === 'INPUT' || el.getAttribute('role') === 'checkbox' ? 0
    : (el.tagName === 'BUTTON' || el.getAttribute('role') === 'button') ? 1 : 2;
  els.sort((a, b) => rank(a) - rank(b));
  return els.slice(0, 100).map((el, i) => {
    el.setAttribute('data-lh-idx', String(i));
    const tag = el.tagName.toLowerCase();
    return {
      idx: i, tag, type: tag === 'input' ? (el.type || 'text') : (el.getAttribute('type') || ''),
      name: cut(el.name), id: cut(el.id), placeholder: cut(el.placeholder),
      aria: cut(el.getAttribute('aria-label')), autocomplete: cut(el.getAttribute('autocomplete')),
      checked: (el.type === 'checkbox' || el.getAttribute('role') === 'checkbox') ? !!(el.checked || el.getAttribute('aria-checked') === 'true') : undefined,
      label: cut(labelOf(el)), text: tag === 'input' ? cut(el.type === 'submit' ? el.value : '') : cut(el.innerText),
      form: el.form ? [...document.forms].indexOf(el.form) : (el.closest('form') ? [...document.forms].indexOf(el.closest('form')) : -1),
    };
  });
}
""".replace("__VIS__", VIS_JS)

PROMPT = """You are given the interactive elements of a web page as JSON.
Identify the login form elements. Reply with ONLY a JSON object:
{"username_idx": int|null, "password_idx": int|null, "submit_idx": int|null, "next_idx": int|null}
- username_idx: the user id / email / phone input of the login form.
- password_idx: the password input (type "password").
- submit_idx: the button that submits the login (log in / sign in / 로그인).
- next_idx: only for two-step logins where the page shows a username but no password yet: the "next / 다음 / continue" button. Otherwise null.
Use null when an element is absent. Ignore search boxes, sign-up and social-login buttons.

Elements:
"""


CONSENT_PROMPT = """You are given the interactive elements of a web page as JSON.
The page asks the user to agree to terms / privacy consents. Reply with ONLY a JSON object:
{"required_idx": [int], "optional_idx": [int], "all_idx": int|null, "submit_idx": int|null}
- required_idx: checkboxes that are mandatory (labels like 필수, (required), 이용약관, 개인정보 수집·이용 필수).
- optional_idx: optional checkboxes (선택, optional, 마케팅, 광고, 이벤트 수신).
- all_idx: a single "agree to all / 전체 동의 / 모두 동의" checkbox or button, else null.
- submit_idx: the button that continues after agreeing (다음, 동의하고 계속, 확인, continue, agree), else null.
Do not put the all_idx element into required_idx or optional_idx.

Elements:
"""


ALLISH = re.compile(r"전체|모두|모든|일괄|\ball\b", re.I)
CONTINUEISH = re.compile(r"동의|다음|계속|확인|가입|agree|accept|continue|next|confirm|submit|sign\s?-?up", re.I)
DANGER = re.compile(r"탈퇴|결제|구매|주문|삭제|해지|철회|거부|취소|delete|remove|pay|buy|purchase|order|cancel|decline|withdraw", re.I)


def _name(e):
    return e["label"] or e["aria"] or e["text"] or f"#{e['idx']}"


def _is_checkbox(e):
    return (e["tag"] == "input" and e["type"] == "checkbox") or e.get("checked") is not None


async def locate_consent(page, base_url, model):
    elements = await extract(page)
    return validate_consent(await ask_llm(elements, base_url, model, prompt=CONSENT_PROMPT), elements)


CONSENT_PRESENT_JS = r"""() => {
  const vis = __VIS__;
  const byVis = el => (el.getAttribute('aria-labelledby') || '').split(/\s+/).some(id => { const l = id && document.getElementById(id); return l && vis(l); });
  const lblVis = el => { const l = el.closest('label') || (el.id && document.querySelector(`label[for="${CSS.escape(el.id)}"]`)); return !!((l && vis(l)) || byVis(el)); };
  return [...document.querySelectorAll('input[type=checkbox], [role=checkbox]')].some(el => vis(el) || (el.type === 'checkbox' && lblVis(el)));
}""".replace("__VIS__", VIS_JS)


def _is_int(x):
    return isinstance(x, int) and not isinstance(x, bool)


def _is_clickable(e):
    return _is_checkbox(e) or not (e["tag"] == "input" and e["type"] not in ("submit", "button", "image"))


def validate_consent(plan, elements):
    """Code-side checks: page text can steer the LLM, so only consent-looking elements are clickable.
    Every accepted element gets a label, which the user sees on Telegram before anything is clicked."""
    by = {e["idx"]: e for e in elements}
    out = {"required": [], "optional": [], "all": None, "all_is_checkbox": False, "submit": None, "labels": {}}
    seen = set()
    a = plan.get("all_idx")
    if _is_int(a) and a in by and _is_clickable(by[a]) and ALLISH.search(_name(by[a])) and not DANGER.search(_name(by[a])):
        out["all"] = a
        out["all_is_checkbox"] = _is_checkbox(by[a])
        out["labels"][a] = _name(by[a])
        seen.add(a)
    for key, dst in (("required_idx", "required"), ("optional_idx", "optional")):
        for i in plan.get(key) or []:
            if _is_int(i) and i in by and i not in seen and _is_checkbox(by[i]):
                out[dst].append(i)
                out["labels"][i] = _name(by[i])
                seen.add(i)
    sb = plan.get("submit_idx")
    if (_is_int(sb) and sb in by and sb not in seen and not _is_checkbox(by[sb]) and _is_clickable(by[sb])
            and CONTINUEISH.search(_name(by[sb])) and not DANGER.search(_name(by[sb]))):
        out["submit"] = sb
        out["labels"][sb] = _name(by[sb])
    if not out["required"] and out["all"] is None:
        raise ValueError("no consent checkboxes found")
    return out


async def extract(page):
    return await page.evaluate(EXTRACT_JS)


async def ask_llm(elements, base_url, model, timeout=180, prompt=PROMPT):
    body = {
        "model": model,
        "messages": [{"role": "user", "content": prompt + json.dumps(elements, ensure_ascii=False) + "\n/no_think"}],
        "temperature": 0,
        "max_tokens": 300,
    }
    async with httpx.AsyncClient(timeout=timeout) as c:
        r = await c.post(f"{base_url}/chat/completions", json=body)
        r.raise_for_status()
        text = r.json()["choices"][0]["message"]["content"]
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S)
    dec = json.JSONDecoder()
    for m in re.finditer(r"\{", text):
        try:
            obj, _ = dec.raw_decode(text, m.start())
        except ValueError:
            continue
        if isinstance(obj, dict):
            return obj
    raise ValueError("LLM returned no JSON")


def validate(plan, elements):
    """Code-side checks so a wrong LLM answer can't send the secret to the wrong field."""
    by = {e["idx"]: e for e in elements}
    get = lambda k: by.get(plan.get(k)) if isinstance(plan.get(k), int) else None
    pw, user, sub, nxt = get("password_idx"), get("username_idx"), get("submit_idx"), get("next_idx")
    out = {}
    if pw:
        if not (pw["tag"] == "input" and pw["type"] == "password"):
            raise ValueError("password_idx is not a password input")
        out["password_idx"] = pw["idx"]
    if user:
        if not (user["tag"] == "input" and user["type"] in ("text", "email", "tel", "")):
            raise ValueError("username_idx is not a text-like input")
        out["username_idx"] = user["idx"]
    for k, e in (("submit_idx", sub), ("next_idx", nxt)):
        if e:
            # Everything EXTRACT_JS returns is clickable except text-like inputs.
            if e["tag"] == "input" and e["type"] not in ("submit", "button", "image"):
                raise ValueError(f"{k} is not clickable")
            out[k] = e["idx"]
    # Models mix up "next" and "submit"; the meaning follows from whether a password field is present.
    if "password_idx" in out and "submit_idx" not in out and "next_idx" in out:
        out["submit_idx"] = out.pop("next_idx")
    if "password_idx" not in out and "next_idx" not in out and "submit_idx" in out:
        out["next_idx"] = out.pop("submit_idx")
    if "password_idx" not in out and not ("username_idx" in out and "next_idx" in out):
        raise ValueError("no usable login form found")
    if "password_idx" in out and "submit_idx" not in out:
        out["submit_idx"] = None  # fall back to pressing Enter
    return out


TEXTLIKE = ("text", "email", "tel", "")
SEARCH = re.compile(r"search|query|검색", re.I)
USERISH = re.compile(r"user|login|e-?mail|identifier|account|아이디|이메일|학번|사번|휴대폰|phone|\bid\b", re.I)
SUBMITISH = re.compile(r"^\s*(로그인|log\s?-?in|sign\s?-?in|확인|submit)\s*$", re.I)
NEXTISH = re.compile(r"^\s*(다음|next|continue|계속)\s*$", re.I)


def _blob(e):
    return " ".join(str(e.get(k) or "") for k in ("name", "id", "placeholder", "aria", "autocomplete", "label"))


def _pick_button(elements, form, pattern):
    """The single clickable in `form` whose text matches `pattern` (or the single type=submit inside a <form>)."""
    btns = [e for e in elements if e["form"] == form and not (e["tag"] == "input" and e["type"] not in ("submit", "button", "image"))]
    named = [e for e in btns if pattern.search(e["text"] or e["aria"] or "")]
    if len(named) == 1:
        return named[0]["idx"]
    if form == -1:  # outside <form>, unrelated buttons (e.g. nav search) default to type=submit
        return None
    subs = [e for e in btns if e["type"] == "submit"]
    return subs[0]["idx"] if len(subs) == 1 else None


def plan_fast(elements):
    """Rule-based locator for ordinary forms; None means 'ask the LLM'. Same output as validate()."""
    pws = [e for e in elements if e["tag"] == "input" and e["type"] == "password"]
    texts = [e for e in elements if e["tag"] == "input" and e["type"] in TEXTLIKE and not SEARCH.search(_blob(e))]
    is_user = lambda e: bool(USERISH.search(_blob(e)) or e["autocomplete"] in ("username", "email"))
    if len(pws) == 1:
        pw = pws[0]
        same = [e for e in texts if e["form"] == pw["form"]]
        if not same:
            user = None
        elif len(same) == 1 and (pw["form"] != -1 or is_user(same[0])):
            user = same[0]
        else:
            users = [e for e in same if is_user(e)]
            if len(users) != 1:
                return None
            user = users[0]
        sub = _pick_button(elements, pw["form"], SUBMITISH)
        if sub is None:
            return None
        return validate({"password_idx": pw["idx"], "username_idx": user and user["idx"], "submit_idx": sub}, elements)
    if not pws:
        users = [e for e in texts if is_user(e)]
        if len(users) == 1 and users[0]["form"] != -1:
            nxt = _pick_button(elements, users[0]["form"], NEXTISH)
            if nxt is not None:
                return validate({"username_idx": users[0]["idx"], "next_idx": nxt}, elements)
    return None


async def locate_fast(page):
    try:
        return plan_fast(await extract(page))
    except ValueError:
        return None


async def locate(page, base_url, model):
    elements = await extract(page)
    if not elements:
        raise ValueError("no interactive elements")
    return validate(await ask_llm(elements, base_url, model), elements)
