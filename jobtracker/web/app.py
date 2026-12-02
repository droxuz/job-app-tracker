"""Small Flask app to browse and manage applications and discovered jobs."""
from __future__ import annotations

from datetime import datetime, timezone

from flask import Flask, Response, abort, g, jsonify, redirect, render_template, request, url_for

from .. import db, export
from ..config import Config, load


def create_app(cfg: Config | None = None) -> Flask:
    cfg = cfg or load()
    app = Flask(__name__)
    app.config["JT"] = cfg

    def conn():
        if "conn" not in g:
            g.conn = db.connect(cfg.database)
        return g.conn

    @app.teardown_appcontext
    def _close(_exc):
        c = g.pop("conn", None)
        if c is not None:
            c.commit()
            c.close()

    @app.template_filter("ago")
    def ago(iso):
        if not iso:
            return ""
        try:
            d = datetime.fromisoformat(iso.replace("Z", "+00:00"))
        except ValueError:
            return iso
        if d.tzinfo is None:
            d = d.replace(tzinfo=timezone.utc)
        s = (datetime.now(timezone.utc) - d).total_seconds()
        if s < 3600:
            return f"{max(1, int(s // 60))}m ago"
        if s < 86400:
            return f"{int(s // 3600)}h ago"
        if s < 86400 * 60:
            return f"{int(s // 86400)}d ago"
        return d.date().isoformat()

    @app.template_filter("internish")
    def internish(title):
        from ..scrapers.base import is_internship

        return is_internship(title)

    @app.template_filter("day")
    def day(iso):
        return (iso or "")[:10]

    # ---------- applications ----------
    @app.get("/")
    def applications():
        status = request.args.get("status", "")
        q = request.args.get("q", "").strip()
        sql = ("SELECT a.*, j.is_internship, j.employment_type, j.hiring_manager, j.hiring_manager_url "
               "FROM applications a LEFT JOIN jobs j ON j.id=a.job_id WHERE 1=1")
        args: list = []
        if status:
            sql += " AND a.status=?"
            args.append(status)
        if q:
            sql += " AND (a.company LIKE ? OR a.title LIKE ? OR a.location LIKE ? OR a.notes LIKE ?)"
            args += [f"%{q}%"] * 4
        sql += " ORDER BY a.last_update_at DESC"
        rows = conn().execute(sql, args).fetchall()
        counts = {r["status"]: r["n"] for r in conn().execute("SELECT status, COUNT(*) n FROM applications GROUP BY status")}
        total = sum(counts.values())
        applied = sum(n for s, n in counts.items() if db.STATUS_RANK.get(s, 0) >= 1)
        heard = sum(counts.get(s, 0) for s in ("assessment", "interview", "offer", "rejected"))
        last_sync = db.get_state(conn(), "gmail_last_sync")
        return render_template("applications.html", rows=rows, counts=counts, total=total, statuses=db.STATUSES,
                               status=status, q=q, applied=applied, heard=heard, last_sync=last_sync)

    @app.post("/applications")
    def create_application():
        f = request.form
        if not f.get("company", "").strip():
            abort(400, "company is required")
        status = f.get("status") or "applied"
        app_id = db.create_application(conn(), company=f["company"].strip(), title=f.get("title") or None,
                                       location=f.get("location") or None, url=f.get("url") or None,
                                       status="saved", notes=f.get("notes") or None, origin="manual")
        if status != "saved":
            db.record_status(conn(), app_id, status, source="manual",
                             occurred_at=_date_or_now(f.get("applied_at")), force=True)
        return redirect(url_for("application_detail", app_id=app_id))

    @app.get("/applications/<int:app_id>")
    def application_detail(app_id):
        a = conn().execute("SELECT * FROM applications WHERE id=?", (app_id,)).fetchone() or abort(404)
        job = conn().execute("SELECT * FROM jobs WHERE id=?", (a["job_id"],)).fetchone() if a["job_id"] else None
        events = conn().execute("SELECT * FROM status_events WHERE application_id=? ORDER BY occurred_at DESC",
                                (app_id,)).fetchall()
        return render_template("application.html", a=a, job=job, events=events, statuses=db.STATUSES)

    @app.post("/applications/<int:app_id>")
    def update_application(app_id):
        a = conn().execute("SELECT * FROM applications WHERE id=?", (app_id,)).fetchone() or abort(404)
        f = request.form
        conn().execute("UPDATE applications SET company=?, title=?, location=?, url=?, notes=? WHERE id=?",
                       (f.get("company") or a["company"], f.get("title") or None, f.get("location") or None,
                        f.get("url") or None, f.get("notes") or None, app_id))
        new_status = f.get("status")
        if new_status and new_status != a["status"]:
            db.record_status(conn(), app_id, new_status, source="manual", force=True,
                             occurred_at=max(db.utcnow(), a["last_update_at"] or ""))
        return redirect(request.referrer or url_for("application_detail", app_id=app_id))

    @app.post("/applications/<int:app_id>/delete")
    def delete_application(app_id):
        conn().execute("DELETE FROM applications WHERE id=?", (app_id,))
        return redirect(url_for("applications"))

    # ---------- jobs ----------
    @app.get("/jobs")
    def jobs():
        kind = request.args.get("kind", "")
        days = int(request.args.get("days", 7) or 7)
        sql = ("SELECT j.*, a.id AS app_id, a.status AS app_status FROM jobs j "
               "LEFT JOIN applications a ON a.job_id=j.id "
               "WHERE j.discovered_at >= datetime('now', ?)")
        args: list = [f"-{days} days"]
        if kind == "intern":
            sql += " AND j.is_internship=1"
        elif kind == "fulltime":
            sql += " AND j.is_internship=0"
        sql += " ORDER BY j.discovered_at DESC, j.posted_at DESC"
        rows = conn().execute(sql, args).fetchall()
        runs = conn().execute("SELECT * FROM scrape_runs ORDER BY id DESC LIMIT 5").fetchall()
        return render_template("jobs.html", rows=rows, kind=kind, days=days, runs=runs)

    @app.post("/jobs/<int:job_id>/track")
    def track_job(job_id):
        j = conn().execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone() or abort(404)
        existing = conn().execute("SELECT id FROM applications WHERE job_id=?", (job_id,)).fetchone()
        app_id = existing["id"] if existing else db.create_application(
            conn(), company=j["company"], title=j["title"], location=j["location"], url=j["url"],
            job_id=job_id, origin="discovered")
        status = request.form.get("status", "saved")
        if status != "saved":
            db.record_status(conn(), app_id, status, source="manual", force=True)
        return redirect(request.referrer or url_for("jobs"))

    # ---------- export / api ----------
    @app.get("/export.xlsx")
    def export_xlsx():
        data = export.to_xlsx(conn())
        name = f"job-tracker-{datetime.now().date()}.xlsx"
        return Response(data, mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        headers={"Content-Disposition": f"attachment; filename={name}"})

    @app.get("/export/<what>.csv")
    def export_csv(what):
        if what not in ("applications", "jobs", "events"):
            abort(404)
        return Response(export.to_csv(conn(), what), mimetype="text/csv",
                        headers={"Content-Disposition": f"attachment; filename={what}.csv"})

    @app.get("/api/applications")
    def api_applications():
        return jsonify([dict(r) for r in conn().execute("SELECT * FROM applications ORDER BY last_update_at DESC")])

    @app.get("/api/jobs")
    def api_jobs():
        return jsonify([dict(r) for r in conn().execute(
            "SELECT id, source, title, company, location, employment_type, is_internship, hiring_manager, "
            "workplace_type, salary, applicants, apply_type, industries, job_function, insights, company_url, "
            "posted_at, discovered_at, url FROM jobs ORDER BY discovered_at DESC")])

    return app


def _date_or_now(s: str | None) -> str:
    if s:
        try:
            return datetime.fromisoformat(s).replace(tzinfo=timezone.utc).isoformat()
        except ValueError:
            pass
    return db.utcnow()
