"""Generates grafana/dashboards/job-tracker.json. Edit here, then re-run."""
import json
from pathlib import Path

DS = {"type": "frser-sqlite-datasource", "uid": "jobtracker"}
STATUS_COLORS = {"saved": "#8a8f98", "applied": "#3274d9", "assessment": "#8f3bb8", "interview": "#e0a400",
                 "offer": "#37872d", "rejected": "#c4162a", "withdrawn": "#6b6f76", "ghosted": "#a3a3a3"}
panels, pid = [], 0


def target(sql, fmt="table", time_cols=None):
    return {"datasource": DS, "refId": "A", "queryType": fmt, "rawQueryText": sql, "queryText": sql,
            "timeColumns": time_cols or ["time"]}


def add(kind, title, sql, x, y, w, h, fmt="table", **extra):
    global pid
    pid += 1
    p = {"id": pid, "type": kind, "title": title, "datasource": DS, "gridPos": {"x": x, "y": y, "w": w, "h": h},
         "targets": [target(sql, fmt)], "options": {}, "fieldConfig": {"defaults": {}, "overrides": []}}
    for k, v in extra.items():
        if isinstance(v, dict) and isinstance(p.get(k), dict):
            p[k].update(v)
        else:
            p[k] = v
    panels.append(p)
    return p


def stat(title, sql, x, color="blue", unit=None):
    d = {"color": {"mode": "fixed", "fixedColor": color}}
    if unit:
        d["unit"] = unit
    add("stat", title, sql, x, 0, 4, 4,
        options={"reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False},
                 "colorMode": "background", "graphMode": "none", "textMode": "value", "justifyMode": "center"},
        fieldConfig={"defaults": d, "overrides": []})


stat("Tracked", "SELECT COUNT(*) AS value FROM applications", 0, "#6b6f76")
stat("Applied", "SELECT COUNT(*) AS value FROM applications WHERE status NOT IN ('saved')", 4, "#3274d9")
stat("Response rate",
     "SELECT ROUND(100.0 * SUM(status IN ('assessment','interview','offer','rejected')) / MAX(1, SUM(status <> 'saved')), 1) AS value FROM applications",
     8, "#8f3bb8", "percent")
stat("Interviews", "SELECT COUNT(*) AS value FROM applications WHERE status = 'interview' OR id IN (SELECT application_id FROM status_events WHERE status='interview')", 12, "#e0a400")
stat("Offers", "SELECT COUNT(*) AS value FROM applications WHERE status = 'offer'", 16, "#37872d")
stat("Jobs found (7d)", "SELECT COUNT(*) AS value FROM jobs WHERE discovered_at >= datetime('now','-7 days')", 20, "#1f9eaa")

add("timeseries", "Applications per week",
    "SELECT CAST(strftime('%s', date(applied_at, 'weekday 0', '-6 days')) AS INTEGER) AS time, COUNT(*) AS applications\n"
    "FROM applications WHERE applied_at IS NOT NULL\n"
    "  AND applied_at >= datetime($__from / 1000, 'unixepoch') AND applied_at <= datetime($__to / 1000, 'unixepoch')\n"
    "GROUP BY 1 ORDER BY 1",
    0, 4, 12, 8, fmt="time series",
    fieldConfig={"defaults": {"custom": {"drawStyle": "bars", "fillOpacity": 80, "barAlignment": 0, "lineWidth": 1},
                              "color": {"mode": "fixed", "fixedColor": "#3274d9"}}, "overrides": []},
    options={"legend": {"showLegend": False}, "tooltip": {"mode": "single"}})

add("barchart", "Current status",
    "SELECT status, COUNT(*) AS applications FROM applications GROUP BY status\n"
    "ORDER BY CASE status WHEN 'saved' THEN 0 WHEN 'applied' THEN 1 WHEN 'assessment' THEN 2 WHEN 'interview' THEN 3 "
    "WHEN 'offer' THEN 4 WHEN 'rejected' THEN 5 WHEN 'withdrawn' THEN 6 ELSE 7 END",
    12, 4, 6, 8,
    options={"orientation": "horizontal", "xField": "status", "showValue": "auto", "legend": {"showLegend": False},
             "colorByField": "status"},
    fieldConfig={"defaults": {"color": {"mode": "fixed", "fixedColor": "#3274d9"}},
                 "overrides": []})

add("bargauge", "Funnel",
    "SELECT\n  SUM(status <> 'saved') AS \"Applied\",\n"
    "  SUM(status IN ('assessment','interview','offer','rejected')) AS \"Heard back\",\n"
    "  (SELECT COUNT(DISTINCT application_id) FROM status_events WHERE status IN ('assessment','interview','offer')) AS \"Assessment / interview\",\n"
    "  SUM(status = 'offer') AS \"Offer\"\nFROM applications",
    18, 4, 6, 8,
    options={"orientation": "horizontal", "displayMode": "basic", "showUnfilled": True,
             "reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False}},
    fieldConfig={"defaults": {"color": {"mode": "continuous-BlPu"}, "min": 0}, "overrides": []})

add("timeseries", "Jobs discovered per day",
    "SELECT CAST(strftime('%s', date(discovered_at)) AS INTEGER) AS time,\n"
    "  SUM(is_internship) AS internship, SUM(1 - is_internship) AS \"full-time / other\"\n"
    "FROM jobs WHERE discovered_at >= datetime($__from / 1000, 'unixepoch')\nGROUP BY 1 ORDER BY 1",
    0, 12, 12, 8, fmt="time series",
    fieldConfig={"defaults": {"custom": {"drawStyle": "bars", "fillOpacity": 80, "stacking": {"mode": "normal"}}}, "overrides": []},
    options={"legend": {"showLegend": True, "displayMode": "list", "placement": "bottom"}})

add("piechart", "Internship / co-op vs full-time (applications)",
    "SELECT CASE WHEN j.is_internship = 1 OR lower(a.title) LIKE '%intern%' OR lower(a.title) LIKE '%co-op%'\n"
    "  OR lower(a.title) LIKE '%coop%' OR lower(a.title) LIKE '%student%' THEN 'Internship / co-op'\n"
    "  WHEN a.title IS NULL AND j.id IS NULL THEN 'Unknown' ELSE 'Full-time / other' END AS kind,\n"
    "  COUNT(*) AS n FROM applications a LEFT JOIN jobs j ON j.id = a.job_id GROUP BY 1",
    12, 12, 6, 8,
    options={"reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": True}, "pieType": "donut",
             "legend": {"showLegend": True, "placement": "bottom", "displayMode": "list"}})

add("piechart", "Where jobs are",
    "SELECT COALESCE(NULLIF(TRIM(SUBSTR(location, 1, INSTR(location || ',', ',') - 1)), ''), 'Unknown') AS city, COUNT(*) AS n\n"
    "FROM jobs GROUP BY 1 ORDER BY n DESC LIMIT 8",
    18, 12, 6, 8,
    options={"reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": True}, "pieType": "pie",
             "legend": {"showLegend": True, "placement": "right", "displayMode": "list"}})

add("table", "All applications",
    "SELECT a.company AS Company, a.title AS Role, a.status AS Status, date(a.applied_at) AS Applied,\n"
    "  date(a.last_update_at) AS \"Last update\", CAST(julianday('now') - julianday(COALESCE(a.applied_at, a.created_at)) AS INTEGER) AS \"Days open\",\n"
    "  CASE WHEN j.is_internship = 1 THEN 'Intern' ELSE COALESCE(j.employment_type, '') END AS Type, COALESCE(a.location, j.location, '') AS Location,\n"
    "  COALESCE(j.hiring_manager, '') AS \"Hiring manager\"\n"
    "FROM applications a LEFT JOIN jobs j ON j.id = a.job_id ORDER BY a.last_update_at DESC",
    0, 20, 24, 10,
    options={"showHeader": True, "cellHeight": "sm", "footer": {"show": False}},
    fieldConfig={"defaults": {"custom": {"filterable": True}}, "overrides": [
        {"matcher": {"id": "byName", "options": "Status"},
         "properties": [{"id": "custom.cellOptions", "value": {"type": "color-text"}},
                        {"id": "mappings", "value": [{"type": "value", "options": {
                            s: {"color": c, "index": i, "text": s.capitalize()} for i, (s, c) in enumerate(STATUS_COLORS.items())}}]}]}]})

add("table", "Recent status changes",
    "SELECT datetime(e.occurred_at) AS \"When (UTC)\", a.company AS Company, a.title AS Role, e.status AS Status, e.source AS Source,\n"
    "  COALESCE(e.email_subject, '') AS Email\nFROM status_events e JOIN applications a ON a.id = e.application_id\n"
    "ORDER BY e.occurred_at DESC LIMIT 50",
    0, 30, 14, 9, options={"showHeader": True, "cellHeight": "sm"})

add("table", "Newest discovered jobs",
    "SELECT date(posted_at) AS Posted, title AS Role, company AS Company, CASE WHEN is_internship THEN 'Intern' ELSE COALESCE(employment_type,'') END AS Type,\n"
    "  location AS Location, COALESCE(hiring_manager, '') AS \"Hiring manager\", url AS Link\nFROM jobs ORDER BY discovered_at DESC LIMIT 50",
    14, 30, 10, 9, options={"showHeader": True, "cellHeight": "sm"},
    fieldConfig={"defaults": {}, "overrides": [{"matcher": {"id": "byName", "options": "Link"},
        "properties": [{"id": "links", "value": [{"title": "Open", "url": "${__value.raw}", "targetBlank": True}]}]}]})

add("table", "Scraper runs",
    "SELECT datetime(started_at) AS \"Started (UTC)\", source AS Source, seen AS Seen, inserted AS \"New\", COALESCE(error, '') AS Error\n"
    "FROM scrape_runs ORDER BY id DESC LIMIT 20",
    0, 39, 24, 6, options={"showHeader": True, "cellHeight": "sm"})

dash = {
    "uid": "job-tracker", "title": "Job Tracker", "tags": ["jobs"], "timezone": "browser", "schemaVersion": 39,
    "editable": True, "graphTooltip": 1, "refresh": "5m", "time": {"from": "now-6M", "to": "now"},
    "panels": panels, "templating": {"list": []}, "annotations": {"list": []},
}
out = Path(__file__).parent / "dashboards" / "job-tracker.json"
out.write_text(json.dumps(dash, indent=2))
print(f"wrote {out} ({len(panels)} panels)")
