"""
Working-with-the-data tools that live inside existing pages (no new pages):

  * Review notes      visit page panel + Data quality "Open notes" tab (/notes/add, /notes/<id>/resolve)
  * Workbook export   Downloads page card -> /export/workbook.csv in the ALL DATA column layout
  * Site report       printable summary section on the site page (site_report())
  * Quality hub       counts for open notes and results over a standard (quality_counts())
"""
from __future__ import annotations

import io
import secrets
from datetime import date

from flask import Response, abort, redirect, request, session, url_for

from dashboard.qa_review import OPEN_NOTE_SQL, STANDARDS

# ---------------------------------------------------------------- review notes

NOTE_TABLES = {
    "visit": "Whole visit",
    "chemical": "Chemistry package",
    "bacteria": "E. coli record",
    "macro_analysis": "Bug scores",
    "habitat_assessment": "Habitat assessment",
}
_NOTE_PK = {"chemical": "chemical_id", "bacteria": "bacteria_id",
            "macro_analysis": "macro_analysis_id", "habitat_assessment": "habitat_id"}
MAX_NOTE = 2000


def parse_note_target(raw):
    """'chemical:12' -> ('chemical', 12); '' or 'visit' -> ('visit', None). Raises ValueError."""
    raw = (raw or "visit").strip()
    if raw == "visit":
        return "visit", None
    table, _, rid = raw.partition(":")
    if table not in _NOTE_PK or not rid.isdigit():
        raise ValueError("Choose what the note is about.")
    return table, int(rid)


def note_targets(cur, visit_id):
    """[(value, label)] for the records on this visit a note can be about."""
    out = [("visit", NOTE_TABLES["visit"])]
    for table, pk in _NOTE_PK.items():
        cur.execute(f"SELECT {pk} FROM {table} WHERE visit_id = %s ORDER BY {pk}", (visit_id,))
        for (rid,) in cur.fetchall():
            out.append((f"{table}:{rid}", f"{NOTE_TABLES[table]} {rid}"))
    return out


def load_visit_notes(cur, visit_id):
    """Notes for a visit (open first), or None when the notes table isn't installed yet."""
    try:
        cur.execute("SAVEPOINT notes_probe")
        cur.execute("""SELECT note_id, result_table, record_id, body, author, status,
                              to_char(created_at AT TIME ZONE 'America/New_York', 'Mon FMDD, YYYY'),
                              to_char(resolved_at AT TIME ZONE 'America/New_York', 'Mon FMDD, YYYY')
                       FROM record_note WHERE visit_id = %s
                       ORDER BY status = 'resolved', created_at DESC""", (visit_id,))
        rows = cur.fetchall()
        cur.execute("RELEASE SAVEPOINT notes_probe")
    except Exception:
        cur.execute("ROLLBACK TO SAVEPOINT notes_probe")
        return None
    keys = ["note_id", "result_table", "record_id", "body", "author", "status", "created", "resolved"]
    notes = [dict(zip(keys, r)) for r in rows]
    for n in notes:
        n["about"] = NOTE_TABLES[n["result_table"]] + (f" {n['record_id']}" if n["record_id"] else "")
    return notes


def note_csrf_token():
    if "note_csrf" not in session:
        session["note_csrf"] = secrets.token_hex(24)
    return session["note_csrf"]


def _check_csrf():
    sent = request.form.get("csrf", "")
    if not session.get("note_csrf") or not secrets.compare_digest(session["note_csrf"], sent):
        abort(400, "This form expired. Reload the page and try again.")


# ------------------------------------------------------------ workbook export

# The ALL DATA header row of All StreamWatch Data (v2026-10-26), in order.
WORKBOOK_HEADERS = [
    "Data Condition", "Notes", "Method", "Site", "Date", "Time",
    "Air Temperature (°C)", "Water Temperature (°C)", "Nitrate (mg/L)", "NIT4_GL", "Phosphate (mg/L)", "PHOS_GL",
    "pH", "PH_GL", "Turbidity (JTU/NTU)", "TURB_GL", "DO (ppm)", "DO (%)", "Conductivity (µS/cm)", "Chloride (mg/L)",
    "N.bat", "NJIS", "HGMI.Family", "HGMI.Genus", "CPMI", "FBI", "E. coli Mod.", "E. coli Result",
    "Epifaunal Substrate/Available Cover", "Embeddedness - High Gradient",
    "Pool Substrate Characterization - Low Gradient", "Velocity/Depth Combinations - High Gradient",
    "Pool Variability - Low Gradient", "Sediment Deposition", "Channel Flow Status", "Channel Alteration",
    "Frequency of Riffles - High Gradient", "Channel Sinuosity - Low Gradient",
    "Bank Stability - Left", "Bank Stability - Right", "Bank Vegetative Protection - Left",
    "Bank Vegetative Protection - Right", "Riparian Vegetative Zone - Left", "Riparian Vegetative Zone - Right",
]
# Workbook column -> database column, per record type. Columns not listed stay blank
# (the *_GL columns are not stored in the database).
WORKBOOK_CHEM = {
    "Air Temperature (°C)": "air_temp_c", "Water Temperature (°C)": "water_temp_c",
    "Nitrate (mg/L)": "nitrate_ug_l", "Phosphate (mg/L)": "phosphate_mg_l", "pH": "ph",
    "Turbidity (JTU/NTU)": "turbidity_ntu", "DO (ppm)": "dissolved_oxygen_ppm", "DO (%)": "dissolved_oxygen_pct",
    "Conductivity (µS/cm)": "conductivity_us_cm", "Chloride (mg/L)": "chloride_mg_l",
}
WORKBOOK_BIO = {"N.bat": "total_organisms", "NJIS": "njis_score", "HGMI.Family": "hgmi_family",
                "HGMI.Genus": "hgmi_genus", "CPMI": "cpmi_score", "FBI": "fbi"}
WORKBOOK_HABITAT = {
    "Epifaunal Substrate/Available Cover": "epifaunal_substrate", "Embeddedness - High Gradient": "embeddedness",
    "Pool Substrate Characterization - Low Gradient": "pool_substrate",
    "Velocity/Depth Combinations - High Gradient": "velocity_depth",
    "Pool Variability - Low Gradient": "pool_variability", "Sediment Deposition": "sediment_deposition",
    "Channel Flow Status": "channel_flow_status", "Channel Alteration": "channel_alteration",
    "Frequency of Riffles - High Gradient": "freq_riffles", "Channel Sinuosity - Low Gradient": "channel_sinuosity",
    "Bank Stability - Left": "bank_stability_left", "Bank Stability - Right": "bank_stability_right",
    "Bank Vegetative Protection - Left": "bank_veg_protection_left",
    "Bank Vegetative Protection - Right": "bank_veg_protection_right",
    "Riparian Vegetative Zone - Left": "riparian_zone_left", "Riparian Vegetative Zone - Right": "riparian_zone_right",
}


def _cond(alias):
    return f"COALESCE(replace(dc_{alias}.code, '_', ' '), {alias}.source_data_condition)"


def workbook_sql(filters):
    """One row per stored record, as the workbook has them: a chemistry package, an
    E. coli record, or a BAT visit's bug scores + habitat. Returns (sql, params)."""
    chem = ", ".join(f"c.{c}" for c in WORKBOOK_CHEM.values())
    bio = ", ".join(f"ma.{c}" for c in WORKBOOK_BIO.values())
    hab = ", ".join(f"h.{c}" for c in WORKBOOK_HABITAT.values())
    nulls = lambda d: ", ".join("NULL::numeric" for _ in d)  # noqa: E731
    where, params = ["TRUE"], []
    if filters.get("site_code"):
        where.append("s.site_code = %s"); params.append(filters["site_code"])
    if filters.get("date_start"):
        where.append("v.sample_date >= %s"); params.append(filters["date_start"])
    if filters.get("date_end"):
        where.append("v.sample_date <= %s"); params.append(filters["date_end"])
    w = " AND ".join(where)
    base = "FROM visit v JOIN site s ON s.site_id = v.site_id LEFT JOIN lst_method lm ON lm.method_id = v.method_id"
    sql = f"""
      SELECT * FROM (
        SELECT 1 kind, c.chemical_id rid, {_cond('c')} cond, v.notes, COALESCE(lm2.name, lm.name) method, s.site_code,
               v.sample_date, v.sample_time, {chem}, {nulls(WORKBOOK_BIO)}, NULL::text mod, NULL::int ecoli, {nulls(WORKBOOK_HABITAT)}
        {base} JOIN chemical c ON c.visit_id = v.visit_id
        LEFT JOIN lst_method lm2 ON lm2.method_id = c.method_id
        LEFT JOIN data_condition dc_c ON dc_c.data_condition_id = c.data_condition_id WHERE {w}
        UNION ALL
        SELECT 2, b.bacteria_id, {_cond('b')}, v.notes, COALESCE(lm.name, 'BACT'), s.site_code, v.sample_date, v.sample_time,
               {nulls(WORKBOOK_CHEM)}, {nulls(WORKBOOK_BIO)}, b.detection_limit_note, b.e_coli_mpn_100ml, {nulls(WORKBOOK_HABITAT)}
        {base} JOIN bacteria b ON b.visit_id = v.visit_id
        LEFT JOIN data_condition dc_b ON dc_b.data_condition_id = b.data_condition_id WHERE {w}
        UNION ALL
        SELECT 3, v.visit_id, COALESCE({_cond('ma')}, {_cond('h')}), v.notes, COALESCE(lm.name, 'BAT'), s.site_code,
               v.sample_date, v.sample_time, {nulls(WORKBOOK_CHEM)}, {bio}, NULL::text, NULL::int, {hab}
        {base} LEFT JOIN macro_analysis ma ON ma.visit_id = v.visit_id
        LEFT JOIN habitat_assessment h ON h.visit_id = v.visit_id
        LEFT JOIN data_condition dc_ma ON dc_ma.data_condition_id = ma.data_condition_id
        LEFT JOIN data_condition dc_h ON dc_h.data_condition_id = h.data_condition_id
        WHERE (ma.macro_analysis_id IS NOT NULL OR h.habitat_id IS NOT NULL) AND {w}
      ) x ORDER BY sample_date, site_code, kind, rid"""
    return sql, params * 3


def workbook_row(r):
    """Map one query row to the WORKBOOK_HEADERS order."""
    values = list(r[2:])
    cond, notes, method, site, day, time_ = values[:6]
    rest = values[6:]
    chem = dict(zip(WORKBOOK_CHEM, rest[:len(WORKBOOK_CHEM)])); rest = rest[len(WORKBOOK_CHEM):]
    bio = dict(zip(WORKBOOK_BIO, rest[:len(WORKBOOK_BIO)])); rest = rest[len(WORKBOOK_BIO):]
    mod, ecoli = rest[0], rest[1]
    hab = dict(zip(WORKBOOK_HABITAT, rest[2:]))
    cells = {"Data Condition": cond, "Notes": notes, "Method": method, "Site": site, "Date": day, "Time": time_,
             "E. coli Mod.": mod, "E. coli Result": ecoli, **chem, **bio, **hab}
    return [_cell(cells.get(h)) for h in WORKBOOK_HEADERS]


def _cell(v):
    if v is None:
        return None
    if isinstance(v, str):
        return "'" + v if v.lstrip().startswith(("=", "+", "-", "@")) else v
    if hasattr(v, "as_integer_ratio") and not isinstance(v, (int, float)):  # Decimal
        f = float(v)
        return int(f) if f == int(f) else f
    return v


def build_workbook_csv(rows):
    """UTF-8 CSV with a byte-order mark so Excel opens it with °/µ intact. CSV rather
    than .xlsx: a full export (~21k rows) builds in well under a second, which
    matters on Render's free instance."""
    import csv

    buf = io.StringIO()
    buf.write("\ufeff")
    w = csv.writer(buf, lineterminator="\r\n")
    w.writerow(WORKBOOK_HEADERS)
    for r in rows:
        w.writerow(["" if v is None else v for v in workbook_row(r)])
    return buf.getvalue().encode("utf-8")


# ----------------------------------------------------------------- site report

def site_report(cur, site_code):
    """Long-term summary for the printable site report; None if the site is unknown."""
    cur.execute("SELECT site_id FROM site WHERE site_code = %s", (site_code,))
    hit = cur.fetchone()
    if not hit:
        return None
    site_id = hit[0]
    from dashboard.report_queries import REPORT_CHEM_FIELDS

    params = [("e_coli_mpn_100ml", "E. coli", "MPN/100 mL")] + [p for p in REPORT_CHEM_FIELDS if p[0] != "air_temp_c"]
    stats = []
    for key, label, unit in params:
        table = "bacteria" if key == "e_coli_mpn_100ml" else "chemical"
        limit = STANDARDS.get(key)
        cur.execute(f"""
            SELECT count(t.{key}), min(v.sample_date), max(v.sample_date),
                   percentile_cont(0.5) WITHIN GROUP (ORDER BY t.{key}),
                   (array_agg(t.{key} ORDER BY v.sample_date DESC) FILTER (WHERE t.{key} IS NOT NULL))[1],
                   max(v.sample_date) FILTER (WHERE t.{key} IS NOT NULL),
                   count(*) FILTER (WHERE %s::numeric IS NOT NULL AND t.{key} > %s::numeric),
                   count(*) FILTER (WHERE %s::numeric IS NOT NULL AND t.{key} > %s::numeric
                                    AND v.sample_date >= date_trunc('year', CURRENT_DATE) - interval '5 years')
            FROM {table} t JOIN visit v ON v.visit_id = t.visit_id
            WHERE v.site_id = %s AND t.{key} IS NOT NULL""", (limit, limit, limit, limit, site_id))
        n, first, last, median, latest, latest_date, over, over5 = cur.fetchone()
        if n:
            stats.append(dict(key=key, label=label, unit=unit, n=n, first=first.year, last=last.year,
                              median=median, latest=latest, latest_date=latest_date, standard=limit, over=over, over_recent=over5))
    cur.execute("""
        SELECT v.sample_date, ma.njis_score, ma.njis_rating, ma.hgmi_genus, ma.hgmi_family, ma.hgmi_rating,
               ma.cpmi_score, ma.cpmi_rating
        FROM macro_analysis ma JOIN visit v ON v.visit_id = ma.visit_id
        WHERE v.site_id = %s AND (ma.njis_score IS NOT NULL OR ma.hgmi_genus IS NOT NULL
                                  OR ma.hgmi_family IS NOT NULL OR ma.cpmi_score IS NOT NULL)
        ORDER BY v.sample_date DESC LIMIT 12""", (site_id,))
    keys = ["date", "njis", "njis_rating", "hgmi_genus", "hgmi_family", "hgmi_rating", "cpmi", "cpmi_rating"]
    bugs = [dict(zip(keys, r)) for r in cur.fetchall()]
    cur.execute("""SELECT count(*), min(sample_date), max(sample_date) FROM visit WHERE site_id = %s""", (site_id,))
    visits, first, last = cur.fetchone()
    return dict(stats=stats, bugs=bugs, visits=visits, first=first, last=last,
                generated=date.today().strftime("%B %-d, %Y"))


# --------------------------------------------------------------- quality hub

def quality_counts(cur):
    """{'open_notes': n|None, 'over_standard': n} for the Data quality tab counts."""
    over_sql = " UNION ALL ".join(
        f"SELECT count(*) FROM {'bacteria' if k == 'e_coli_mpn_100ml' else 'chemical'} WHERE {k} > %s"
        for k in STANDARDS)
    cur.execute(f"SELECT sum(count) FROM ({over_sql}) x", list(STANDARDS.values()))
    over = int(cur.fetchone()[0] or 0)
    try:
        cur.execute("SAVEPOINT notes_probe")
        cur.execute("SELECT count(*) FROM record_note WHERE status = 'open'")
        notes = cur.fetchone()[0]
        cur.execute("RELEASE SAVEPOINT notes_probe")
    except Exception:
        cur.execute("ROLLBACK TO SAVEPOINT notes_probe")
        notes = None
    return {"open_notes": notes, "over_standard": over}


# -------------------------------------------------------------------- routes

def register(app, get_db):
    app.jinja_env.globals["note_csrf_token"] = note_csrf_token

    @app.route("/export/workbook.csv")
    def export_workbook():
        filters = {k: (request.args.get(k) or "").strip() for k in ("site_code", "date_start", "date_end")}
        for k in ("date_start", "date_end"):
            if filters[k]:
                try:
                    filters[k] = date.fromisoformat(filters[k]).isoformat()
                except ValueError:
                    abort(400, "Enter valid From and To dates.")
        conn = get_db()
        try:
            conn.set_session(readonly=True)
            cur = conn.cursor()
            sql, params = workbook_sql(filters)
            cur.execute(sql, params)
            rows = cur.fetchall()
        finally:
            conn.close()
        name = "StreamWatch ALL DATA" + (f" {filters['site_code']}" if filters["site_code"] else "") + f" {date.today().isoformat()}.csv"
        return Response(build_workbook_csv(rows), mimetype="text/csv; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="{name}"'})

    @app.route("/notes/add", methods=["POST"])
    def note_add():
        _check_csrf()
        try:
            visit_id = int(request.form.get("visit_id", ""))
        except ValueError:
            abort(400)
        body = (request.form.get("body") or "").strip()
        author = (request.form.get("author") or "").strip()[:80] or None
        back = url_for("visit_detail_page", visit_id=visit_id) + "#review-notes"
        try:
            table, rid = parse_note_target(request.form.get("about"))
        except ValueError:
            abort(400, "Choose what the note is about.")
        if not body:
            return redirect(back)
        if len(body) > MAX_NOTE:
            abort(400, f"Notes can be up to {MAX_NOTE} characters.")
        conn = get_db()
        try:
            cur = conn.cursor()
            if rid is not None:
                cur.execute(f"SELECT 1 FROM {table} WHERE {_NOTE_PK[table]} = %s AND visit_id = %s", (rid, visit_id))
                if not cur.fetchone():
                    abort(400, "That record is not on this visit.")
            else:
                cur.execute("SELECT 1 FROM visit WHERE visit_id = %s", (visit_id,))
                if not cur.fetchone():
                    abort(404)
            cur.execute("""INSERT INTO record_note (visit_id, result_table, record_id, body, author)
                           VALUES (%s, %s, %s, %s, %s)""", (visit_id, table, rid, body, author))
            conn.commit()
        finally:
            conn.close()
        return redirect(back)

    @app.route("/notes/<int:note_id>/resolve", methods=["POST"])
    def note_resolve(note_id):
        _check_csrf()
        reopen = request.form.get("reopen") == "1"
        conn = get_db()
        try:
            cur = conn.cursor()
            cur.execute("""UPDATE record_note
                           SET status = %s, resolved_at = CASE WHEN %s THEN NULL ELSE CURRENT_TIMESTAMP END
                           WHERE note_id = %s RETURNING visit_id""",
                        ("open" if reopen else "resolved", reopen, note_id))
            hit = cur.fetchone()
            if not hit:
                abort(404)
            conn.commit()
        finally:
            conn.close()
        return redirect(url_for("visit_detail_page", visit_id=hit[0]) + "#review-notes")
