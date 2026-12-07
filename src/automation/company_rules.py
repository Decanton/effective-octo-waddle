"""Per-company rules: never apply to one role twice, and respect a company's application limit.

Some companies say how many applications they accept (Supabase: 3 in 60 days; ElevenLabs: 2 in
90 days). Everyone else gets company_limits.default from config/agent_settings.yaml, so one
company never gets a flood of applications. Names are compared loosely ("Acme Ltd" = "ACME").
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

SUFFIX = re.compile(r"\b(ltd|limited|inc|incorporated|llc|plc|gmbh|corp|corporation|co|company|s\.?a|b\.?v|pty)\b\.?", re.I)
SENT = ("SUBMITTED", "SENT_UNCONFIRMED")


def norm_company(name: str | None) -> str:
    n = SUFFIX.sub(" ", (name or "").lower().replace("&", " and "))
    return re.sub(r"[^a-z0-9]+", " ", n).strip()


GENDER_TAG = re.compile(r"\(\s*[mfwdx]\s*/\s*[mfwdx](\s*/\s*[mfwdx])?\s*\)|\b(all genders|m/f/d|f/m/x|m/w/d)\b", re.I)
JOB_SITES = re.compile(r"^(reliefweb|linkedin|indeed|glassdoor|brightermonday|fuzu|myjobmag|jobberman|careerjet|jooble|"
                       r"kenyajob|jobwebkenya|corporate staffing|career point kenya|opportunities for young kenyans|"
                       r"remotive|jobicy|himalayas|wellfound|workable)$", re.I)


def norm_title(title: str | None) -> str:
    t = GENDER_TAG.sub(" ", title or "")
    return re.sub(r"[^a-z0-9]+", " ", t.lower()).strip()


def employer_name(company: str | None, form_url: str | None) -> str | None:
    """The real employer: a job site's name, a one-letter fragment ('M' for M-KOPA) or a blank is
    replaced by the company in the application address (the email's domain or the board's slug)."""
    c = (company or "").strip()
    if c and len(norm_company(c)) > 2 and not JOB_SITES.match(norm_company(c)):
        return c
    key = employer_key(form_url)
    if not key:
        return c or None
    if c and len(norm_company(c)) <= 2 and not key.startswith(norm_company(c).replace(" ", "")):
        return c
    return key.replace("-", " ").replace("_", " ").title().replace("Kopa", "KOPA") if key else c or None


ATS_SLUG = re.compile(r"(?:greenhouse\.io|lever\.co|ashbyhq\.com|workable\.com|smartrecruiters\.com|recruitee\.com|"
                      r"breezy\.hr|bamboohr\.com|teamtailor\.com)/(?:j/|jobs/|embed/job_app\?for=)?([a-z0-9_-]+)", re.I)
GENERIC_MAIL = {"gmail", "yahoo", "outlook", "hotmail", "live", "icloud", "proton", "protonmail", "aol", "mail", "ymail"}


GENERAL_CALL = re.compile(r"submit (your )?cvs?|cv (drop|bank|call)|general (application|recruitment)|new recruitment|"
                          r"\(\s*\d+\s+vacancies\s*\)|\b\d+\s+vacancies\b|multiple (positions|vacancies)", re.I)


def employer_key(url: str | None) -> str:
    """Who the application goes to, read from where it's sent: the email's domain or the job board's
    company slug (belonging@booksy.com and apply.workable.com/booksy-1 are both 'booksy')."""
    u = (url or "").lower()
    if u.startswith("mailto:"):
        dom = u[7:].split("?")[0].split("@")[-1]
        parts = [p for p in dom.split(".") if p not in ("co", "com", "ac", "or", "ke", "org", "net", "io", "uk", "online", "careers", "jobs")]
        key = parts[-1] if parts else ""
        return "" if key in GENERIC_MAIL else key
    m = ATS_SLUG.search(u)
    return re.sub(r"-\d+$", "", m.group(1)) if m else ""


def _sent_rows(conn, exclude_job: int | None = None):
    return conn.execute(
        "SELECT j.id, j.company, j.title, s.form_url, COALESCE(s.submitted_at, s.created_at) AS at FROM staged_forms s "
        "JOIN jobs j ON j.id = s.job_id WHERE s.state IN ('SUBMITTED','SENT_UNCONFIRMED') AND j.id != ?",
        (exclude_job or -1,)).fetchall()


def already_applied(conn, job: dict) -> bool:
    """The same role at the same company was already sent (from any site or by email)."""
    c, t = norm_company(job.get("company")), norm_title(job.get("title"))
    k = employer_key(job.get("form_url"))
    if not t:
        return False
    for r in _sent_rows(conn, job.get("id")):
        if norm_title(r["title"]) != t:
            continue
        if (c and norm_company(r["company"]) == c) or (k and employer_key(r["form_url"]) == k):
            return True
    return False


def limit_for(company: str | None, cfg: dict | None) -> tuple[int, int]:
    cfg = cfg or {}
    key = norm_company(company)
    for name, rule in (cfg.get("per_company") or {}).items():
        if norm_company(name) == key:
            return int(rule.get("max", 3)), int(rule.get("days", 60))
    d = cfg.get("default") or {}
    return int(d.get("max", 3)), int(d.get("days", 60))


def sent_recently(conn, company: str | None, days: int) -> int:
    c = norm_company(company)
    if not c:
        return 0
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
    return sum(1 for r in _sent_rows(conn) if norm_company(r["company"]) == c and (r["at"] or "") >= since)


def blocked(conn, job: dict, cfg: dict | None, extra_sent: int = 0) -> str | None:
    """Why this job must not be sent, or None."""
    if already_applied(conn, job):
        return "already applied to this role (found again on another site)"
    if not job.get("company"):
        return None
    mx, days = limit_for(job.get("company"), cfg)
    n = sent_recently(conn, job.get("company"), days) + extra_sent
    if n >= mx:
        return f"{job['company']} limit: {n} sent in {days} days (max {mx})"
    return None


def prune_ready(conn, cfg: dict | None) -> int:
    """Forms waiting on the review page that must not go: repeats of a role already sent, and those
    over a company's limit (the best-ranked ones are kept). Marked skipped, with the reason."""
    rows = conn.execute(
        "SELECT s.id, s.job_id, s.form_url, j.company, j.title FROM staged_forms s JOIN jobs j ON j.id = s.job_id "
        "WHERE s.state = 'READY_TO_SUBMIT' AND s.id = (SELECT MAX(id) FROM staged_forms WHERE job_id = s.job_id) "
        "ORDER BY j.priority_score DESC").fetchall()
    from ..discovery.common import fix_title_company
    fixed = []
    for r in rows:  # titles saved before the clean-up existed ('Jobs similar to')
        t, c = fix_title_company(r["title"], r["company"])
        c = employer_name(c, r["form_url"])
        if (t, c) != (r["title"], r["company"]):
            conn.execute("UPDATE jobs SET title = ?, company = ? WHERE id = ?", (t, c, r["job_id"]))
        fixed.append({**dict(r), "title": t, "company": c})
    rows = fixed
    kept: dict[str, int] = {}
    seen, n, mailed = set(), 0, set()
    for r in rows:
        c = norm_company(r["company"])
        key = (c, norm_title(r["title"]))
        why, to_manual = None, False
        t = norm_title(r["title"])
        url = (r["form_url"] or "").lower()
        ek = employer_key(url)
        if c and key in seen or (t, url) in seen or (ek and (ek, t) in seen):
            why = "same role as another form waiting for you"
        elif GENERAL_CALL.search(r["title"] or ""):
            why, to_manual = "a general CV call or a list of vacancies, not one role: apply yourself if it fits", True
        elif url.startswith("mailto:") and (url in mailed or conn.execute(
                "SELECT 1 FROM staged_forms WHERE lower(form_url) = ? AND state IN ('SUBMITTED','SENT_UNCONFIRMED') "
                "AND submitted_at >= datetime('now', '-14 days') LIMIT 1", (url,)).fetchone()):
            why = "the same recruiter inbox already has an application from you in this batch"
        elif already_applied(conn, {"id": r["job_id"], "company": r["company"], "title": r["title"], "form_url": r["form_url"]}):
            why = "already applied to this role (found again on another site)"
        elif c:
            mx, days = limit_for(r["company"], cfg)
            if sent_recently(conn, r["company"], days) + kept.get(c, 0) >= mx:
                why = f"{r['company']} limit: at most {mx} applications in {days} days"
        if why:
            state = "MANUAL_APPLY" if to_manual else "SKIPPED"
            conn.execute("UPDATE staged_forms SET state = ?, error = ? WHERE id = ?", (state, why, r["id"]))
            conn.execute("UPDATE jobs SET status = ?, status_reason = ? WHERE id = ?", (state, why, r["job_id"]))
            n += 1
            continue
        seen.update({key, (t, url)} | ({(ek, t)} if ek else set()))
        if url.startswith("mailto:"):
            mailed.add(url)
        if c:
            kept[c] = kept.get(c, 0) + 1
    return n
