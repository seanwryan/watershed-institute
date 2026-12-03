"""
StreamWatch dashboard API and multi-page web app.
JSON endpoints for sites, time series, QA; HTML routes for Map, Sites, Site detail, Explore, QA, Export.
"""
import os
import sys
import math
import re
import json
import tempfile
import time
import uuid
import secrets
from itsdangerous import URLSafeTimedSerializer, BadSignature
from pathlib import Path
from datetime import date, datetime

import psycopg2
from flask import Flask, jsonify, request, send_from_directory, render_template, Response, redirect, url_for, abort
from werkzeug.utils import secure_filename

# Allow importing etl when running from dashboard/
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
# Allow importing sibling helpers (report_queries) when running as python dashboard/app.py
sys.path.insert(0, str(Path(__file__).resolve().parent))

from etl.chem_recon import CHEM_VALUE_FIELDS, round_chem
from etl.biological_indices import calculate_visit_indices
from dashboard.explore_helpers import fetch_time_series_date_bounds, normalize_explore_parameter
from dashboard.methods_reference import (
    ANALYSIS_EXCLUSION_BULLETS,
    ANALYSIS_EXCLUSION_NOTE,
    CHLORIDE_BULLETS,
    CHLORIDE_NOTE,
    METHOD_GROUPS,
    METHOD_ROWS,
    METHODS_SUBTITLE,
    PROGRAM_SUMMARIES,
    SOURCE_LINE,
    SOURCE_NOTES,
    TIMELINE_EVENTS,
)
from dashboard.methods_store import (
    FIELDS as METHOD_FIELDS,
    baseline_rows,
    read_rows as read_method_rows,
    save_revision,
    validate_form as validate_method_form,
)
from dashboard import qa_review as qr
from dashboard.data_pipeline_reference import (
    ETL_DEFINITION,
    FLOW_STEPS,
    INTERPRETATION_NOTES,
    LINEAGE_ROWS,
    PIPELINE_OVERVIEW,
    PIPELINE_RAW_DATA_NOTE,
    PIPELINE_SECTIONS,
    PIPELINE_SOURCE_CAVEAT,
    PIPELINE_SUBTITLE,
)
from etl.bact_reconcile import preview_bact_workbook, validate_bact_workbook
from etl.bat_reconcile import preview_bat_files
from etl.bact_scoring import (
    SOURCE_NOTE as BACT_SCORE_SOURCE_NOTE,
    dashboard_values_row,
    score_bact_analysis_workbook,
)
from etl.hab_status import preview_hab_workbook
import report_queries as rq
from read_only import register_read_only
from public_demo import register_public_demo, is_public_demo_mode
from staff_auth import register_staff_auth

# Strip quotes so pasting 'postgresql://...' in Render Environment still works
_raw = os.getenv("DATABASE_URL", "postgresql://localhost/streamwatch") or ""
DATABASE_URL = _raw.strip().strip("'\"").strip()

app = Flask(__name__, static_folder="static", template_folder="templates")


def _as_date(value):
    """date, datetime or an ISO string ("2025-11-16", "2025-11-16T…") -> (date, datetime|None)."""
    from datetime import date as _date, datetime as _datetime
    if isinstance(value, _datetime):
        return value.date(), value
    if isinstance(value, _date):
        return value, None
    if isinstance(value, str):
        try:
            return _datetime.strptime(value[:10], "%Y-%m-%d").date(), None
        except ValueError:
            return None, None
    return None, None


@app.template_filter("fdate")
def fdate(value, empty="—"):
    """One date style everywhere: "Nov 16, 2025". Unreadable values are shown as they are."""
    if value in (None, ""):
        return empty
    d, _ = _as_date(value)
    return f"{d:%b} {d.day}, {d.year}" if d else str(value)


from zoneinfo import ZoneInfo
_LOCAL_TZ = ZoneInfo("America/New_York")


@app.template_filter("fdatetime")
def fdatetime(value, empty="—"):
    """"Nov 16, 2025, 3:04 PM" for timestamps; plain dates fall back to fdate."""
    if value in (None, ""):
        return empty
    if isinstance(value, datetime) and value.tzinfo is not None:
        value = value.astimezone(_LOCAL_TZ)  # database times are UTC; show Eastern
    d, dt = _as_date(value)
    if dt is None:
        return fdate(value, empty)
    return f"{fdate(d)}, {dt:%I:%M %p}".replace(", 0", ", ")
register_staff_auth(app)  # first, so sign-in is checked before anything else
register_read_only(app)
register_public_demo(app)
from dashboard.bact_workspace import register as register_bact_workspace
register_bact_workspace(app, lambda: get_db())
from dashboard.data_browser import register as register_data_browser, format_value as _format_value
register_data_browser(app, lambda: get_db())
from dashboard.data_audit import register as register_data_audit
register_data_audit(app, lambda: get_db())
from dashboard.ask_data import register as register_ask_data
register_ask_data(app, lambda: get_db(), _format_value)
from dashboard import data_tools
data_tools.register(app, lambda: get_db())
from dashboard.record_editor import register as register_record_editor
register_record_editor(app, lambda: get_db())
from dashboard import edit_flow
edit_flow.register(app, lambda: get_db())
from dashboard.search import register as register_search
register_search(app, lambda: get_db())


@app.errorhandler(404)
def _not_found(e):
    if request.path.startswith("/api/") or "application/json" in (request.headers.get("Accept") or ""):
        return jsonify({"error": "Not found"}), 404
    return render_template("error.html", code="Page not found", title="We couldn't find that page",
                           message="The link may be out of date or mistyped. Search for what you need, or start from Home."), 404


@app.errorhandler(500)
def _server_error(e):
    if request.path.startswith("/api/"):
        return jsonify({"error": "Something went wrong"}), 500
    return render_template("error.html", code="Something went wrong", title="This page hit a problem",
                           message="It's been logged. Try again in a moment; if it keeps happening, tell whoever maintains StreamWatch which page it was."), 500
# Restarting without a configured SECRET_KEY invalidates open editing forms safely.
_method_signer = URLSafeTimedSerializer(os.getenv("SECRET_KEY") or secrets.token_hex(32), salt="method-reference-edit")


def get_db():
    # Short timeout so an unreachable DB cannot wedge the single Gunicorn worker.
    return psycopg2.connect(DATABASE_URL, connect_timeout=5)


def get_db_or_503():
    """Return (conn, None) or (None, response_tuple) so API routes can return JSON 503 on DB failure."""
    try:
        return get_db(), None
    except psycopg2.Error:
        return None, (jsonify({"error": "Service temporarily unavailable. Please try again in a moment."}), 503)


@app.route("/health")
def health():
    """Check app and database connectivity. Returns 200 if DB is reachable, 503 otherwise."""
    try:
        conn = get_db()
        conn.close()
        return jsonify({"status": "ok", "database": "connected"})
    except psycopg2.Error:
        return jsonify({"status": "degraded", "database": "disconnected"}), 503


SITE_STATUSES = {
    "active": "WHERE s.is_active = true",
    "inactive": "WHERE s.is_active = false",
    "all": "",
    # Active sites with no visit in the newest season on record (the Home "not sampled" card).
    "due": """WHERE s.is_active = true AND NOT EXISTS (
                SELECT 1 FROM visit v2 WHERE v2.site_id = s.site_id
                AND v2.sample_date >= make_date((SELECT extract(year FROM max(sample_date))::int FROM visit), 1, 1))""",
}


def _safe_coord(val):
    if val is None:
        return None
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def list_sites(cur, status="active"):
    """Sites with their latest sample date and visit count. status: active, inactive, all or due."""
    where = SITE_STATUSES.get(status, SITE_STATUSES["active"])
    cur.execute(f"""
        SELECT s.site_id, s.site_code, w.name AS waterbody_name, s.latitude, s.longitude, s.description,
               (SELECT MAX(v.sample_date)::text FROM visit v WHERE v.site_id = s.site_id),
               (SELECT COUNT(*) FROM visit v WHERE v.site_id = s.site_id),
               s.is_active, s.habitat_type::text
        FROM site s
        LEFT JOIN waterbody w ON w.waterbody_id = s.waterbody_id
        {where}
        ORDER BY s.site_code
        """)
    return [
        {
            "site_id": r[0],
            "site_code": r[1],
            "waterbody_name": r[2],
            "latitude": _safe_coord(r[3]),
            "longitude": _safe_coord(r[4]),
            "description": r[5],
            "last_sample_date": r[6],
            "visit_count": r[7],
            "is_active": r[8],
            "habitat_type": r[9],
        }
        for r in cur.fetchall()
    ]


@app.route("/api/sites")
def api_sites():
    """List sites with last sample date and visit count (for maps and site pages).

    ?status=active (default, used by the maps), inactive, all, or due.
    """
    status = (request.args.get("status") or "active").strip().lower()
    conn, err = get_db_or_503()
    if err:
        return err
    try:
        return jsonify(list_sites(conn.cursor(), status))
    finally:
        conn.close()


@app.route("/api/time_series")
def api_time_series():
    """Time series: parameter values by site and date range. Query params: site_code, parameter, date_start, date_end."""
    site_code = request.args.get("site_code")
    parameter = request.args.get("parameter", "water_temp_c")
    date_start = request.args.get("date_start")
    date_end = request.args.get("date_end")
    conn, err = get_db_or_503()
    if err:
        return err
    try:
        cur = conn.cursor()
        allowed = {"water_temp_c", "nitrate_ug_l", "phosphate_mg_l", "ph", "turbidity_ntu", "dissolved_oxygen_ppm", "chloride_mg_l", "e_coli_mpn_100ml"}
        if parameter not in allowed:
            parameter = "water_temp_c"
        if "e_coli" in parameter:
            cur.execute("""
                SELECT v.sample_date::text, b.e_coli_mpn_100ml
                FROM visit v
                JOIN site s ON s.site_id = v.site_id
                JOIN bacteria b ON b.visit_id = v.visit_id
                WHERE (%s IS NULL OR s.site_code = %s) AND (%s::date IS NULL OR v.sample_date >= %s) AND (%s::date IS NULL OR v.sample_date <= %s)
                ORDER BY v.sample_date
                """, (site_code, site_code, date_start, date_start, date_end, date_end))
        else:
            cur.execute(f"""
                SELECT v.sample_date::text, c.{parameter}
                FROM chemical c
                JOIN visit v ON v.visit_id = c.visit_id
                JOIN site s ON s.site_id = v.site_id
                WHERE (%s IS NULL OR s.site_code = %s) AND (%s::date IS NULL OR v.sample_date >= %s) AND (%s::date IS NULL OR v.sample_date <= %s)
                ORDER BY v.sample_date
                """, (site_code, site_code, date_start, date_start, date_end, date_end))
        rows = cur.fetchall()
        return jsonify([{"date": r[0], "value": float(r[1]) if r[1] is not None else None} for r in rows])
    finally:
        conn.close()


@app.route("/api/time_series_bounds")
def api_time_series_bounds():
    """Available sample_date range for a site (or sites) and parameter where values are non-null."""
    site_code = request.args.get("site_code")
    site_codes_raw = request.args.get("site_codes")
    parameter = request.args.get("parameter", "water_temp_c")
    if site_codes_raw:
        site_codes = [s.strip() for s in site_codes_raw.split(",") if s.strip()]
    elif site_code:
        site_codes = [site_code.strip()]
    else:
        return jsonify({"error": "Provide site_code or site_codes"}), 400
    if not site_codes or len(site_codes) > 5:
        return jsonify({"error": "Provide 1–5 site codes"}), 400
    parameter = normalize_explore_parameter(parameter)
    conn, err = get_db_or_503()
    if err:
        return err
    try:
        cur = conn.cursor()
        bounds = fetch_time_series_date_bounds(cur, site_codes, parameter)
        return jsonify(bounds)
    finally:
        conn.close()


@app.route("/api/qa_summary")
def api_qa_summary():
    """QA summary: flagged chemical count, exceedance count, meter-fail count (for internal QA dashboard)."""
    conn, err = get_db_or_503()
    if err:
        return err
    try:
        cur = conn.cursor()
        cur.execute(FLAGGED_CHEMISTRY_SQL)
        flagged = cur.fetchone()[0]
        cur.execute("SELECT COUNT(*) FROM result_flag WHERE flag_type_id IN (SELECT flag_type_id FROM flag_type WHERE code = 'Exceedance')")
        exceedance = cur.fetchone()[0]
        cur.execute("SELECT COUNT(*) FROM result_flag WHERE flag_type_id IN (SELECT flag_type_id FROM flag_type WHERE code = 'Meter_Failed_Test')")
        meter_fail = cur.fetchone()[0]
        return jsonify({"flagged_chemical_count": flagged, "exceedance_flag_count": exceedance, "meter_failed_flag_count": meter_fail})
    finally:
        conn.close()


def home_summary(cur):
    """Counts and recent sampling activity for the Home page (also served at /api/home_summary)."""
    cur.execute("SELECT COUNT(*) FROM site")
    sites_total = cur.fetchone()[0]
    cur.execute("SELECT COUNT(*) FROM site WHERE is_active = true")
    sites_active = cur.fetchone()[0]
    cur.execute("SELECT COUNT(*) FROM visit")
    visits = cur.fetchone()[0]
    cur.execute("SELECT COUNT(*) FROM chemical")
    chemistry = cur.fetchone()[0]
    cur.execute("SELECT COUNT(*) FROM result_flag")
    qa_flags = cur.fetchone()[0]
    cur.execute(FLAGGED_CHEMISTRY_SQL)
    flagged_chemistry = cur.fetchone()[0]
    cur.execute(
        "SELECT COUNT(*) FROM result_flag WHERE flag_type_id IN "
        "(SELECT flag_type_id FROM flag_type WHERE code = 'Exceedance')"
    )
    exceedance_flags = cur.fetchone()[0]
    cur.execute(
        "SELECT COUNT(*) FROM result_flag WHERE flag_type_id IN "
        "(SELECT flag_type_id FROM flag_type WHERE code = 'Meter_Failed_Test')"
    )
    meter_fail_flags = cur.fetchone()[0]
    cur.execute("SELECT COUNT(*) FROM volunteer")
    volunteers = cur.fetchone()[0]
    cur.execute("SELECT COUNT(*) FROM equipment WHERE equipment_code ~* '^TWI[0-9]{3}$'")
    equipment = cur.fetchone()[0]
    cur.execute(
        """
        SELECT s.site_code,
               w.name AS waterbody_name,
               MAX(v.sample_date)::text AS last_sample_date,
               COUNT(v.visit_id) AS visit_count
        FROM site s
        JOIN visit v ON v.site_id = s.site_id
        LEFT JOIN waterbody w ON w.waterbody_id = s.waterbody_id
        GROUP BY s.site_id, s.site_code, w.name
        HAVING MAX(v.sample_date) IS NOT NULL
        ORDER BY MAX(v.sample_date) DESC, s.site_code
        LIMIT 8
        """
    )
    recent = [
        {
            "site_code": r[0],
            "waterbody_name": r[1],
            "last_sample_date": r[2],
            "visit_count": r[3],
        }
        for r in cur.fetchall()
    ]
    payload = {
            "sites_total": sites_total,
            "sites_active": sites_active,
            "sampling_visits": visits,
            "chemistry_results": chemistry,
            "qa_flags": qa_flags,
            "flagged_chemistry_results": flagged_chemistry,
            "exceedance_flags": exceedance_flags,
            "meter_related_flags": meter_fail_flags,
            "recent_sites": recent,
        }
    if not is_public_demo_mode():
        payload["volunteers"] = volunteers
        payload["equipment"] = equipment
    return payload


@app.route("/api/home_summary")
def api_home_summary():
    """
    Read-only aggregate counts and recent sampling activity for the Home dashboard.
    No business rules beyond simple COUNT / ORDER BY last sample date.
    """
    conn, err = get_db_or_503()
    if err:
        return err
    try:
        return jsonify(home_summary(conn.cursor()))
    finally:
        conn.close()


@app.route("/api/data_conditions")
def api_data_conditions():
    """List data_condition codes and descriptions for QA legend."""
    conn, err = get_db_or_503()
    if err:
        return err
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT code, description, domain FROM data_condition "
            "ORDER BY CASE domain "
            "WHEN 'quality_status' THEN 1 "
            "WHEN 'issues_anomalies' THEN 2 "
            "WHEN 'processing_modifiers' THEN 3 "
            "ELSE 4 END, code"
        )
        rows = cur.fetchall()
        return jsonify([{"code": r[0], "description": r[1] or "", "domain": r[2] or ""} for r in rows])
    finally:
        conn.close()


@app.route("/api/qa_flags")
def api_qa_flags():
    """List recent flagged records. Params: site_code, flag_type (code), date_start, date_end, limit (default 200)."""
    site_code = request.args.get("site_code")
    flag_type_code = request.args.get("flag_type")
    date_start = request.args.get("date_start")
    date_end = request.args.get("date_end")
    limit = min(int(request.args.get("limit", 200)), 500)
    conn, err = get_db_or_503()
    if err:
        return err
    try:
        cur = conn.cursor()
        # Chemical flags: rf -> chemical -> visit -> site
        cur.execute("""
            SELECT s.site_code, v.sample_date::text, ft.code AS flag_type_code, ft.description AS flag_type_desc, 'chemical' AS result_table, c.chemical_id AS result_pk
            FROM result_flag rf
            JOIN flag_type ft ON ft.flag_type_id = rf.flag_type_id
            JOIN chemical c ON rf.result_table = 'chemical' AND rf.result_pk = c.chemical_id
            JOIN visit v ON v.visit_id = c.visit_id
            JOIN site s ON s.site_id = v.site_id
            WHERE (%s IS NULL OR s.site_code = %s) AND (%s IS NULL OR ft.code = %s)
            AND (%s::date IS NULL OR v.sample_date >= %s) AND (%s::date IS NULL OR v.sample_date <= %s)
            ORDER BY v.sample_date DESC, s.site_code
            LIMIT %s
        """, (site_code, site_code, flag_type_code, flag_type_code, date_start, date_start, date_end, date_end, limit))
        rows = cur.fetchall()
        # Bacteria flags: rf -> bacteria -> visit -> site
        cur.execute("""
            SELECT s.site_code, v.sample_date::text, ft.code AS flag_type_code, ft.description AS flag_type_desc, 'bacteria' AS result_table, b.bacteria_id AS result_pk
            FROM result_flag rf
            JOIN flag_type ft ON ft.flag_type_id = rf.flag_type_id
            JOIN bacteria b ON rf.result_table = 'bacteria' AND rf.result_pk = b.bacteria_id
            JOIN visit v ON v.visit_id = b.visit_id
            JOIN site s ON s.site_id = v.site_id
            WHERE (%s IS NULL OR s.site_code = %s) AND (%s IS NULL OR ft.code = %s)
            AND (%s::date IS NULL OR v.sample_date >= %s) AND (%s::date IS NULL OR v.sample_date <= %s)
            ORDER BY v.sample_date DESC, s.site_code
            LIMIT %s
        """, (site_code, site_code, flag_type_code, flag_type_code, date_start, date_start, date_end, date_end, limit))
        rows = list(rows) + list(cur.fetchall())
        rows.sort(key=lambda r: (r[1] or "", r[0] or ""), reverse=True)
        flags = [{"site_code": r[0], "sample_date": r[1], "flag_type_code": r[2], "flag_type_description": r[3], "result_table": r[4]} for r in rows[:limit]]
        return jsonify({"flags": flags})
    finally:
        conn.close()


@app.route("/api/flag_types")
def api_flag_types():
    """List flag_type codes for QA filter dropdown."""
    conn, err = get_db_or_503()
    if err:
        return err
    try:
        cur = conn.cursor()
        cur.execute("SELECT code, description FROM flag_type ORDER BY code")
        rows = cur.fetchall()
        return jsonify([{"code": r[0], "description": r[1] or ""} for r in rows])
    finally:
        conn.close()


# Chemistry whose Data Condition includes "Flagged", alone or combined (e.g. "Flagged; Incomplete").
FLAGGED_CHEMISTRY_SQL = (
    "SELECT COUNT(*) FROM chemical c "
    "LEFT JOIN data_condition dc ON dc.data_condition_id = c.data_condition_id "
    "WHERE dc.code = 'Flagged' OR c.source_data_condition ~ '(^|; )Flagged(;|$)'"
)


# Regulatory thresholds (DataDictionary / 30-yr analysis) for optional chart lines
THRESHOLDS = {
    "water_temp_c": 31,
    "nitrate_ug_l": 10,  # 10 ppm; column holds mg/L despite its name
    "phosphate_mg_l": None,
    "ph": None,
    "turbidity_ntu": None,
    "dissolved_oxygen_ppm": None,
    "chloride_mg_l": None,
    "e_coli_mpn_100ml": 235,
}


@app.route("/api/thresholds")
def api_thresholds():
    """Return parameter thresholds for chart reference lines (e.g. temp 31°C, nitrate 10 ppm)."""
    return jsonify({k: v for k, v in THRESHOLDS.items() if v is not None})


@app.route("/api/time_series_multi")
def api_time_series_multi():
    """Time series for multiple sites (compare mode). Params: site_codes (comma-separated), parameter, date_start, date_end.
    Returns { "series": [ { "site_code": "AC1", "label": "AC1 – Stream", "data": [ {"date": "...", "value": 12.3} ] }, ... ] }.
    """
    site_codes_raw = request.args.get("site_codes")
    parameter = request.args.get("parameter", "water_temp_c")
    date_start = request.args.get("date_start")
    date_end = request.args.get("date_end")
    site_codes = [s.strip() for s in site_codes_raw.split(",")] if site_codes_raw else []
    if not site_codes or len(site_codes) > 5:
        return jsonify({"error": "Provide 1–5 comma-separated site codes"}), 400
    conn, err = get_db_or_503()
    if err:
        return err
    allowed = {"water_temp_c", "nitrate_ug_l", "phosphate_mg_l", "ph", "turbidity_ntu", "dissolved_oxygen_ppm", "chloride_mg_l", "e_coli_mpn_100ml"}
    if parameter not in allowed:
        parameter = "water_temp_c"
    try:
        cur = conn.cursor()
        series_list = []
        for site_code in site_codes:
            if "e_coli" in parameter:
                cur.execute("""
                    SELECT v.sample_date::text, b.e_coli_mpn_100ml
                    FROM visit v JOIN site s ON s.site_id = v.site_id
                    JOIN bacteria b ON b.visit_id = v.visit_id
                    WHERE s.site_code = %s AND (%s::date IS NULL OR v.sample_date >= %s) AND (%s::date IS NULL OR v.sample_date <= %s)
                    ORDER BY v.sample_date
                """, (site_code, date_start, date_start, date_end, date_end))
            else:
                cur.execute(f"""
                    SELECT v.sample_date::text, c.{parameter}
                    FROM chemical c JOIN visit v ON v.visit_id = c.visit_id
                    JOIN site s ON s.site_id = v.site_id
                    WHERE s.site_code = %s AND (%s::date IS NULL OR v.sample_date >= %s) AND (%s::date IS NULL OR v.sample_date <= %s)
                    ORDER BY v.sample_date
                """, (site_code, date_start, date_start, date_end, date_end))
            rows = cur.fetchall()
            cur.execute("SELECT w.name FROM site s LEFT JOIN waterbody w ON w.waterbody_id = s.waterbody_id WHERE s.site_code = %s", (site_code,))
            wb = (cur.fetchone() or (None,))[0]
            label = site_code + (" – " + wb if wb else "")
            series_list.append({
                "site_code": site_code,
                "label": label,
                "data": [{"date": r[0], "value": float(r[1]) if r[1] is not None else None} for r in rows],
            })
        return jsonify({"series": series_list, "parameter": parameter})
    finally:
        conn.close()


@app.route("/api/scatter")
def api_scatter():
    """Scatter data: two parameters (x and y) for same visits. Params: param_x, param_y, site_code (optional), date_start, date_end.
    Returns { "points": [ {"x": 12.3, "y": 8.1, "date": "...", "site_code": "AC1"} ], "param_x": "...", "param_y": "..." }.
    """
    param_x = request.args.get("param_x", "water_temp_c")
    param_y = request.args.get("param_y", "dissolved_oxygen_ppm")
    site_code = request.args.get("site_code")
    date_start = request.args.get("date_start")
    date_end = request.args.get("date_end")
    allowed = {"water_temp_c", "nitrate_ug_l", "phosphate_mg_l", "ph", "turbidity_ntu", "dissolved_oxygen_ppm", "chloride_mg_l", "e_coli_mpn_100ml"}
    if param_x not in allowed:
        param_x = "water_temp_c"
    if param_y not in allowed:
        param_y = "dissolved_oxygen_ppm"
    conn, err = get_db_or_503()
    if err:
        return err
    try:
        cur = conn.cursor()
        # Both from chemical except e_coli from bacteria; need join visit+chemical and optionally bacteria
        if "e_coli" in param_x and "e_coli" in param_y:
            cur.execute("""
                SELECT b.e_coli_mpn_100ml, b.e_coli_mpn_100ml, v.sample_date::text, s.site_code
                FROM visit v JOIN site s ON s.site_id = v.site_id
                JOIN bacteria b ON b.visit_id = v.visit_id
                WHERE (%s IS NULL OR s.site_code = %s) AND (%s::date IS NULL OR v.sample_date >= %s) AND (%s::date IS NULL OR v.sample_date <= %s)
                AND b.e_coli_mpn_100ml IS NOT NULL
            """, (site_code, site_code, date_start, date_start, date_end, date_end))
            rows = [(r[0], r[1], r[2], r[3]) for r in cur.fetchall()]
        elif "e_coli" in param_x:
            cur.execute(f"""
                SELECT b.e_coli_mpn_100ml, c.{param_y}, v.sample_date::text, s.site_code
                FROM visit v JOIN site s ON s.site_id = v.site_id
                JOIN chemical c ON c.visit_id = v.visit_id
                JOIN bacteria b ON b.visit_id = v.visit_id
                WHERE (%s IS NULL OR s.site_code = %s) AND (%s::date IS NULL OR v.sample_date >= %s) AND (%s::date IS NULL OR v.sample_date <= %s)
                AND b.e_coli_mpn_100ml IS NOT NULL AND c.{param_y} IS NOT NULL
            """, (site_code, site_code, date_start, date_start, date_end, date_end))
            rows = [(r[0], float(r[1]) if r[1] is not None else None, r[2], r[3]) for r in cur.fetchall()]
        elif "e_coli" in param_y:
            cur.execute(f"""
                SELECT c.{param_x}, b.e_coli_mpn_100ml, v.sample_date::text, s.site_code
                FROM visit v JOIN site s ON s.site_id = v.site_id
                JOIN chemical c ON c.visit_id = v.visit_id
                JOIN bacteria b ON b.visit_id = v.visit_id
                WHERE (%s IS NULL OR s.site_code = %s) AND (%s::date IS NULL OR v.sample_date >= %s) AND (%s::date IS NULL OR v.sample_date <= %s)
                AND c.{param_x} IS NOT NULL AND b.e_coli_mpn_100ml IS NOT NULL
            """, (site_code, site_code, date_start, date_start, date_end, date_end))
            rows = [(float(r[0]) if r[0] is not None else None, r[1], r[2], r[3]) for r in cur.fetchall()]
        else:
            cur.execute(f"""
                SELECT c1.{param_x}, c2.{param_y}, v.sample_date::text, s.site_code
                FROM visit v JOIN site s ON s.site_id = v.site_id
                JOIN chemical c1 ON c1.visit_id = v.visit_id
                JOIN chemical c2 ON c2.visit_id = v.visit_id AND c1.chemical_id = c2.chemical_id
                WHERE (%s IS NULL OR s.site_code = %s) AND (%s::date IS NULL OR v.sample_date >= %s) AND (%s::date IS NULL OR v.sample_date <= %s)
                AND c1.{param_x} IS NOT NULL AND c2.{param_y} IS NOT NULL
            """, (site_code, site_code, date_start, date_start, date_end, date_end))
            rows = [(float(r[0]) if r[0] is not None else None, float(r[1]) if r[1] is not None else None, r[2], r[3]) for r in cur.fetchall()]
        points = [{"x": r[0], "y": r[1], "date": r[2], "site_code": r[3]} for r in rows]
        return jsonify({"points": points, "param_x": param_x, "param_y": param_y})
    finally:
        conn.close()


@app.route("/api/parameters")
def api_parameters():
    """List available parameters for time series dropdown (human labels + units)."""
    return jsonify([
        {"id": "water_temp_c", "label": "Water temperature", "unit": "°C"},
        {"id": "nitrate_ug_l", "label": "Nitrate", "unit": "mg/L"},
        {"id": "phosphate_mg_l", "label": "Phosphate", "unit": "mg/L"},
        {"id": "ph", "label": "pH", "unit": ""},
        {"id": "turbidity_ntu", "label": "Turbidity", "unit": "NTU"},
        {"id": "dissolved_oxygen_ppm", "label": "Dissolved oxygen", "unit": "mg/L"},
        {"id": "chloride_mg_l", "label": "Chloride", "unit": "mg/L"},
        {"id": "e_coli_mpn_100ml", "label": "E. coli", "unit": "MPN/100mL"},
    ])


@app.route("/api/site/<site_code>")
def api_site(site_code):
    """Full site info + last sample date + visit count + recent chemical/bacteria summary (last 5 visits)."""
    conn, err = get_db_or_503()
    if err:
        return err
    try:
        cur = conn.cursor()
        cur.execute("""
            SELECT s.site_id, s.site_code, w.name AS waterbody_name, s.description, s.latitude, s.longitude,
                   s.is_active, s.site_type::text, s.property_type::text, s.habitat_type::text, s.notes,
                   (SELECT MAX(v.sample_date)::text FROM visit v WHERE v.site_id = s.site_id),
                   (SELECT COUNT(*) FROM visit v WHERE v.site_id = s.site_id)
            FROM site s
            LEFT JOIN waterbody w ON w.waterbody_id = s.waterbody_id
            WHERE s.site_code = %s
            """, (site_code,))
        row = cur.fetchone()
        if not row:
            return jsonify({"error": "Site not found"}), 404

        def _safe_float(val):
            if val is None:
                return None
            try:
                f = float(val)
            except (TypeError, ValueError):
                return None
            return f if math.isfinite(f) else None

        site = {
            "site_id": row[0],
            "site_code": row[1],
            "waterbody_name": row[2],
            "description": row[3],
            "latitude": _safe_float(row[4]),
            "longitude": _safe_float(row[5]),
            "is_active": bool(row[6]),
            "site_type": row[7],
            "property_type": row[8],
            "habitat_type": row[9],
            "notes": row[10],
            "last_sample_date": row[11],
            "visit_count": row[12],
        }
        cur.execute("""
            SELECT m.name
            FROM junc_site_municipality j
            JOIN municipality m ON m.municipality_id = j.municipality_id
            WHERE j.site_id = %s
            ORDER BY m.name
            """, (site["site_id"],))
        site["municipalities"] = [r[0] for r in cur.fetchall()]
        cur.execute("""
            SELECT sw.name
            FROM junc_site_subwatershed j
            JOIN subwatershed sw ON sw.subwatershed_id = j.subwatershed_id
            WHERE j.site_id = %s
            ORDER BY sw.name
            """, (site["site_id"],))
        site["subwatersheds"] = [r[0] for r in cur.fetchall()]
        cur.execute("""
            SELECT v.visit_id, v.sample_date::text, c.water_temp_c, c.nitrate_ug_l, c.phosphate_mg_l, c.ph, c.turbidity_ntu, c.dissolved_oxygen_ppm, c.chloride_mg_l, b.e_coli_mpn_100ml
            FROM visit v
            LEFT JOIN chemical c ON c.visit_id = v.visit_id
            LEFT JOIN bacteria b ON b.visit_id = v.visit_id
            WHERE v.site_id = %s
            ORDER BY v.sample_date DESC
            LIMIT 5
            """, (site["site_id"],))
        recent = []
        for r in cur.fetchall():
            recent.append({
                "visit_id": r[0],
                "sample_date": r[1],
                "water_temp_c": float(r[2]) if r[2] is not None else None,
                "nitrate_ug_l": float(r[3]) if r[3] is not None else None,
                "phosphate_mg_l": float(r[4]) if r[4] is not None else None,
                "ph": float(r[5]) if r[5] is not None else None,
                "turbidity_ntu": float(r[6]) if r[6] is not None else None,
                "dissolved_oxygen_ppm": float(r[7]) if r[7] is not None else None,
                "chloride_mg_l": float(r[8]) if r[8] is not None else None,
                "e_coli_mpn_100ml": r[9],
            })
        site["recent_results"] = recent
        return jsonify(site)
    finally:
        conn.close()


@app.route("/export/explore_csv")
def export_explore_csv():
    """Download current Explore view as CSV. Params: parameter, date_start, date_end, site_codes (optional, comma-separated).
    If site_codes given: columns date, site_code, value. Else: date, value (all sites aggregated in one series).
    """
    import io
    import csv
    parameter = request.args.get("parameter", "water_temp_c")
    date_start = request.args.get("date_start")
    date_end = request.args.get("date_end")
    site_codes_raw = request.args.get("site_codes")
    site_codes = [s.strip() for s in site_codes_raw.split(",")] if site_codes_raw else []
    conn, err = get_db_or_503()
    if err:
        return err
    allowed = {"water_temp_c", "nitrate_ug_l", "phosphate_mg_l", "ph", "turbidity_ntu", "dissolved_oxygen_ppm", "chloride_mg_l", "e_coli_mpn_100ml"}
    if parameter not in allowed:
        parameter = "water_temp_c"
    buf = io.StringIO()
    try:
        cur = conn.cursor()
        if site_codes:
            writer = csv.writer(buf)
            writer.writerow(["date", "site_code", "value"])
            for site_code in site_codes:
                if "e_coli" in parameter:
                    cur.execute("""
                        SELECT v.sample_date::text, b.e_coli_mpn_100ml FROM visit v JOIN site s ON s.site_id = v.site_id
                        JOIN bacteria b ON b.visit_id = v.visit_id
                        WHERE s.site_code = %s AND (%s::date IS NULL OR v.sample_date >= %s) AND (%s::date IS NULL OR v.sample_date <= %s)
                        ORDER BY v.sample_date
                    """, (site_code, date_start, date_start, date_end, date_end))
                else:
                    cur.execute(f"""
                        SELECT v.sample_date::text, c.{parameter} FROM chemical c JOIN visit v ON v.visit_id = c.visit_id
                        JOIN site s ON s.site_id = v.site_id
                        WHERE s.site_code = %s AND (%s::date IS NULL OR v.sample_date >= %s) AND (%s::date IS NULL OR v.sample_date <= %s)
                        ORDER BY v.sample_date
                    """, (site_code, date_start, date_start, date_end, date_end))
                for row in cur.fetchall():
                    writer.writerow([row[0], site_code, row[1] if row[1] is not None else ""])
        else:
            writer = csv.writer(buf)
            writer.writerow(["date", "value"])
            if "e_coli" in parameter:
                cur.execute("""
                    SELECT v.sample_date::text, b.e_coli_mpn_100ml FROM visit v JOIN bacteria b ON b.visit_id = v.visit_id
                    WHERE (%s::date IS NULL OR v.sample_date >= %s) AND (%s::date IS NULL OR v.sample_date <= %s)
                    ORDER BY v.sample_date
                """, (date_start, date_start, date_end, date_end))
            else:
                cur.execute(f"""
                    SELECT v.sample_date::text, c.{parameter} FROM chemical c JOIN visit v ON v.visit_id = c.visit_id
                    WHERE (%s::date IS NULL OR v.sample_date >= %s) AND (%s::date IS NULL OR v.sample_date <= %s)
                    ORDER BY v.sample_date
                """, (date_start, date_start, date_end, date_end))
            for row in cur.fetchall():
                writer.writerow([row[0], row[1] if row[1] is not None else ""])
        buf.seek(0)
        return Response(buf.getvalue(), mimetype="text/csv", headers={"Content-Disposition": "attachment; filename=streamwatch_explore.csv"})
    finally:
        conn.close()


CHEM_PARAMS = [
    "air_temp_c", "water_temp_c", "nitrate_ug_l", "nitrate_dilution_adj", "phosphate_mg_l",
    "ph", "turbidity_ntu", "dissolved_oxygen_ppm", "dissolved_oxygen_pct", "conductivity_us_cm", "chloride_mg_l",
]


@app.route("/export/csv")
def export_csv():
    """Generic analytical CSV: site_code, sample_date, parameter, value, data_condition, method.
    Params: date_start, date_end, site_code (optional). One row per result value."""
    import io
    import csv
    date_start = request.args.get("date_start")
    date_end = request.args.get("date_end")
    site_code = request.args.get("site_code")
    conn, err = get_db_or_503()
    if err:
        return err
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["site_code", "sample_date", "parameter", "value", "data_condition", "method"])
    try:
        cur = conn.cursor()
        cur.execute("""
            SELECT s.site_code, v.sample_date::text, COALESCE(dc.code, c.source_data_condition),
                   c.air_temp_c, c.water_temp_c, c.nitrate_ug_l, c.nitrate_dilution_adj, c.phosphate_mg_l,
                   c.ph, c.turbidity_ntu, c.dissolved_oxygen_ppm, c.dissolved_oxygen_pct, c.conductivity_us_cm, c.chloride_mg_l,
                   COALESCE(m.name, '')
            FROM chemical c
            JOIN visit v ON v.visit_id = c.visit_id
            JOIN site s ON s.site_id = v.site_id
            LEFT JOIN data_condition dc ON dc.data_condition_id = c.data_condition_id
            LEFT JOIN lst_method m ON m.method_id = c.method_id
            WHERE (%s::date IS NULL OR v.sample_date >= %s) AND (%s::date IS NULL OR v.sample_date <= %s)
              AND (%s IS NULL OR s.site_code = %s)
            ORDER BY s.site_code, v.sample_date
        """, (date_start, date_start, date_end, date_end, site_code, site_code))
        for row in cur.fetchall():
            site_code_val, sample_date, dc_code = row[0], row[1], row[2] or ""
            method = row[14] or ""
            for i, param in enumerate(CHEM_PARAMS):
                val = row[3 + i]
                if val is not None:
                    writer.writerow([site_code_val, sample_date, param, val, dc_code, method])
        cur.execute("""
            SELECT s.site_code, v.sample_date::text, COALESCE(dc.code, b.source_data_condition), b.e_coli_mpn_100ml
            FROM bacteria b
            JOIN visit v ON v.visit_id = b.visit_id
            JOIN site s ON s.site_id = v.site_id
            LEFT JOIN data_condition dc ON dc.data_condition_id = b.data_condition_id
            WHERE (%s::date IS NULL OR v.sample_date >= %s) AND (%s::date IS NULL OR v.sample_date <= %s)
              AND (%s IS NULL OR s.site_code = %s)
            ORDER BY s.site_code, v.sample_date
        """, (date_start, date_start, date_end, date_end, site_code, site_code))
        for row in cur.fetchall():
            site_code_val, sample_date, dc_code, ecol = row[0], row[1], row[2] or "", row[3]
            if ecol is not None:
                writer.writerow([site_code_val, sample_date, "e_coli_mpn_100ml", ecol, dc_code, ""])
        buf.seek(0)
        return Response(buf.getvalue(), mimetype="text/csv", headers={"Content-Disposition": "attachment; filename=streamwatch_data.csv"})
    finally:
        conn.close()


@app.route("/export/wqx")
def export_wqx():
    """Download WQX CSV. Query params: date_start, date_end, site_code (optional, single or comma-separated)."""
    date_start = request.args.get("date_start")
    date_end = request.args.get("date_end")
    site_codes = request.args.get("site_code")
    date_start = date.fromisoformat(date_start) if date_start else None
    date_end = date.fromisoformat(date_end) if date_end else None
    site_codes = [s.strip() for s in site_codes.split(",")] if site_codes else None
    try:
        from etl.export_wqx import build_wqx_csv
        buf = build_wqx_csv(date_start=date_start, date_end=date_end, site_codes=site_codes)
        csv_content = buf.getvalue()
    except Exception as e:
        return Response(str(e), status=500, mimetype="text/plain")
    return Response(csv_content, mimetype="text/csv", headers={"Content-Disposition": "attachment; filename=streamwatch_wqx_export.csv"})


# --- HTML page routes (multi-page web app) ---

@app.route("/")
def index():
    """Home: what needs attention (notes, results over a standard, sites not sampled this
    season, recent edits), the newest visits and the network at a glance. Rendered on the server."""
    from dashboard.home_hub import home_hub

    summary = hub = None
    conn = None
    try:
        conn = get_db()
        cur = conn.cursor()
        summary = home_summary(cur)
        hub = home_hub(cur, staff=not is_public_demo_mode())
    except Exception:
        app.logger.exception("home page data failed")
    finally:
        if conn is not None:
            conn.close()
    return render_template("home.html", summary=summary, hub=hub)


@app.route("/map")
def map_page():
    return render_template("map.html")


SITE_STATUS_LABELS = (("active", "Active"), ("inactive", "Inactive"), ("all", "All sites"),
                      ("due", "Not sampled this season"))


@app.route("/sites")
def sites_page():
    """Every site in one table, rendered on the server; the status choice reloads the page."""
    status = (request.args.get("status") or "active").strip().lower()
    if status not in SITE_STATUSES:
        status = "active"
    sites = None
    conn = None
    try:
        conn = get_db()
        sites = list_sites(conn.cursor(), status)
    except Exception:
        app.logger.exception("sites list failed")
    finally:
        if conn is not None:
            conn.close()
    return render_template("sites.html", sites=sites, status=status, statuses=SITE_STATUS_LABELS)


_SITE_TYPES = ("HUC", "Target", "Project", "Legacy", "MUNI", "V.Req")
_PROPERTY_TYPES = ("Public", "Private", "TWI", "Other")
_HABITAT_TYPES = ("High Gradient", "Low Gradient", "Canal", "Lake")
_SITE_CODE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,31}$")


def _empty_site_form(defaults=None):
    form = {
        "site_code": "",
        "waterbody_id": "",
        "site_type": "",
        "is_active": True,
        "property_type": "",
        "latitude": "",
        "longitude": "",
        "municipality_ids": [],
        "subwatershed_ids": [],
        "description": "",
        "notes": "",
        "habitat_type": "",
    }
    if defaults:
        form.update(defaults)
    return form


def _site_form_from_request():
    return {
        "site_code": (request.form.get("site_code") or "").strip(),
        "waterbody_id": (request.form.get("waterbody_id") or "").strip(),
        "site_type": (request.form.get("site_type") or "").strip(),
        "is_active": _form_bool(request.form, "is_active"),
        "property_type": (request.form.get("property_type") or "").strip(),
        "latitude": (request.form.get("latitude") or "").strip(),
        "longitude": (request.form.get("longitude") or "").strip(),
        "municipality_ids": [v.strip() for v in request.form.getlist("municipality_ids") if str(v).strip()],
        "subwatershed_ids": [v.strip() for v in request.form.getlist("subwatershed_ids") if str(v).strip()],
        "description": (request.form.get("description") or "").strip(),
        "notes": (request.form.get("notes") or "").strip(),
        "habitat_type": (request.form.get("habitat_type") or "").strip(),
    }


def _load_waterbodies(cur):
    cur.execute("SELECT waterbody_id, name FROM waterbody ORDER BY name")
    return [{"waterbody_id": r[0], "name": r[1]} for r in cur.fetchall()]


def _load_subwatersheds(cur):
    cur.execute("SELECT subwatershed_id, name FROM subwatershed ORDER BY name")
    return [{"subwatershed_id": r[0], "name": r[1]} for r in cur.fetchall()]


def _parse_optional_coord(raw, kind):
    """Parse lat/lng. Returns (value_or_None, error_or_None)."""
    if raw is None:
        return None, None
    s = str(raw).strip()
    if not s:
        return None, None
    try:
        val = float(s)
    except (TypeError, ValueError):
        return None, "invalid"
    if not math.isfinite(val):
        return None, "invalid"
    if kind == "lat" and not (-90.0 <= val <= 90.0):
        return None, "range"
    if kind == "lng" and not (-180.0 <= val <= 180.0):
        return None, "range"
    return val, None


def _validate_site_form(cur, form, *, require_code=True, existing_site_id=None):
    """
    Validate site create/edit fields.
    Returns (error_message_or_None, parsed_dict).
    """
    parsed = {
        "site_code": form.get("site_code") or "",
        "waterbody_id": None,
        "site_type": form.get("site_type") or None,
        "is_active": bool(form.get("is_active")),
        "property_type": form.get("property_type") or None,
        "latitude": None,
        "longitude": None,
        "municipality_ids": [],
        "subwatershed_ids": [],
        "description": form.get("description") or None,
        "notes": form.get("notes") or None,
        "habitat_type": form.get("habitat_type") or None,
    }

    if require_code:
        if not parsed["site_code"]:
            return "Site code is required.", None
        if not _SITE_CODE_RE.fullmatch(parsed["site_code"]):
            return (
                "Site code must start with a letter or number and use only letters, "
                "numbers, periods, hyphens, or underscores (max 32 characters)."
            ), None
        cur.execute(
            "SELECT site_id FROM site WHERE lower(site_code) = lower(%s)",
            (parsed["site_code"],),
        )
        row = cur.fetchone()
        if row and (existing_site_id is None or row[0] != existing_site_id):
            return "That site code is already in use.", None

    if form.get("waterbody_id"):
        waterbody_id, wb_err = _parse_optional_int(form["waterbody_id"])
        if wb_err or waterbody_id is None:
            return "Waterbody selection is invalid.", None
        cur.execute("SELECT 1 FROM waterbody WHERE waterbody_id = %s", (waterbody_id,))
        if not cur.fetchone():
            return "Waterbody selection is invalid.", None
        parsed["waterbody_id"] = waterbody_id

    if parsed["site_type"] and parsed["site_type"] not in _SITE_TYPES:
        return "Site type selection is invalid.", None
    if not parsed["site_type"]:
        parsed["site_type"] = None

    if parsed["property_type"] and parsed["property_type"] not in _PROPERTY_TYPES:
        return "Property type selection is invalid.", None
    if not parsed["property_type"]:
        parsed["property_type"] = None

    if parsed["habitat_type"] and parsed["habitat_type"] not in _HABITAT_TYPES:
        return "Habitat type selection is invalid.", None
    if not parsed["habitat_type"]:
        parsed["habitat_type"] = None

    lat, lat_err = _parse_optional_coord(form.get("latitude"), "lat")
    if lat_err == "invalid":
        return "Latitude must be a valid number.", None
    if lat_err == "range":
        return "Latitude must be between -90 and 90.", None
    lng, lng_err = _parse_optional_coord(form.get("longitude"), "lng")
    if lng_err == "invalid":
        return "Longitude must be a valid number.", None
    if lng_err == "range":
        return "Longitude must be between -180 and 180.", None
    parsed["latitude"] = lat
    parsed["longitude"] = lng

    for raw in form.get("municipality_ids") or []:
        mid, mid_err = _parse_optional_int(raw)
        if mid_err or mid is None:
            return "Municipality selection is invalid.", None
        cur.execute("SELECT 1 FROM municipality WHERE municipality_id = %s", (mid,))
        if not cur.fetchone():
            return "Municipality selection is invalid.", None
        parsed["municipality_ids"].append(mid)
    parsed["municipality_ids"] = sorted(set(parsed["municipality_ids"]))

    for raw in form.get("subwatershed_ids") or []:
        sid, sid_err = _parse_optional_int(raw)
        if sid_err or sid is None:
            return "Subwatershed selection is invalid.", None
        cur.execute("SELECT 1 FROM subwatershed WHERE subwatershed_id = %s", (sid,))
        if not cur.fetchone():
            return "Subwatershed selection is invalid.", None
        parsed["subwatershed_ids"].append(sid)
    parsed["subwatershed_ids"] = sorted(set(parsed["subwatershed_ids"]))

    if parsed["description"] == "":
        parsed["description"] = None
    if parsed["notes"] == "":
        parsed["notes"] = None

    return None, parsed


def _sync_site_junctions(cur, site_id, municipality_ids, subwatershed_ids):
    cur.execute("DELETE FROM junc_site_municipality WHERE site_id = %s", (site_id,))
    for mid in municipality_ids:
        cur.execute(
            "INSERT INTO junc_site_municipality (site_id, municipality_id) VALUES (%s, %s)",
            (site_id, mid),
        )
    cur.execute("DELETE FROM junc_site_subwatershed WHERE site_id = %s", (site_id,))
    for sid in subwatershed_ids:
        cur.execute(
            "INSERT INTO junc_site_subwatershed (site_id, subwatershed_id) VALUES (%s, %s)",
            (site_id, sid),
        )


def _load_site_edit_context(cur, site_code):
    cur.execute(
        """
        SELECT s.site_id, s.site_code, s.waterbody_id, s.site_type::text, s.is_active,
               s.property_type::text, s.latitude, s.longitude, s.description, s.notes,
               s.habitat_type::text
        FROM site s
        WHERE s.site_code = %s
        """,
        (site_code,),
    )
    row = cur.fetchone()
    if not row:
        return None
    site_id = row[0]
    cur.execute(
        "SELECT municipality_id FROM junc_site_municipality WHERE site_id = %s ORDER BY 1",
        (site_id,),
    )
    muni_ids = [str(r[0]) for r in cur.fetchall()]
    cur.execute(
        "SELECT subwatershed_id FROM junc_site_subwatershed WHERE site_id = %s ORDER BY 1",
        (site_id,),
    )
    sub_ids = [str(r[0]) for r in cur.fetchall()]
    form = {
        "site_code": row[1],
        "waterbody_id": "" if row[2] is None else str(row[2]),
        "site_type": row[3] or "",
        "is_active": bool(row[4]),
        "property_type": row[5] or "",
        "latitude": "" if row[6] is None else str(row[6]),
        "longitude": "" if row[7] is None else str(row[7]),
        "description": row[8] or "",
        "notes": row[9] or "",
        "habitat_type": row[10] or "",
        "municipality_ids": muni_ids,
        "subwatershed_ids": sub_ids,
    }
    return {"site_id": site_id, "site_code": row[1], "form": form}


def _site_form_template_kwargs(form, waterbodies, municipalities, subwatersheds, **extra):
    kw = {
        "form": form,
        "waterbodies": waterbodies,
        "municipalities": municipalities,
        "subwatersheds": subwatersheds,
        "site_types": _SITE_TYPES,
        "property_types": _PROPERTY_TYPES,
        "habitat_types": _HABITAT_TYPES,
    }
    kw.update(extra)
    return kw


@app.route("/sites/new", methods=["GET", "POST"])
def site_new():
    """
    Staff form to create a monitoring site.
    NOTE: Write access is intentionally open in this milestone.
    """
    conn, err = get_db_or_503()
    if err:
        return render_template(
            "site_form.html",
            **_site_form_template_kwargs(
                _empty_site_form(),
                [],
                [],
                [],
                mode="new",
                error="Service temporarily unavailable. Please try again in a moment.",
            ),
        ), 503

    try:
        cur = conn.cursor()
        waterbodies = _load_waterbodies(cur)
        municipalities = _load_municipalities(cur)
        subwatersheds = _load_subwatersheds(cur)

        if request.method == "GET":
            return render_template(
                "site_form.html",
                **_site_form_template_kwargs(
                    _empty_site_form(),
                    waterbodies,
                    municipalities,
                    subwatersheds,
                    mode="new",
                    error=None,
                ),
            )

        form = _site_form_from_request()

        def _form_error(msg):
            return render_template(
                "site_form.html",
                **_site_form_template_kwargs(
                    form,
                    waterbodies,
                    municipalities,
                    subwatersheds,
                    mode="new",
                    error=msg,
                ),
            ), 400

        val_err, parsed = _validate_site_form(cur, form, require_code=True)
        if val_err:
            return _form_error(val_err)

        try:
            cur.execute(
                """
                INSERT INTO site (
                    site_code, is_active, waterbody_id, description,
                    latitude, longitude, site_type, property_type,
                    habitat_type, notes
                ) VALUES (
                    %s, %s, %s, %s,
                    %s, %s, %s::site_type_enum, %s::property_type_enum,
                    %s::habitat_type_enum, %s
                )
                RETURNING site_id, site_code
                """,
                (
                    parsed["site_code"],
                    parsed["is_active"],
                    parsed["waterbody_id"],
                    parsed["description"],
                    parsed["latitude"],
                    parsed["longitude"],
                    parsed["site_type"],
                    parsed["property_type"],
                    parsed["habitat_type"],
                    parsed["notes"],
                ),
            )
            site_id, site_code = cur.fetchone()
            _sync_site_junctions(
                cur, site_id, parsed["municipality_ids"], parsed["subwatershed_ids"]
            )
            conn.commit()
        except psycopg2.IntegrityError:
            conn.rollback()
            return _form_error("That site code is already in use.")
        except Exception:
            conn.rollback()
            return render_template(
                "site_form.html",
                **_site_form_template_kwargs(
                    form,
                    waterbodies,
                    municipalities,
                    subwatersheds,
                    mode="new",
                    error="Could not save site right now. Please try again in a moment.",
                ),
            ), 500

        return redirect(url_for("site_detail_page", site_code=site_code))
    finally:
        conn.close()


@app.route("/site/<site_code>")
def site_detail_page(site_code):
    """Site hub: header, parameter tiles with trends, visits, biology and the printable report.

    Rendered on the server so the page arrives complete (no "Loading…")."""
    from dashboard.site_hub import site_hub

    hub, report, failed = None, None, False
    try:
        conn = get_db()
        try:
            conn.set_session(readonly=True)
            cur = conn.cursor()
            hub = site_hub(cur, site_code, staff=not is_public_demo_mode())
            if hub is not None:
                try:
                    report = data_tools.site_report(cur, site_code)
                except Exception:
                    app.logger.exception("Site report unavailable for %s", site_code)
        finally:
            conn.close()
    except Exception:
        app.logger.exception("Site page failed for %s", site_code)
        failed = True
    if hub is None and not failed:
        return render_template("error.html", code="Site not found", title=f"We couldn't find site {site_code}",
                               message="Check the site code, or browse the full list of sites."), 404
    return render_template("site_detail.html", site_code=site_code, hub=hub, report=report, failed=failed)


@app.route("/site/<site_code>/edit", methods=["GET", "POST"])
def site_edit(site_code):
    """
    Staff form to edit an existing monitoring site.
    site_code is stable (read-only) to preserve URLs and relationships.
    """
    conn, err = get_db_or_503()
    if err:
        return render_template(
            "site_form.html",
            **_site_form_template_kwargs(
                _empty_site_form({"site_code": site_code}),
                [],
                [],
                [],
                mode="edit",
                site_code=site_code,
                error="Service temporarily unavailable. Please try again in a moment.",
            ),
        ), 503

    try:
        cur = conn.cursor()
        ctx = _load_site_edit_context(cur, site_code)
        if not ctx:
            return render_template(
                "site_form.html",
                **_site_form_template_kwargs(
                    _empty_site_form({"site_code": site_code}),
                    [],
                    [],
                    [],
                    mode="edit",
                    site_code=site_code,
                    error="Site not found.",
                ),
            ), 404

        waterbodies = _load_waterbodies(cur)
        municipalities = _load_municipalities(cur)
        subwatersheds = _load_subwatersheds(cur)
        site_id = ctx["site_id"]
        stable_code = ctx["site_code"]

        if request.method == "GET":
            return render_template(
                "site_form.html",
                **_site_form_template_kwargs(
                    ctx["form"],
                    waterbodies,
                    municipalities,
                    subwatersheds,
                    mode="edit",
                    site_code=stable_code,
                    error=None,
                ),
            )

        form = _site_form_from_request()
        form["site_code"] = stable_code  # ignore posted code changes

        def _form_error(msg):
            return render_template(
                "site_form.html",
                **_site_form_template_kwargs(
                    form,
                    waterbodies,
                    municipalities,
                    subwatersheds,
                    mode="edit",
                    site_code=stable_code,
                    error=msg,
                ),
            ), 400

        val_err, parsed = _validate_site_form(
            cur, form, require_code=False, existing_site_id=site_id
        )
        if val_err:
            return _form_error(val_err)

        try:
            cur.execute(
                """
                UPDATE site SET
                    is_active = %s,
                    waterbody_id = %s,
                    description = %s,
                    latitude = %s,
                    longitude = %s,
                    site_type = %s::site_type_enum,
                    property_type = %s::property_type_enum,
                    habitat_type = %s::habitat_type_enum,
                    notes = %s,
                    updated_at = NOW()
                WHERE site_id = %s
                """,
                (
                    parsed["is_active"],
                    parsed["waterbody_id"],
                    parsed["description"],
                    parsed["latitude"],
                    parsed["longitude"],
                    parsed["site_type"],
                    parsed["property_type"],
                    parsed["habitat_type"],
                    parsed["notes"],
                    site_id,
                ),
            )
            if cur.rowcount != 1:
                conn.rollback()
                return _form_error("Site not found.")
            _sync_site_junctions(
                cur, site_id, parsed["municipality_ids"], parsed["subwatershed_ids"]
            )
            conn.commit()
        except Exception:
            conn.rollback()
            return render_template(
                "site_form.html",
                **_site_form_template_kwargs(
                    form,
                    waterbodies,
                    municipalities,
                    subwatersheds,
                    mode="edit",
                    site_code=stable_code,
                    error="Could not save site right now. Please try again in a moment.",
                ),
            ), 500

        return redirect(url_for("site_detail_page", site_code=stable_code))
    finally:
        conn.close()


# —— Visit / Chemistry / Bacteria data entry (v1) ——

_CHEM_FORM_FIELDS = [
    ("air_temp_c", "Air temperature (°C)"),
    ("water_temp_c", "Water temperature (°C)"),
    ("dissolved_oxygen_ppm", "Dissolved oxygen (mg/L)"),
    ("dissolved_oxygen_pct", "Dissolved oxygen saturation (%)"),
    ("nitrate_ug_l", "Nitrate (mg/L)"),
    ("phosphate_mg_l", "Phosphate (mg/L)"),
    ("ph", "pH"),
    ("turbidity_ntu", "Turbidity (NTU)"),
    ("conductivity_us_cm", "Conductivity (µS/cm)"),
    ("chloride_mg_l", "Chloride (mg/L)"),
]

_CHEM_PARAM_LABELS = {k: label for k, label in _CHEM_FORM_FIELDS}
edit_flow.LABELS.update(_CHEM_PARAM_LABELS)

_CHEM_QA_THRESHOLDS = (
    ("water_temp_c", 31, "Water temperature exceeds 31°C (existing StreamWatch review threshold)."),
    ("nitrate_ug_l", 10, "Nitrate exceeds 10 mg/L (10 ppm drinking-water standard)."),
)


def _empty_visit_form(overrides=None):
    form = {
        "site_id": "",
        "sample_date": "",
        "sample_time": "",
        "sample_code": "",
        "method_id": "",
        "equipment_id": "",
        "notes": "",
    }
    if overrides:
        form.update(overrides)
    return form


def _visit_form_from_request():
    return {
        "site_id": (request.form.get("site_id") or "").strip(),
        "sample_date": (request.form.get("sample_date") or "").strip(),
        "sample_time": (request.form.get("sample_time") or "").strip(),
        "sample_code": (request.form.get("sample_code") or "").strip(),
        "method_id": (request.form.get("method_id") or "").strip(),
        "equipment_id": (request.form.get("equipment_id") or "").strip(),
        "notes": (request.form.get("notes") or "").strip(),
    }


def _load_visit_sites(cur):
    cur.execute(
        """
        SELECT s.site_id, s.site_code, w.name AS waterbody_name, s.is_active
        FROM site s
        LEFT JOIN waterbody w ON w.waterbody_id = s.waterbody_id
        ORDER BY s.is_active DESC, s.site_code
        """
    )
    return [
        {
            "site_id": r[0],
            "site_code": r[1],
            "waterbody_name": r[2],
            "is_active": bool(r[3]),
        }
        for r in cur.fetchall()
    ]


def _load_methods(cur):
    cur.execute("SELECT method_id, name FROM lst_method ORDER BY name")
    return [{"method_id": r[0], "name": r[1]} for r in cur.fetchall()]


def _load_equipment_options(cur):
    cur.execute(
        """
        SELECT equipment_id, equipment_code, COALESCE(equipment_type, '') AS equipment_type
        FROM equipment
        ORDER BY equipment_code
        """
    )
    return [
        {"equipment_id": r[0], "equipment_code": r[1], "equipment_type": r[2]}
        for r in cur.fetchall()
    ]


def _load_data_conditions(cur):
    cur.execute(
        "SELECT data_condition_id, code, description FROM data_condition ORDER BY code"
    )
    return [
        {"data_condition_id": r[0], "code": r[1], "description": r[2]}
        for r in cur.fetchall()
    ]


def _parse_optional_int_id(raw, label):
    if raw is None or str(raw).strip() == "":
        return None, None
    try:
        return int(str(raw).strip()), None
    except (TypeError, ValueError):
        return None, f"Choose a valid {label}."


def _parse_sample_date(raw):
    if not raw:
        return None, "Sample date is required."
    try:
        return date.fromisoformat(raw), None
    except ValueError:
        return None, "Enter a valid sample date."


def _parse_sample_time(raw):
    if not raw:
        return None, None
    text = raw.strip()
    for fmt in ("%H:%M", "%H:%M:%S"):
        try:
            return datetime.strptime(text, fmt).time(), None
        except ValueError:
            continue
    return None, "Enter a valid sample time (HH:MM)."


def _validate_visit_form(cur, form):
    site_id, err = _parse_optional_int_id(form.get("site_id"), "site")
    if err or site_id is None:
        return "Choose a monitoring site.", None
    cur.execute("SELECT site_id FROM site WHERE site_id = %s", (site_id,))
    if not cur.fetchone():
        return "Choose a monitoring site.", None

    sample_date, err = _parse_sample_date(form.get("sample_date"))
    if err:
        return err, None

    sample_time, err = _parse_sample_time(form.get("sample_time"))
    if err:
        return err, None

    method_id, err = _parse_optional_int_id(form.get("method_id"), "method")
    if err:
        return err, None
    if method_id is not None:
        cur.execute("SELECT method_id FROM lst_method WHERE method_id = %s", (method_id,))
        if not cur.fetchone():
            return "Choose a valid method/program.", None

    equipment_id, err = _parse_optional_int_id(form.get("equipment_id"), "equipment")
    if err:
        return err, None
    if equipment_id is not None:
        cur.execute(
            "SELECT equipment_id FROM equipment WHERE equipment_id = %s", (equipment_id,)
        )
        if not cur.fetchone():
            return "Choose a valid equipment item.", None

    sample_code = (form.get("sample_code") or "").strip() or None
    notes = (form.get("notes") or "").strip() or None
    if notes and len(notes) > 4000:
        return "Notes are too long (maximum 4000 characters).", None
    if sample_code and len(sample_code) > 200:
        return "Sample code is too long (maximum 200 characters).", None

    return None, {
        "site_id": site_id,
        "sample_date": sample_date,
        "sample_time": sample_time,
        "sample_code": sample_code,
        "method_id": method_id,
        "equipment_id": equipment_id,
        "notes": notes,
    }


def _visit_form_template_kwargs(form, sites, methods, equipment, mode="new", visit=None, error=None):
    return {
        "form": form,
        "sites": sites,
        "methods": methods,
        "equipment": equipment,
        "mode": mode,
        "visit": visit,
        "error": error,
    }


def _load_visit_header(cur, visit_id):
    cur.execute(
        """
        SELECT v.visit_id, v.site_id, s.site_code, w.name AS waterbody_name,
               v.sample_date, v.sample_time, v.sample_code,
               v.method_id, m.name AS method_name,
               v.equipment_id, e.equipment_code,
               v.notes, s.habitat_type::text
        FROM visit v
        JOIN site s ON s.site_id = v.site_id
        LEFT JOIN waterbody w ON w.waterbody_id = s.waterbody_id
        LEFT JOIN lst_method m ON m.method_id = v.method_id
        LEFT JOIN equipment e ON e.equipment_id = v.equipment_id
        WHERE v.visit_id = %s
        """,
        (visit_id,),
    )
    r = cur.fetchone()
    if not r:
        return None
    sample_date = r[4]
    sample_time = r[5]
    return {
        "visit_id": r[0],
        "site_id": r[1],
        "site_code": r[2],
        "waterbody_name": r[3],
        "sample_date": sample_date.isoformat() if sample_date else None,
        "sample_time": sample_time.strftime("%H:%M") if sample_time else None,
        "sample_code": r[6],
        "method_id": r[7],
        "method_name": r[8],
        "equipment_id": r[9],
        "equipment_code": r[10],
        "notes": r[11],
        "habitat_type": r[12],
    }


def _fmt_chem_display(val):
    if val is None:
        return None
    try:
        f = float(val)
    except (TypeError, ValueError):
        return str(val)
    if abs(f - round(f)) < 1e-9:
        return str(int(round(f)))
    text = f"{f:.4f}".rstrip("0").rstrip(".")
    return text


def _load_visit_chemistry(cur, visit_id):
    cur.execute(
        """
        SELECT c.chemical_id, m.name AS method_name, COALESCE(dc.code, c.source_data_condition) AS data_condition,
               c.air_temp_c, c.water_temp_c, c.dissolved_oxygen_ppm, c.dissolved_oxygen_pct,
               c.nitrate_ug_l, c.phosphate_mg_l, c.ph, c.turbidity_ntu,
               c.conductivity_us_cm, c.chloride_mg_l, c.detection_limit_note, c.created_at
        FROM chemical c
        LEFT JOIN lst_method m ON m.method_id = c.method_id
        LEFT JOIN data_condition dc ON dc.data_condition_id = c.data_condition_id
        WHERE c.visit_id = %s
        ORDER BY c.chemical_id
        """,
        (visit_id,),
    )
    rows = []
    cols = [
        "air_temp_c",
        "water_temp_c",
        "dissolved_oxygen_ppm",
        "dissolved_oxygen_pct",
        "nitrate_ug_l",
        "phosphate_mg_l",
        "ph",
        "turbidity_ntu",
        "conductivity_us_cm",
        "chloride_mg_l",
    ]
    for r in cur.fetchall():
        measured = []
        values = r[3:13]
        for key, val in zip(cols, values):
            if val is not None:
                measured.append(
                    {"key": key, "label": _CHEM_PARAM_LABELS[key], "value": _fmt_chem_display(val)}
                )
        created = r[14]
        rows.append(
            {
                "chemical_id": r[0],
                "method_name": r[1],
                "data_condition": r[2],
                "measured": measured,
                "detection_limit_note": r[13],
                "created_at": created.strftime("%Y-%m-%d") if created else None,
            }
        )
    return rows


def _load_visit_bacteria(cur, visit_id):
    cur.execute(
        """
        SELECT b.bacteria_id, COALESCE(dc.code, b.source_data_condition) AS data_condition,
               b.e_coli_mpn_100ml, b.total_coliform_mpn, b.detection_limit_note,
               b.holding_time_flag, b.holding_temp_flag, b.created_at
        FROM bacteria b
        LEFT JOIN data_condition dc ON dc.data_condition_id = b.data_condition_id
        WHERE b.visit_id = %s
        ORDER BY b.bacteria_id
        """,
        (visit_id,),
    )
    rows = []
    for r in cur.fetchall():
        created = r[7]
        rows.append(
            {
                "bacteria_id": r[0],
                "data_condition": r[1],
                "e_coli_mpn_100ml": r[2],
                "total_coliform_mpn": r[3],
                "detection_limit_note": r[4],
                "holding_time_flag": r[5],
                "holding_temp_flag": r[6],
                "created_at": created.strftime("%Y-%m-%d") if created else None,
            }
        )
    return rows


def _empty_chemical_form(overrides=None):
    form = {k: "" for k, _ in _CHEM_FORM_FIELDS}
    form.update(
        {
            "method_id": "",
            "data_condition_id": "",
            "detection_limit_note": "",
        }
    )
    if overrides:
        form.update({k: edit_flow.plain(v) for k, v in overrides.items()})
    return form


def _chemical_form_from_request():
    form = {
        "method_id": (request.form.get("method_id") or "").strip(),
        "data_condition_id": (request.form.get("data_condition_id") or "").strip(),
        "detection_limit_note": (request.form.get("detection_limit_note") or "").strip(),
    }
    for key, _ in _CHEM_FORM_FIELDS:
        form[key] = (request.form.get(key) or "").strip()
    return form


def _parse_chem_float(raw, label):
    if raw is None or str(raw).strip() == "":
        return None, None
    text = str(raw).strip()
    if re.search(r"[<>]", text):
        return None, f"{label}: censored or inequality values are not supported in this form."
    try:
        return float(text), None
    except ValueError:
        return None, f"Enter a valid number for {label}."


def _chem_qa_warnings(values):
    warnings = []
    for key, limit, msg in _CHEM_QA_THRESHOLDS:
        val = values.get(key)
        if val is not None and val > limit:
            warnings.append(msg)
    return warnings


def _chem_package_fingerprint(method_name, values):
    """Visit-scoped exact package fingerprint (method + rounded measurements)."""
    method = (method_name or "").strip() or None
    rounded = tuple(round_chem(values.get(f)) for f in CHEM_VALUE_FIELDS)
    return (method,) + rounded


def _method_name_by_id(methods, method_id):
    if method_id is None:
        return None
    for m in methods:
        if m["method_id"] == method_id:
            return m["name"]
    return None


def _validate_chemical_form(cur, form, methods):
    method_id, err = _parse_optional_int_id(form.get("method_id"), "method")
    if err:
        return err, None, []
    if method_id is not None:
        cur.execute("SELECT method_id FROM lst_method WHERE method_id = %s", (method_id,))
        if not cur.fetchone():
            return "Choose a valid method.", None, []

    data_condition_id, err = _parse_optional_int_id(
        form.get("data_condition_id"), "data condition"
    )
    if err:
        return err, None, []
    if data_condition_id is not None:
        cur.execute(
            "SELECT data_condition_id FROM data_condition WHERE data_condition_id = %s",
            (data_condition_id,),
        )
        if not cur.fetchone():
            return "Choose a valid data condition.", None, []

    values = {}
    for key, label in _CHEM_FORM_FIELDS:
        val, err = _parse_chem_float(form.get(key), label)
        if err:
            return err, None, []
        values[key] = val

    if all(v is None for v in values.values()):
        return "Enter at least one chemistry measurement.", None, []

    note = (form.get("detection_limit_note") or "").strip() or None
    if note and len(note) > 2000:
        return "Detection limit note is too long (maximum 2000 characters).", None, []

    # Soft range hints only — no invented hard rejects beyond parseability.
    qa_warnings = _chem_qa_warnings(values)
    method_name = _method_name_by_id(methods, method_id)

    return None, {
        "method_id": method_id,
        "method_name": method_name,
        "data_condition_id": data_condition_id,
        "detection_limit_note": note,
        "values": values,
        "fingerprint": _chem_package_fingerprint(method_name, values),
    }, qa_warnings


def _existing_chem_fingerprints(cur, visit_id, exclude_chemical_id=None):
    cur.execute(
        """
        SELECT c.chemical_id, m.name,
               c.air_temp_c, c.water_temp_c, c.nitrate_ug_l, c.phosphate_mg_l, c.ph,
               c.turbidity_ntu, c.dissolved_oxygen_ppm, c.dissolved_oxygen_pct,
               c.conductivity_us_cm, c.chloride_mg_l
        FROM chemical c
        LEFT JOIN lst_method m ON m.method_id = c.method_id
        WHERE c.visit_id = %s
        """,
        (visit_id,),
    )
    fps = {}
    for r in cur.fetchall():
        chemical_id = r[0]
        if exclude_chemical_id is not None and chemical_id == exclude_chemical_id:
            continue
        values = {
            "air_temp_c": float(r[2]) if r[2] is not None else None,
            "water_temp_c": float(r[3]) if r[3] is not None else None,
            "nitrate_ug_l": float(r[4]) if r[4] is not None else None,
            "phosphate_mg_l": float(r[5]) if r[5] is not None else None,
            "ph": float(r[6]) if r[6] is not None else None,
            "turbidity_ntu": float(r[7]) if r[7] is not None else None,
            "dissolved_oxygen_ppm": float(r[8]) if r[8] is not None else None,
            "dissolved_oxygen_pct": float(r[9]) if r[9] is not None else None,
            "conductivity_us_cm": float(r[10]) if r[10] is not None else None,
            "chloride_mg_l": float(r[11]) if r[11] is not None else None,
        }
        fps[chemical_id] = _chem_package_fingerprint(r[1], values)
    return fps


def _empty_bacteria_form(overrides=None):
    form = {
        "data_condition_id": "",
        "e_coli_mpn_100ml": "",
        "total_coliform_mpn": "",
        "detection_limit_note": "",
        "holding_time_flag": False,
        "holding_temp_flag": False,
    }
    if overrides:
        form.update(overrides)
    return form


def _bacteria_form_from_request():
    return {
        "data_condition_id": (request.form.get("data_condition_id") or "").strip(),
        "e_coli_mpn_100ml": (request.form.get("e_coli_mpn_100ml") or "").strip(),
        "total_coliform_mpn": (request.form.get("total_coliform_mpn") or "").strip(),
        "detection_limit_note": (request.form.get("detection_limit_note") or "").strip(),
        "holding_time_flag": request.form.get("holding_time_flag") == "1",
        "holding_temp_flag": request.form.get("holding_temp_flag") == "1",
    }


def _looks_censored_numeric(raw):
    if raw is None:
        return False
    text = str(raw).strip()
    if not text:
        return False
    if re.search(r"[<>]", text):
        return True
    # e.g. "GT 2419.6", "LT 1.0"
    if re.match(r"(?i)^(gt|lt|gte|lte)\b", text):
        return True
    return False


def _parse_optional_int_mpn(raw, label):
    if raw is None or str(raw).strip() == "":
        return None, None
    text = str(raw).strip()
    if _looks_censored_numeric(text):
        return None, (
            f"{label}: censored results such as >2419.6 or <1.0 are not supported yet. "
            "A storage policy still needs confirmation. Enter integer MPN values only."
        )
    try:
        # Allow "12" or "12.0" only; reject true decimals / non-numeric.
        f = float(text)
    except ValueError:
        return None, f"Enter a valid integer for {label}."
    if not f.is_integer():
        return None, f"{label} must be a whole number (integer MPN)."
    return int(f), None


def _validate_bacteria_form(cur, form):
    data_condition_id, err = _parse_optional_int_id(
        form.get("data_condition_id"), "data condition"
    )
    if err:
        return err, None
    if data_condition_id is not None:
        cur.execute(
            "SELECT data_condition_id FROM data_condition WHERE data_condition_id = %s",
            (data_condition_id,),
        )
        if not cur.fetchone():
            return "Choose a valid data condition.", None

    e_coli, err = _parse_optional_int_mpn(form.get("e_coli_mpn_100ml"), "E. coli")
    if err:
        return err, None
    total_coliform, err = _parse_optional_int_mpn(
        form.get("total_coliform_mpn"), "Total coliform"
    )
    if err:
        return err, None
    if e_coli is None and total_coliform is None:
        return "Enter E. coli and/or Total coliform.", None
    if e_coli is not None and e_coli < 0:
        return "E. coli cannot be negative.", None
    if total_coliform is not None and total_coliform < 0:
        return "Total coliform cannot be negative.", None

    note = (form.get("detection_limit_note") or "").strip() or None
    if note and len(note) > 2000:
        return "Detection limit note is too long (maximum 2000 characters).", None

    return None, {
        "data_condition_id": data_condition_id,
        "e_coli_mpn_100ml": e_coli,
        "total_coliform_mpn": total_coliform,
        "detection_limit_note": note,
        "holding_time_flag": bool(form.get("holding_time_flag")),
        "holding_temp_flag": bool(form.get("holding_temp_flag")),
    }


def _bacteria_duplicate_exists(cur, visit_id, parsed, exclude_bacteria_id=None):
    cur.execute(
        """
        SELECT bacteria_id
        FROM bacteria
        WHERE visit_id = %s
          AND e_coli_mpn_100ml IS NOT DISTINCT FROM %s
          AND total_coliform_mpn IS NOT DISTINCT FROM %s
          AND data_condition_id IS NOT DISTINCT FROM %s
          AND (%s::int IS NULL OR bacteria_id <> %s)
        LIMIT 1
        """,
        (
            visit_id,
            parsed["e_coli_mpn_100ml"],
            parsed["total_coliform_mpn"],
            parsed["data_condition_id"],
            exclude_bacteria_id,
            exclude_bacteria_id,
        ),
    )
    return cur.fetchone() is not None


@app.route("/visits/new", methods=["GET", "POST"])
def visit_new():
    """
    Staff form to create a sampling visit.
    NOTE: Write access is intentionally open in this milestone.
    """
    conn, err = get_db_or_503()
    if err:
        return render_template(
            "visit_form.html",
            **_visit_form_template_kwargs(
                _empty_visit_form(),
                [],
                [],
                [],
                mode="new",
                error="Service temporarily unavailable. Please try again in a moment.",
            ),
        ), 503

    try:
        cur = conn.cursor()
        sites = _load_visit_sites(cur)
        methods = _load_methods(cur)
        equipment = _load_equipment_options(cur)

        if request.method == "GET":
            form = _empty_visit_form()
            site_code = (request.args.get("site") or "").strip()
            if site_code:
                for s in sites:
                    if s["site_code"] == site_code:
                        form["site_id"] = str(s["site_id"])
                        break
            return render_template(
                "visit_form.html",
                **_visit_form_template_kwargs(
                    form, sites, methods, equipment, mode="new", error=None
                ),
            )

        form = _visit_form_from_request()

        def _form_error(msg):
            return render_template(
                "visit_form.html",
                **_visit_form_template_kwargs(
                    form, sites, methods, equipment, mode="new", error=msg
                ),
            ), 400

        val_err, parsed = _validate_visit_form(cur, form)
        if val_err:
            return _form_error(val_err)

        try:
            edit_flow.tag(cur)  # who added it, if they have saved an edit this session
            cur.execute(
                """
                INSERT INTO visit (
                    site_id, sample_date, sample_time, sample_code,
                    method_id, equipment_id, notes
                ) VALUES (%s, %s, %s, %s, %s, %s, %s)
                RETURNING visit_id
                """,
                (
                    parsed["site_id"],
                    parsed["sample_date"],
                    parsed["sample_time"],
                    parsed["sample_code"],
                    parsed["method_id"],
                    parsed["equipment_id"],
                    parsed["notes"],
                ),
            )
            visit_id = cur.fetchone()[0]
            conn.commit()
        except Exception:
            conn.rollback()
            return render_template(
                "visit_form.html",
                **_visit_form_template_kwargs(
                    form,
                    sites,
                    methods,
                    equipment,
                    mode="new",
                    error="Could not save visit right now. Please try again in a moment.",
                ),
            ), 500

        return redirect(url_for("visit_detail_page", visit_id=visit_id))
    finally:
        conn.close()


@app.route("/visits/<int:visit_id>")
def visit_detail_page(visit_id):
    conn, err = get_db_or_503()
    if err:
        return render_template(
            "visit_detail.html",
            visit=None,
            chemistry=[],
            bacteria=[],
            habitats=[],
            macro_summary=None,
            error="Service temporarily unavailable. Please try again in a moment.",
            notice=None,
        ), 503
    try:
        cur = conn.cursor()
        visit = _load_visit_header(cur, visit_id)
        if not visit:
            return render_template(
                "visit_detail.html",
                visit=None,
                chemistry=[],
                bacteria=[],
                habitats=[],
                macro_summary=None,
                error="Visit not found.",
                notice=None,
            ), 404
        chemistry = _load_visit_chemistry(cur, visit_id)
        bacteria = _load_visit_bacteria(cur, visit_id)
        habitats = _load_visit_habitats(cur, visit_id, visit.get("habitat_type"))
        macro_summary = _load_macro_summary(cur, visit_id)
        history = edit_flow.visit_history(cur, visit_id)
        review_notes = data_tools.load_visit_notes(cur, visit_id)
        note_choices = data_tools.note_targets(cur, visit_id) if review_notes is not None else []
        note_on = request.args.get("note_on", "")
        try:
            from dashboard.site_hub import visit_context
            cur.execute("SAVEPOINT visit_ctx")
            context = visit_context(cur, visit)
            cur.execute("RELEASE SAVEPOINT visit_ctx")
        except Exception:
            app.logger.exception("Visit context unavailable for %s", visit_id)
            try:
                cur.execute("ROLLBACK TO SAVEPOINT visit_ctx")
            except Exception:
                pass
            context = None
        notice = None
        if request.args.get("qa_warn") == "1":
            notice = (
                "Saved. One or more values exceed an existing StreamWatch review threshold. "
                "No automatic QA flags were created."
            )
        return render_template(
            "visit_detail.html",
            visit=visit,
            chemistry=chemistry,
            bacteria=bacteria,
            habitats=habitats,
            macro_summary=macro_summary,
            error=None,
            notice=notice,
            review_notes=review_notes,
            note_choices=note_choices,
            note_on=note_on if note_on in dict(note_choices) else "visit",
            context=context,
            history=history,
        )
    finally:
        conn.close()


@app.route("/visits/<int:visit_id>/edit", methods=["GET", "POST"])
def visit_edit(visit_id):
    """Staff form to edit an existing sampling visit in place."""
    conn, err = get_db_or_503()
    if err:
        return render_template(
            "visit_form.html",
            **_visit_form_template_kwargs(
                _empty_visit_form(),
                [],
                [],
                [],
                mode="edit",
                visit={"visit_id": visit_id},
                error="Service temporarily unavailable. Please try again in a moment.",
            ),
        ), 503

    try:
        cur = conn.cursor()
        header = _load_visit_header(cur, visit_id)
        if not header:
            return render_template(
                "visit_form.html",
                **_visit_form_template_kwargs(
                    _empty_visit_form(),
                    [],
                    [],
                    [],
                    mode="edit",
                    visit={"visit_id": visit_id},
                    error="Visit not found.",
                ),
            ), 404

        sites = _load_visit_sites(cur)
        methods = _load_methods(cur)
        equipment = _load_equipment_options(cur)

        if request.method == "GET":
            form = _empty_visit_form(
                {
                    "site_id": str(header["site_id"]),
                    "sample_date": header["sample_date"] or "",
                    "sample_time": header["sample_time"] or "",
                    "sample_code": header["sample_code"] or "",
                    "method_id": str(header["method_id"] or ""),
                    "equipment_id": str(header["equipment_id"] or ""),
                    "notes": header["notes"] or "",
                }
            )
            return render_template(
                "visit_form.html",
                **_visit_form_template_kwargs(
                    form,
                    sites,
                    methods,
                    equipment,
                    mode="edit",
                    visit=header,
                    error=None,
                ),
            )

        form = _visit_form_from_request()

        def _form_error(msg):
            return render_template(
                "visit_form.html",
                **_visit_form_template_kwargs(
                    form,
                    sites,
                    methods,
                    equipment,
                    mode="edit",
                    visit=header,
                    error=msg,
                ),
            ), 400

        val_err, parsed = _validate_visit_form(cur, form)
        if val_err:
            return _form_error(val_err)

        gate = edit_flow.review(
            cur, [], table="visit", record_id=visit_id, visit=header,
            proposed={k: parsed[k] for k in ("site_id", "sample_date", "sample_time", "sample_code",
                                             "method_id", "equipment_id", "notes")},
            action=url_for("visit_edit", visit_id=visit_id), title="Edit visit",
            back=url_for("visit_edit", visit_id=visit_id))
        if gate.response:
            return gate.response

        try:
            gate.save(cur)
            cur.execute(
                """
                UPDATE visit SET
                    site_id = %s,
                    sample_date = %s,
                    sample_time = %s,
                    sample_code = %s,
                    method_id = %s,
                    equipment_id = %s,
                    notes = %s,
                    updated_at = NOW()
                WHERE visit_id = %s
                """,
                (
                    parsed["site_id"],
                    parsed["sample_date"],
                    parsed["sample_time"],
                    parsed["sample_code"],
                    parsed["method_id"],
                    parsed["equipment_id"],
                    parsed["notes"],
                    visit_id,
                ),
            )
            if cur.rowcount != 1:
                conn.rollback()
                return _form_error("Visit not found.")
            change_id = edit_flow.last_change_id(cur, "visit", visit_id)
            conn.commit()
        except Exception:
            conn.rollback()
            return render_template(
                "visit_form.html",
                **_visit_form_template_kwargs(
                    form,
                    sites,
                    methods,
                    equipment,
                    mode="edit",
                    visit=header,
                    error="Could not save visit right now. Please try again in a moment.",
                ),
            ), 500

        return edit_flow.done(visit_id, "saved", change_id)
    finally:
        conn.close()


def _chemical_form_render(
    visit, form, methods, conditions, mode, chemical_id=None, error=None, qa_warnings=None, status=200
):
    return (
        render_template(
            "chemical_form.html",
            visit=visit,
            form=form,
            methods=methods,
            conditions=conditions,
            chem_fields=_CHEM_FORM_FIELDS,
            mode=mode,
            chemical_id=chemical_id,
            error=error,
            qa_warnings=qa_warnings or [],
        ),
        status,
    )


@app.route("/visits/<int:visit_id>/chemistry/new", methods=["GET", "POST"])
def chemical_new(visit_id):
    """Add a chemistry package to a visit. Multiple packages per visit are allowed."""
    conn, err = get_db_or_503()
    if err:
        return _chemical_form_render(
            {"visit_id": visit_id},
            _empty_chemical_form(),
            [],
            [],
            "new",
            error="Service temporarily unavailable. Please try again in a moment.",
            status=503,
        )[0], 503

    try:
        cur = conn.cursor()
        visit = _load_visit_header(cur, visit_id)
        if not visit:
            return _chemical_form_render(
                {"visit_id": visit_id},
                _empty_chemical_form(),
                [],
                [],
                "new",
                error="Visit not found.",
                status=404,
            )[0], 404

        methods = _load_methods(cur)
        conditions = _load_data_conditions(cur)

        if request.method == "GET":
            form = _empty_chemical_form()
            if visit.get("method_id"):
                form["method_id"] = str(visit["method_id"])
            return _chemical_form_render(
                visit, form, methods, conditions, "new", error=None
            )[0]

        form = _chemical_form_from_request()
        val_err, parsed, qa_warnings = _validate_chemical_form(cur, form, methods)
        if val_err:
            return _chemical_form_render(
                visit,
                form,
                methods,
                conditions,
                "new",
                error=val_err,
                qa_warnings=qa_warnings,
                status=400,
            )

        existing = _existing_chem_fingerprints(cur, visit_id)
        if parsed["fingerprint"] in existing.values():
            return _chemical_form_render(
                visit,
                form,
                methods,
                conditions,
                "new",
                error=(
                    "This chemistry package matches an existing package on this visit "
                    "(same method and measurements). Change a value or method, or return "
                    "to the visit without saving a duplicate."
                ),
                qa_warnings=qa_warnings,
                status=400,
            )

        cols = ["visit_id", "data_condition_id", "method_id", "detection_limit_note"]
        vals = [
            visit_id,
            parsed["data_condition_id"],
            parsed["method_id"],
            parsed["detection_limit_note"],
        ]
        for key in CHEM_VALUE_FIELDS:
            if parsed["values"].get(key) is not None:
                cols.append(key)
                vals.append(parsed["values"][key])

        try:
            edit_flow.tag(cur)  # who added it, if they have saved an edit this session
            cur.execute(
                "INSERT INTO chemical ("
                + ", ".join(cols)
                + ") VALUES ("
                + ", ".join(["%s"] * len(cols))
                + ") RETURNING chemical_id",
                vals,
            )
            cur.fetchone()
            conn.commit()
        except Exception:
            conn.rollback()
            return _chemical_form_render(
                visit,
                form,
                methods,
                conditions,
                "new",
                error="Could not save chemistry right now. Please try again in a moment.",
                qa_warnings=qa_warnings,
                status=500,
            )

        if qa_warnings:
            return redirect(
                url_for("visit_detail_page", visit_id=visit_id, qa_warn="1")
            )
        return redirect(url_for("visit_detail_page", visit_id=visit_id))
    finally:
        conn.close()


@app.route(
    "/visits/<int:visit_id>/chemistry/<int:chemical_id>/edit", methods=["GET", "POST"]
)
def chemical_edit(visit_id, chemical_id):
    conn, err = get_db_or_503()
    if err:
        return _chemical_form_render(
            {"visit_id": visit_id},
            _empty_chemical_form(),
            [],
            [],
            "edit",
            chemical_id=chemical_id,
            error="Service temporarily unavailable. Please try again in a moment.",
            status=503,
        )[0], 503

    try:
        cur = conn.cursor()
        visit = _load_visit_header(cur, visit_id)
        if not visit:
            abort(404)

        cur.execute(
            """
            SELECT chemical_id, method_id, data_condition_id, detection_limit_note,
                   air_temp_c, water_temp_c, dissolved_oxygen_ppm, dissolved_oxygen_pct,
                   nitrate_ug_l, phosphate_mg_l, ph, turbidity_ntu,
                   conductivity_us_cm, chloride_mg_l
            FROM chemical
            WHERE chemical_id = %s AND visit_id = %s
            """,
            (chemical_id, visit_id),
        )
        row = cur.fetchone()
        if not row:
            abort(404)

        methods = _load_methods(cur)
        conditions = _load_data_conditions(cur)

        if request.method == "GET":
            form = _empty_chemical_form(
                {
                    "method_id": row[1] or "",
                    "data_condition_id": row[2] or "",
                    "detection_limit_note": row[3] or "",
                    "air_temp_c": row[4],
                    "water_temp_c": row[5],
                    "dissolved_oxygen_ppm": row[6],
                    "dissolved_oxygen_pct": row[7],
                    "nitrate_ug_l": row[8],
                    "phosphate_mg_l": row[9],
                    "ph": row[10],
                    "turbidity_ntu": row[11],
                    "conductivity_us_cm": row[12],
                    "chloride_mg_l": row[13],
                }
            )
            vals = {}
            for key, _ in _CHEM_FORM_FIELDS:
                raw = form.get(key)
                if raw not in ("", None):
                    try:
                        vals[key] = float(raw)
                    except ValueError:
                        vals[key] = None
                else:
                    vals[key] = None
            return _chemical_form_render(
                visit,
                form,
                methods,
                conditions,
                "edit",
                chemical_id=chemical_id,
                qa_warnings=_chem_qa_warnings(vals),
            )[0]

        form = _chemical_form_from_request()
        val_err, parsed, qa_warnings = _validate_chemical_form(cur, form, methods)
        if val_err:
            return _chemical_form_render(
                visit,
                form,
                methods,
                conditions,
                "edit",
                chemical_id=chemical_id,
                error=val_err,
                qa_warnings=qa_warnings,
                status=400,
            )

        existing = _existing_chem_fingerprints(
            cur, visit_id, exclude_chemical_id=chemical_id
        )
        if parsed["fingerprint"] in existing.values():
            return _chemical_form_render(
                visit,
                form,
                methods,
                conditions,
                "edit",
                chemical_id=chemical_id,
                error=(
                    "This chemistry package matches another package on this visit "
                    "(same method and measurements). Change a value or method before saving."
                ),
                qa_warnings=qa_warnings,
                status=400,
            )

        gate = edit_flow.review(
            cur, conditions, table="chemical", record_id=chemical_id, visit=visit,
            proposed={"method_id": parsed["method_id"], "data_condition_id": parsed["data_condition_id"],
                      "detection_limit_note": parsed["detection_limit_note"], **parsed["values"]},
            action=url_for("chemical_edit", visit_id=visit_id, chemical_id=chemical_id),
            title="Edit chemistry", back=url_for("chemical_edit", visit_id=visit_id, chemical_id=chemical_id))
        if gate.response:
            return gate.response

        try:
            gate.save(cur)
            cur.execute(
                """
                UPDATE chemical SET
                    method_id = %s,
                    data_condition_id = %s,
                    detection_limit_note = %s,
                    air_temp_c = %s,
                    water_temp_c = %s,
                    dissolved_oxygen_ppm = %s,
                    dissolved_oxygen_pct = %s,
                    nitrate_ug_l = %s,
                    phosphate_mg_l = %s,
                    ph = %s,
                    turbidity_ntu = %s,
                    conductivity_us_cm = %s,
                    chloride_mg_l = %s
                WHERE chemical_id = %s AND visit_id = %s
                """,
                (
                    parsed["method_id"],
                    parsed["data_condition_id"],
                    parsed["detection_limit_note"],
                    parsed["values"]["air_temp_c"],
                    parsed["values"]["water_temp_c"],
                    parsed["values"]["dissolved_oxygen_ppm"],
                    parsed["values"]["dissolved_oxygen_pct"],
                    parsed["values"]["nitrate_ug_l"],
                    parsed["values"]["phosphate_mg_l"],
                    parsed["values"]["ph"],
                    parsed["values"]["turbidity_ntu"],
                    parsed["values"]["conductivity_us_cm"],
                    parsed["values"]["chloride_mg_l"],
                    chemical_id,
                    visit_id,
                ),
            )
            if cur.rowcount != 1:
                conn.rollback()
                abort(404)
            change_id = edit_flow.last_change_id(cur, "chemical", chemical_id)
            conn.commit()
        except Exception:
            conn.rollback()
            return _chemical_form_render(
                visit,
                form,
                methods,
                conditions,
                "edit",
                chemical_id=chemical_id,
                error="Could not save chemistry right now. Please try again in a moment.",
                qa_warnings=qa_warnings,
                status=500,
            )

        if qa_warnings:
            return edit_flow.done(visit_id, "saved", change_id, qa_warn="1")
        return edit_flow.done(visit_id, "saved", change_id)
    finally:
        conn.close()


def _bacteria_form_render(
    visit, form, conditions, mode, bacteria_id=None, error=None, status=200
):
    return (
        render_template(
            "bacteria_form.html",
            visit=visit,
            form=form,
            conditions=conditions,
            mode=mode,
            bacteria_id=bacteria_id,
            error=error,
        ),
        status,
    )


@app.route("/visits/<int:visit_id>/bacteria/new", methods=["GET", "POST"])
def bacteria_new(visit_id):
    conn, err = get_db_or_503()
    if err:
        return _bacteria_form_render(
            {"visit_id": visit_id},
            _empty_bacteria_form(),
            [],
            "new",
            error="Service temporarily unavailable. Please try again in a moment.",
            status=503,
        )[0], 503

    try:
        cur = conn.cursor()
        visit = _load_visit_header(cur, visit_id)
        if not visit:
            return _bacteria_form_render(
                {"visit_id": visit_id},
                _empty_bacteria_form(),
                [],
                "new",
                error="Visit not found.",
                status=404,
            )[0], 404

        conditions = _load_data_conditions(cur)

        if request.method == "GET":
            return _bacteria_form_render(
                visit, _empty_bacteria_form(), conditions, "new"
            )[0]

        form = _bacteria_form_from_request()
        val_err, parsed = _validate_bacteria_form(cur, form)
        if val_err:
            return _bacteria_form_render(
                visit, form, conditions, "new", error=val_err, status=400
            )

        if _bacteria_duplicate_exists(cur, visit_id, parsed):
            return _bacteria_form_render(
                visit,
                form,
                conditions,
                "new",
                error=(
                    "A bacteria result with the same E. coli, total coliform, and data "
                    "condition already exists on this visit. Change a value before saving."
                ),
                status=400,
            )

        try:
            edit_flow.tag(cur)  # who added it, if they have saved an edit this session
            cur.execute(
                """
                INSERT INTO bacteria (
                    visit_id, data_condition_id, e_coli_mpn_100ml, total_coliform_mpn,
                    detection_limit_note, holding_time_flag, holding_temp_flag
                ) VALUES (%s, %s, %s, %s, %s, %s, %s)
                RETURNING bacteria_id
                """,
                (
                    visit_id,
                    parsed["data_condition_id"],
                    parsed["e_coli_mpn_100ml"],
                    parsed["total_coliform_mpn"],
                    parsed["detection_limit_note"],
                    parsed["holding_time_flag"],
                    parsed["holding_temp_flag"],
                ),
            )
            cur.fetchone()
            conn.commit()
        except Exception:
            conn.rollback()
            return _bacteria_form_render(
                visit,
                form,
                conditions,
                "new",
                error="Could not save bacteria result right now. Please try again in a moment.",
                status=500,
            )

        return redirect(url_for("visit_detail_page", visit_id=visit_id))
    finally:
        conn.close()


@app.route(
    "/visits/<int:visit_id>/bacteria/<int:bacteria_id>/edit", methods=["GET", "POST"]
)
def bacteria_edit(visit_id, bacteria_id):
    conn, err = get_db_or_503()
    if err:
        return _bacteria_form_render(
            {"visit_id": visit_id},
            _empty_bacteria_form(),
            [],
            "edit",
            bacteria_id=bacteria_id,
            error="Service temporarily unavailable. Please try again in a moment.",
            status=503,
        )[0], 503

    try:
        cur = conn.cursor()
        visit = _load_visit_header(cur, visit_id)
        if not visit:
            abort(404)

        cur.execute(
            """
            SELECT bacteria_id, data_condition_id, e_coli_mpn_100ml, total_coliform_mpn,
                   detection_limit_note, holding_time_flag, holding_temp_flag
            FROM bacteria
            WHERE bacteria_id = %s AND visit_id = %s
            """,
            (bacteria_id, visit_id),
        )
        row = cur.fetchone()
        if not row:
            abort(404)

        conditions = _load_data_conditions(cur)

        if request.method == "GET":
            form = _empty_bacteria_form(
                {
                    "data_condition_id": str(row[1] or ""),
                    "e_coli_mpn_100ml": "" if row[2] is None else str(row[2]),
                    "total_coliform_mpn": "" if row[3] is None else str(row[3]),
                    "detection_limit_note": row[4] or "",
                    "holding_time_flag": bool(row[5]),
                    "holding_temp_flag": bool(row[6]),
                }
            )
            return _bacteria_form_render(
                visit, form, conditions, "edit", bacteria_id=bacteria_id
            )[0]

        form = _bacteria_form_from_request()
        val_err, parsed = _validate_bacteria_form(cur, form)
        if val_err:
            return _bacteria_form_render(
                visit,
                form,
                conditions,
                "edit",
                bacteria_id=bacteria_id,
                error=val_err,
                status=400,
            )

        if _bacteria_duplicate_exists(
            cur, visit_id, parsed, exclude_bacteria_id=bacteria_id
        ):
            return _bacteria_form_render(
                visit,
                form,
                conditions,
                "edit",
                bacteria_id=bacteria_id,
                error=(
                    "Another bacteria result on this visit already has the same E. coli, "
                    "total coliform, and data condition. Change a value before saving."
                ),
                status=400,
            )

        gate = edit_flow.review(
            cur, conditions, table="bacteria", record_id=bacteria_id, visit=visit,
            proposed={k: parsed[k] for k in ("data_condition_id", "e_coli_mpn_100ml", "total_coliform_mpn",
                                             "detection_limit_note", "holding_time_flag", "holding_temp_flag")},
            action=url_for("bacteria_edit", visit_id=visit_id, bacteria_id=bacteria_id),
            title="Edit bacteria result", back=url_for("bacteria_edit", visit_id=visit_id, bacteria_id=bacteria_id))
        if gate.response:
            return gate.response

        try:
            gate.save(cur)
            cur.execute(
                """
                UPDATE bacteria SET
                    data_condition_id = %s,
                    e_coli_mpn_100ml = %s,
                    total_coliform_mpn = %s,
                    detection_limit_note = %s,
                    holding_time_flag = %s,
                    holding_temp_flag = %s
                WHERE bacteria_id = %s AND visit_id = %s
                """,
                (
                    parsed["data_condition_id"],
                    parsed["e_coli_mpn_100ml"],
                    parsed["total_coliform_mpn"],
                    parsed["detection_limit_note"],
                    parsed["holding_time_flag"],
                    parsed["holding_temp_flag"],
                    bacteria_id,
                    visit_id,
                ),
            )
            if cur.rowcount != 1:
                conn.rollback()
                abort(404)
            change_id = edit_flow.last_change_id(cur, "bacteria", bacteria_id)
            conn.commit()
        except Exception:
            conn.rollback()
            return _bacteria_form_render(
                visit,
                form,
                conditions,
                "edit",
                bacteria_id=bacteria_id,
                error="Could not save bacteria result right now. Please try again in a moment.",
                status=500,
            )

        return edit_flow.done(visit_id, "saved", change_id)
    finally:
        conn.close()


# —— Habitat assessment + Macroinvertebrate counts ——

_HABITAT_SHARED_FIELDS = [
    ("epifaunal_substrate", "Epifaunal substrate", "general"),
    ("sediment_deposition", "Sediment deposition", "general"),
    ("channel_flow_status", "Channel flow status", "general"),
    ("channel_alteration", "Channel alteration", "general"),
    ("bank_stability_left", "Bank stability — left", "bank"),
    ("bank_stability_right", "Bank stability — right", "bank"),
    ("bank_veg_protection_left", "Bank vegetative protection — left", "bank"),
    ("bank_veg_protection_right", "Bank vegetative protection — right", "bank"),
    ("riparian_zone_left", "Riparian / vegetative zone — left", "bank"),
    ("riparian_zone_right", "Riparian / vegetative zone — right", "bank"),
]

_HABITAT_HIGH_FIELDS = [
    ("embeddedness", "Embeddedness", "general"),
    ("velocity_depth", "Velocity / depth combination", "general"),
    ("freq_riffles", "Frequency of riffles", "general"),
]

_HABITAT_LOW_FIELDS = [
    ("pool_substrate", "Pool substrate characterization", "general"),
    ("pool_variability", "Pool variability", "general"),
    ("channel_sinuosity", "Channel sinuosity", "general"),
]

_HABITAT_ALL_METRIC_KEYS = [
    f[0] for f in (_HABITAT_SHARED_FIELDS + _HABITAT_HIGH_FIELDS + _HABITAT_LOW_FIELDS)
]
edit_flow.LABELS.update({k: label for k, label, _kd in _HABITAT_SHARED_FIELDS + _HABITAT_HIGH_FIELDS + _HABITAT_LOW_FIELDS})


def _habitat_gradient_mode(habitat_type):
    """Return 'high', 'low', or None when habitat entry is not supported."""
    if habitat_type == "High Gradient":
        return "high"
    if habitat_type == "Low Gradient":
        return "low"
    return None


def _habitat_entry_block_message(habitat_type):
    """Staff-facing explanation when habitat assessment entry cannot proceed."""
    if not habitat_type:
        return (
            "This site does not have a habitat type recorded yet. Habitat assessment "
            "entry is available only after the site is classified as High Gradient or "
            "Low Gradient on the Site page. Canal and Lake scoring models are not "
            "enabled yet."
        )
    return (
        f"This site's habitat type is “{habitat_type}”. Habitat assessment forms are "
        "currently defined only for High Gradient and Low Gradient sites. Canal and "
        "Lake scoring models are not enabled yet."
    )


def _habitat_fields_for_mode(mode):
    if mode == "high":
        return _HABITAT_SHARED_FIELDS + _HABITAT_HIGH_FIELDS
    if mode == "low":
        return _HABITAT_SHARED_FIELDS + _HABITAT_LOW_FIELDS
    return []


def _habitat_component_total(values, mode):
    total = 0
    any_val = False
    for key, _label, _kind in _habitat_fields_for_mode(mode):
        v = values.get(key)
        if v is not None:
            total += int(v)
            any_val = True
    return total if any_val else None


def _empty_habitat_form(overrides=None):
    form = {"data_condition_id": ""}
    for key in _HABITAT_ALL_METRIC_KEYS:
        form[key] = ""
    if overrides:
        for k, v in overrides.items():
            form[k] = "" if v is None else str(v)
    return form


def _habitat_form_from_request():
    form = {"data_condition_id": (request.form.get("data_condition_id") or "").strip()}
    for key in _HABITAT_ALL_METRIC_KEYS:
        form[key] = (request.form.get(key) or "").strip()
    return form


def _parse_optional_habitat_int(raw, label):
    if raw is None or str(raw).strip() == "":
        return None, None
    text = str(raw).strip()
    try:
        val = int(float(text))
    except ValueError:
        return None, f"Enter a whole number for {label}."
    if float(text) != val:
        return None, f"{label} must be a whole number."
    return val, None


def _habitat_domain_warnings(values, fields):
    warnings = []
    for key, label, kind in fields:
        v = values.get(key)
        if v is None:
            continue
        if kind == "bank":
            if v < 0 or v > 10:
                warnings.append(
                    f"{label}: {v} is outside the historically observed 0–10 range for bank/riparian components."
                )
        else:
            if v < 0 or v > 20:
                warnings.append(
                    f"{label}: {v} is outside the historically observed 0–20 range for RBP habitat components."
                )
    return warnings


def _validate_habitat_form(cur, form, mode):
    if mode not in ("high", "low"):
        return (
            "Habitat scoring is not yet defined for this site's habitat type.",
            None,
            [],
        )

    data_condition_id, err = _parse_optional_int_id(
        form.get("data_condition_id"), "data condition"
    )
    if err:
        return err, None, []
    if data_condition_id is not None:
        cur.execute(
            "SELECT data_condition_id FROM data_condition WHERE data_condition_id = %s",
            (data_condition_id,),
        )
        if not cur.fetchone():
            return "Choose a valid data condition.", None, []

    fields = _habitat_fields_for_mode(mode)
    values = {k: None for k in _HABITAT_ALL_METRIC_KEYS}
    for key, label, _kind in fields:
        val, err = _parse_optional_habitat_int(form.get(key), label)
        if err:
            return err, None, []
        values[key] = val

    if all(values.get(k) is None for k, _l, _kd in fields):
        return "Enter at least one habitat component score.", None, []

    warnings = _habitat_domain_warnings(values, fields)
    return None, {
        "data_condition_id": data_condition_id,
        "values": values,
        "component_total": _habitat_component_total(values, mode),
    }, warnings


def _load_visit_habitats(cur, visit_id, habitat_type):
    mode = _habitat_gradient_mode(habitat_type)
    fields = _habitat_fields_for_mode(mode) if mode else (
        _HABITAT_SHARED_FIELDS + _HABITAT_HIGH_FIELDS + _HABITAT_LOW_FIELDS
    )
    cols = [f[0] for f in fields]
    cur.execute(
        """
        SELECT h.habitat_id, COALESCE(dc.code, h.source_data_condition) AS data_condition,
               h.epifaunal_substrate, h.sediment_deposition, h.channel_flow_status,
               h.channel_alteration, h.bank_stability_left, h.bank_stability_right,
               h.bank_veg_protection_left, h.bank_veg_protection_right,
               h.riparian_zone_left, h.riparian_zone_right,
               h.embeddedness, h.velocity_depth, h.freq_riffles,
               h.pool_substrate, h.pool_variability, h.channel_sinuosity
        FROM habitat_assessment h
        LEFT JOIN data_condition dc ON dc.data_condition_id = h.data_condition_id
        WHERE h.visit_id = %s
        ORDER BY h.habitat_id
        """,
        (visit_id,),
    )
    col_index = {
        "epifaunal_substrate": 2,
        "sediment_deposition": 3,
        "channel_flow_status": 4,
        "channel_alteration": 5,
        "bank_stability_left": 6,
        "bank_stability_right": 7,
        "bank_veg_protection_left": 8,
        "bank_veg_protection_right": 9,
        "riparian_zone_left": 10,
        "riparian_zone_right": 11,
        "embeddedness": 12,
        "velocity_depth": 13,
        "freq_riffles": 14,
        "pool_substrate": 15,
        "pool_variability": 16,
        "channel_sinuosity": 17,
    }
    rows = []
    for r in cur.fetchall():
        measured = []
        values = {}
        for key, label, _kind in fields:
            val = r[col_index[key]]
            values[key] = val
            if val is not None:
                measured.append({"key": key, "label": label, "value": val})
        rows.append(
            {
                "habitat_id": r[0],
                "data_condition": r[1],
                "measured": measured,
                "component_total": _habitat_component_total(values, mode) if mode else sum(
                    v for v in values.values() if v is not None
                )
                or None,
                "gradient_mode": mode,
            }
        )
    return rows


def _load_habitat_row(cur, visit_id, habitat_id):
    cur.execute(
        """
        SELECT habitat_id, data_condition_id,
               epifaunal_substrate, sediment_deposition, channel_flow_status,
               channel_alteration, bank_stability_left, bank_stability_right,
               bank_veg_protection_left, bank_veg_protection_right,
               riparian_zone_left, riparian_zone_right,
               embeddedness, velocity_depth, freq_riffles,
               pool_substrate, pool_variability, channel_sinuosity
        FROM habitat_assessment
        WHERE habitat_id = %s AND visit_id = %s
        """,
        (habitat_id, visit_id),
    )
    r = cur.fetchone()
    if not r:
        return None
    keys = [
        "habitat_id",
        "data_condition_id",
        "epifaunal_substrate",
        "sediment_deposition",
        "channel_flow_status",
        "channel_alteration",
        "bank_stability_left",
        "bank_stability_right",
        "bank_veg_protection_left",
        "bank_veg_protection_right",
        "riparian_zone_left",
        "riparian_zone_right",
        "embeddedness",
        "velocity_depth",
        "freq_riffles",
        "pool_substrate",
        "pool_variability",
        "channel_sinuosity",
    ]
    return dict(zip(keys, r))


def _habitat_form_render(
    visit,
    form,
    conditions,
    mode,
    gradient_mode,
    habitat_id=None,
    error=None,
    warnings=None,
    entry_blocked=False,
    block_message=None,
    status=200,
):
    fields = _habitat_fields_for_mode(gradient_mode) if gradient_mode else []
    values = {}
    for key, _l, _k in fields:
        raw = form.get(key)
        if raw not in ("", None):
            try:
                values[key] = int(float(raw))
            except ValueError:
                values[key] = None
        else:
            values[key] = None
    component_total = (
        _habitat_component_total(values, gradient_mode) if gradient_mode else None
    )
    return (
        render_template(
            "habitat_form.html",
            visit=visit,
            form=form,
            conditions=conditions,
            mode=mode,
            habitat_id=habitat_id,
            gradient_mode=gradient_mode,
            shared_fields=_HABITAT_SHARED_FIELDS,
            high_fields=_HABITAT_HIGH_FIELDS if gradient_mode == "high" else [],
            low_fields=_HABITAT_LOW_FIELDS if gradient_mode == "low" else [],
            component_total=component_total,
            error=error,
            warnings=warnings or [],
            entry_blocked=entry_blocked,
            block_message=block_message,
        ),
        status,
    )


def _load_macro_summary(cur, visit_id):
    cur.execute(
        """
        SELECT
            COALESCE(SUM(amount), 0),
            COUNT(*),
            COALESCE(SUM(CASE WHEN exclude THEN 1 ELSE 0 END), 0),
            COALESCE(SUM(CASE WHEN NOT exclude THEN amount ELSE 0 END), 0)
        FROM bug_count
        WHERE visit_id = %s
        """,
        (visit_id,),
    )
    total, taxa, excluded, scoring_total = cur.fetchone()
    cur.execute(
        """
        SELECT total_organisms, total_taxa, hgmi_genus, hgmi_family, hgmi_rating,
               njis_score, njis_rating, hbi, fbi, dominant_taxon, pct_dominance,
               cpmi_score, cpmi_rating
        FROM macro_analysis
        WHERE visit_id = %s
        """,
        (visit_id,),
    )
    m = cur.fetchone()
    scores = None
    if m:
        scores = {
            "total_organisms": m[0],
            "total_taxa": m[1],
            "hgmi_genus": float(m[2]) if m[2] is not None else None,
            "hgmi_family": float(m[3]) if m[3] is not None else None,
            "hgmi_rating": m[4],
            "njis_score": float(m[5]) if m[5] is not None else None,
            "njis_rating": m[6],
            "hbi": float(m[7]) if m[7] is not None else None,
            "fbi": float(m[8]) if m[8] is not None else None,
            "dominant_taxon": m[9],
            "pct_dominance": float(m[10]) if m[10] is not None else None,
            "cpmi_score": float(m[11]) if m[11] is not None else None,
            "cpmi_rating": m[12],
        }
    return {
        "has_counts": taxa > 0,
        "total_organisms": int(total or 0),
        "taxa_count": int(taxa or 0),
        "excluded_count": int(excluded or 0),
        "scoring_organisms": int(scoring_total or 0),
        "scores": scores,
    }


def _load_bug_counts(cur, visit_id):
    cur.execute(
        """
        SELECT bc.bug_count_id, bc.bug_id, bl.bug_code, bl.family, bl.genus_species,
               bc.amount, bc.exclude
        FROM bug_count bc
        JOIN bug_list bl ON bl.bug_id = bc.bug_id
        WHERE bc.visit_id = %s
        ORDER BY bl.family, bl.genus_species NULLS LAST, bl.bug_code, bc.bug_count_id
        """,
        (visit_id,),
    )
    return [
        {
            "bug_count_id": r[0],
            "bug_id": r[1],
            "bug_code": r[2],
            "family": r[3],
            "genus_species": r[4],
            "amount": r[5],
            "exclude": bool(r[6]),
            "label": _taxon_label(r[3], r[4], r[2]),
        }
        for r in cur.fetchall()
    ]


def _taxon_label(family, genus_species, bug_code):
    parts = [family or "Unknown family"]
    if genus_species:
        parts.append(genus_species)
    if bug_code:
        parts.append(f"[{bug_code}]")
    return " — ".join(parts)


def _load_bug_list_options(cur):
    cur.execute(
        """
        SELECT bug_id, bug_code, family, genus_species
        FROM bug_list
        ORDER BY family, genus_species NULLS LAST, bug_code, bug_id
        """
    )
    return [
        {
            "bug_id": r[0],
            "bug_code": r[1],
            "family": r[2],
            "genus_species": r[3],
            "label": _taxon_label(r[2], r[3], r[1]),
        }
        for r in cur.fetchall()
    ]


def _empty_taxon_form(overrides=None):
    form = {"bug_id": "", "amount": "", "exclude": False}
    if overrides:
        form.update(overrides)
    return form


def _taxon_form_from_request():
    return {
        "bug_id": (request.form.get("bug_id") or "").strip(),
        "amount": (request.form.get("amount") or "").strip(),
        "exclude": request.form.get("exclude") == "1",
    }


def _validate_taxon_form(cur, form):
    bug_id, err = _parse_optional_int_id(form.get("bug_id"), "taxon")
    if err or bug_id is None:
        return "Choose a taxon from the list.", None
    cur.execute("SELECT bug_id FROM bug_list WHERE bug_id = %s", (bug_id,))
    if not cur.fetchone():
        return "Choose a taxon from the list.", None

    amount_raw = (form.get("amount") or "").strip()
    if not amount_raw:
        return "Enter a count of at least 1.", None
    try:
        amount = int(float(amount_raw))
    except ValueError:
        return "Count must be a whole number.", None
    if float(amount_raw) != amount or amount < 1:
        return "Count must be an integer of at least 1.", None

    return None, {
        "bug_id": bug_id,
        "amount": amount,
        "exclude": bool(form.get("exclude")),
    }


def _bug_count_exists(cur, visit_id, bug_id, exclude_bug_count_id=None):
    cur.execute(
        """
        SELECT bug_count_id FROM bug_count
        WHERE visit_id = %s AND bug_id = %s
          AND (%s::int IS NULL OR bug_count_id <> %s)
        LIMIT 1
        """,
        (visit_id, bug_id, exclude_bug_count_id, exclude_bug_count_id),
    )
    return cur.fetchone() is not None


def macro_auto_recalc_enabled() -> bool:
    return (os.getenv("MACRO_AUTO_RECALC") or "").strip().lower() in {"1", "true", "yes", "on"}


def _recalc_visit_macro(conn, visit_id):
    """Recalculate macro_analysis for one visit after a taxon edit.

    Off by default. Stored scores come from the reviewed All StreamWatch Data
    workbook, while etl.biological_indices is a simplified, unvalidated
    calculation that would overwrite them (or delete them on visits that have
    scores but no taxon counts). Set MACRO_AUTO_RECALC=true only once the
    formulas match BugCountsInfo and have been checked against Watershed scores.
    """
    if not macro_auto_recalc_enabled():
        return False
    return calculate_visit_indices(conn, visit_id, clear_if_empty=True)


@app.route("/visits/<int:visit_id>/habitat/new", methods=["GET", "POST"])
def habitat_new(visit_id):
    conn, err = get_db_or_503()
    if err:
        return _habitat_form_render(
            {"visit_id": visit_id},
            _empty_habitat_form(),
            [],
            "new",
            None,
            error="Service temporarily unavailable. Please try again in a moment.",
            entry_blocked=True,
            status=503,
        )[0], 503

    try:
        cur = conn.cursor()
        visit = _load_visit_header(cur, visit_id)
        if not visit:
            return _habitat_form_render(
                {"visit_id": visit_id},
                _empty_habitat_form(),
                [],
                "new",
                None,
                error="Visit not found.",
                entry_blocked=True,
                status=404,
            )[0], 404

        conditions = _load_data_conditions(cur)
        gradient_mode = _habitat_gradient_mode(visit.get("habitat_type"))
        blocked = gradient_mode is None
        block_message = None
        if blocked:
            block_message = _habitat_entry_block_message(visit.get("habitat_type"))

        if request.method == "GET":
            return _habitat_form_render(
                visit,
                _empty_habitat_form(),
                conditions,
                "new",
                gradient_mode,
                entry_blocked=blocked,
                block_message=block_message,
            )[0]

        if blocked:
            return _habitat_form_render(
                visit,
                _habitat_form_from_request(),
                conditions,
                "new",
                gradient_mode,
                error=block_message,
                entry_blocked=True,
                block_message=block_message,
                status=400,
            )

        form = _habitat_form_from_request()
        val_err, parsed, warnings = _validate_habitat_form(cur, form, gradient_mode)
        if val_err:
            return _habitat_form_render(
                visit,
                form,
                conditions,
                "new",
                gradient_mode,
                error=val_err,
                warnings=warnings,
                status=400,
            )

        cols = ["visit_id", "data_condition_id"]
        vals = [visit_id, parsed["data_condition_id"]]
        for key, _l, _k in _habitat_fields_for_mode(gradient_mode):
            if parsed["values"].get(key) is not None:
                cols.append(key)
                vals.append(parsed["values"][key])

        try:
            edit_flow.tag(cur)  # who added it, if they have saved an edit this session
            cur.execute(
                "INSERT INTO habitat_assessment ("
                + ", ".join(cols)
                + ") VALUES ("
                + ", ".join(["%s"] * len(cols))
                + ") RETURNING habitat_id",
                vals,
            )
            cur.fetchone()
            conn.commit()
        except Exception:
            conn.rollback()
            return _habitat_form_render(
                visit,
                form,
                conditions,
                "new",
                gradient_mode,
                error="Could not save habitat assessment right now. Please try again in a moment.",
                warnings=warnings,
                status=500,
            )

        return redirect(url_for("visit_detail_page", visit_id=visit_id))
    finally:
        conn.close()


@app.route(
    "/visits/<int:visit_id>/habitat/<int:habitat_id>/edit", methods=["GET", "POST"]
)
def habitat_edit(visit_id, habitat_id):
    conn, err = get_db_or_503()
    if err:
        return _habitat_form_render(
            {"visit_id": visit_id},
            _empty_habitat_form(),
            [],
            "edit",
            None,
            habitat_id=habitat_id,
            error="Service temporarily unavailable. Please try again in a moment.",
            entry_blocked=True,
            status=503,
        )[0], 503

    try:
        cur = conn.cursor()
        visit = _load_visit_header(cur, visit_id)
        if not visit:
            abort(404)
        row = _load_habitat_row(cur, visit_id, habitat_id)
        if not row:
            abort(404)

        conditions = _load_data_conditions(cur)
        gradient_mode = _habitat_gradient_mode(visit.get("habitat_type"))
        blocked = gradient_mode is None
        block_message = _habitat_entry_block_message(visit.get("habitat_type")) if blocked else None

        if request.method == "GET":
            form = _empty_habitat_form(
                {
                    "data_condition_id": row["data_condition_id"] or "",
                    **{k: row[k] for k in _HABITAT_ALL_METRIC_KEYS},
                }
            )
            fields = _habitat_fields_for_mode(gradient_mode) if gradient_mode else []
            values = {k: row[k] for k, _l, _kd in fields} if fields else {}
            warnings = (
                _habitat_domain_warnings(values, fields) if fields else []
            )
            return _habitat_form_render(
                visit,
                form,
                conditions,
                "edit",
                gradient_mode,
                habitat_id=habitat_id,
                warnings=warnings,
                entry_blocked=blocked,
                block_message=block_message,
            )[0]

        if blocked:
            return _habitat_form_render(
                visit,
                _habitat_form_from_request(),
                conditions,
                "edit",
                gradient_mode,
                habitat_id=habitat_id,
                error=block_message,
                entry_blocked=True,
                block_message=block_message,
                status=400,
            )

        form = _habitat_form_from_request()
        val_err, parsed, warnings = _validate_habitat_form(cur, form, gradient_mode)
        if val_err:
            return _habitat_form_render(
                visit,
                form,
                conditions,
                "edit",
                gradient_mode,
                habitat_id=habitat_id,
                error=val_err,
                warnings=warnings,
                status=400,
            )

        # Clear gradient-irrelevant metrics on save so hidden fields do not linger.
        set_parts = ["data_condition_id = %s"]
        vals = [parsed["data_condition_id"]]
        for key in _HABITAT_ALL_METRIC_KEYS:
            set_parts.append(f"{key} = %s")
            if any(key == f[0] for f in _habitat_fields_for_mode(gradient_mode)):
                vals.append(parsed["values"].get(key))
            else:
                vals.append(None)
        proposed = dict(zip([p.split(" = ")[0] for p in set_parts], vals))
        gate = edit_flow.review(
            cur, conditions, table="habitat_assessment", record_id=habitat_id, visit=visit, proposed=proposed,
            action=url_for("habitat_edit", visit_id=visit_id, habitat_id=habitat_id),
            title="Edit habitat assessment", back=url_for("habitat_edit", visit_id=visit_id, habitat_id=habitat_id))
        if gate.response:
            return gate.response
        vals.extend([habitat_id, visit_id])

        try:
            gate.save(cur)
            cur.execute(
                "UPDATE habitat_assessment SET "
                + ", ".join(set_parts)
                + " WHERE habitat_id = %s AND visit_id = %s",
                vals,
            )
            if cur.rowcount != 1:
                conn.rollback()
                abort(404)
            change_id = edit_flow.last_change_id(cur, "habitat_assessment", habitat_id)
            conn.commit()
        except Exception:
            conn.rollback()
            return _habitat_form_render(
                visit,
                form,
                conditions,
                "edit",
                gradient_mode,
                habitat_id=habitat_id,
                error="Could not save habitat assessment right now. Please try again in a moment.",
                warnings=warnings,
                status=500,
            )

        return edit_flow.done(visit_id, "saved", change_id)
    finally:
        conn.close()


@app.route("/visits/<int:visit_id>/macro")
def macro_workspace(visit_id):
    conn, err = get_db_or_503()
    if err:
        return render_template(
            "macro_workspace.html",
            visit=None,
            counts=[],
            summary=None,
            error="Service temporarily unavailable. Please try again in a moment.",
        ), 503
    try:
        cur = conn.cursor()
        visit = _load_visit_header(cur, visit_id)
        if not visit:
            return render_template(
                "macro_workspace.html",
                visit=None,
                counts=[],
                summary=None,
                error="Visit not found.",
            ), 404
        counts = _load_bug_counts(cur, visit_id)
        summary = _load_macro_summary(cur, visit_id)
        return render_template(
            "macro_workspace.html",
            visit=visit,
            counts=counts,
            summary=summary,
            error=None,
        )
    finally:
        conn.close()


def _taxon_form_render(
    visit, form, taxa, mode, bug_count_id=None, error=None, status=200
):
    return (
        render_template(
            "taxon_form.html",
            visit=visit,
            form=form,
            taxa=taxa,
            mode=mode,
            bug_count_id=bug_count_id,
            error=error,
        ),
        status,
    )


@app.route("/visits/<int:visit_id>/macro/taxa/new", methods=["GET", "POST"])
def taxon_new(visit_id):
    conn, err = get_db_or_503()
    if err:
        return _taxon_form_render(
            {"visit_id": visit_id},
            _empty_taxon_form(),
            [],
            "new",
            error="Service temporarily unavailable. Please try again in a moment.",
            status=503,
        )[0], 503

    try:
        cur = conn.cursor()
        visit = _load_visit_header(cur, visit_id)
        if not visit:
            return _taxon_form_render(
                {"visit_id": visit_id},
                _empty_taxon_form(),
                [],
                "new",
                error="Visit not found.",
                status=404,
            )[0], 404

        taxa = _load_bug_list_options(cur)

        if request.method == "GET":
            return _taxon_form_render(
                visit, _empty_taxon_form(), taxa, "new"
            )[0]

        form = _taxon_form_from_request()
        val_err, parsed = _validate_taxon_form(cur, form)
        if val_err:
            return _taxon_form_render(
                visit, form, taxa, "new", error=val_err, status=400
            )

        if _bug_count_exists(cur, visit_id, parsed["bug_id"]):
            return _taxon_form_render(
                visit,
                form,
                taxa,
                "new",
                error=(
                    "This taxon is already recorded for this visit. "
                    "Edit the existing count instead."
                ),
                status=400,
            )

        try:
            cur.execute(
                """
                INSERT INTO bug_count (visit_id, bug_id, amount, exclude)
                VALUES (%s, %s, %s, %s)
                RETURNING bug_count_id
                """,
                (visit_id, parsed["bug_id"], parsed["amount"], parsed["exclude"]),
            )
            cur.fetchone()
            _recalc_visit_macro(conn, visit_id)
            conn.commit()
        except Exception:
            conn.rollback()
            return _taxon_form_render(
                visit,
                form,
                taxa,
                "new",
                error="Could not save taxon count right now. Please try again in a moment.",
                status=500,
            )

        return redirect(url_for("macro_workspace", visit_id=visit_id))
    finally:
        conn.close()


@app.route(
    "/visits/<int:visit_id>/macro/taxa/<int:bug_count_id>/edit",
    methods=["GET", "POST"],
)
def taxon_edit(visit_id, bug_count_id):
    conn, err = get_db_or_503()
    if err:
        return _taxon_form_render(
            {"visit_id": visit_id},
            _empty_taxon_form(),
            [],
            "edit",
            bug_count_id=bug_count_id,
            error="Service temporarily unavailable. Please try again in a moment.",
            status=503,
        )[0], 503

    try:
        cur = conn.cursor()
        visit = _load_visit_header(cur, visit_id)
        if not visit:
            abort(404)

        cur.execute(
            """
            SELECT bug_count_id, bug_id, amount, exclude
            FROM bug_count
            WHERE bug_count_id = %s AND visit_id = %s
            """,
            (bug_count_id, visit_id),
        )
        row = cur.fetchone()
        if not row:
            abort(404)

        taxa = _load_bug_list_options(cur)

        if request.method == "GET":
            form = _empty_taxon_form(
                {
                    "bug_id": str(row[1]),
                    "amount": str(row[2]),
                    "exclude": bool(row[3]),
                }
            )
            return _taxon_form_render(
                visit, form, taxa, "edit", bug_count_id=bug_count_id
            )[0]

        form = _taxon_form_from_request()
        val_err, parsed = _validate_taxon_form(cur, form)
        if val_err:
            return _taxon_form_render(
                visit,
                form,
                taxa,
                "edit",
                bug_count_id=bug_count_id,
                error=val_err,
                status=400,
            )

        if _bug_count_exists(
            cur, visit_id, parsed["bug_id"], exclude_bug_count_id=bug_count_id
        ):
            return _taxon_form_render(
                visit,
                form,
                taxa,
                "edit",
                bug_count_id=bug_count_id,
                error=(
                    "This taxon is already recorded for this visit. "
                    "Edit the existing count instead."
                ),
                status=400,
            )

        try:
            cur.execute(
                """
                UPDATE bug_count
                SET bug_id = %s, amount = %s, exclude = %s
                WHERE bug_count_id = %s AND visit_id = %s
                """,
                (
                    parsed["bug_id"],
                    parsed["amount"],
                    parsed["exclude"],
                    bug_count_id,
                    visit_id,
                ),
            )
            if cur.rowcount != 1:
                conn.rollback()
                abort(404)
            _recalc_visit_macro(conn, visit_id)
            conn.commit()
        except Exception:
            conn.rollback()
            return _taxon_form_render(
                visit,
                form,
                taxa,
                "edit",
                bug_count_id=bug_count_id,
                error="Could not save taxon count right now. Please try again in a moment.",
                status=500,
            )

        return redirect(url_for("macro_workspace", visit_id=visit_id))
    finally:
        conn.close()


@app.route(
    "/visits/<int:visit_id>/macro/taxa/<int:bug_count_id>/delete",
    methods=["POST"],
)
def taxon_delete(visit_id, bug_count_id):
    conn, err = get_db_or_503()
    if err:
        abort(503)
    try:
        cur = conn.cursor()
        visit = _load_visit_header(cur, visit_id)
        if not visit:
            abort(404)
        cur.execute(
            """
            SELECT bug_count_id FROM bug_count
            WHERE bug_count_id = %s AND visit_id = %s
            """,
            (bug_count_id, visit_id),
        )
        if not cur.fetchone():
            abort(404)
        try:
            cur.execute(
                "DELETE FROM bug_count WHERE bug_count_id = %s AND visit_id = %s",
                (bug_count_id, visit_id),
            )
            if cur.rowcount != 1:
                conn.rollback()
                abort(404)
            _recalc_visit_macro(conn, visit_id)
            conn.commit()
        except Exception:
            conn.rollback()
            return redirect(url_for("macro_workspace", visit_id=visit_id))
        return redirect(url_for("macro_workspace", visit_id=visit_id))
    finally:
        conn.close()


@app.route("/explore")
def explore_page():
    return render_template("explore.html")


CONDITION_GROUPS = (("quality_status", "Quality status"), ("issues_anomalies", "Data issues"),
                    ("processing_modifiers", "Processing"))


def load_definitions():
    """Flag and Data Condition codes stored in StreamWatch, for the Methods page; None if unavailable."""
    conn = None
    try:
        conn = get_db()
        cur = conn.cursor()
        cur.execute("SELECT code, description FROM flag_type ORDER BY code")
        flags = [dict(code=c, description=d or "") for c, d in cur.fetchall()]
        cur.execute("SELECT code, description, domain FROM data_condition ORDER BY code")
        conditions = [dict(code=c, description=d or "", domain=g or "") for c, d, g in cur.fetchall()]
    except Exception:
        app.logger.exception("definitions unavailable")
        return None
    finally:
        if conn is not None:
            conn.close()
    known = {k for k, _ in CONDITION_GROUPS}
    groups = [(title, [c for c in conditions if c["domain"] == key]) for key, title in CONDITION_GROUPS]
    groups.append(("Other", [c for c in conditions if c["domain"] not in known]))
    return dict(flags=flags, groups=[(t, items) for t, items in groups if items])


@app.route("/methods")
def methods_page():
    rows = baseline_rows()
    editable = False
    conn = None
    try:
        # Unreviewed staff annotations are internal; public demos retain source content.
        if not is_public_demo_mode():
            conn = get_db()
            rows = read_method_rows(conn)
            editable = True
    except psycopg2.Error:
        if conn:
            conn.rollback()
    finally:
        if conn:
            conn.close()
    return render_template(
        "methods.html",
        subtitle=METHODS_SUBTITLE,
        rows=rows,
        methods_editable=editable,
        method_groups=METHOD_GROUPS,
        timeline=TIMELINE_EVENTS,
        source_notes=SOURCE_NOTES,
        source_line=SOURCE_LINE,
        program_summaries=PROGRAM_SUMMARIES,
        chloride_note=CHLORIDE_NOTE,
        chloride_bullets=CHLORIDE_BULLETS,
        analysis_exclusion_note=ANALYSIS_EXCLUSION_NOTE,
        analysis_exclusion_bullets=ANALYSIS_EXCLUSION_BULLETS,
        definitions=load_definitions(),
    )


@app.route("/methods/new", methods=["GET", "POST"])
@app.route("/methods/<reference_id>/edit", methods=["GET", "POST"])
def method_reference_edit(reference_id=None):
    is_new = reference_id is None
    conn, err = get_db_or_503()
    if err:
        return err
    try:
        try:
            rows = read_method_rows(conn)
            key = reference_id or "staff-" + uuid.uuid4().hex
            row = next((r for r in rows if r["reference_id"] == key), None)
            if not is_new and row is None:
                abort(404)
            row = row or dict.fromkeys(METHOD_FIELDS, "")
            form, error, status = row, None, 200
            token = _method_signer.dumps([key, row.get("revision", 0)])
            if request.method == "POST":
                form = request.form
                try:
                    signed_key, expected = _method_signer.loads(form.get("edit_token", ""), max_age=7200)
                    if (not is_new and signed_key != key) or (is_new and not signed_key.startswith("staff-")):
                        abort(400)
                    key = signed_key
                except (BadSignature, ValueError, TypeError):
                    abort(400, description="This form has expired. Open it again before saving.")
                fields, source, note, error = validate_method_form(form)
                if not error:
                    if save_revision(conn, key, expected, fields, source, note):
                        conn.commit()
                        return redirect(url_for("methods_page"))
                    conn.rollback()
                    error = "This reference changed while you were editing. Open a fresh form and review the latest version before saving."
                    status = 409
                else:
                    status = 400
                token = form.get("edit_token", "")
            with conn.cursor() as cur:
                cur.execute("""SELECT created_at, change_note, fields, source_reference
                               FROM method_reference_revision WHERE reference_id = %s
                               ORDER BY revision DESC""", (key,))
                history = cur.fetchall()
            return render_template("method_reference_form.html", fields=METHOD_FIELDS,
                                   form=form, error=error, edit_token=token,
                                   is_new=is_new, history=history), status
        except psycopg2.Error:
            conn.rollback()
            return render_template("read_only_blocked.html", blocked_form=True,
                                   message="Method editing is temporarily unavailable. Please contact your project administrator."), 503
    finally:
        conn.close()


@app.route("/data-pipeline")
def data_pipeline_page():
    return render_template(
        "data_pipeline.html",
        subtitle=PIPELINE_SUBTITLE,
        overview=PIPELINE_OVERVIEW,
        etl_definition=ETL_DEFINITION,
        raw_data_note=PIPELINE_RAW_DATA_NOTE,
        source_caveat=PIPELINE_SOURCE_CAVEAT,
        flow_steps=FLOW_STEPS,
        sections=PIPELINE_SECTIONS,
        lineage=LINEAGE_ROWS,
        notes=INTERPRETATION_NOTES,
    )


@app.route("/api/bio_scores")
def api_bio_scores():
    """Biological index scores per visit (HGMI, NJIS, CPMI from macro_analysis). Params: site_code, date_start, date_end, limit (default 500)."""
    site_code = request.args.get("site_code")
    date_start = request.args.get("date_start")
    date_end = request.args.get("date_end")
    limit = min(int(request.args.get("limit", 500)), 1000)
    conn, err = get_db_or_503()
    if err:
        return err
    try:
        cur = conn.cursor()
        cur.execute("""
            SELECT s.site_code, v.sample_date::text, m.njis_score, m.njis_rating, m.hgmi_genus, m.hgmi_family, m.hgmi_rating, m.cpmi_score, m.cpmi_rating, m.index_type
            FROM macro_analysis m
            JOIN visit v ON v.visit_id = m.visit_id
            JOIN site s ON s.site_id = v.site_id
            WHERE (%s IS NULL OR s.site_code = %s) AND (%s::date IS NULL OR v.sample_date >= %s) AND (%s::date IS NULL OR v.sample_date <= %s)
            ORDER BY v.sample_date DESC, s.site_code
            LIMIT %s
        """, (site_code, site_code, date_start, date_start, date_end, date_end, limit))
        rows = cur.fetchall()
        scores = [{"site_code": r[0], "sample_date": r[1], "njis_score": float(r[2]) if r[2] is not None else None, "njis_rating": r[3],
                   "hgmi_genus": float(r[4]) if r[4] is not None else None, "hgmi_family": float(r[5]) if r[5] is not None else None, "hgmi_rating": r[6],
                   "cpmi_score": float(r[7]) if r[7] is not None else None, "cpmi_rating": r[8], "index_type": r[9]} for r in rows]
        return jsonify({"scores": scores})
    finally:
        conn.close()


@app.route("/qa")
def qa_page():
    """Data quality is one area with tabs, starting on the results (staff) or completeness (public demo).
    The flag and Data Condition definitions that used to be here are on the Methods page."""
    if is_public_demo_mode():
        return redirect(url_for("report_completeness"))
    return redirect(url_for("qa_review_page", **request.args))


@app.route("/qa/review")
def qa_review_page():
    return _qa_review_response()


@app.route("/qa/review.csv")
def qa_review_csv():
    return _qa_review_response(export=True)


def _qa_review_response(export=False):
    empty = dict(filters={}, show_choices=qr.SHOW_CHOICES, rows=[], total=0, page=1, sites=[], flag_types=[],
                 conditions=[], parameters=qr.PARAMETERS, previous_url=None,
                 next_url=None, csv_url=None, nitrate_note=False)
    try:
        filters, page = qr.parse_filters(request.args)
    except ValueError as exc:
        return render_template("qa_review.html", error=str(exc), **empty), 400
    conn = None
    try:
        conn = get_db()
        # This entire workflow fails closed if a read-only session cannot be set.
        conn.set_session(readonly=True, isolation_level="REPEATABLE READ")
        cur = conn.cursor()
        rows, total = qr.review_rows(cur, filters, page=page, export=export)
        if export:
            return _csv_download("streamwatch_qa_review.csv", [
                "site_code", "sample_date", "sample_code", "visit_id", "result_type", "record_id",
                "method", "parameter", "value", "unit", "data_condition", "flags", "flag_notes",
                "result_detection_note", "visit_note", "holding_time_flag", "holding_temp_flag",
            ], qr.csv_cells(rows))
        sites = rq.load_site_options(cur)
        try:
            cur.execute("SAVEPOINT tab_counts")
            counts = data_tools.quality_counts(cur)
            cur.execute("RELEASE SAVEPOINT tab_counts")
            if not isinstance(counts, dict):
                counts = None
        except psycopg2.Error:
            cur.execute("ROLLBACK TO SAVEPOINT tab_counts")
            counts = None
        cur.execute("SELECT code FROM flag_type ORDER BY code")
        flag_types = [r[0] for r in cur.fetchall()]
        cur.execute("SELECT code FROM data_condition ORDER BY code")
        conditions = [r[0] for r in cur.fetchall()]
        # Combined workbook conditions such as "Outlier; Incomplete" (stored as text).
        cur.execute(
            "SELECT source_data_condition FROM chemical WHERE source_data_condition IS NOT NULL "
            "UNION SELECT source_data_condition FROM bacteria WHERE source_data_condition IS NOT NULL "
            "ORDER BY 1"
        )
        conditions += [r[0] for r in cur.fetchall()]
        return render_template("qa_review.html", error=None, filters=filters, rows=rows, show_choices=qr.SHOW_CHOICES,
                               total=total, page=page, sites=sites, flag_types=flag_types, counts=counts,
                               conditions=conditions, parameters=qr.PARAMETERS,
                               previous_url=url_for("qa_review_page", **filters, page=page-1) if page > 1 else None,
                               next_url=url_for("qa_review_page", **filters, page=page+1) if page*qr.PAGE_SIZE < total else None,
                               csv_url=url_for("qa_review_csv", **filters),
                               nitrate_note=any(r["parameter"] == "nitrate_ug_l" for r in rows))
    except psycopg2.Error:
        return render_template("qa_review.html", error="Results could not be loaded. Please try again later.", **empty), 503
    finally:
        if conn:
            conn.close()


@app.route("/scores")
def scores_page():
    return render_template("scores.html")


@app.route("/export")
def export_page():
    return render_template("export.html")


def _csv_download(filename, header, rows):
    import csv
    import io

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(header)
    for row in rows:
        writer.writerow(row)
    buf.seek(0)
    return Response(
        buf.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


def _report_db():
    return get_db_or_503()


@app.route("/reports")
def reports_hub():
    """Retired 2026-11: reports now live with what they describe (Data, Quality, Operations, Season files)."""
    return redirect(url_for("data_browser_page"), code=301)

@app.route("/reports/sites")
def report_sites():
    """Retired: the Sites page has the same list with status filter and CSV."""
    return redirect(url_for("sites_page", status=request.args.get("status") or None, q=request.args.get("q") or None), code=301)

@app.route("/reports/sites.csv")
def report_sites_csv():
    q = (request.args.get("q") or "").strip()
    status = (request.args.get("status") or "").strip().lower()
    conn, err = _report_db()
    if err:
        return err
    try:
        cur = conn.cursor()
        rows = rq.site_summary_rows(cur, q=q, status=status)
        return _csv_download(
            "site_summary.csv",
            ["site_code", "waterbody", "active", "habitat_type", "last_sample_date", "visit_count"],
            [
                [
                    r["site_code"],
                    r["waterbody_name"] or "",
                    "yes" if r["is_active"] else "no",
                    r["habitat_type"] or "",
                    r["last_sample_date"] or "",
                    r["visit_count"],
                ]
                for r in rows
            ],
        )
    finally:
        conn.close()


@app.route("/reports/visits")
def report_visits():
    """Retired: Data browser > Visits lists visits with links to their results."""
    return redirect(url_for("data_table_page", table="visit", site=request.args.get("site_code") or None), code=301)

@app.route("/reports/visits.csv")
def report_visits_csv():
    return redirect(url_for("data_table_csv", table="visit", site=request.args.get("site_code") or None), code=301)

@app.route("/reports/completeness")
def report_completeness():
    filters = {
        "site_code": (request.args.get("site_code") or "").strip(),
        "date_start": (request.args.get("date_start") or "").strip(),
        "date_end": (request.args.get("date_end") or "").strip(),
        "gap": (request.args.get("gap") or "").strip(),
    }
    limit = 500
    conn, err = _report_db()
    if err:
        return render_template(
            "report_completeness.html",
            summary={
                "total_visits": 0,
                "with_chemistry": 0,
                "without_chemistry": 0,
                "with_bacteria": 0,
                "without_bacteria": 0,
                "with_macro": 0,
                "with_habitat": 0,
            },
            rows=[],
            sites=[],
            filters=filters,
            limit=limit,
        ), 503
    try:
        cur = conn.cursor()
        sites = rq.load_site_options(cur)
        ds = rq.parse_optional_date(filters["date_start"])
        de = rq.parse_optional_date(filters["date_end"])
        summary = rq.completeness_summary(
            cur, site_code=filters["site_code"], date_start=ds, date_end=de
        )
        rows = rq.completeness_rows(
            cur,
            site_code=filters["site_code"],
            date_start=ds,
            date_end=de,
            gap=filters["gap"],
            limit=limit,
        )
        return render_template(
            "report_completeness.html",
            summary=summary,
            rows=rows,
            sites=sites,
            filters=filters,
            limit=limit,
        )
    finally:
        conn.close()


@app.route("/reports/training")
def report_training():
    filters = {
        "volunteer_id": (request.args.get("volunteer_id") or "").strip(),
        "training_type_id": (request.args.get("training_type_id") or "").strip(),
        "status": (request.args.get("status") or "").strip().lower(),
        "expires_before": (request.args.get("expires_before") or "").strip(),
    }
    conn, err = _report_db()
    if err:
        return render_template(
            "report_training.html",
            rows=[],
            volunteers=[],
            training_types=[],
            filters=filters,
        ), 503
    try:
        cur = conn.cursor()
        volunteers = rq.load_volunteer_options(cur)
        cur.execute(
            "SELECT training_type_id, name FROM lst_training_type ORDER BY name"
        )
        training_types = [
            {"training_type_id": r[0], "name": r[1]} for r in cur.fetchall()
        ]
        vol_id = int(filters["volunteer_id"]) if filters["volunteer_id"].isdigit() else None
        type_id = (
            int(filters["training_type_id"])
            if filters["training_type_id"].isdigit()
            else None
        )
        rows = rq.training_rows(
            cur,
            volunteer_id=vol_id,
            training_type_id=type_id,
            status=filters["status"],
            expires_before=rq.parse_optional_date(filters["expires_before"]),
        )
        return render_template(
            "report_training.html",
            rows=rows,
            volunteers=volunteers,
            training_types=training_types,
            filters=filters,
        )
    finally:
        conn.close()


@app.route("/reports/training.csv")
def report_training_csv():
    volunteer_id = request.args.get("volunteer_id") or ""
    training_type_id = request.args.get("training_type_id") or ""
    status = (request.args.get("status") or "").strip().lower()
    expires_before = rq.parse_optional_date(request.args.get("expires_before"))
    conn, err = _report_db()
    if err:
        return err
    try:
        cur = conn.cursor()
        rows = rq.training_rows(
            cur,
            volunteer_id=int(volunteer_id) if str(volunteer_id).isdigit() else None,
            training_type_id=int(training_type_id)
            if str(training_type_id).isdigit()
            else None,
            status=status,
            expires_before=expires_before,
        )
        return _csv_download(
            "training_compliance.csv",
            [
                "volunteer",
                "training_type",
                "training_date",
                "attendance_status",
                "expiration_date",
                "days_until_expiration",
                "expiration_status",
            ],
            [
                [
                    r["volunteer_name"],
                    r["training_type"] or "",
                    r["training_date"] or "",
                    r["attendance_status"] or "",
                    r["expiration_date"] or "",
                    r["days_until_expiration"]
                    if r["days_until_expiration"] is not None
                    else "",
                    r["expiration_status"],
                ]
                for r in rows
            ],
        )
    finally:
        conn.close()


@app.route("/reports/assignments")
def report_assignments():
    filters = {
        "site_code": (request.args.get("site_code") or "").strip(),
        "volunteer_id": (request.args.get("volunteer_id") or "").strip(),
        "role_id": (request.args.get("role_id") or "").strip(),
        "active": (request.args.get("active") or "").strip().lower(),
    }
    conn, err = _report_db()
    if err:
        return render_template(
            "report_assignments.html",
            rows=[],
            sites=[],
            volunteers=[],
            roles=[],
            filters=filters,
        ), 503
    try:
        cur = conn.cursor()
        sites = rq.load_site_options(cur)
        volunteers = rq.load_volunteer_options(cur)
        cur.execute("SELECT role_id, name FROM lst_role ORDER BY name")
        roles = [{"role_id": r[0], "name": r[1]} for r in cur.fetchall()]
        rows = rq.assignment_rows(
            cur,
            site_code=filters["site_code"],
            volunteer_id=int(filters["volunteer_id"])
            if filters["volunteer_id"].isdigit()
            else None,
            role_id=int(filters["role_id"]) if filters["role_id"].isdigit() else None,
            active=filters["active"],
        )
        return render_template(
            "report_assignments.html",
            rows=rows,
            sites=sites,
            volunteers=volunteers,
            roles=roles,
            filters=filters,
        )
    finally:
        conn.close()


@app.route("/reports/assignments.csv")
def report_assignments_csv():
    site_code = (request.args.get("site_code") or "").strip()
    volunteer_id = request.args.get("volunteer_id") or ""
    role_id = request.args.get("role_id") or ""
    active = (request.args.get("active") or "").strip().lower()
    conn, err = _report_db()
    if err:
        return err
    try:
        cur = conn.cursor()
        rows = rq.assignment_rows(
            cur,
            site_code=site_code,
            volunteer_id=int(volunteer_id) if str(volunteer_id).isdigit() else None,
            role_id=int(role_id) if str(role_id).isdigit() else None,
            active=active,
        )
        return _csv_download(
            "assignment_coverage.csv",
            [
                "volunteer",
                "site_code",
                "waterbody",
                "role",
                "start_date",
                "end_date",
                "status",
            ],
            [
                [
                    r["volunteer_name"],
                    r["site_code"],
                    r["waterbody_name"] or "",
                    r["role_name"] or "",
                    r["start_date"] or "",
                    r["end_date"] or "",
                    r["assignment_status"],
                ]
                for r in rows
            ],
        )
    finally:
        conn.close()


@app.route("/reports/results")
def report_results():
    """Retired: Data browser > Chemistry / E. coli (and Ask the data) cover this."""
    table = "bacteria" if (request.args.get("family") or "").lower() == "bacteria" else "chemical"
    return redirect(url_for("data_table_page", table=table, site=request.args.get("site_code") or None), code=301)

@app.route("/reports/results.csv")
def report_results_csv():
    table = "bacteria" if (request.args.get("family") or "").lower() == "bacteria" else "chemical"
    return redirect(url_for("data_table_csv", table=table, site=request.args.get("site_code") or None), code=301)

_BACT_PREVIEW_DIR = Path(tempfile.gettempdir()) / "streamwatch_bact_previews"
_BACT_PREVIEW_TTL_SEC = 2 * 60 * 60


def _bact_preview_cleanup(now=None):
    now = now or time.time()
    try:
        _BACT_PREVIEW_DIR.mkdir(parents=True, exist_ok=True)
    except OSError:
        return
    for p in _BACT_PREVIEW_DIR.glob("*.json"):
        try:
            if now - p.stat().st_mtime > _BACT_PREVIEW_TTL_SEC:
                p.unlink(missing_ok=True)
        except OSError:
            continue


def _bact_preview_path(token):
    safe = re.sub(r"[^a-f0-9-]", "", (token or "").lower())
    if not safe or safe != (token or "").lower():
        return None
    return _BACT_PREVIEW_DIR / f"{safe}.json"


def _load_bact_preview(token):
    path = _bact_preview_path(token)
    if not path or not path.is_file():
        return None
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return None



@app.route("/imports")
def imports_hub():
    return render_template("imports.html")


@app.route("/imports/bact", methods=["GET"])
def imports_bact():
    return render_template("imports_bact.html", error=None)


@app.route("/imports/hab", methods=["GET"])
def imports_hab():
    return render_template("imports_hab.html", error=None)


@app.route("/imports/bat", methods=["GET"])
def imports_bat():
    return render_template("imports_bat.html", error=None)


@app.route("/imports/bat/preview", methods=["POST"])
def imports_bat_preview_post():
    _bact_preview_cleanup()
    if request.content_length and request.content_length > 16 * 1024 * 1024:
        return render_template("imports_bat.html", error="Choose files totaling 16 MB or less."), 400
    paths, filenames = {}, {}
    try:
        for field, suffix in (("bugs", ".csv"), ("habitat", ".xlsx")):
            upload = request.files.get(field)
            if upload is None or not (upload.filename or "").strip():
                continue
            filename = secure_filename(upload.filename)
            if not filename.lower().endswith(suffix):
                return render_template("imports_bat.html", error=f"Choose a {suffix} file for {field}."), 400
            with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp:
                paths[field] = Path(tmp.name)
            upload.save(paths[field])
            filenames[field] = filename
        if not paths:
            return render_template("imports_bat.html", error="Choose a BAT bug CSV, a habitat workbook, or both."), 400
        conn, err = get_db_or_503()
        if err:
            return render_template("imports_bat.html", error="StreamWatch data is unavailable. Please try again later."), 503
        try:
            # Fail closed if a read-only database session cannot be established.
            conn.set_session(readonly=True, autocommit=True)
            result = preview_bat_files(paths.get("bugs"), paths.get("habitat"), conn)
        except ValueError as exc:
            return render_template("imports_bat.html", error=str(exc)), 400
        except psycopg2.Error:
            return render_template("imports_bat.html", error="StreamWatch data could not be checked. Please try again later."), 503
        except Exception:
            return render_template("imports_bat.html", error="The files could not be reviewed. Check the CSV and Excel file formats."), 400
        finally:
            conn.close()
        token = str(uuid.uuid4())
        payload = {"kind": "bat", "filenames": filenames, "created_at": time.time(), "result": result}
        with open(_bact_preview_path(token), "w", encoding="utf-8") as output:
            json.dump(payload, output)
        return redirect(url_for("imports_bat_preview", token=token))
    finally:
        for path in paths.values():
            path.unlink(missing_ok=True)


@app.route("/imports/bat/preview/<token>")
def imports_bat_preview(token):
    _bact_preview_cleanup()
    payload = _load_bact_preview(token)
    if not payload or payload.get("kind") != "bat":
        return render_template("imports_bat.html", error="That preview has expired or was not found. Upload the files again."), 404
    return render_template("imports_bat_preview.html", result=payload["result"], filenames=payload["filenames"])


@app.route("/imports/hab/preview", methods=["POST"])
def imports_hab_preview_post():
    _bact_preview_cleanup()
    upload = request.files.get("workbook")
    if upload is None or not (upload.filename or "").strip():
        return render_template(
            "imports_hab.html",
            error="Choose an Excel workbook (.xlsx) to review.",
        ), 400

    filename = secure_filename(upload.filename) or "bact_hab_workbook.xlsx"
    if not filename.lower().endswith(".xlsx"):
        return render_template(
            "imports_hab.html",
            error="Please upload an .xlsx Excel workbook.",
        ), 400

    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(suffix=".xlsx", delete=False) as tmp:
            tmp_path = Path(tmp.name)
            upload.save(tmp_path)
        try:
            result = preview_hab_workbook(tmp_path)
        except Exception:
            return render_template(
                "imports_hab.html",
                error="The workbook could not be reviewed. Check that it includes PHYCOCYANIN and/or SURVEY123 sheets.",
            ), 400
        if not result["sheets_present"]["phycocyanin"] and not result["sheets_present"]["survey123"]:
            return render_template(
                "imports_hab.html",
                error="This workbook needs a PHYCOCYANIN and/or SURVEY123 sheet.",
            ), 400

        token = str(uuid.uuid4())
        _BACT_PREVIEW_DIR.mkdir(parents=True, exist_ok=True)
        payload = {
            "kind": "hab",
            "filename": filename,
            "created_at": time.time(),
            "result": result,
        }
        out = _bact_preview_path(token)
        with open(out, "w", encoding="utf-8") as f:
            json.dump(payload, f)
        return redirect(url_for("imports_hab_preview", token=token))
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


@app.route("/imports/hab/preview/<token>")
def imports_hab_preview(token):
    _bact_preview_cleanup()
    payload = _load_bact_preview(token)
    if not payload or payload.get("kind") != "hab":
        return render_template(
            "imports_hab.html",
            error="That preview has expired or was not found. Upload the workbook again.",
        ), 404
    result = payload["result"]
    return render_template(
        "imports_hab_preview.html",
        token=token,
        filename=payload.get("filename") or "workbook.xlsx",
        phyco=result["phyco"],
        survey123=result["survey123"],
        sheets_present=result.get("sheets_present") or {},
        source_note=result.get("source_note") or "",
    )


@app.route("/imports/bact/preview", methods=["POST"])
def imports_bact_preview_post():
    _bact_preview_cleanup()
    upload = request.files.get("workbook")
    if upload is None or not (upload.filename or "").strip():
        return render_template(
            "imports_bact.html",
            error="Choose an Excel workbook (.xlsx) to review.",
        ), 400

    filename = secure_filename(upload.filename) or "bact_workbook.xlsx"
    if not filename.lower().endswith(".xlsx"):
        return render_template(
            "imports_bact.html",
            error="Please upload an .xlsx Excel workbook.",
        ), 400

    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(suffix=".xlsx", delete=False) as tmp:
            tmp_path = Path(tmp.name)
            upload.save(tmp_path)

        xl, verr = validate_bact_workbook(tmp_path)
        if verr:
            return render_template("imports_bact.html", error=verr), 400

        conn, err = get_db_or_503()
        if err:
            return render_template(
                "imports_bact.html",
                error="Database unavailable. Try again when StreamWatch data is online.",
            ), 503
        try:
            try:
                conn.set_session(readonly=True, autocommit=True)
            except Exception:
                pass
            try:
                result = preview_bact_workbook(tmp_path, conn)
            except ValueError as e:
                return render_template("imports_bact.html", error=str(e)), 400
            except Exception:
                return render_template(
                    "imports_bact.html",
                    error="The workbook could not be reviewed. Check that it is a valid BACT Excel file.",
                ), 400
        finally:
            conn.close()

        token = str(uuid.uuid4())
        _BACT_PREVIEW_DIR.mkdir(parents=True, exist_ok=True)
        payload = {
            "filename": filename,
            "created_at": time.time(),
            "result": result,
        }
        out = _bact_preview_path(token)
        with open(out, "w", encoding="utf-8") as f:
            json.dump(payload, f)

        return redirect(url_for("imports_bact_preview", token=token))
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


@app.route("/imports/bact/preview/<token>")
def imports_bact_preview(token):
    _bact_preview_cleanup()
    payload = _load_bact_preview(token)
    if not payload or payload.get("kind", "bact") != "bact":
        return render_template(
            "imports_bact.html",
            error="That preview has expired or was not found. Upload the workbook again.",
        ), 404

    result = payload["result"]
    filters = {
        "s123_status": (request.args.get("s123_status") or "").strip(),
        "idexx_status": (request.args.get("idexx_status") or "").strip(),
    }
    s123_rows = result["survey123"]["rows"]
    idexx_rows = result["idexx"]["rows"]
    if filters["s123_status"]:
        s123_rows = [r for r in s123_rows if r["status"] == filters["s123_status"]]
    if filters["idexx_status"]:
        idexx_rows = [r for r in idexx_rows if r["status"] == filters["idexx_status"]]

    return render_template(
        "imports_bact_preview.html",
        token=token,
        filename=payload.get("filename") or "workbook.xlsx",
        survey123=result["survey123"],
        idexx=result["idexx"],
        survey123_rows=s123_rows,
        idexx_rows=idexx_rows,
        unmatched_idexx_rows=[
            r for r in result["idexx"]["rows"] if r.get("status") == "needs_visit_match"
        ],
        unmatched_investigation=result["idexx"].get("unmatched_investigation") or {},
        sheets_present=result.get("sheets_present") or {},
        filters=filters,
    )


@app.route("/imports/bact/preview/<token>.csv")
def imports_bact_preview_csv(token):
    payload = _load_bact_preview(token)
    if not payload or payload.get("kind", "bact") != "bact":
        abort(404)
    result = payload["result"]

    def source_text(value):
        # Keep uploaded free-text annotations literal when opened in a spreadsheet.
        value = value or ""
        return "'" + value if value.lstrip().startswith(("=", "+", "-", "@")) else value

    rows = []
    for r in result["survey123"]["rows"]:
        proposed = ""
        if r.get("proposed_fields"):
            proposed = "; ".join(
                f"{f['label']}={f['value']}" for f in r["proposed_fields"]
            )
        else:
            proposed = r.get("proposed_action") or ""
        rows.append(
            [
                r.get("source"),
                r.get("source_row"),
                r.get("site_code") or "",
                r.get("sample_date") or "",
                r.get("sample_code") or "",
                r.get("visit_id") or "",
                r.get("status_label") or r.get("status"),
                proposed,
                r.get("detail") or "",
                "",
                "",
                "",
                "",
                "",
                source_text(r.get("source_data_conditions")),
                source_text(r.get("source_notes")),
            ]
        )
    for r in result["idexx"]["rows"]:
        rows.append(
            [
                r.get("source"),
                r.get("source_row"),
                r.get("site_code") or "",
                r.get("sample_date") or "",
                r.get("sample_code") or "",
                r.get("visit_id") or "",
                r.get("status_label") or r.get("status"),
                r.get("proposed_action") or "",
                r.get("detail") or "",
                r.get("parsed_site_code") or "",
                r.get("parsed_sample_date") or "",
                ""
                if r.get("site_exists") is None
                else ("yes" if r.get("site_exists") else "no"),
                ""
                if r.get("exact_visit_count") is None
                else r.get("exact_visit_count"),
                ""
                if r.get("nearby_visit_count") is None
                else r.get("nearby_visit_count"),
                source_text(r.get("source_data_conditions")),
                source_text(r.get("source_notes")),
            ]
        )
    return _csv_download(
        "bact_import_preview.csv",
        [
            "source",
            "source_row",
            "site_code",
            "sample_date",
            "sample_code",
            "visit_id",
            "status",
            "proposed_action",
            "detail",
            "parsed_site_code",
            "parsed_sample_date",
            "site_exists",
            "exact_visit_count",
            "nearby_visit_count",
            "source_data_conditions",
            "source_notes",
        ],
        rows,
    )


@app.route("/reports/bact", methods=["GET"])
def report_bact():
    """Upload 2025 BACT Analysis.xlsx for read-only seasonal score review."""
    return render_template("report_bact.html", error=None)


@app.route("/reports/bact/preview", methods=["POST"])
def report_bact_preview_post():
    _bact_preview_cleanup()
    upload = request.files.get("workbook")
    if upload is None or not (upload.filename or "").strip():
        return render_template(
            "report_bact.html",
            error="Choose a 2025 BACT Analysis workbook (.xlsx).",
        ), 400

    filename = secure_filename(upload.filename) or "bact_analysis.xlsx"
    if not filename.lower().endswith(".xlsx"):
        return render_template(
            "report_bact.html",
            error="Please upload an .xlsx Excel workbook.",
        ), 400

    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(suffix=".xlsx", delete=False) as tmp:
            tmp_path = Path(tmp.name)
            upload.save(tmp_path)
        try:
            scored = score_bact_analysis_workbook(tmp_path)
        except ValueError as e:
            return render_template("report_bact.html", error=str(e)), 400
        except Exception:
            return render_template(
                "report_bact.html",
                error=(
                    "The workbook could not be scored. Use a saved "
                    "2025 BACT Analysis.xlsx with calculated values."
                ),
            ), 400

        token = str(uuid.uuid4())
        _BACT_PREVIEW_DIR.mkdir(parents=True, exist_ok=True)
        payload = {
            "kind": "bact_scores",
            "filename": filename,
            "created_at": time.time(),
            "result": scored,
        }
        out = _bact_preview_path(token)
        with open(out, "w", encoding="utf-8") as f:
            json.dump(payload, f)
        return redirect(url_for("report_bact_preview", token=token))
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


@app.route("/reports/bact/preview/<token>")
def report_bact_preview(token):
    _bact_preview_cleanup()
    payload = _load_bact_preview(token)
    if not payload or payload.get("kind") != "bact_scores":
        return render_template(
            "report_bact.html",
            error="That score preview has expired or was not found. Upload the workbook again.",
        ), 404
    result = payload["result"]
    site_filter = (request.args.get("site_code") or "").strip()
    site_results = result.get("site_results") or []
    if site_filter:
        site_results = [s for s in site_results if s.get("site_code") == site_filter]
    sites = sorted({s.get("site_code") for s in (result.get("site_results") or []) if s.get("site_code")})
    return render_template(
        "report_bact_preview.html",
        token=token,
        filename=payload.get("filename") or "workbook.xlsx",
        site_results=site_results,
        sites=sites,
        filters={"site_code": site_filter},
        season_dates=result.get("season_dates") or [],
        source_note=result.get("source_note") or BACT_SCORE_SOURCE_NOTE,
        authority_note=result.get("authority_note") or "",
        input_source=result.get("input_source") or "",
    )


@app.route("/reports/bact/preview/<token>.csv")
def report_bact_preview_csv(token):
    payload = _load_bact_preview(token)
    if not payload or payload.get("kind") != "bact_scores":
        abort(404)
    site_filter = (request.args.get("site_code") or "").strip()
    site_results = payload["result"].get("site_results") or []
    if site_filter:
        site_results = [s for s in site_results if s.get("site_code") == site_filter]
    header = [
        "Site",
        "Waterbody",
        "LastSampleDate",
        "SampleNumber",
        "Temperature_Score",
        "AvgTemp",
        "E__Coli_Score",
        "EcoliGeoMean",
        "Turbidity_Score",
        "AvgTurbidity",
        "Chloride_Score",
        "AvgChloride",
        "Phosphate_Score",
        "AvgPhosphate",
        "Nitrate_Score",
        "AvgNitrate",
    ]
    rows = []
    for result in site_results:
        dv = dashboard_values_row(result)
        rows.append([dv.get(h) if dv.get(h) is not None else "" for h in header])
    return _csv_download("bact_seasonal_scores.csv", header, rows)


@app.route("/about")
def about_page():
    return render_template("about.html")


# --- Equipment (staff meter inventory / testing) ---

_TWI_EQUIPMENT_RE = re.compile(r"^TWI\d{3}$", re.IGNORECASE)
_METER_PARAMETERS = ("pH", "DO", "EC")
_PASS_FAIL_OPTIONS = ("Pass", "Fail")


def _parse_optional_float(raw):
    if raw is None:
        return None, None
    s = str(raw).strip()
    if not s:
        return None, None
    try:
        return float(s), None
    except (TypeError, ValueError):
        return None, "invalid"


def _parse_optional_int(raw):
    if raw is None:
        return None, None
    s = str(raw).strip()
    if not s:
        return None, None
    try:
        return int(s), None
    except (TypeError, ValueError):
        return None, "invalid"


def _normalize_equipment_code(code):
    if not code:
        return None
    s = str(code).strip()
    if not _TWI_EQUIPMENT_RE.fullmatch(s):
        return None
    return s.upper()


@app.route("/api/equipment")
def api_equipment():
    """List TWI multiparameter meters with last test date (from v_equipment_inventory)."""
    conn, err = get_db_or_503()
    if err:
        return err
    try:
        return jsonify(list_equipment(conn.cursor()))
    finally:
        conn.close()


@app.route("/api/equipment/<equipment_code>")
def api_equipment_detail(equipment_code):
    """Equipment metadata plus meter-test history (newest first)."""
    code = _normalize_equipment_code(equipment_code)
    if not code:
        return jsonify({"error": "Equipment not found"}), 404
    conn, err = get_db_or_503()
    if err:
        return err
    try:
        cur = conn.cursor()
        cur.execute("""
            SELECT e.equipment_id, e.equipment_code, e.equipment_type, e.serial_number, e.status,
                   v.last_test_date::text
            FROM equipment e
            LEFT JOIN v_equipment_inventory v ON v.equipment_id = e.equipment_id
            WHERE e.equipment_code = %s
            """, (code,))
        row = cur.fetchone()
        if not row:
            return jsonify({"error": "Equipment not found"}), 404
        eq = {
            "equipment_id": row[0],
            "equipment_code": row[1],
            "equipment_type": row[2],
            "serial_number": row[3],
            "status": row[4],
            "last_test_date": row[5],
        }
        cur.execute("""
            SELECT s.date_start::text, mt.round_number, mt.parameter_type,
                   mt.reference_value, mt.measured_value, mt.difference, mt.pass_fail
            FROM meter_testing mt
            JOIN session s ON s.session_id = mt.session_id
            WHERE mt.equipment_id = %s
            ORDER BY s.date_start DESC NULLS LAST, mt.round_number DESC NULLS LAST,
                     mt.meter_testing_id DESC
            """, (eq["equipment_id"],))
        tests = []
        for r in cur.fetchall():
            tests.append({
                "test_date": r[0],
                "round_number": r[1],
                "parameter_type": r[2],
                "reference_value": float(r[3]) if r[3] is not None else None,
                "measured_value": float(r[4]) if r[4] is not None else None,
                "difference": float(r[5]) if r[5] is not None else None,
                "pass_fail": r[6],
            })
        eq["meter_tests"] = tests
        return jsonify(eq)
    finally:
        conn.close()


def list_equipment(cur):
    """TWI multiparameter meters with their last test date (from v_equipment_inventory)."""
    cur.execute("""
        SELECT equipment_id, equipment_code, equipment_type, serial_number, status,
               last_test_date::text
        FROM v_equipment_inventory
        WHERE equipment_code ~* '^TWI[0-9]{3}$'
        ORDER BY equipment_code
        """)
    return [
        {
            "equipment_id": r[0],
            "equipment_code": r[1],
            "equipment_type": r[2],
            "serial_number": r[3],
            "status": r[4],
            "last_test_date": r[5],
        }
        for r in cur.fetchall()
    ]


@app.route("/equipment")
def equipment_page():
    return render_template("equipment.html", equipment=_load_list(list_equipment, "equipment"))


@app.route("/equipment/<equipment_code>")
def equipment_detail_page(equipment_code):
    code = _normalize_equipment_code(equipment_code) or equipment_code
    return render_template("equipment_detail.html", equipment_code=code)


@app.route("/equipment/<equipment_code>/meter-tests/new", methods=["GET", "POST"])
def meter_test_new(equipment_code):
    """
    Staff form to add a meter test (creates session + meter_testing).
    NOTE: Write access is intentionally open in this milestone. Protect this route
    (auth / network restriction) before any production deployment.
    """
    code = _normalize_equipment_code(equipment_code)
    if not code:
        return render_template(
            "meter_test_form.html",
            equipment_code=equipment_code,
            error="Equipment not found.",
            form={},
            parameters=_METER_PARAMETERS,
            pass_fail_options=_PASS_FAIL_OPTIONS,
        ), 404

    conn, err = get_db_or_503()
    if err:
        return render_template(
            "meter_test_form.html",
            equipment_code=code,
            error="Service temporarily unavailable. Please try again in a moment.",
            form=request.form if request.method == "POST" else {},
            parameters=_METER_PARAMETERS,
            pass_fail_options=_PASS_FAIL_OPTIONS,
        ), 503

    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT equipment_id, equipment_code FROM equipment WHERE equipment_code = %s",
            (code,),
        )
        eq = cur.fetchone()
        if not eq:
            return render_template(
                "meter_test_form.html",
                equipment_code=code,
                error="Equipment not found.",
                form={},
                parameters=_METER_PARAMETERS,
                pass_fail_options=_PASS_FAIL_OPTIONS,
            ), 404
        equipment_id = eq[0]

        if request.method == "GET":
            return render_template(
                "meter_test_form.html",
                equipment_code=code,
                error=None,
                form={},
                parameters=_METER_PARAMETERS,
                pass_fail_options=_PASS_FAIL_OPTIONS,
            )

        form = {
            "test_date": (request.form.get("test_date") or "").strip(),
            "staff": (request.form.get("staff") or "").strip(),
            "parameter_type": (request.form.get("parameter_type") or "").strip(),
            "round_number": (request.form.get("round_number") or "").strip(),
            "reference_value": (request.form.get("reference_value") or "").strip(),
            "measured_value": (request.form.get("measured_value") or "").strip(),
            "pass_fail": (request.form.get("pass_fail") or "").strip(),
            "action_taken": (request.form.get("action_taken") or "").strip(),
        }

        def _form_error(msg):
            return render_template(
                "meter_test_form.html",
                equipment_code=code,
                error=msg,
                form=form,
                parameters=_METER_PARAMETERS,
                pass_fail_options=_PASS_FAIL_OPTIONS,
            ), 400

        if not form["test_date"]:
            return _form_error("Test date is required.")
        try:
            test_date = datetime.strptime(form["test_date"], "%Y-%m-%d").date()
        except ValueError:
            return _form_error("Test date must be a valid date.")

        if form["parameter_type"] not in _METER_PARAMETERS:
            return _form_error("Parameter must be pH, DO, or EC.")

        measured_value, meas_err = _parse_optional_float(form["measured_value"])
        if meas_err or measured_value is None:
            return _form_error("Measured value is required and must be a number.")

        reference_value, ref_err = _parse_optional_float(form["reference_value"])
        if ref_err:
            return _form_error("Reference value must be a number.")

        round_number, round_err = _parse_optional_int(form["round_number"])
        if round_err:
            return _form_error("Round number must be a whole number.")

        pass_fail = form["pass_fail"] or None
        if pass_fail and pass_fail not in _PASS_FAIL_OPTIONS:
            return _form_error("Pass/Fail must be Pass or Fail.")

        staff = form["staff"] or None
        action_taken = form["action_taken"] or None
        difference = None
        if measured_value is not None and reference_value is not None:
            difference = measured_value - reference_value

        try:
            cur.execute(
                "SELECT session_type_id FROM lst_session_type WHERE name = %s",
                ("Quarterly maintenance",),
            )
            st = cur.fetchone()
            if not st:
                conn.rollback()
                return _form_error("Could not save meter test right now. Please try again in a moment.")
            session_type_id = st[0]

            summary = f"Staff meter test {code} ({form['parameter_type']})"
            cur.execute(
                """
                INSERT INTO session (session_type_id, date_start, date_end, staff, summary)
                VALUES (%s, %s, %s, %s, %s) RETURNING session_id
                """,
                (session_type_id, test_date, test_date, staff, summary),
            )
            session_id = cur.fetchone()[0]

            cur.execute(
                """
                INSERT INTO meter_testing (
                    session_id, equipment_id, parameter_type, round_number,
                    reference_value, measured_value, difference, pass_fail, action_taken
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    session_id,
                    equipment_id,
                    form["parameter_type"],
                    round_number,
                    reference_value,
                    measured_value,
                    difference,
                    pass_fail,
                    action_taken,
                ),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            return render_template(
                "meter_test_form.html",
                equipment_code=code,
                error="Could not save meter test right now. Please try again in a moment.",
                form=form,
                parameters=_METER_PARAMETERS,
                pass_fail_options=_PASS_FAIL_OPTIONS,
            ), 500

        return redirect(url_for("equipment_detail_page", equipment_code=code))
    finally:
        conn.close()


# --- Volunteers (staff volunteer management v1) ---

_VOLUNTEER_STATUSES = ("Active", "Inactive", "Parent", "Unknown")
_TRAINING_LOG_STATUSES = ("Passed", "Not Started")


def _form_bool(form, name):
    """Checkbox / truthy form values → bool."""
    return str(form.get(name, "")).strip().lower() in ("1", "true", "yes", "on", "x")


def _parse_optional_date(raw):
    """Parse YYYY-MM-DD to date, or (None, None) if blank, or (None, 'invalid')."""
    if raw is None:
        return None, None
    s = str(raw).strip()
    if not s:
        return None, None
    try:
        return datetime.strptime(s, "%Y-%m-%d").date(), None
    except (TypeError, ValueError):
        return None, "invalid"


def _volunteer_row_to_dict(row):
    return {
        "volunteer_id": row[0],
        "first_name": row[1],
        "last_name": row[2],
        "perfect_id": row[3],
        "is_under_17": bool(row[4]),
        "email": row[5],
        "alt_email": row[6],
        "phone": row[7],
        "alt_phone": row[8],
        "address": row[9],
        "city_id": row[10],
        "city_name": row[11],
        "state": (row[12].strip() if row[12] is not None else None),
        "zip_code": row[13],
        "active_cat": bool(row[14]),
        "active_bat": bool(row[15]),
        "active_bact": bool(row[16]),
        "status": row[17],
        "notes": row[18],
    }


def _empty_volunteer_form(defaults=None):
    form = {
        "first_name": "",
        "last_name": "",
        "perfect_id": "",
        "email": "",
        "alt_email": "",
        "phone": "",
        "alt_phone": "",
        "address": "",
        "city_id": "",
        "state": "NJ",
        "zip_code": "",
        "status": "Active",
        "active_cat": False,
        "active_bat": False,
        "active_bact": False,
        "is_under_17": False,
        "notes": "",
    }
    if defaults:
        form.update(defaults)
    return form


def _volunteer_form_from_request():
    return {
        "first_name": (request.form.get("first_name") or "").strip(),
        "last_name": (request.form.get("last_name") or "").strip(),
        "perfect_id": (request.form.get("perfect_id") or "").strip(),
        "email": (request.form.get("email") or "").strip(),
        "alt_email": (request.form.get("alt_email") or "").strip(),
        "phone": (request.form.get("phone") or "").strip(),
        "alt_phone": (request.form.get("alt_phone") or "").strip(),
        "address": (request.form.get("address") or "").strip(),
        "city_id": (request.form.get("city_id") or "").strip(),
        "state": (request.form.get("state") or "").strip(),
        "zip_code": (request.form.get("zip_code") or "").strip(),
        "status": (request.form.get("status") or "").strip(),
        "active_cat": _form_bool(request.form, "active_cat"),
        "active_bat": _form_bool(request.form, "active_bat"),
        "active_bact": _form_bool(request.form, "active_bact"),
        "is_under_17": _form_bool(request.form, "is_under_17"),
        "notes": (request.form.get("notes") or "").strip(),
    }


def _volunteer_to_form(v):
    return {
        "first_name": v.get("first_name") or "",
        "last_name": v.get("last_name") or "",
        "perfect_id": v.get("perfect_id") or "",
        "email": v.get("email") or "",
        "alt_email": v.get("alt_email") or "",
        "phone": v.get("phone") or "",
        "alt_phone": v.get("alt_phone") or "",
        "address": v.get("address") or "",
        "city_id": "" if v.get("city_id") is None else str(v.get("city_id")),
        "state": v.get("state") or "",
        "zip_code": v.get("zip_code") or "",
        "status": v.get("status") or "Unknown",
        "active_cat": bool(v.get("active_cat")),
        "active_bat": bool(v.get("active_bat")),
        "active_bact": bool(v.get("active_bact")),
        "is_under_17": bool(v.get("is_under_17")),
        "notes": v.get("notes") or "",
    }


def _validate_volunteer_form(cur, form):
    """
    Validate volunteer create/edit form fields.
    Returns (error_message_or_None, city_id_or_None, state_val_or_None).
    Mutates form['state'] to normalized 2-letter (or '').
    """
    if not form["first_name"] or not form["last_name"]:
        return "First name and last name are required.", None, None
    if form["status"] not in _VOLUNTEER_STATUSES:
        return "Status must be Active, Inactive, Parent, or Unknown.", None, None

    state_val = form["state"].upper() if form["state"] else None
    if state_val is not None and len(state_val) != 2:
        return "State must be a 2-letter code (for example NJ).", None, None
    form["state"] = state_val or ""

    city_id = None
    if form["city_id"]:
        city_id, city_err = _parse_optional_int(form["city_id"])
        if city_err or city_id is None:
            return "Municipality selection is invalid.", None, None
        cur.execute("SELECT 1 FROM municipality WHERE municipality_id = %s", (city_id,))
        if not cur.fetchone():
            return "Municipality selection is invalid.", None, None
    return None, city_id, state_val


def _load_municipalities(cur):
    cur.execute("SELECT municipality_id, name FROM municipality ORDER BY name")
    return [{"municipality_id": r[0], "name": r[1]} for r in cur.fetchall()]


def _load_volunteer_name(cur, volunteer_id):
    cur.execute(
        "SELECT first_name, last_name FROM volunteer WHERE volunteer_id = %s",
        (volunteer_id,),
    )
    row = cur.fetchone()
    if not row:
        return None
    name = ((row[0] or "") + " " + (row[1] or "")).strip()
    return name or ("Volunteer " + str(volunteer_id))


def _load_roles(cur):
    cur.execute("SELECT role_id, name FROM lst_role ORDER BY name")
    return [{"role_id": r[0], "name": r[1]} for r in cur.fetchall()]


def _load_sites_for_assign(cur):
    cur.execute("""
        SELECT s.site_id, s.site_code, w.name AS waterbody_name
        FROM site s
        LEFT JOIN waterbody w ON w.waterbody_id = s.waterbody_id
        WHERE s.is_active = true
        ORDER BY s.site_code
        """)
    return [
        {
            "site_id": r[0],
            "site_code": r[1],
            "label": r[1] + ((" – " + r[2]) if r[2] else ""),
        }
        for r in cur.fetchall()
    ]


def _load_training_types(cur):
    cur.execute("SELECT training_type_id, name FROM lst_training_type ORDER BY name")
    return [{"training_type_id": r[0], "name": r[1]} for r in cur.fetchall()]


def _format_training_session_label(training_date, type_name, trainer, location):
    parts = [type_name or "Unspecified training"]
    if training_date:
        parts.append(str(training_date))
    if trainer:
        parts.append(trainer)
    elif location:
        parts.append(location)
    return " · ".join(parts)


def _load_training_sessions(cur, limit=250):
    cur.execute(
        """
        SELECT t.training_id, t.training_date::text,
               COALESCE(tt.name, 'Unspecified') AS training_type,
               t.trainer, t.location
        FROM training t
        LEFT JOIN lst_training_type tt ON tt.training_type_id = t.training_type_id
        ORDER BY t.training_date DESC NULLS LAST, t.training_id DESC
        LIMIT %s
        """,
        (limit,),
    )
    sessions = []
    for r in cur.fetchall():
        sessions.append(
            {
                "training_id": r[0],
                "training_date": r[1],
                "training_type": r[2],
                "trainer": r[3],
                "location": r[4],
                "label": _format_training_session_label(r[1], r[2], r[3], r[4]),
            }
        )
    return sessions


def _refresh_training_attendee_count(cur, training_id):
    cur.execute(
        """
        UPDATE training
        SET total_attendees = (
            SELECT COUNT(*) FROM training_log WHERE training_id = %s
        )
        WHERE training_id = %s
        """,
        (training_id, training_id),
    )


_VOLUNTEER_SELECT = """
    SELECT v.volunteer_id, v.first_name, v.last_name, v.perfect_id, v.is_under_17,
           v.email, v.alt_email, v.phone, v.alt_phone, v.address,
           v.city_id, m.name AS city_name, v.state, v.zip_code,
           v.active_cat, v.active_bat, v.active_bact, v.status, v.notes
    FROM volunteer v
    LEFT JOIN municipality m ON m.municipality_id = v.city_id
"""


@app.route("/api/volunteers")
def api_volunteers():
    """List volunteers for staff management (searchable client-side)."""
    conn, err = get_db_or_503()
    if err:
        return err
    try:
        cur = conn.cursor()
        cur.execute(_VOLUNTEER_SELECT + " ORDER BY v.last_name, v.first_name, v.volunteer_id")
        rows = cur.fetchall()
        return jsonify([_volunteer_row_to_dict(r) for r in rows])
    finally:
        conn.close()


@app.route("/api/volunteers/<int:volunteer_id>")
def api_volunteer_detail(volunteer_id):
    """Volunteer profile plus read-only training history and site assignments."""
    conn, err = get_db_or_503()
    if err:
        return err
    try:
        cur = conn.cursor()
        cur.execute(_VOLUNTEER_SELECT + " WHERE v.volunteer_id = %s", (volunteer_id,))
        row = cur.fetchone()
        if not row:
            return jsonify({"error": "Volunteer not found"}), 404
        vol = _volunteer_row_to_dict(row)

        cur.execute("""
            SELECT COALESCE(tt.name, 'Unspecified') AS training_type,
                   t.training_date::text, tl.status, tl.expiration_date::text, t.trainer
            FROM training_log tl
            JOIN training t ON t.training_id = tl.training_id
            LEFT JOIN lst_training_type tt ON tt.training_type_id = t.training_type_id
            WHERE tl.volunteer_id = %s
            ORDER BY t.training_date DESC NULLS LAST, tl.training_log_id DESC
            """, (volunteer_id,))
        vol["trainings"] = [
            {
                "training_type": r[0],
                "training_date": r[1],
                "status": r[2],
                "expiration_date": r[3],
                "trainer": r[4],
            }
            for r in cur.fetchall()
        ]

        cur.execute("""
            SELECT a.assignment_id, s.site_code, w.name AS waterbody_name, r.name AS role_name,
                   a.start_date::text, a.end_date::text
            FROM junc_assignments a
            JOIN site s ON s.site_id = a.site_id
            LEFT JOIN waterbody w ON w.waterbody_id = s.waterbody_id
            LEFT JOIN lst_role r ON r.role_id = a.role_id
            WHERE a.volunteer_id = %s
            ORDER BY (a.end_date IS NULL) DESC, a.start_date DESC NULLS LAST, s.site_code
            """, (volunteer_id,))
        vol["assignments"] = [
            {
                "assignment_id": r[0],
                "site_code": r[1],
                "waterbody_name": r[2],
                "role": r[3] or "Unspecified",
                "start_date": r[4],
                "end_date": r[5],
                "is_active": r[5] is None,
            }
            for r in cur.fetchall()
        ]
        return jsonify(vol)
    finally:
        conn.close()


def _load_list(loader, what):
    """Run a list query for a server-rendered table page; None (the page shows a retry) on failure."""
    conn = None
    try:
        conn = get_db()
        return loader(conn.cursor())
    except Exception:
        app.logger.exception("%s list failed", what)
        return None
    finally:
        if conn is not None:
            conn.close()


@app.route("/volunteers")
def volunteers_page():
    def load(cur):
        cur.execute(_VOLUNTEER_SELECT + " ORDER BY v.last_name, v.first_name, v.volunteer_id")
        return [_volunteer_row_to_dict(r) for r in cur.fetchall()]
    return render_template("volunteers.html", volunteers=_load_list(load, "volunteer"))


@app.route("/volunteers/new", methods=["GET", "POST"])
def volunteer_new():
    """
    Staff form to create a new volunteer record.
    NOTE: Write access is intentionally open in this milestone. Protect this route
    (auth / network restriction) before any production deployment.
    """
    conn, err = get_db_or_503()
    if err:
        return render_template(
            "volunteer_new.html",
            error="Service temporarily unavailable. Please try again in a moment.",
            form=_empty_volunteer_form(),
            municipalities=[],
            statuses=_VOLUNTEER_STATUSES,
        ), 503

    try:
        cur = conn.cursor()
        municipalities = _load_municipalities(cur)

        if request.method == "GET":
            return render_template(
                "volunteer_new.html",
                error=None,
                form=_empty_volunteer_form(),
                municipalities=municipalities,
                statuses=_VOLUNTEER_STATUSES,
            )

        form = _volunteer_form_from_request()

        def _form_error(msg):
            return render_template(
                "volunteer_new.html",
                error=msg,
                form=form,
                municipalities=municipalities,
                statuses=_VOLUNTEER_STATUSES,
            ), 400

        val_err, city_id, state_val = _validate_volunteer_form(cur, form)
        if val_err:
            return _form_error(val_err)

        try:
            cur.execute(
                """
                INSERT INTO volunteer (
                    first_name, last_name, perfect_id, email, alt_email, phone, alt_phone,
                    address, city_id, state, zip_code, status,
                    active_cat, active_bat, active_bact, is_under_17, notes
                ) VALUES (
                    %s, %s, %s, %s, %s, %s, %s,
                    %s, %s, COALESCE(%s, 'NJ'), %s, %s::volunteer_status_enum,
                    %s, %s, %s, %s, %s
                )
                RETURNING volunteer_id
                """,
                (
                    form["first_name"],
                    form["last_name"],
                    form["perfect_id"] or None,
                    form["email"] or None,
                    form["alt_email"] or None,
                    form["phone"] or None,
                    form["alt_phone"] or None,
                    form["address"] or None,
                    city_id,
                    state_val,
                    form["zip_code"] or None,
                    form["status"],
                    form["active_cat"],
                    form["active_bat"],
                    form["active_bact"],
                    form["is_under_17"],
                    form["notes"] or None,
                ),
            )
            new_id = cur.fetchone()[0]
            conn.commit()
        except Exception:
            conn.rollback()
            return render_template(
                "volunteer_new.html",
                error="Could not save volunteer right now. Please try again in a moment.",
                form=form,
                municipalities=municipalities,
                statuses=_VOLUNTEER_STATUSES,
            ), 500

        return redirect(url_for("volunteer_detail_page", volunteer_id=new_id))
    finally:
        conn.close()


@app.route("/volunteers/<int:volunteer_id>")
def volunteer_detail_page(volunteer_id):
    return render_template("volunteer_detail.html", volunteer_id=volunteer_id)


@app.route("/volunteers/<int:volunteer_id>/edit", methods=["GET", "POST"])
def volunteer_edit(volunteer_id):
    """
    Staff form to edit an existing volunteer record.
    NOTE: Write access is intentionally open in this milestone. Protect this route
    (auth / network restriction) before any production deployment.
    """
    conn, err = get_db_or_503()
    if err:
        return render_template(
            "volunteer_edit.html",
            volunteer_id=volunteer_id,
            error="Service temporarily unavailable. Please try again in a moment.",
            form=_empty_volunteer_form(),
            municipalities=[],
            statuses=_VOLUNTEER_STATUSES,
        ), 503

    try:
        cur = conn.cursor()
        cur.execute(_VOLUNTEER_SELECT + " WHERE v.volunteer_id = %s", (volunteer_id,))
        row = cur.fetchone()
        if not row:
            return render_template(
                "volunteer_edit.html",
                volunteer_id=volunteer_id,
                error="Volunteer not found.",
                form=_empty_volunteer_form(),
                municipalities=[],
                statuses=_VOLUNTEER_STATUSES,
            ), 404
        vol = _volunteer_row_to_dict(row)
        municipalities = _load_municipalities(cur)

        if request.method == "GET":
            return render_template(
                "volunteer_edit.html",
                volunteer_id=volunteer_id,
                error=None,
                form=_volunteer_to_form(vol),
                municipalities=municipalities,
                statuses=_VOLUNTEER_STATUSES,
            )

        form = _volunteer_form_from_request()

        def _form_error(msg):
            return render_template(
                "volunteer_edit.html",
                volunteer_id=volunteer_id,
                error=msg,
                form=form,
                municipalities=municipalities,
                statuses=_VOLUNTEER_STATUSES,
            ), 400

        val_err, city_id, state_val = _validate_volunteer_form(cur, form)
        if val_err:
            return _form_error(val_err)

        try:
            cur.execute(
                """
                UPDATE volunteer SET
                    first_name = %s,
                    last_name = %s,
                    perfect_id = %s,
                    email = %s,
                    alt_email = %s,
                    phone = %s,
                    alt_phone = %s,
                    address = %s,
                    city_id = %s,
                    state = COALESCE(%s, state),
                    zip_code = %s,
                    status = %s::volunteer_status_enum,
                    active_cat = %s,
                    active_bat = %s,
                    active_bact = %s,
                    is_under_17 = %s,
                    notes = %s,
                    updated_at = NOW()
                WHERE volunteer_id = %s
                """,
                (
                    form["first_name"],
                    form["last_name"],
                    form["perfect_id"] or None,
                    form["email"] or None,
                    form["alt_email"] or None,
                    form["phone"] or None,
                    form["alt_phone"] or None,
                    form["address"] or None,
                    city_id,
                    state_val,
                    form["zip_code"] or None,
                    form["status"],
                    form["active_cat"],
                    form["active_bat"],
                    form["active_bact"],
                    form["is_under_17"],
                    form["notes"] or None,
                    volunteer_id,
                ),
            )
            if cur.rowcount != 1:
                conn.rollback()
                return _form_error("Volunteer not found.")
            conn.commit()
        except Exception:
            conn.rollback()
            return render_template(
                "volunteer_edit.html",
                volunteer_id=volunteer_id,
                error="Could not save volunteer right now. Please try again in a moment.",
                form=form,
                municipalities=municipalities,
                statuses=_VOLUNTEER_STATUSES,
            ), 500

        return redirect(url_for("volunteer_detail_page", volunteer_id=volunteer_id))
    finally:
        conn.close()


@app.route("/volunteers/<int:volunteer_id>/assignments/new", methods=["GET", "POST"])
def volunteer_assignment_new(volunteer_id):
    """Assign a volunteer to a site (junc_assignments)."""
    conn, err = get_db_or_503()
    if err:
        return render_template(
            "volunteer_assignment_form.html",
            volunteer_id=volunteer_id,
            volunteer_name="Volunteer",
            mode="new",
            assignment_id=None,
            error="Service temporarily unavailable. Please try again in a moment.",
            form={},
            sites=[],
            roles=[],
            current_assignments=[],
        ), 503

    try:
        cur = conn.cursor()
        volunteer_name = _load_volunteer_name(cur, volunteer_id)
        if not volunteer_name:
            return render_template(
                "volunteer_assignment_form.html",
                volunteer_id=volunteer_id,
                volunteer_name="Volunteer",
                mode="new",
                assignment_id=None,
                error="Volunteer not found.",
                form={},
                sites=[],
                roles=[],
                current_assignments=[],
            ), 404

        sites = _load_sites_for_assign(cur)
        roles = _load_roles(cur)
        cur.execute("""
            SELECT s.site_code, r.name AS role_name, a.start_date::text, a.end_date::text
            FROM junc_assignments a
            JOIN site s ON s.site_id = a.site_id
            LEFT JOIN lst_role r ON r.role_id = a.role_id
            WHERE a.volunteer_id = %s
            ORDER BY (a.end_date IS NULL) DESC, a.start_date DESC NULLS LAST, s.site_code
            """, (volunteer_id,))
        current_assignments = [
            {
                "site_code": r[0],
                "role": r[1] or "Unspecified",
                "start_date": r[2],
                "end_date": r[3],
                "is_active": r[3] is None,
            }
            for r in cur.fetchall()
        ]

        empty_form = {"site_id": "", "role_id": "", "start_date": "", "end_date": ""}

        if request.method == "GET":
            return render_template(
                "volunteer_assignment_form.html",
                volunteer_id=volunteer_id,
                volunteer_name=volunteer_name,
                mode="new",
                assignment_id=None,
                error=None,
                form=empty_form,
                sites=sites,
                roles=roles,
                current_assignments=current_assignments,
            )

        form = {
            "site_id": (request.form.get("site_id") or "").strip(),
            "role_id": (request.form.get("role_id") or "").strip(),
            "start_date": (request.form.get("start_date") or "").strip(),
            "end_date": (request.form.get("end_date") or "").strip(),
        }

        def _form_error(msg):
            return render_template(
                "volunteer_assignment_form.html",
                volunteer_id=volunteer_id,
                volunteer_name=volunteer_name,
                mode="new",
                assignment_id=None,
                error=msg,
                form=form,
                sites=sites,
                roles=roles,
                current_assignments=current_assignments,
            ), 400

        site_id, site_err = _parse_optional_int(form["site_id"])
        if site_err or site_id is None:
            return _form_error("Site is required.")
        cur.execute("SELECT 1 FROM site WHERE site_id = %s", (site_id,))
        if not cur.fetchone():
            return _form_error("Site selection is invalid.")

        role_id = None
        if form["role_id"]:
            role_id, role_err = _parse_optional_int(form["role_id"])
            if role_err or role_id is None:
                return _form_error("Role selection is invalid.")
            cur.execute("SELECT 1 FROM lst_role WHERE role_id = %s", (role_id,))
            if not cur.fetchone():
                return _form_error("Role selection is invalid.")

        start_date, start_err = _parse_optional_date(form["start_date"])
        if start_err:
            return _form_error("Start date must be a valid date.")
        end_date, end_err = _parse_optional_date(form["end_date"])
        if end_err:
            return _form_error("End date must be a valid date.")
        if start_date and end_date and end_date < start_date:
            return _form_error("End date cannot be before start date.")

        cur.execute(
            "SELECT 1 FROM junc_assignments WHERE volunteer_id = %s AND site_id = %s",
            (volunteer_id, site_id),
        )
        if cur.fetchone():
            return _form_error(
                "This volunteer already has an assignment for that site. "
                "Edit the existing assignment instead of creating a new one."
            )

        try:
            cur.execute(
                """
                INSERT INTO junc_assignments (volunteer_id, site_id, role_id, start_date, end_date)
                VALUES (%s, %s, %s, %s, %s)
                """,
                (volunteer_id, site_id, role_id, start_date, end_date),
            )
            conn.commit()
        except psycopg2.IntegrityError:
            conn.rollback()
            return _form_error(
                "This volunteer already has an assignment for that site. "
                "Edit the existing assignment instead of creating a new one."
            )
        except Exception:
            conn.rollback()
            return render_template(
                "volunteer_assignment_form.html",
                volunteer_id=volunteer_id,
                volunteer_name=volunteer_name,
                mode="new",
                assignment_id=None,
                error="Could not save assignment right now. Please try again in a moment.",
                form=form,
                sites=sites,
                roles=roles,
                current_assignments=current_assignments,
            ), 500

        return redirect(url_for("volunteer_detail_page", volunteer_id=volunteer_id))
    finally:
        conn.close()


@app.route(
    "/volunteers/<int:volunteer_id>/assignments/<int:assignment_id>/edit",
    methods=["GET", "POST"],
)
def volunteer_assignment_edit(volunteer_id, assignment_id):
    """Edit role/dates for an existing assignment (including ending it)."""
    conn, err = get_db_or_503()
    if err:
        return render_template(
            "volunteer_assignment_form.html",
            volunteer_id=volunteer_id,
            volunteer_name="Volunteer",
            mode="edit",
            assignment_id=assignment_id,
            error="Service temporarily unavailable. Please try again in a moment.",
            form={},
            sites=[],
            roles=[],
            current_assignments=[],
            site_label="",
        ), 503

    try:
        cur = conn.cursor()
        volunteer_name = _load_volunteer_name(cur, volunteer_id)
        if not volunteer_name:
            return render_template(
                "volunteer_assignment_form.html",
                volunteer_id=volunteer_id,
                volunteer_name="Volunteer",
                mode="edit",
                assignment_id=assignment_id,
                error="Volunteer not found.",
                form={},
                sites=[],
                roles=[],
                current_assignments=[],
                site_label="",
            ), 404

        cur.execute("""
            SELECT a.assignment_id, a.site_id, a.role_id, a.start_date::text, a.end_date::text,
                   s.site_code, w.name AS waterbody_name
            FROM junc_assignments a
            JOIN site s ON s.site_id = a.site_id
            LEFT JOIN waterbody w ON w.waterbody_id = s.waterbody_id
            WHERE a.assignment_id = %s AND a.volunteer_id = %s
            """, (assignment_id, volunteer_id))
        row = cur.fetchone()
        if not row:
            return render_template(
                "volunteer_assignment_form.html",
                volunteer_id=volunteer_id,
                volunteer_name=volunteer_name,
                mode="edit",
                assignment_id=assignment_id,
                error="Assignment not found for this volunteer.",
                form={},
                sites=[],
                roles=_load_roles(cur),
                current_assignments=[],
                site_label="",
            ), 404

        site_label = row[5] + ((" – " + row[6]) if row[6] else "")
        roles = _load_roles(cur)
        form_from_db = {
            "site_id": str(row[1]),
            "role_id": "" if row[2] is None else str(row[2]),
            "start_date": row[3] or "",
            "end_date": row[4] or "",
        }

        if request.method == "GET":
            return render_template(
                "volunteer_assignment_form.html",
                volunteer_id=volunteer_id,
                volunteer_name=volunteer_name,
                mode="edit",
                assignment_id=assignment_id,
                error=None,
                form=form_from_db,
                sites=[],
                roles=roles,
                current_assignments=[],
                site_label=site_label,
            )

        form = {
            "site_id": form_from_db["site_id"],
            "role_id": (request.form.get("role_id") or "").strip(),
            "start_date": (request.form.get("start_date") or "").strip(),
            "end_date": (request.form.get("end_date") or "").strip(),
        }

        def _form_error(msg):
            return render_template(
                "volunteer_assignment_form.html",
                volunteer_id=volunteer_id,
                volunteer_name=volunteer_name,
                mode="edit",
                assignment_id=assignment_id,
                error=msg,
                form=form,
                sites=[],
                roles=roles,
                current_assignments=[],
                site_label=site_label,
            ), 400

        role_id = None
        if form["role_id"]:
            role_id, role_err = _parse_optional_int(form["role_id"])
            if role_err or role_id is None:
                return _form_error("Role selection is invalid.")
            cur.execute("SELECT 1 FROM lst_role WHERE role_id = %s", (role_id,))
            if not cur.fetchone():
                return _form_error("Role selection is invalid.")

        start_date, start_err = _parse_optional_date(form["start_date"])
        if start_err:
            return _form_error("Start date must be a valid date.")
        end_date, end_err = _parse_optional_date(form["end_date"])
        if end_err:
            return _form_error("End date must be a valid date.")
        if start_date and end_date and end_date < start_date:
            return _form_error("End date cannot be before start date.")

        try:
            cur.execute(
                """
                UPDATE junc_assignments
                SET role_id = %s, start_date = %s, end_date = %s
                WHERE assignment_id = %s AND volunteer_id = %s
                """,
                (role_id, start_date, end_date, assignment_id, volunteer_id),
            )
            if cur.rowcount != 1:
                conn.rollback()
                return _form_error("Assignment not found for this volunteer.")
            conn.commit()
        except Exception:
            conn.rollback()
            return render_template(
                "volunteer_assignment_form.html",
                volunteer_id=volunteer_id,
                volunteer_name=volunteer_name,
                mode="edit",
                assignment_id=assignment_id,
                error="Could not save assignment right now. Please try again in a moment.",
                form=form,
                sites=[],
                roles=roles,
                current_assignments=[],
                site_label=site_label,
            ), 500

        return redirect(url_for("volunteer_detail_page", volunteer_id=volunteer_id))
    finally:
        conn.close()


@app.route("/trainings/new", methods=["GET", "POST"])
def training_session_new():
    """
    Create a training session/event (training table only).
    Optional ?volunteer_id=N returns to that volunteer's attendance form after create.
    """
    volunteer_id_raw = (request.values.get("volunteer_id") or "").strip()
    return_volunteer_id = None
    if volunteer_id_raw:
        return_volunteer_id, _ = _parse_optional_int(volunteer_id_raw)
        if return_volunteer_id is None:
            return_volunteer_id = None

    today = date.today().isoformat()
    empty_form = {
        "training_type_id": "",
        "training_date": today,
        "trainer": "",
        "location": "",
        "notes": "",
    }

    conn, err = get_db_or_503()
    if err:
        return render_template(
            "training_new.html",
            error="Service temporarily unavailable. Please try again in a moment.",
            form=empty_form,
            training_types=[],
            volunteer_id=return_volunteer_id,
            volunteer_name=None,
        ), 503

    try:
        cur = conn.cursor()
        training_types = _load_training_types(cur)
        volunteer_name = None
        if return_volunteer_id is not None:
            volunteer_name = _load_volunteer_name(cur, return_volunteer_id)
            if not volunteer_name:
                return_volunteer_id = None

        if request.method == "GET":
            return render_template(
                "training_new.html",
                error=None,
                form=empty_form,
                training_types=training_types,
                volunteer_id=return_volunteer_id,
                volunteer_name=volunteer_name,
            )

        form = {
            "training_type_id": (request.form.get("training_type_id") or "").strip(),
            "training_date": (request.form.get("training_date") or "").strip(),
            "trainer": (request.form.get("trainer") or "").strip(),
            "location": (request.form.get("location") or "").strip(),
            "notes": (request.form.get("notes") or "").strip(),
        }

        def _form_error(msg):
            return render_template(
                "training_new.html",
                error=msg,
                form=form,
                training_types=training_types,
                volunteer_id=return_volunteer_id,
                volunteer_name=volunteer_name,
            ), 400

        if not form["training_date"]:
            return _form_error("Training date is required.")
        training_date, date_err = _parse_optional_date(form["training_date"])
        if date_err or training_date is None:
            return _form_error("Training date must be a valid date.")

        training_type_id = None
        if form["training_type_id"]:
            training_type_id, tt_err = _parse_optional_int(form["training_type_id"])
            if tt_err or training_type_id is None:
                return _form_error("Training type selection is invalid.")
            cur.execute(
                "SELECT 1 FROM lst_training_type WHERE training_type_id = %s",
                (training_type_id,),
            )
            if not cur.fetchone():
                return _form_error("Training type selection is invalid.")

        try:
            cur.execute(
                """
                INSERT INTO training (
                    training_type_id, training_date, trainer, location, notes, total_attendees
                ) VALUES (%s, %s, %s, %s, %s, 0)
                RETURNING training_id
                """,
                (
                    training_type_id,
                    training_date,
                    form["trainer"] or None,
                    form["location"] or None,
                    form["notes"] or None,
                ),
            )
            training_id = cur.fetchone()[0]
            conn.commit()
        except Exception:
            conn.rollback()
            return render_template(
                "training_new.html",
                error="Could not save training session right now. Please try again in a moment.",
                form=form,
                training_types=training_types,
                volunteer_id=return_volunteer_id,
                volunteer_name=volunteer_name,
            ), 500

        if return_volunteer_id is not None:
            return redirect(
                url_for(
                    "volunteer_training_new",
                    volunteer_id=return_volunteer_id,
                    training_id=training_id,
                )
            )
        return redirect(url_for("training_detail_page", training_id=training_id))
    finally:
        conn.close()


@app.route("/trainings/<int:training_id>")
def training_detail_page(training_id):
    """Compact training session view with attendees."""
    conn, err = get_db_or_503()
    if err:
        return render_template(
            "training_detail.html",
            error="Service temporarily unavailable. Please try again in a moment.",
            session=None,
            attendees=[],
        ), 503
    try:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT t.training_id, t.training_date::text,
                   COALESCE(tt.name, 'Unspecified') AS training_type,
                   t.trainer, t.location, t.notes, t.total_attendees
            FROM training t
            LEFT JOIN lst_training_type tt ON tt.training_type_id = t.training_type_id
            WHERE t.training_id = %s
            """,
            (training_id,),
        )
        row = cur.fetchone()
        if not row:
            return render_template(
                "training_detail.html",
                error="Training session not found.",
                session=None,
                attendees=[],
            ), 404
        session = {
            "training_id": row[0],
            "training_date": row[1],
            "training_type": row[2],
            "trainer": row[3],
            "location": row[4],
            "notes": row[5],
            "total_attendees": row[6],
        }
        cur.execute(
            """
            SELECT v.volunteer_id, v.first_name, v.last_name, tl.status, tl.expiration_date::text
            FROM training_log tl
            JOIN volunteer v ON v.volunteer_id = tl.volunteer_id
            WHERE tl.training_id = %s
            ORDER BY v.last_name, v.first_name, v.volunteer_id
            """,
            (training_id,),
        )
        attendees = [
            {
                "volunteer_id": r[0],
                "name": ((r[1] or "") + " " + (r[2] or "")).strip() or ("Volunteer " + str(r[0])),
                "status": r[3],
                "expiration_date": r[4],
            }
            for r in cur.fetchall()
        ]
        return render_template(
            "training_detail.html",
            error=None,
            session=session,
            attendees=attendees,
        )
    finally:
        conn.close()


@app.route("/volunteers/<int:volunteer_id>/training/new", methods=["GET", "POST"])
def volunteer_training_new(volunteer_id):
    """
    Record attendance for an existing training session (training_log only).
    Optional ?training_id=N preselects a session (e.g. after creating one).
    """
    preset_training_id = (request.values.get("training_id") or "").strip()
    empty_form = {
        "training_id": preset_training_id,
        "status": "Passed",
        "expiration_date": "",
    }

    conn, err = get_db_or_503()
    if err:
        return render_template(
            "volunteer_training_form.html",
            volunteer_id=volunteer_id,
            volunteer_name="Volunteer",
            error="Service temporarily unavailable. Please try again in a moment.",
            form=empty_form,
            sessions=[],
            statuses=_TRAINING_LOG_STATUSES,
        ), 503

    try:
        cur = conn.cursor()
        volunteer_name = _load_volunteer_name(cur, volunteer_id)
        if not volunteer_name:
            return render_template(
                "volunteer_training_form.html",
                volunteer_id=volunteer_id,
                volunteer_name="Volunteer",
                error="Volunteer not found.",
                form=empty_form,
                sessions=[],
                statuses=_TRAINING_LOG_STATUSES,
            ), 404

        sessions = _load_training_sessions(cur)

        if request.method == "GET":
            return render_template(
                "volunteer_training_form.html",
                volunteer_id=volunteer_id,
                volunteer_name=volunteer_name,
                error=None,
                form=empty_form,
                sessions=sessions,
                statuses=_TRAINING_LOG_STATUSES,
            )

        form = {
            "training_id": (request.form.get("training_id") or "").strip(),
            "status": (request.form.get("status") or "").strip(),
            "expiration_date": (request.form.get("expiration_date") or "").strip(),
        }

        def _form_error(msg):
            return render_template(
                "volunteer_training_form.html",
                volunteer_id=volunteer_id,
                volunteer_name=volunteer_name,
                error=msg,
                form=form,
                sessions=sessions,
                statuses=_TRAINING_LOG_STATUSES,
            ), 400

        training_id, tid_err = _parse_optional_int(form["training_id"])
        if tid_err or training_id is None:
            return _form_error("Training session is required.")
        cur.execute("SELECT 1 FROM training WHERE training_id = %s", (training_id,))
        if not cur.fetchone():
            return _form_error("Training session selection is invalid.")

        status_val = form["status"] or None
        if status_val and status_val not in _TRAINING_LOG_STATUSES:
            return _form_error("Attendance status is invalid.")

        expiration_date, exp_err = _parse_optional_date(form["expiration_date"])
        if exp_err:
            return _form_error("Expiration date must be a valid date.")

        cur.execute(
            """
            SELECT 1 FROM training_log
            WHERE training_id = %s AND volunteer_id = %s
            """,
            (training_id, volunteer_id),
        )
        if cur.fetchone():
            return _form_error(
                "This volunteer is already recorded for that training session."
            )

        try:
            cur.execute(
                """
                INSERT INTO training_log (
                    training_id, volunteer_id, status, expiration_date
                ) VALUES (%s, %s, %s, %s)
                """,
                (training_id, volunteer_id, status_val, expiration_date),
            )
            _refresh_training_attendee_count(cur, training_id)
            conn.commit()
        except psycopg2.IntegrityError:
            conn.rollback()
            return _form_error(
                "This volunteer is already recorded for that training session."
            )
        except Exception:
            conn.rollback()
            return render_template(
                "volunteer_training_form.html",
                volunteer_id=volunteer_id,
                volunteer_name=volunteer_name,
                error="Could not save attendance right now. Please try again in a moment.",
                form=form,
                sessions=sessions,
                statuses=_TRAINING_LOG_STATUSES,
            ), 500

        return redirect(url_for("volunteer_detail_page", volunteer_id=volunteer_id))
    finally:
        conn.close()


@app.route("/static/<path:path>")
def static_file(path):
    return send_from_directory(app.static_folder, path)


if __name__ == "__main__":
    port = int(os.getenv("PORT", "5000"))
    app.run(host="0.0.0.0", port=port, debug=os.getenv("FLASK_DEBUG", "false").lower() == "true")
