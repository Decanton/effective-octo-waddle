"""Local review page at http://127.0.0.1:8000 (only reachable from this laptop)."""
from __future__ import annotations

import json
import threading
from pathlib import Path

from fastapi import Body, FastAPI, HTTPException
from fastapi.responses import FileResponse, HTMLResponse

from .. import database as db

HERE = Path(__file__).resolve().parent
_submit_lock = threading.Lock()  # one browser at a time


def create_app(ws) -> FastAPI:
    import time
    from .. import updater
    _started, _commit = time.time(), updater.installed()  # the code this process is running
    app = FastAPI(title="Job Sprint review", docs_url=None, redoc_url=None)
    try:  # forms that must not go (repeats, over a company's limit) leave the list when the page starts
        from ..automation.company_rules import prune_ready
        from ..settings import load_settings
        with db.session(ws.db_path) as _c:
            prune_ready(_c, load_settings().get("company_limits"))
    except Exception:
        pass

    def _inside_ws(p: str) -> Path:
        path = Path(p).resolve()
        if ws.root.resolve() not in path.parents:
            raise HTTPException(403, "outside the workspace")
        if not path.exists():
            raise HTTPException(404, "file missing")
        return path

    @app.get("/api/version")
    def version():
        import os
        return {"commit": _commit, "started_at": _started, "token": os.environ.get("JOBSPRINT_BACKEND_TOKEN") or None}

    @app.get("/", response_class=HTMLResponse)
    def index():
        return (HERE / "index.html").read_text(encoding="utf-8")

    @app.get("/api/staged")
    def staged():
        with db.session(ws.db_path) as c:
            rows = c.execute("""
                SELECT s.id, s.state, s.form_url, s.answers_json, s.missing_json, s.error, s.created_at, s.submitted_at, s.receipt_json,
                       j.id AS job_id, j.title, j.company, j.location, j.age_hours, j.applicant_count, j.track,
                       j.priority_score, j.fit_score, j.url, j.source, t.docx_path, t.matched_keywords,
                       (SELECT path FROM screenshots WHERE staged_form_id = s.id ORDER BY id DESC LIMIT 1) AS shot
                FROM staged_forms s JOIN jobs j ON j.id = s.job_id LEFT JOIN tailored_cvs t ON t.id = s.cv_id
                WHERE (s.state IN ('READY_TO_SUBMIT','NEEDS_USER_INPUT','MANUAL_APPLY','NEEDS_LOGIN','NEEDS_MANUAL_OTP','SENT_UNCONFIRMED')
                       OR (s.state = 'SUBMITTED' AND s.submitted_at >= date('now', '-14 days')))
                  AND s.id = (SELECT MAX(id) FROM staged_forms WHERE job_id = s.job_id)  -- only a job's latest fill
                ORDER BY CASE s.state WHEN 'READY_TO_SUBMIT' THEN 0 WHEN 'NEEDS_USER_INPUT' THEN 1 WHEN 'SENT_UNCONFIRMED' THEN 2
                         WHEN 'NEEDS_MANUAL_OTP' THEN 3 WHEN 'NEEDS_LOGIN' THEN 3 WHEN 'MANUAL_APPLY' THEN 4 ELSE 5 END,
                         s.submitted_at DESC, j.priority_score DESC""").fetchall()
        out, seen = [], set()
        for r in rows:
            d = dict(r)
            key = ((d["company"] or "").strip().lower(), (d["title"] or "").strip().lower())
            if d["company"] and key in seen:  # the same job found under two links: show it once
                continue
            seen.add(key)
            from ..discovery.common import fix_title_company
            d["title"], d["company"] = fix_title_company(d["title"], d["company"])  # rows saved before the clean-up
            d["answers"] = json.loads(d.pop("answers_json") or "[]")
            d["missing"] = json.loads(d.pop("missing_json") or "[]")
            d["has_shot"] = bool(d.pop("shot"))
            d["has_cv"] = bool(d.pop("docx_path"))
            d["receipt"] = json.loads(d.pop("receipt_json") or "null")
            out.append(d)
        return out

    def _review():
        from ..automation.auto_submitter import review_mode
        try:
            return review_mode()
        except Exception:
            return False

    @app.get("/api/summary")
    def summary():
        with db.session(ws.db_path) as c:
            forms = {r[0]: r[1] for r in c.execute("SELECT state, COUNT(*) FROM staged_forms GROUP BY state")}
            from ..automation.auto_submitter import sent_today
            from ..settings import load_settings
            st = load_settings()
            last = c.execute("SELECT started_at, finished_at, mode, jobs_found, jobs_kept FROM sprint_runs "
                             "ORDER BY id DESC LIMIT 1").fetchone()
            return {"forms": forms, "jobs": db.count_by_status(c),
                    "sent_today": {"forms": sent_today(c), "email": sent_today(c, by_email=True)},
                    "settings": {"auto_forms": st["auto_submit"]["enabled"], "forms_per_day": st["auto_submit"]["max_per_day"],
                                 "auto_email": st["email_applications"]["enabled"], "email_per_day": st["email_applications"]["max_per_day"],
                                 "google": st["google_sign_in"]["enabled"]},
                    "last_run": dict(last) if last else None,
                    "emails_waiting": c.execute("SELECT COUNT(*) FROM recruiter_emails WHERE state = 'DRAFTED'").fetchone()[0],
                    "linkedin_held": c.execute("SELECT COUNT(*) FROM jobs WHERE status = 'QUALIFIED' AND "
                                               "status_reason LIKE 'LinkedIn Easy Apply: review mode%'").fetchone()[0],
                    "review_mode": _review(),
                    "task": _task_status()}

    @app.get("/api/explain/{sid}")
    def explain_job(sid: int):
        """Why this job: matched and missing requirements, and the scores."""
        from ..cv_tailor.single_template_tailor import load_profile
        from ..intelligence.explain import explain
        with db.session(ws.db_path) as c:
            r = c.execute("SELECT j.* FROM staged_forms s JOIN jobs j ON j.id = s.job_id WHERE s.id = ?", (sid,)).fetchone()
        if not r:
            raise HTTPException(404)
        return explain(dict(r), load_profile())

    @app.get("/api/record/{sid}")
    def record(sid: int):
        """Everything about one application: the post as it was, the answers, the CV, the receipt, replies."""
        from .. import analytics
        with db.session(ws.db_path) as c:
            r = c.execute("SELECT s.*, j.title, j.company, j.url, j.description, j.posted_at, t.docx_path, t.matched_keywords, t.track "
                          "FROM staged_forms s JOIN jobs j ON j.id = s.job_id LEFT JOIN tailored_cvs t ON t.id = s.cv_id WHERE s.id = ?",
                          (sid,)).fetchone()
            if not r:
                raise HTTPException(404)
            d = dict(r)
            mails = [dict(m) for m in c.execute("SELECT from_addr, from_name, subject, category, received_at FROM recruiter_emails")]
            replies = analytics.replies_for(c, d, mails)
            fu = c.execute("SELECT to_addr, sent_at FROM followups WHERE staged_form_id = ?", (sid,)).fetchone()
        return {"title": d["title"], "company": d["company"], "state": d["state"], "applied_to": d["form_url"],
                "posting": json.loads(d["posting_snapshot"] or "null") or {"title": d["title"], "company": d["company"], "url": d["url"],
                                                                         "posted_at": d["posted_at"], "description": d["description"],
                                                                         "captured_at": None},
                "answers": json.loads(d["answers_json"] or "[]"),
                "cv": {"file": Path(d["docx_path"]).name if d["docx_path"] else None, "track": d["track"],
                       "matched_keywords": [k for k in (d["matched_keywords"] or "").split(", ") if k]},
                "receipt": json.loads(d["receipt_json"] or "null"), "submitted_at": d["submitted_at"],
                "follow_up": dict(fu) if fu else None, "replies": replies}

    @app.get("/api/cvdiff/{sid}")
    def cv_diff(sid: int):
        """Side by side: your standard CV for this track, and what was changed for this job."""
        import difflib

        from docx import Document

        from ..cv_tailor.single_template_tailor import build_cv
        with db.session(ws.db_path) as c:
            r = c.execute("SELECT t.docx_path, t.track FROM staged_forms s JOIN tailored_cvs t ON t.id = s.cv_id WHERE s.id = ?",
                          (sid,)).fetchone()
        if not r or not r["docx_path"] or not Path(r["docx_path"]).exists():
            raise HTTPException(404, "no tailored CV for this application")
        base = ws.data / f"cv_standard_{r['track']}.docx"
        if not base.exists():
            build_cv("", base, track=r["track"])
        text = lambda p: [x.text.strip() for x in Document(str(p)).paragraphs if x.text.strip()]  # noqa: E731
        a, b = text(base), text(r["docx_path"])
        rows = []
        for op, i1, i2, j1, j2 in difflib.SequenceMatcher(a=a, b=b, autojunk=False).get_opcodes():
            left, right = a[i1:i2], b[j1:j2]
            for k in range(max(len(left), len(right))):
                rows.append({"kind": "same" if op == "equal" else "changed",
                             "standard": left[k] if k < len(left) else "", "tailored": right[k] if k < len(right) else ""})
        return {"track": r["track"], "rows": rows, "changed": sum(1 for x in rows if x["kind"] == "changed")}

    @app.get("/api/activity")
    def activity(limit: int = 100):
        """What the agent did outside this laptop, newest first."""
        with db.session(ws.db_path) as c:
            return [dict(r) for r in c.execute("SELECT at, action, target, detail FROM audit_log ORDER BY id DESC LIMIT ?", (min(limit, 500),))]

    @app.get("/api/results")
    def results(days: int = 30):
        from .. import analytics
        from ..settings import load_settings
        with db.session(ws.db_path) as c:
            return analytics.results(c, days, int(load_settings()["follow_ups"].get("after_days", 7)))

    @app.get("/files/screenshot/{sid}")
    def screenshot(sid: int):
        with db.session(ws.db_path) as c:
            r = c.execute("SELECT path FROM screenshots WHERE staged_form_id = ? ORDER BY id DESC LIMIT 1", (sid,)).fetchone()
        if not r:
            raise HTTPException(404)
        return FileResponse(_inside_ws(r[0]))

    @app.get("/files/cv/{sid}")
    def cv(sid: int):
        with db.session(ws.db_path) as c:
            r = c.execute("SELECT t.docx_path FROM staged_forms s JOIN tailored_cvs t ON t.id = s.cv_id WHERE s.id = ?", (sid,)).fetchone()
        if not r:
            raise HTTPException(404)
        p = _inside_ws(r[0])
        return FileResponse(p, filename=p.name)

    @app.post("/api/submit/{sid}")
    def submit(sid: int, payload: dict = Body(default={})):
        from ..automation.form_submitter import submit as do_submit
        if not _submit_lock.acquire(blocking=False):
            raise HTTPException(409, "another submission is running")
        try:
            return do_submit(ws, sid, payload.get("overrides"), payload.get("consents"), attended=True)
        finally:
            _submit_lock.release()

    _bulk = {"running": False, "result": None, "waiting": None}
    _task = {"proc": None, "what": None}

    def _task_status():
        p = _task["proc"]
        return {"running": bool(p and p.poll() is None), "what": _task["what"]}

    @app.post("/api/run/{what}")
    def run_task(what: str):
        """Start the daily run or the sign-in window in its own console window."""
        import subprocess
        import sys
        args = {"sprint": ["--no-review"], "login": ["--login-setup"]}.get(what)
        if args is None:
            raise HTTPException(404)
        if _task_status()["running"]:
            raise HTTPException(409, f"'{_task['what']}' is still running")
        flags = getattr(subprocess, "CREATE_NEW_CONSOLE", 0)
        root = HERE.parents[1]
        _task["proc"] = subprocess.Popen([sys.executable, str(root / "run_sprint.py"), *args], cwd=str(root), creationflags=flags)
        _task["what"] = what
        return {"ok": True}

    def _scheduler():
        """Runs the full sprint by itself every schedule.every_minutes while the review page is open, so the
        agent keeps applying overnight with nobody at the PC. A run lock stops two runs overlapping."""
        import logging
        import time as _t
        from .. import run_lock
        from ..settings import load_settings
        log = logging.getLogger("jobsprint")
        _t.sleep(float((load_settings().get("schedule") or {}).get("first_after_minutes", 5)) * 60)
        while True:
            cfg = load_settings().get("schedule") or {}
            if cfg.get("enabled") and not _task_status()["running"] and run_lock.holder(ws) is None:
                try:
                    run_task("sprint")
                    log.info("Scheduled run started.")
                except Exception as exc:
                    log.warning("Scheduled run didn't start: %s", exc)
            _t.sleep(max(15.0, float(cfg.get("every_minutes", 90))) * 60)

    import os as _os
    if _os.environ.get("JOBSPRINT_BACKEND_TOKEN") and _os.environ.get("JOBSPRINT_NO_SCHEDULE") != "1":
        import threading as _th
        _th.Thread(target=_scheduler, daemon=True).start()

    @app.post("/api/submit_all")
    def submit_all():
        """'Send all ready': you approve every complete form at once."""
        from ..automation import auto_submitter
        from ..settings import load_settings
        if _bulk["running"] or not _submit_lock.acquire(blocking=False):
            raise HTTPException(409, "a submission is already running")
        settings = load_settings()
        settings["auto_submit"] = {**settings["auto_submit"], "enabled": True, "only_hosts": [""],
                                   "max_per_day": 10_000}
        settings["email_applications"] = {**settings["email_applications"], "enabled": True, "max_per_day": 10_000}
        _bulk["running"] = True

        def waiting(h):
            _bulk["waiting"] = f"waiting for the {h.get('what', 'run')} to finish (started {h.get('minutes', 0)} min ago)"

        def work():
            import os as _o
            from .. import run_lock
            try:
                # Waits for a run that is filling forms, so the two don't share the database and Chrome.
                with run_lock.held(ws, "Send all ready", wait_minutes=60, on_wait=waiting):
                    _bulk["waiting"] = None
                    res = auto_submitter.run(ws, settings, approved=True)
                    # LinkedIn Easy Apply jobs held back by review mode: apply to them now that you've said go.
                    with db.session(ws.db_path) as c:
                        held = [r[0] for r in c.execute("SELECT id FROM jobs WHERE status = 'QUALIFIED' "
                                                        "AND status_reason LIKE 'LinkedIn Easy Apply: review mode%'")]
                    if held:
                        from ..automation import form_stager
                        _o.environ["JOBSPRINT_APPROVED"] = "1"
                        try:
                            st = form_stager.run(ws, len(held), only_ids=held)
                        finally:
                            _o.environ.pop("JOBSPRINT_APPROVED", None)
                        res["linkedin_sent"] = st.get("SUBMITTED", 0) + st.get("SENT_UNCONFIRMED", 0)
                        res["sent"] += res["linkedin_sent"]
                    _bulk["result"] = res
            except Exception as exc:
                _bulk["result"] = {"sent": 0, "failed": 0, "waiting_for_you": 0, "why": [f"error: {exc}"]}
            finally:
                _bulk["running"] = False
                _bulk["waiting"] = None
                _submit_lock.release()
        threading.Thread(target=work, daemon=True).start()
        return {"ok": True, "started": True}

    @app.get("/api/submit_all")
    def submit_all_status():
        return _bulk

    def _set(sid: int, form_state: str, job_status: str, reason: str):
        with db.session(ws.db_path) as c:
            r = c.execute("SELECT job_id FROM staged_forms WHERE id = ?", (sid,)).fetchone()
            if not r:
                raise HTTPException(404)
            c.execute("UPDATE staged_forms SET state = ?, submitted_at = CASE WHEN ? = 'SUBMITTED' THEN ? ELSE submitted_at END WHERE id = ?",
                      (form_state, form_state, db.now_iso(), sid))
            db.set_job_status(c, r[0], job_status, reason)
        return {"ok": True}

    @app.post("/api/skip/{sid}")
    def skip(sid: int):
        res = _set(sid, "SKIPPED", "SKIPPED", "skipped on the review page")
        with db.session(ws.db_path) as c:  # the same job found under another link goes too
            for (other,) in c.execute(
                    "SELECT s.id FROM staged_forms s JOIN jobs j ON j.id = s.job_id JOIN staged_forms me ON me.id = ? "
                    "JOIN jobs mj ON mj.id = me.job_id WHERE s.id != me.id AND j.company IS NOT NULL "
                    "AND lower(j.company) = lower(mj.company) AND lower(j.title) = lower(mj.title) "
                    "AND s.state NOT IN ('SUBMITTED','SKIPPED','SENT_UNCONFIRMED')", (sid,)).fetchall():
                c.execute("UPDATE staged_forms SET state = 'SKIPPED' WHERE id = ?", (other,))
                j = c.execute("SELECT job_id FROM staged_forms WHERE id = ?", (other,)).fetchone()[0]
                db.set_job_status(c, j, "SKIPPED", "skipped on the review page (same job)")
        return res

    @app.post("/api/applied_myself/{sid}")
    def applied_myself(sid: int):
        return _set(sid, "SUBMITTED", "SUBMITTED", "you applied yourself")

    @app.get("/api/emails")
    def emails():
        with db.session(ws.db_path) as c:
            rows = [dict(r) for r in c.execute(
                "SELECT id, from_addr, from_name, subject, received_at, body_text, category, draft_reply, state, sent_at "
                "FROM recruiter_emails WHERE state != 'DISMISSED' ORDER BY state = 'SENT', received_at DESC LIMIT 400")]
        from ..email_agent.recruiter_replies import machine_sender
        out, seen = [], set()
        for r in rows:  # newsletters and mailers saved before the filter existed, and repeats of one email
            key = ((r["from_addr"] or "").lower(), (r["subject"] or "").strip().lower())
            if machine_sender(r["from_addr"], r["subject"]) or key in seen:
                continue
            seen.add(key)
            out.append(r)
        return out[:200]

    @app.post("/api/emails/{eid}/send")
    def send_email(eid: int, payload: dict = Body(...)):
        """Sends your reply. Only this button sends email; nothing is sent automatically."""
        from ..email_agent.recruiter_replies import send
        with db.session(ws.db_path) as c:
            return send(c, eid, payload.get("body") or "")

    @app.post("/api/emails/{eid}/dismiss")
    def dismiss_email(eid: int):
        with db.session(ws.db_path) as c:
            c.execute("UPDATE recruiter_emails SET state = 'DISMISSED' WHERE id = ?", (eid,))
        return {"ok": True}

    @app.get("/api/platforms")
    def platforms():
        with db.session(ws.db_path) as c:
            return [dict(r) for r in c.execute("SELECT * FROM platforms ORDER BY status, name")]

    @app.post("/api/platforms/{name}")
    def set_platform(name: str, payload: dict = Body(...)):
        from ..discovery.ai_platforms import mark_platform
        with db.session(ws.db_path) as c:
            mark_platform(c, name, payload.get("status", "APPLIED"))
        return {"ok": True}

    return app


def serve(ws, open_browser: bool = True, port: int = 8000) -> None:
    import webbrowser

    import uvicorn
    url = f"http://127.0.0.1:{port}"
    if open_browser:
        threading.Timer(1.5, lambda: webbrowser.open(url)).start()
    print(f"\nReview page: {url}  (press Ctrl+C here to stop it)\n")
    uvicorn.run(create_app(ws), host="127.0.0.1", port=port, log_level="warning")
