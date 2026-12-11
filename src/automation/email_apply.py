"""Applying by email: for jobs that say "send your CV and cover letter to hr@company.com".

1. Finds the application address and any requested subject line in the job text.
2. Builds the tailored CV (single master template) and a cover letter that uses only
   facts from your profile (an AI draft that is checked for invented numbers, or a
   plain template when no AI is available).
3. Saves it as a staged application (form_url "mailto:...") so it shows on the
   review page with the cover letter editable.
4. Sends it by SMTP from EMAIL_ADDRESS in .env, with the CV and cover letter attached:
   automatically within the limits in config/agent_settings.yaml (email_applications),
   or when you press Submit on the review page. Each job is emailed at most once.
"""
from __future__ import annotations

import json
import logging
import os
import re
import smtplib
from email.message import EmailMessage
from email.utils import make_msgid
from pathlib import Path

from .. import database as db
from .. import llm_client
from ..intelligence.answer_engine import _profile_facts, _unverified_numbers

log = logging.getLogger("jobsprint")

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")
APPLY_WORDS = re.compile(r"\b(send|e-?mail|submit|forward|apply|applications?|address(ed)?)\b", re.I)
DOC_WORDS = re.compile(r"\b(cv|c\.v\.|resume|résumé|curriculum vitae|cover(ing)? letter|application|applications|documents)\b", re.I)
# Anywhere in the address: these inboxes never take applications (accommodation requests, privacy, mailers).
BAD_ANYWHERE = re.compile(r"accommodat|accessib|disabilit|privacy|gdpr|no-?reply|do-?not-?reply|unsubscribe|abuse|ethics|"
                          r"belonging|diversity|inclusion|\bdei\b|"
                          r"whistle|compliance|legal|security|billing|invoice|press|media|webmaster", re.I)
BAD_LOCAL = re.compile(r"^(no-?reply|do-?not-?reply|privacy|gdpr|dpo|legal|abuse|support|help|press|media|"
                       r"accommodations?|accessibility|disability|webmaster|unsubscribe|security|billing|sales|"
                       r"ict ?help|it ?help|helpdesk|service ?desk|ict ?support|it ?support)", re.I)
BAD_DOMAIN = ("example.com", "example.org", "domain.com", "email.com", "sentry.io", "wixpress.com", "linkedin.com",
              "greenhouse.io", "lever.co", "ashbyhq.com", "indeed.com", "glassdoor.com",
              # job sites and blogs that list jobs: their own addresses never take applications
              "jobwebkenya.com", "corporatestaffing.co.ke", "careerpointkenya.co.ke", "opportunitiesforyoungkenyans.co.ke",
              "myjobmag.co.ke", "myjobmag.com", "brightermonday.co.ke", "fuzu.com", "kenyajob.com", "ngojobsinafrica.com",
              "weworkremotely.com", "himalayas.app", "jobicy.com", "remotive.com", "remoteok.com", "arbeitnow.com",
              "workingnomads.com", "workingnomads.co")
SUBJECT_RE = re.compile(r"(?:subject(?: line)?|title of (?:the|your) (?:e-?mail|mail))\s*(?:line)?\s*(?:should (?:be|read)|:|as|must be|of)?\s*"
                        r"[\"'“‘]?([^\"'”’\n]{4,120}?)[\"'”’]?(?:\.\s|\n|$|,)", re.I)


def blocked_recipient(addr: str) -> str | None:
    """Why this address must never get an application, or None. Checked again right before every send,
    so a draft saved by an older version can't go to an accommodation, privacy or no-reply inbox."""
    addr = (addr or "").strip().lower()
    local, _, domain = addr.partition("@")
    if BAD_ANYWHERE.search(addr) or BAD_LOCAL.search(local):
        return f"{addr} is an accommodation, privacy, support or no-reply inbox, not a hiring inbox"
    if any(domain == d or domain.endswith("." + d) for d in BAD_DOMAIN):
        return f"{addr} belongs to a job site, not the employer"
    return None


STOP_WORDS = {"group", "ltd", "limited", "kenya", "company", "the", "inc", "plc", "international", "services", "service",
              "consulting", "consultants", "solutions", "africa", "east", "foundation", "network", "development", "holdings",
              "llc", "and", "for", "agency", "careers", "jobs", "recruitment", "global", "enterprises", "trust", "institute"}
TLD_PARTS = {"com", "co", "ke", "org", "net", "io", "ac", "go", "or", "ne", "info", "biz", "africa", "uk", "us", "int", "edu", "gov"}


def _words(s: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", (s or "").lower())


def employer_domain(addr: str, company: str | None) -> bool:
    """The address's domain belongs to the employer: acme.co.ke for "Acme Ltd", akdn.org for
    "Aga Khan Development Network"."""
    from .company_rules import GENERIC_MAIL, JOB_SITES
    domain = addr.split("@")[-1].lower()
    parts = [p for p in re.split(r"[.-]", domain) if p and p not in TLD_PARTS]
    dom = "".join(parts)
    c = (company or "").strip()
    if not dom or dom in GENERIC_MAIL or not c or JOB_SITES.match(c):
        return False
    words = _words(c)
    toks = [w for w in words if len(w) >= 3 and w not in STOP_WORDS]
    compact = "".join(words)
    initials = "".join(w[0] for w in words if w not in ("the", "and", "of", "ltd", "limited", "plc"))
    return (any(t in dom for t in toks if len(t) >= 4 or t == dom) or (len(dom) >= 4 and dom in compact)
            or (len(initials) >= 3 and dom.startswith(initials)))


def _near(text: str, pos: int, job: dict, span: int = 700) -> tuple[bool, bool]:
    """(title nearby, company nearby) around the address."""
    from .company_rules import JOB_SITES
    win = text[max(0, pos - span): pos + span].lower()
    flat = " ".join(_words(win))
    title_words = [w for w in _words(job.get("title")) if len(w) >= 4 and w not in STOP_WORDS]
    title_near = bool(title_words) and (" ".join(_words(job.get("title"))) in flat
                                        or sum(w in flat for w in title_words) >= min(2, len(title_words)))
    c = (job.get("company") or "").strip()
    cwords = [w for w in _words(c) if len(w) >= 3 and w not in STOP_WORDS]
    company_near = bool(cwords) and not JOB_SITES.match(c) and all(w in flat for w in cwords[:2])
    return title_near, company_near


def _belongs(addr: str, text: str, pos: int, job: dict | None, strict: bool) -> bool:
    """The address is for THIS job, not for another listing on the same page (aggregator sites put
    several jobs, and their addresses, on one page)."""
    if not job:
        return True
    if employer_domain(addr, job.get("company")):
        return True
    title_near, company_near = _near(text, pos, job)
    if strict:  # a whole web page: the address must sit with this role and (when known) this employer
        from .company_rules import JOB_SITES
        known = bool((job.get("company") or "").strip()) and not JOB_SITES.match(job.get("company") or "")
        return title_near and (company_near or not known)
    return title_near or company_near


def find_apply_email(text: str, job: dict | None = None, strict: bool = False) -> dict | None:
    """The address the job asks applications to be sent to, or None.

    The address must sit within ~200 characters of words like "send/email ... CV / application".
    Privacy, accessibility, support and no-reply addresses are never used. Given the job, the
    address must also belong to it: the employer's own domain, or written next to this role
    (and, for a whole web page, next to this employer too).
    """
    if not text:
        return None
    best = None
    for m in EMAIL_RE.finditer(text):
        addr = m.group(0).rstrip(".").lower()
        local, _, domain = addr.partition("@")
        if BAD_LOCAL.search(local) or BAD_ANYWHERE.search(local) or any(domain.endswith(d) for d in BAD_DOMAIN):
            continue
        if not _belongs(addr, text, m.start(), job, strict):
            log.info("  not using %s: it isn't this job's address (another listing on the page?)", addr)
            continue
        window = text[max(0, m.start() - 220): m.end() + 80]
        if not (APPLY_WORDS.search(window) and DOC_WORDS.search(window)):
            continue
        if re.search(r"accommodat|disabilit|privacy|data protection|questions about", window, re.I) and \
                not re.search(r"\b(send|submit|forward)\b.{0,60}\b(cv|resume|application)", window, re.I):
            continue
        score = len(re.findall(r"\b(send|submit|forward|cv|resume|cover letter|apply)\b", window, re.I))
        if best is None or score > best[0]:
            best = (score, addr, m.start())
    if not best:
        return None
    near = text[max(0, best[2] - 400): best[2] + 400]
    quoted = re.search(r"subject(?: line)?[^\"“'\n]{0,40}[\"“]([^\"”\n]{4,120})[\"”]", near, re.I)
    subj = quoted or SUBJECT_RE.search(near)
    return {"to": best[1], "subject_hint": subj.group(1).strip() if subj else None}


def subject_for(job: dict, hint: str | None, profile: dict) -> str:
    name = profile["personal"]["full_name"]
    if hint and not re.search(r"\b(your|the) (name|position|role|job title)\b|\[|<", hint, re.I):
        return hint
    if hint:  # e.g. "the job title and your name"
        return f"{job['title']} - {name}"
    return f"Application: {job['title']} - {name}"


COVER_SYSTEM = ("You write concise, specific cover letters (180-260 words) for a job seeker. Use ONLY facts from the "
                "candidate profile. Never invent employers, dates, numbers, degrees, tools or achievements. Do not "
                "mention salary or notice period. No placeholders, no address block, no date line. Start with "
                "'Dear Hiring Manager,' (or the named contact if the job names one) and end with 'Kind regards,' and "
                "the candidate's full name.")


def _template_letter(profile: dict, job: dict, track: str) -> str:
    p = profile["personal"]
    summary = profile["summaries"].get(track) or profile["summaries"]["general"]
    company = job.get("company") or "your team"
    return (f"Dear Hiring Manager,\n\nI am writing to apply for the {job['title']} role at {company}. "
            f"{summary}\n\nI would welcome the chance to bring this experience to {company}. My tailored CV is attached, "
            f"and you can see more of my work at {p.get('portfolio') or p.get('github')}.\n\n"
            f"Thank you for your time and consideration.\n\nKind regards,\n{p['full_name']}\n{p['phone']} | {p['email']}")


def cover_letter(profile: dict, job: dict, track: str) -> tuple[str, str]:
    """(letter, source) where source is 'ai_draft' or 'template'."""
    if llm_client.available():
        facts = _profile_facts(profile)
        prompt = (f"Candidate profile:\n{facts}\nContact: {profile['personal']['phone']} | {profile['personal']['email']} | "
                  f"{profile['personal'].get('portfolio')}\n\nJob: {job['title']} at {job.get('company')}\n"
                  f"{(job.get('description') or '')[:5000]}\n\nWrite the cover letter.")
        try:
            text = llm_client.complete(prompt, COVER_SYSTEM)
            bad = _unverified_numbers(text, facts + " " + profile["personal"]["phone"] + " " + job["title"] + " " +
                                      (job.get("description") or "")[:5000])
            if text and not bad and "[" not in text:
                return text.strip(), "ai_draft"
            log.info("AI cover letter for %s had unverified details %s; using the plain template.", job["title"], bad)
        except Exception as exc:
            log.info("AI cover letter failed (%s); using the plain template.", exc)
    return _template_letter(profile, job, track), "template"


def _letter_docx(text: str, path: Path) -> Path:
    from docx import Document
    d = Document()
    for para in text.split("\n\n"):
        d.add_paragraph(para.strip())
    d.save(path)
    return path


def stage(conn, ws, job: dict, cv_id: int, cv_path: Path, track: str, found: dict, profile: dict) -> str:
    from .company_rules import GENERAL_CALL
    if GENERAL_CALL.search(job.get("title") or ""):
        why = "a general CV call or a list of vacancies, not one role: apply yourself if it fits"
        conn.execute("INSERT INTO staged_forms(job_id, cv_id, form_url, state, error, created_at) VALUES (?,?,?,?,?,?)",
                     (job["id"], cv_id, f"mailto:{found['to']}", "MANUAL_APPLY", why, db.now_iso()))
        db.set_job_status(conn, job["id"], "MANUAL_APPLY", why)
        return "MANUAL_APPLY"
    letter, source = cover_letter(profile, job, track)
    subject = subject_for(job, found.get("subject_hint"), profile)
    answers = [
        {"label": "To", "kind": "text", "value": found["to"], "source": "job post", "required": True, "filled": True,
         "needs_user": False, "consent": False, "note": "address taken from the job post"},
        {"label": "Subject", "kind": "text", "value": subject, "source": "job post" if found.get("subject_hint") else "profile",
         "required": True, "filled": True, "needs_user": False, "consent": False, "note": found.get("subject_hint") and "the post asked for this subject"},
        {"label": "Cover letter", "kind": "textarea", "value": letter, "source": "ai_draft" if source == "ai_draft" else "profile",
         "required": True, "filled": True, "needs_user": False, "consent": False, "note": "also attached as a Word file"},
        {"label": "CV", "kind": "file", "value": Path(cv_path).name, "source": "cv", "required": True, "filled": True,
         "needs_user": False, "consent": False, "note": None},
    ]
    conn.execute("INSERT INTO staged_forms(job_id, cv_id, form_url, answers_json, missing_json, state, error, created_at) "
                 "VALUES (?,?,?,?,?,?,?,?)", (job["id"], cv_id, f"mailto:{found['to']}", json.dumps(answers), "[]",
                                              "READY_TO_SUBMIT", "Apply by email: the agent emails your CV and cover letter.",
                                              db.now_iso()))
    db.set_job_status(conn, job["id"], "READY_TO_SUBMIT", f"apply by email to {found['to']}")
    return "READY_TO_SUBMIT"


def send(ws, staged_id: int, overrides: dict | None = None, smtp_factory=None) -> dict:
    """Email the application. Refuses to send the same job twice."""
    overrides = {" ".join(k.lower().split()): v for k, v in (overrides or {}).items() if v not in (None, "")}
    with db.session(ws.db_path) as conn:
        row = conn.execute("SELECT s.*, j.title, j.company FROM staged_forms s JOIN jobs j ON j.id = s.job_id WHERE s.id = ?",
                           (staged_id,)).fetchone()
        if row is None or not (row["form_url"] or "").startswith("mailto:"):
            return {"ok": False, "error": "not an email application"}
        if row["state"] in ("SUBMITTED", "SENT_UNCONFIRMED"):
            return {"ok": False, "error": "already sent"}
        cv = conn.execute("SELECT docx_path FROM tailored_cvs WHERE id = ?", (row["cv_id"],)).fetchone()
    vals = {a["label"].lower(): a.get("value") for a in json.loads(row["answers_json"] or "[]")}
    vals.update({k: v for k, v in overrides.items()})
    to, subject, letter = vals.get("to"), vals.get("subject"), vals.get("cover letter") or ""
    if not (to and EMAIL_RE.fullmatch(to)):
        return {"ok": False, "error": f"bad address: {to}"}
    why = blocked_recipient(to)
    if why:
        with db.session(ws.db_path) as conn:
            conn.execute("UPDATE staged_forms SET state = 'MANUAL_APPLY', error = ? WHERE id = ?", (why + ". Not sent.", staged_id))
            db.set_job_status(conn, row["job_id"], "MANUAL_APPLY", why)
        return {"ok": False, "error": why + ". Nothing was sent."}
    if re.search(r"\[[^\]]*\]", letter):
        return {"ok": False, "error": "the cover letter still has a placeholder in [brackets]"}
    from .company_rules import GENERAL_CALL
    with db.session(ws.db_path) as conn:
        why = None
        if GENERAL_CALL.search(row["title"] or ""):
            why, state = "a general CV call or a list of vacancies, not one role: apply yourself if it fits", "MANUAL_APPLY"
        elif conn.execute("SELECT 1 FROM staged_forms WHERE id != ? AND lower(form_url) = lower(?) AND state IN ('SUBMITTED','SENT_UNCONFIRMED') "
                          "AND submitted_at >= datetime('now', '-14 days') LIMIT 1", (staged_id, row["form_url"])).fetchone():
            why, state = f"{to} already got an application from you in the last 14 days", "SKIPPED"
        if why:
            conn.execute("UPDATE staged_forms SET state = ?, error = ? WHERE id = ?", (state, why + ". Not sent.", staged_id))
            db.set_job_status(conn, row["job_id"], state, why)
            return {"ok": False, "error": why + ". Nothing was sent."}
        dup = conn.execute("SELECT 1 FROM staged_forms s JOIN jobs j ON j.id = s.job_id WHERE s.id != ? AND s.form_url = ? "
                           "AND s.state IN ('SUBMITTED','SENT_UNCONFIRMED') AND lower(j.title) = lower(?)",
                           (staged_id, row["form_url"], row["title"])).fetchone()
        if dup:
            conn.execute("UPDATE staged_forms SET state = 'SKIPPED', error = ? WHERE id = ?",
                         ("Already emailed this application from another listing.", staged_id))
            db.set_job_status(conn, row["job_id"], "SKIPPED", "duplicate of an application already emailed")
            return {"ok": False, "error": "already emailed this job from another listing"}
    if not cv or not Path(cv["docx_path"]).exists():
        return {"ok": False, "error": "tailored CV file is missing"}
    addr, pw = os.environ.get("EMAIL_ADDRESS"), os.environ.get("EMAIL_APP_PASSWORD")
    if not (addr and pw):
        return {"ok": False, "error": "EMAIL_ADDRESS / EMAIL_APP_PASSWORD missing in .env"}

    from ..cv_tailor.single_template_tailor import load_profile
    name = load_profile()["personal"]["full_name"]
    safe = re.sub(r"[^A-Za-z0-9]+", "_", name).strip("_")
    letter_path = _letter_docx(letter, ws.tailored_cvs / f"{row['job_id']}_cover_letter.docx")
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"], msg["Message-ID"] = f"{name} <{addr}>", to, subject, make_msgid()
    msg.set_content(letter)
    for path, fname in ((Path(cv["docx_path"]), f"{safe}_CV.docx"), (letter_path, f"{safe}_Cover_Letter.docx")):
        msg.add_attachment(path.read_bytes(), maintype="application",
                           subtype="vnd.openxmlformats-officedocument.wordprocessingml.document", filename=fname)
    host, port = os.environ.get("SMTP_HOST", "smtp.gmail.com"), int(os.environ.get("SMTP_PORT", "465"))
    factory = smtp_factory or (lambda: smtplib.SMTP_SSL(host, port, timeout=60))
    try:
        with factory() as s:
            s.login(addr, pw.replace(" ", ""))
            s.send_message(msg)
    except (smtplib.SMTPException, OSError) as exc:
        return {"ok": False, "error": f"could not send: {exc}"}
    with db.session(ws.db_path) as conn:
        receipt = {"method": "email", "to": to, "subject": subject, "message_id": msg["Message-ID"], "submitted_at": db.now_iso(),
                   "confirmation": f"Sent from {addr} to {to} with the CV and cover letter attached"}
        conn.execute("UPDATE staged_forms SET state = 'SUBMITTED', submitted_at = ?, error = ?, receipt_json = ? WHERE id = ?",
                     (db.now_iso(), f"Emailed to {to}", json.dumps(receipt), staged_id))
        db.set_job_status(conn, row["job_id"], "SUBMITTED", f"emailed CV and cover letter to {to}")
        db.audit(conn, "email_application", to, f"{row['title']} @ {row['company']}")
    log.info("Emailed application for %s @ %s to %s", row["title"], row["company"], to)
    return {"ok": True}
