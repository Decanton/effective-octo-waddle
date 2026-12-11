"""Uses "Continue with Google" on job sites that want an account.

It works only after you have signed in to Google once in the agent's browser
(START_SPRINT.bat --login-setup). The agent then clicks the site's Google button
and picks your job-search account (EMAIL_ADDRESS). It never types a password: if
Google asks for one, or for a phone prompt, it stops and the job waits for you.
"""
from __future__ import annotations

import logging
import re

log = logging.getLogger("jobsprint")

GOOGLE_BTN = re.compile(r"(continue|sign ?in|log ?in|sign ?up|join|register|apply)\s+(with|using|via)\s+google|^google$", re.I)
GOOGLE_HOST = "accounts.google.com"
CONTINUE_BTN = re.compile(r"^(continue|allow|next|confirm|i agree)$", re.I)


CANDIDATES = ("button, a, [role=button], [role=link], div[tabindex], span[tabindex], input[type=button], input[type=submit], "
              "[data-provider*='google' i], [class*='google' i], [id*='google' i], [aria-label*='google' i], [title*='google' i]")


def _label(el) -> str:
    try:
        return " ".join(((el.inner_text(timeout=300) or "") + " " + (el.get_attribute("aria-label") or "") + " " +
                         (el.get_attribute("title") or "") + " " + (el.get_attribute("value") or "") + " " +
                         (el.get_attribute("alt") or "")).split())
    except Exception:
        return ""


def _is_google(el, text: str) -> bool:
    if text and GOOGLE_BTN.search(text):
        return True
    try:  # an icon button: the Google logo with little or no text
        meta = el.evaluate("e => [e.id, typeof e.className === 'string' ? e.className : '', e.getAttribute('data-provider') || '',"
                           " e.getAttribute('href') || '', ...[...e.querySelectorAll('img,svg,use')].map(i => (i.getAttribute('alt') || '') + ' ' +"
                           " (i.getAttribute('src') || '') + ' ' + (i.getAttribute('aria-label') || '') + ' ' + (i.getAttribute('href') || '') + ' ' + (i.getAttribute('class') || ''))].join(' ')")
    except Exception:
        return False
    return bool(re.search(r"google", meta or "", re.I)) and len(text) <= 40 and not re.search(r"\b(play|maps|drive|calendar|translate)\b", text, re.I) \
        and not re.search(r"play\.google|maps\.google|google\.com/maps|docs\.google|drive\.google|goo\.gl", meta or "", re.I)


def _google_button(page):
    scopes = [page]
    try:
        scopes += [f for f in page.frames[1:] if GOOGLE_HOST not in (f.url or "")]
    except Exception:
        pass
    for scope in scopes:
        try:
            els = scope.locator(CANDIDATES).all()[:600]
        except Exception:
            continue
        for el in els:
            try:
                if not el.is_visible():
                    continue
            except Exception:
                continue
            if _is_google(el, _label(el)):
                return el
    # Google's own sign-in button lives in an iframe from accounts.google.com.
    for fr in page.frames:
        if GOOGLE_HOST in (fr.url or "") and "gsi/button" in fr.url:
            try:
                btn = fr.locator("[role=button]").first
                if btn.count():
                    return btn
            except Exception:
                pass
    return None


def _press(el) -> bool:
    """Click even when something (a banner, a sticky header) sits on top of the button."""
    try:
        el.scroll_into_view_if_needed(timeout=3000)
    except Exception:
        pass
    for how in ("normal", "force", "js"):
        try:
            if how == "normal":
                el.click(timeout=5000)
            elif how == "force":
                el.click(timeout=5000, force=True)
            else:
                el.evaluate("e => e.click()")
            return True
        except Exception:
            continue
    return False


def _finish_google(gpage, account: str, allow_consent: bool, timeout_ms: int = 25000) -> str:
    """Drive Google's chooser in gpage. Returns 'ok', 'needs_password' or 'failed'."""
    waited = 0
    while waited < timeout_ms:
        try:
            if gpage.is_closed():
                return "ok"
            url = gpage.url
        except Exception:
            return "ok"
        if GOOGLE_HOST not in url:
            return "ok"
        try:
            if gpage.locator("input[type=password]:visible").count() or re.search(r"/challenge/", url):
                return "needs_password"
            if gpage.locator("input[type=email]:visible").count():
                return "needs_password"  # not signed in to Google in this browser yet
            acct = gpage.locator(f"[data-email='{account}' i], [data-identifier='{account}' i]").first
            if account and acct.count() and acct.is_visible():
                acct.click()
            else:
                clicked = False
                if allow_consent:
                    for b in gpage.locator("button:visible, [role=button]:visible").all()[:30]:
                        if CONTINUE_BTN.search(" ".join((b.inner_text(timeout=300) or "").split())):
                            b.click()
                            clicked = True
                            break
                if not clicked and account and gpage.get_by_text(account, exact=False).count():
                    gpage.get_by_text(account, exact=False).first.click()
        except Exception:
            pass
        gpage.wait_for_timeout(1500)
        waited += 1500
    return "failed"


def try_google(page, account: str, allow_consent: bool = True) -> str:
    """'ok' when the site is now signed in via Google, 'no_button', 'needs_password' or 'failed'."""
    from .cookie_banner import dismiss
    try:
        dismiss(page)  # a cookie banner often covers the Google button
    except Exception:
        pass
    btn = None
    for _ in range(3):  # sign-in widgets often draw a moment after the page loads
        btn = _google_button(page)
        if btn is not None:
            break
        page.wait_for_timeout(1500)
    if btn is None:
        return "no_button"
    ctx = page.context
    before = list(ctx.pages)
    gpage = None
    try:
        with ctx.expect_page(timeout=8000) as info:
            if not _press(btn):
                raise RuntimeError("click failed")
        gpage = info.value  # Google opened in a pop-up
    except Exception:
        page.wait_for_timeout(2500)
        gpage = next((p for p in ctx.pages if p not in before and not p.is_closed()), None)
        if gpage is None and GOOGLE_HOST not in page.url and _google_button(page) is not None:
            if not _press(btn):
                return "failed"
            page.wait_for_timeout(2500)
            gpage = next((p for p in ctx.pages if p not in before and not p.is_closed()), None)
    gpage = gpage or page
    try:
        gpage.wait_for_load_state("domcontentloaded", timeout=10000)
    except Exception:
        pass
    result = _finish_google(gpage, account, allow_consent)
    try:
        page.wait_for_load_state("domcontentloaded", timeout=10000)
    except Exception:
        pass
    page.wait_for_timeout(2500)
    if result == "ok":
        log.info("Signed in with Google (%s) at %s", account, page.url.split("/")[2] if "//" in page.url else page.url)
    return result
