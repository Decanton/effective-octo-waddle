"""Gets cookie banners out of the way so they don't cover Apply, Sign in with Google or Submit.

It prefers the privacy-friendly choice ("Reject all", "Only necessary"). When a banner only
offers to accept, it accepts (Kelly asked for banners to be cleared, 2026-12-11), and as a last
resort it closes the banner. It looks in the page and in the banner frames (OneTrust, Cookiebot,
Didomi, TrustArc, Usercentrics, Quantcast...). It never ticks anything else.
"""
from __future__ import annotations

import logging
import re

log = logging.getLogger("jobsprint")

# Known buttons of the common consent tools, in order of preference.
KNOWN_REJECT = ["#onetrust-reject-all-handler", "#CybotCookiebotDialogBodyButtonDecline",
                "#CybotCookiebotDialogBodyLevelButtonLevelOptinDeclineAll", "#didomi-notice-disagree-button",
                "button.didomi-components-button--secondary[aria-label*='Disagree' i]",
                "[data-testid='uc-deny-all-button']", "button[mode='secondary'][aria-label*='Deny' i]",
                ".truste-button2, #truste-consent-required", "button.cky-btn-reject", "#cookie_action_close_header_reject",
                "button[data-cookiefirst-action='reject']", ".cc-deny", "#hs-eu-decline-button", ".qc-cmp2-summary-buttons button[mode='secondary']"]
KNOWN_ACCEPT = ["#onetrust-accept-btn-handler", "#CybotCookiebotDialogBodyLevelButtonLevelOptinAllowAll",
                "#CybotCookiebotDialogBodyButtonAccept", "#didomi-notice-agree-button", "[data-testid='uc-accept-all-button']",
                ".truste-button1, #truste-consent-button", "button.cky-btn-accept", "#cookie_action_close_header",
                "button[data-cookiefirst-action='accept']", ".cc-allow, .cc-dismiss", "#hs-eu-confirmation-button",
                ".qc-cmp2-summary-buttons button[mode='primary']", "#accept-recommended-btn-handler",
                "button[data-test='accept-cookies'], button[data-testid='accept-cookies']"]
REJECT_TEXT = re.compile(r"^(reject|decline|deny|refuse)( all| optional| non-?essential)?( cookies)?$|"
                         r"^(only|use only|allow only|accept only)? ?(strictly )?(necessary|essential|required)( cookies)?( only)?$|"
                         r"^continue without accepting$|^i (do not|don.?t) accept$", re.I)
ACCEPT_TEXT = re.compile(r"^(accept|allow|agree|i agree|i accept|accept & close|accept and close|accept all|allow all|"
                         r"accept all cookies|allow all cookies|accept cookies|allow cookies|got it|ok|okay|i understand|"
                         r"agree and close|agree & close|understood|yes,? i agree|that.?s ok)!?$", re.I)
CLOSE_TEXT = re.compile(r"^(close|dismiss|×|x|✕)$|close (the )?(cookie|banner|notice)", re.I)
BANNER = re.compile(r"cookie|consent|privacy|gdpr|tracking", re.I)
FRAME_HINT = re.compile(r"consent|cookie|onetrust|cookiebot|didomi|trustarc|truste|usercentrics|quantcast|sourcepoint|privacy-mgmt", re.I)


def _click(el) -> bool:
    for how in ("normal", "force", "js"):
        try:
            if how == "normal":
                el.click(timeout=3000)
            elif how == "force":
                el.click(timeout=3000, force=True)
            else:
                el.evaluate("e => e.click()")
            return True
        except Exception:
            continue
    return False


def _visible(loc, limit: int = 60):
    try:
        return [el for el in loc.all()[:limit] if el.is_visible()]
    except Exception:
        return []


def _in_banner(el) -> bool:
    """The button sits in a cookie banner: an overlay (fixed/sticky or a dialog) that talks about
    cookies or consent. So an "OK" or "Accept" on the application form itself is never pressed."""
    try:
        return bool(el.evaluate(
            "e => { let overlay = false, words = false;"
            " for (let n = e, i = 0; n && n !== document.body && i < 12; n = n.parentElement, i++) {"
            "  const cs = getComputedStyle(n), role = (n.getAttribute('role') || '').toLowerCase();"
            "  if (cs.position === 'fixed' || cs.position === 'sticky' || role === 'dialog' || role === 'alertdialog' || role === 'region') overlay = true;"
            "  const t = ((n.id || '') + ' ' + (typeof n.className === 'string' ? n.className : '') + ' ' + (n.getAttribute('aria-label') || '') + ' ' +"
            "   (i >= 1 ? (n.innerText || '').slice(0, 800) : '')).toLowerCase();"
            "  if (/cookie|consent|gdpr/.test(t)) words = true; }"
            " return overlay && words; }"))
    except Exception:
        return False


def _texts(el) -> str:
    try:
        return " ".join(((el.inner_text(timeout=300) or "") + " " + (el.get_attribute("aria-label") or "")).split()).strip()
    except Exception:
        return ""


def _dismiss_in(scope, banner_frame: bool) -> str | None:
    for group, sels in (("rejected", KNOWN_REJECT), ("accepted", KNOWN_ACCEPT)):
        for sel in sels:
            for el in _visible(scope.locator(sel), 3):
                if _click(el):
                    return group
    buttons = _visible(scope.locator("button, [role=button], a[href='#'], a[role=button], input[type=button], input[type=submit]"), 150)
    for rx, group in ((REJECT_TEXT, "rejected"), (ACCEPT_TEXT, "accepted"), (CLOSE_TEXT, "closed")):
        for el in buttons:
            t = _texts(el)
            if not t:
                try:
                    t = (el.get_attribute("value") or "").strip()
                except Exception:
                    t = ""
            hit = bool(t) and len(t) <= 40 and bool(rx.fullmatch(t))
            if hit and (banner_frame or _in_banner(el)) and _click(el):
                return group
    return None


def dismiss(page) -> str | None:
    """Clear a cookie banner if one is showing. Returns 'rejected', 'accepted', 'closed' or None."""
    try:
        body = page.inner_text("body", timeout=3000)[:200000]
    except Exception:
        body = ""
    frames = []
    try:
        frames = [f for f in page.frames[1:] if FRAME_HINT.search(f.url or "") or FRAME_HINT.search(f.name or "")]
    except Exception:
        pass
    if not BANNER.search(body) and not frames:
        return None
    done = None
    for scope, is_banner in [(page, False)] + [(f, True) for f in frames]:
        try:
            done = _dismiss_in(scope, is_banner)
        except Exception:
            done = None
        if done:
            break
    if done:
        try:
            page.wait_for_timeout(800)
        except Exception:
            pass
        log.info("  cookie banner %s", done)
    return done
