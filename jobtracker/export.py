"""Excel / CSV export of applications, jobs and the status history."""
from __future__ import annotations

import csv
import io
from pathlib import Path

APP_SQL = """
SELECT a.id, a.company, a.title, a.location, a.status, a.applied_at, a.last_update_at, a.origin,
       j.employment_type, CASE WHEN j.is_internship THEN 'yes' ELSE '' END AS internship,
       j.hiring_manager, j.posted_at, COALESCE(a.url, j.url) AS url, a.notes
FROM applications a LEFT JOIN jobs j ON j.id = a.job_id
ORDER BY a.last_update_at DESC
"""
JOB_SQL = """
SELECT id, source, title, company, location, employment_type,
       CASE WHEN is_internship THEN 'yes' ELSE '' END AS internship, seniority,
       workplace_type, salary, applicants, apply_type, industries, job_function, insights,
       hiring_manager, hiring_manager_title, hiring_manager_url, posted_at, discovered_at, url, company_url,
       search_keywords
FROM jobs ORDER BY discovered_at DESC
"""
EVENT_SQL = """
SELECT e.id, a.company, a.title, e.status, e.occurred_at, e.source, e.email_subject, e.email_from
FROM status_events e JOIN applications a ON a.id = e.application_id
ORDER BY e.occurred_at DESC
"""


def _rows(conn, sql):
    cur = conn.execute(sql)
    return [d[0] for d in cur.description], [tuple(r) for r in cur.fetchall()]


def to_csv(conn, what: str = "applications") -> str:
    sql = {"applications": APP_SQL, "jobs": JOB_SQL, "events": EVENT_SQL}[what]
    head, rows = _rows(conn, sql)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(head)
    w.writerows(rows)
    return buf.getvalue()


def to_xlsx(conn, path: str | Path | None = None) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter

    wb = Workbook()
    wb.remove(wb.active)
    for name, sql in (("Applications", APP_SQL), ("Jobs", JOB_SQL), ("Status history", EVENT_SQL)):
        ws = wb.create_sheet(name)
        head, rows = _rows(conn, sql)
        ws.append(head)
        for r in rows:
            ws.append(list(r))
        for c in ws[1]:
            c.font = Font(bold=True, color="FFFFFF")
            c.fill = PatternFill("solid", fgColor="334155")
        ws.freeze_panes = "A2"
        ws.auto_filter.ref = ws.dimensions
        for i, h in enumerate(head, 1):
            width = max([len(str(h))] + [len(str(r[i - 1] or "")) for r in rows[:200]])
            ws.column_dimensions[get_column_letter(i)].width = min(max(10, width + 2), 60)
    buf = io.BytesIO()
    wb.save(buf)
    data = buf.getvalue()
    if path:
        Path(path).write_bytes(data)
    return data
