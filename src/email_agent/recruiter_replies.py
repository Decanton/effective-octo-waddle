"""Drafts replies to recruiter emails; sends them when you press Send, or automatically
(recruiter_replies.auto_send in config/agent_settings.yaml) when the draft has no gaps.

Drafts are grounded in your profile (no invented facts). Sending uses SMTP with
EMAIL_ADDRESS / EMAIL_APP_PASSWORD from .env and replies in the same thread.
"""
from __future__ import annotations

import logging
import os
import re
import smtplib
from email.message import EmailMessage
from email.utils import make_msgid

from .. import database as db
from .. import llm_client

log = logging.getLogger("jobsprint")

SYSTEM = ("You write short, warm, professional replies from a job seeker to a recruiter. Use ONLY facts from the "
          "candidate profile given. Never invent dates, times, salaries, availability or experience: where the recruiter "
          "asks for something the profile doesn't have, write [FILL IN: what is needed]. Never accept or decline an "
          "offer. No subject line. "
          "Sign with the candidate's full name.")


def _profile_brief(profile: dict) -> str:
    p = profile.get("personal", {})
    sa = {k: v for k, v in (profile.get("screening_answers") or {}).items() if v is not None and not k.startswith("_")}
    return (f"Name: {p.get('full_name')}\nEmail: {p.get('email')}\nPhone: {p.get('phone')}\nLocation: {p.get('location')}\n"
            f"LinkedIn: {p.get('linkedin')}\nPortfolio: {p.get('portfolio')}\n"
            f"Summary: {(profile.get('summaries') or {}).get('general', '')}\nKnown answers: {sa}")


def fallback_draft(m: dict, profile: dict) -> str:
    name = profile.get("personal", {}).get("full_name", "")
    first = (m.get("from_name") or "").split(" ")[0] or "there"
    cat = m.get("category")
    if cat == "rejection":
        body = "Thank you for letting me know, and for considering me. I'd be glad to be kept in mind for future roles."
    elif cat == "interview_request":
        body = ("Thank you for reaching out. I'd be happy to speak. I'm available [FILL IN: two or three times, "
                "with your time zone (EAT)]. Please let me know what works for you.")
    else:
        body = ("Thank you for reaching out about this opportunity. I'm interested and would be glad to learn more. "
                "I'd be happy to share my CV and answer any questions.")
    return f"Hi {first},\n\n{body}\n\nBest regards,\n{name}"


def draft(m: dict, profile: dict) -> str:
    if llm_client.available():
        prompt = (f"Candidate profile:\n{_profile_brief(profile)}\n\nRecruiter email from {m.get('from_name')} "
                  f"<{m.get('from_addr')}>, subject '{m.get('subject')}':\n{(m.get('text') or '')[:4000]}\n\nWrite the reply.")
        try:
            text = llm_client.complete(prompt, SYSTEM)
            from ..intelligence.answer_engine import _unverified_numbers
            bad = _unverified_numbers(text, _profile_brief(profile) + " " + (m.get("text") or "") + " " + (m.get("subject") or ""))
            if bad:  # a time, date or figure the AI made up: leave it for you
                text += f"\n\n[FILL IN: check these details before sending: {', '.join(bad)}]"
            return text
        except Exception as exc:
            log.info("AI draft failed (%s); using a plain template.", exc)
    return fallback_draft(m, profile)


def save(conn, messages: list[dict], profile: dict) -> int:
    added = 0
    for m in messages:
        if conn.execute("SELECT 1 FROM recruiter_emails WHERE message_id = ?", (m["message_id"],)).fetchone():
            continue
        conn.execute("INSERT INTO recruiter_emails(message_id, thread_id, from_addr, from_name, subject, received_at, "
                     "body_text, category, draft_reply, state, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                     (m["message_id"], m.get("thread_id"), m["from_addr"], m.get("from_name"), m.get("subject"),
                      m.get("received_at"), (m.get("text") or "")[:20000], m.get("category"),
                      draft(m, profile), "DRAFTED", db.now_iso()))
        added += 1
    return added


INTERVIEW_PLATFORM = re.compile(r"complete your (ai )?interview|moving forward.{0,40}complete|take (the|your) assessment|"
                                r"your (application|profile) (is|has been) (moving|reviewed)|start your (interview|assessment)", re.I)


def machine_sender(from_addr: str, subject: str = "") -> bool:
    """A job site's or platform's automatic mailer, not a person. Never answered."""
    from .imap_scanner import ALERT_SENDERS, AUTOMATED, MAILER_DOMAIN, PLATFORM_SUBJECT
    addr = (from_addr or "").lower()
    local, _, domain = addr.partition("@")
    return bool(AUTOMATED.search(addr) or AUTOMATED.search(local) or any(d in domain for d in ALERT_SENDERS)
                or MAILER_DOMAIN.search(domain)
                or PLATFORM_SUBJECT.search(subject or "") or INTERVIEW_PLATFORM.search(subject or ""))


# Newsletters, adverts and portal notices that slip past the header check. Automatic replies skip
# them; they wait on the Recruiter emails tab instead.
BULK_BODY = re.compile(r"unsubscribe|view (this )?(e-?mail )?in (your )?browser|manage (your )?(e-?mail )?preferences|"
                       r"update your (e-?mail )?preferences|opt[- ]out|you are receiving this|you received this (e-?mail|message)|"
                       r"this (e-?mail|message) was sent to|no longer wish to receive|add us to your address book", re.I)
BULK_SUBJECT = re.compile(r"verif(y|ication)|finish (setting up )?your profile|complete your profile|progress update|"
                          r"newsletter|webinar|masterclass|master'?s|mba\b|scholarship|admissions?|enrol|"
                          r"new features?|what'?s new|% off|discount|offer ends|last chance|limited time|"
                          r"e-?recruitment|\botp\b|one[- ]time|security (alert|code)|sign[- ]in", re.I)
JOB_WORDS = re.compile(r"\b(your application|applied|application for|the (role|position)|interview|shortlist|"
                       r"vacancy|candidacy|your cv|your resume|r[eé]sum[eé]|hiring|recruit)", re.I)


def looks_bulk(row) -> bool:
    keys = row.keys() if hasattr(row, "keys") else []
    subject = str(row["subject"] or "") if "subject" in keys else ""
    body = str(row["body_text"] or "") if "body_text" in keys else ""
    return bool(BULK_SUBJECT.search(subject) or BULK_BODY.search(body[-4000:]) or BULK_BODY.search(body[:1500]))


def about_you(conn, row) -> bool:
    """Automatic replies only go to mail that is clearly about you: it names you, or it comes from
    a company you applied to. Anything else waits on the Recruiter emails tab."""
    try:
        from ..cv_tailor.single_template_tailor import load_profile
        per = load_profile()["personal"]
        names = [n for n in (per.get("first_name"), per.get("full_name"), per.get("last_name")) if n]
    except Exception:
        names = []
    keys = row.keys() if hasattr(row, "keys") else []
    text = " ".join(str(row[k] or "") for k in ("subject", "body_text") if k in keys)
    if any(re.search(r"\b" + re.escape(n) + r"\b", text, re.I) for n in names) and JOB_WORDS.search(text):
        return True  # names you AND is about a job (a newsletter saying "Hi Dickens" isn't enough)
    domain = (row["from_addr"] or "").split("@")[-1].lower()
    base = domain.split(".")[-2] if domain.count(".") >= 1 else domain
    if len(base) < 3:
        return False
    for (company,) in conn.execute("SELECT DISTINCT j.company FROM staged_forms s JOIN jobs j ON j.id = s.job_id "
                                   "WHERE s.state IN ('SUBMITTED','SENT_UNCONFIRMED') AND j.company IS NOT NULL").fetchall():
        if base in re.sub(r"[^a-z0-9]", "", company.lower()):
            return True
    return False


def auto_send(conn, cfg: dict, smtp_factory=None) -> dict:
    """Send complete drafts, within the daily cap. Drafts with [FILL IN ...] gaps wait for you."""
    out = {"sent": 0, "waiting": 0}
    from ..automation.auto_submitter import review_mode
    if not cfg.get("auto_send") or review_mode():
        return out
    from datetime import datetime, timezone
    today = datetime.now(timezone.utc).date().isoformat()
    budget = int(cfg.get("max_per_day", 10)) - conn.execute(
        "SELECT COUNT(*) FROM recruiter_emails WHERE state = 'SENT' AND substr(sent_at, 1, 10) = ?", (today,)).fetchone()[0]
    skip = set(cfg.get("skip_categories") or [])
    for row in conn.execute("SELECT * FROM recruiter_emails WHERE state = 'DRAFTED' ORDER BY received_at").fetchall():
        body = row["draft_reply"] or ""
        own = (os.environ.get("EMAIL_ADDRESS") or "").lower()
        replied = conn.execute("SELECT 1 FROM recruiter_emails WHERE state = 'SENT' AND id != ? AND (from_addr = ? "
                               "OR (thread_id IS NOT NULL AND thread_id = ?)) AND substr(sent_at, 1, 10) = ?",
                               (row["id"], row["from_addr"], row["thread_id"], today)).fetchone()
        if machine_sender(row["from_addr"], row["subject"]):
            conn.execute("UPDATE recruiter_emails SET state = 'DISMISSED' WHERE id = ?", (row["id"],))
            log.info("Not replying to %s (%s): an automatic mailer.", row["from_addr"], row["subject"])
            continue
        if row["from_addr"] == own or replied:
            out["waiting"] += 1  # already answered this person today; you decide on a second reply
            continue
        if looks_bulk(row):
            out["waiting"] += 1
            log.info("Not replying automatically to %s (%s): looks like a newsletter, advert or notice.",
                     row["from_addr"], row["subject"])
            continue
        if not about_you(conn, row):
            out["waiting"] += 1  # not clearly about your application: you decide
            log.info("Not replying automatically to %s (%s): it doesn't name you or a company you applied to.",
                     row["from_addr"], row["subject"])
            continue
        if row["category"] in skip or "[FILL IN" in body or budget <= 0:
            out["waiting"] += 1
            continue
        res = send(conn, row["id"], body, smtp_factory=smtp_factory)
        if res["ok"]:
            out["sent"] += 1
            budget -= 1
            log.info("Replied to %s: %s", row["from_addr"], row["subject"])
        else:
            out["waiting"] += 1
            log.info("Reply to %s not sent: %s", row["from_addr"], res["error"])
    if out["sent"] or out["waiting"]:
        log.info("Recruiter replies: %d sent, %d waiting for you on the Recruiter emails tab.", out["sent"], out["waiting"])
    return out


def send(conn, email_id: int, body: str, smtp_factory=None) -> dict:
    """Send your (possibly edited) reply. Called only from the review page's Send button."""
    row = conn.execute("SELECT * FROM recruiter_emails WHERE id = ?", (email_id,)).fetchone()
    if row is None:
        return {"ok": False, "error": "email not found"}
    if row["state"] == "SENT":
        return {"ok": False, "error": "already sent"}
    if "[FILL IN" in body:
        return {"ok": False, "error": "the reply still has a [FILL IN ...] gap"}
    if machine_sender(row["from_addr"], row["subject"]):
        return {"ok": False, "error": f"{row['from_addr']} is an automatic mailer; replies there go nowhere. Nothing was sent."}
    addr, pw = os.environ.get("EMAIL_ADDRESS"), os.environ.get("EMAIL_APP_PASSWORD")
    if not (addr and pw):
        return {"ok": False, "error": "EMAIL_ADDRESS / EMAIL_APP_PASSWORD missing in .env"}
    msg = EmailMessage()
    msg["From"], msg["To"] = addr, row["from_addr"]
    subj = row["subject"] or ""
    msg["Subject"] = subj if subj.lower().startswith("re:") else f"Re: {subj}"
    msg["In-Reply-To"] = msg["References"] = row["message_id"]
    msg["Message-ID"] = make_msgid()
    msg.set_content(body)
    host, port = os.environ.get("SMTP_HOST", "smtp.gmail.com"), int(os.environ.get("SMTP_PORT", "465"))
    factory = smtp_factory or (lambda: smtplib.SMTP_SSL(host, port, timeout=30))
    try:
        with factory() as s:
            s.login(addr, pw.replace(" ", ""))
            s.send_message(msg)
    except (smtplib.SMTPException, OSError) as exc:
        return {"ok": False, "error": f"could not send: {exc}"}
    db.audit(conn, "recruiter_reply", row["from_addr"], row["subject"])
    conn.execute("UPDATE recruiter_emails SET state = 'SENT', sent_at = ?, draft_reply = ? WHERE id = ?",
                 (db.now_iso(), body, email_id))
    return {"ok": True}
