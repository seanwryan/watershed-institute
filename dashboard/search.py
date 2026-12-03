"""
Search everything from one box (⌘K / Ctrl+K, or the search bar at the top of every page).

GET /api/search?q=...  ->  {"query": q, "groups": [{"label": "Sites", "items": [{title, detail, url}]}]}

Finds pages, sites, streams, volunteers, meters, database tables, parameters and visits.
Typing a site and a parameter together ("AC5 nitrate") offers that chart first.
Staff-only things (volunteers, meters, tables, staff pages) are left out in public demo mode.
"""
from __future__ import annotations

import re

from flask import jsonify, request, url_for

from dashboard.public_demo import STAFF_ONLY_ENDPOINTS, is_public_demo_mode

# (title, endpoint, extra words people might type)
PAGES = [
    ("Home", "index", "dashboard start overview"),
    ("Sites", "sites_page", "locations stations list"),
    ("Map", "map_page", "monitoring map locations"),
    ("Charts", "explore_page", "explore trends graph time series plot compare"),
    ("Biology scores", "scores_page", "macro bugs macroinvertebrate hgmi njis cpmi index bat"),
    ("Data quality: results", "qa_review_page", "qa review flags data condition notes check quality"),
    ("Data quality: over a standard", "qa_review_page", "exceedance exceed over standard limit qa"),
    ("Data quality: open notes", "qa_review_page", "review notes questions open qa"),
    ("Data quality: completeness", "report_completeness", "missing gaps coverage completeness"),
    ("Data quality: source audit", "data_audit_page", "audit source files compare reconcile trace"),
    ("Data quality: edit history", "data_table_page", "changes changelog log who changed edits history"),
    ("Browse tables", "data_browser_page", "database tables schema relationships data browser"),
    ("Ask the data", "data_ask_page", "query question filter"),
    ("Downloads", "export_page", "export download csv excel workbook wqx"),
    ("Data Conditions and flags", "methods_page", "definitions data condition flag meaning provisional outlier vocabulary"),
    ("Volunteers", "volunteers_page", "people members contacts"),
    ("Training", "report_training", "training compliance certification"),
    ("Site assignments", "report_assignments", "assignments who samples"),
    ("Equipment", "equipment_page", "meters cat meter calibration"),
    ("Import data", "imports_hub", "season files upload import workbook bact bat habitat"),
    ("Methods", "methods_page", "methods protocols references"),
    ("How data is processed", "data_pipeline_page", "pipeline etl processing"),
    ("About & data use", "about_page", "about terms data use license"),
]
PAGE_ARGS = {
    "Data quality: edit history": {"table": "data_change"},
    "Data quality: over a standard": {"show": "over_standard"},
    "Data quality: open notes": {"show": "open_notes"},
}
PAGE_ANCHORS = {"Data Conditions and flags": "#data-conditions"}

PARAMETERS = [
    ("water_temp_c", "Water temperature", "temp temperature water"),
    ("nitrate_ug_l", "Nitrate", "nitrate no3 nitrogen"),
    ("phosphate_mg_l", "Phosphate", "phosphate phosphorus po4"),
    ("ph", "pH", "ph acidity"),
    ("turbidity_ntu", "Turbidity", "turbidity ntu clarity"),
    ("dissolved_oxygen_ppm", "Dissolved oxygen", "do oxygen dissolved"),
    ("chloride_mg_l", "Chloride", "chloride salt"),
    ("e_coli_mpn_100ml", "E. coli", "ecoli e.coli e coli bacteria bact"),
]

LIMIT = 6


def _like(text):
    return "%" + re.sub(r"([%_\\])", r"\\\1", text) + "%"


def _words(q):
    return [w for w in re.split(r"\s+", q.lower()) if w]


def match_pages(q, public):
    words = _words(q)
    hits = []
    for title, endpoint, extra in PAGES:
        if public and (endpoint in STAFF_ONLY_ENDPOINTS or endpoint == "data_table_page"):
            continue
        hay = f"{title} {extra}".lower()
        if all(w in hay for w in words):
            score = 0 if title.lower().startswith(q.lower()) else 1
            hits.append((score, title, endpoint))
    hits.sort()
    return [dict(title=t, detail="Page", url=url_for(e, **PAGE_ARGS.get(t, {})) + PAGE_ANCHORS.get(t, ""))
            for _, t, e in hits[:LIMIT]]


def match_parameters(q):
    words = _words(q)
    out = []
    for pid, label, extra in PARAMETERS:
        hay = f"{label} {extra}".lower()
        if any(w in hay.split() or (len(w) >= 3 and w in hay) for w in words):
            out.append((pid, label))
    return out


def search(cur, q, public=False):
    q = q.strip()[:80]
    groups = []
    if not q:
        return groups

    def add(label, items):
        if items:
            groups.append(dict(label=label, items=items))

    words = _words(q)
    params = match_parameters(q)

    # Sites: exact code first, then codes that start with it, then stream / description matches.
    cur.execute(
        """SELECT s.site_code, w.name, s.is_active,
                  CASE WHEN lower(s.site_code) = lower(%s) THEN 0
                       WHEN s.site_code ILIKE %s THEN 1 ELSE 2 END AS rank
           FROM site s LEFT JOIN waterbody w ON w.waterbody_id = s.waterbody_id
           WHERE s.site_code ILIKE %s OR w.name ILIKE %s OR s.description ILIKE %s
              OR s.site_code = ANY(%s)
           ORDER BY rank, s.is_active DESC, s.site_code LIMIT %s""",
        (q, q.replace("%", "") + "%", _like(q), _like(q), _like(q), [w.upper() for w in words] + words, LIMIT),
    )
    sites = cur.fetchall()

    # "AC5 nitrate" -> the chart for that site and parameter.
    if params:
        cur.execute("SELECT site_code FROM site WHERE lower(site_code) = ANY(%s) LIMIT 1", (words,))
        hit = cur.fetchone()
        if hit:
            pid, label = params[0]
            add("Chart", [dict(title=f"{label} at {hit[0]}", detail="Open the chart",
                               url=url_for("explore_page", site_code=hit[0], parameter=pid))])

    add("Sites", [dict(title=code, detail=(name or "No stream on file") + ("" if active else " · inactive"),
                       url=url_for("site_detail_page", site_code=code)) for code, name, active, _ in sites])

    cur.execute(
        """SELECT w.name, count(s.site_id) FROM waterbody w LEFT JOIN site s ON s.waterbody_id = w.waterbody_id
           WHERE w.name ILIKE %s GROUP BY w.name ORDER BY count(s.site_id) DESC, w.name LIMIT %s""",
        (_like(q), 4),
    )
    add("Streams and lakes", [dict(title=name, detail=f"{n} site{'s' if n != 1 else ''}",
                                   url=url_for("sites_page", q=name)) for name, n in cur.fetchall()])

    add("Parameters", [dict(title=label, detail="Chart over time", url=url_for("explore_page", parameter=pid))
                       for pid, label in params[:3]])

    m = re.fullmatch(r"(?:visit\s*#?|#)\s*(\d{1,9})", q, re.I)
    if m:
        cur.execute("""SELECT v.visit_id, s.site_code, v.sample_date FROM visit v JOIN site s ON s.site_id = v.site_id
                       WHERE v.visit_id = %s""", (int(m.group(1)),))
        row = cur.fetchone()
        if row:
            add("Visits", [dict(title=f"Visit {row[0]}", detail=f"{row[1]} · {row[2]:%b %-d, %Y}",
                                url=url_for("visit_detail_page", visit_id=row[0]))])

    if not public:
        cur.execute(
            """SELECT volunteer_id, first_name, last_name, status::text FROM volunteer
               WHERE (first_name || ' ' || coalesce(last_name, '')) ILIKE %s OR last_name ILIKE %s
               ORDER BY (status::text = 'Active') DESC, last_name, first_name LIMIT %s""",
            (_like(q), _like(q), LIMIT),
        )
        add("Volunteers", [dict(title=f"{f} {l or ''}".strip(), detail=f"Volunteer · {(s or 'status unknown').lower()}",
                                url=url_for("volunteer_detail_page", volunteer_id=i)) for i, f, l, s in cur.fetchall()])

        cur.execute(
            """SELECT equipment_code, equipment_type::text, concat_ws(' ', manufacturer, model) FROM equipment
               WHERE equipment_code ILIKE %s OR serial_number ILIKE %s OR model ILIKE %s OR manufacturer ILIKE %s
               ORDER BY equipment_code LIMIT %s""",
            (_like(q), _like(q), _like(q), _like(q), 4),
        )
        add("Equipment", [dict(title=code, detail=" · ".join(x for x in (kind, model) if x) or "Meter",
                               url=url_for("equipment_detail_page", equipment_code=code)) for code, kind, model in cur.fetchall()])

        from dashboard.data_browser import CATALOG

        tables = [(t, info["label"]) for t, info in CATALOG.items()
                  if all(w in f"{info['label']} {t.replace('_', ' ')}".lower() for w in words)]
        add("Tables", [dict(title=label, detail="Database table", url=url_for("data_table_page", table=t))
                       for t, label in tables[:4]])

    add("Pages", match_pages(q, public))
    return groups


def register(app, get_db):
    @app.route("/api/search")
    def api_search():
        q = (request.args.get("q") or "").strip()
        if not q:
            return jsonify(query="", groups=[])
        conn = get_db()
        try:
            return jsonify(query=q, groups=search(conn.cursor(), q, public=is_public_demo_mode()))
        finally:
            conn.close()
