"""
Site page data: everything the site page shows, in one pass, rendered on the server.

site_hub(cur, site_code, staff=True) -> dict | None
  site        profile fields, municipalities, subwatersheds
  params      one tile per parameter with data: latest value and date, median, count,
              standard and how many results were over it, plus a sparkline and the
              full series for the in-page chart
  visits      every visit, newest first, with which programs have results and open notes
  bugs        biology index scores, newest first
  people      current volunteer assignments (staff only)
"""
from __future__ import annotations

import math
from datetime import date
from statistics import median

from dashboard.qa_review import STANDARDS

# (key, label, unit, table). Order is the order of the tiles.
PARAMS = [
    ("water_temp_c", "Water temperature", "°C", "chemical"),
    ("dissolved_oxygen_ppm", "Dissolved oxygen", "mg/L", "chemical"),
    ("ph", "pH", "", "chemical"),
    ("nitrate_ug_l", "Nitrate", "mg/L", "chemical"),
    ("phosphate_mg_l", "Phosphate", "mg/L", "chemical"),
    ("turbidity_ntu", "Turbidity", "NTU", "chemical"),
    ("conductivity_us_cm", "Conductivity", "µS/cm", "chemical"),
    ("chloride_mg_l", "Chloride", "mg/L", "chemical"),
    ("e_coli_mpn_100ml", "E. coli", "MPN/100 mL", "bacteria"),
]

SPARK_W, SPARK_H, PAD = 160, 40, 3


def fmt_value(v):
    """Short, readable numbers: 7.25 -> 7.25, 12.0 -> 12, 1234.5 -> 1,235."""
    if v is None:
        return "—"
    v = float(v)
    if not math.isfinite(v):
        return "—"
    if abs(v) >= 100:
        return f"{v:,.0f}"
    return f"{v:,.2f}".rstrip("0").rstrip(".")


def sparkline(points, standard=None):
    """points: [(date, value)] oldest first -> SVG coordinates for a small trend line."""
    pts = [(d, float(v)) for d, v in points if v is not None and math.isfinite(float(v))]
    if len(pts) < 2:
        return None
    x0, x1 = pts[0][0].toordinal(), pts[-1][0].toordinal()
    vals = [v for _, v in pts]
    lo, hi = min(vals), max(vals)
    # Show the standard only when it sits near the data; otherwise it flattens the line.
    show_std = standard is not None and lo <= standard <= hi * 1.6
    if show_std:
        lo, hi = min(lo, standard), max(hi, standard)
    if hi == lo:
        hi, lo = hi + 1, lo - 1
    span_x = max(1, x1 - x0)

    def xy(d, v):
        x = PAD + (d.toordinal() - x0) / span_x * (SPARK_W - 2 * PAD)
        y = PAD + (hi - v) / (hi - lo) * (SPARK_H - 2 * PAD)
        return round(x, 1), round(y, 1)

    coords = [xy(d, v) for d, v in pts]
    last = coords[-1]
    return dict(
        points=" ".join(f"{x},{y}" for x, y in coords),
        area=f"{coords[0][0]},{SPARK_H} " + " ".join(f"{x},{y}" for x, y in coords) + f" {last[0]},{SPARK_H}",
        last=last,
        std_y=xy(pts[0][0], standard)[1] if show_std else None,
        w=SPARK_W, h=SPARK_H,
    )


def _param_tile(key, label, unit, series):
    standard = STANDARDS.get(key)
    vals = [float(v) for _, v in series]
    latest_date, latest = series[-1]
    med = median(vals)
    over = sum(1 for v in vals if standard is not None and v > standard)
    if standard is not None:
        status = "over" if latest > standard else "ok"
    else:
        status = "none"
    if med and latest != med:
        compare = "above" if latest > med else "below"
    else:
        compare = "at"
    return dict(
        key=key, label=label, unit=unit, n=len(vals), latest=latest, latest_text=fmt_value(latest),
        latest_date=latest_date, median=med, median_text=fmt_value(med), compare=compare,
        standard=standard, over=over, status=status,
        first_year=series[0][0].year, last_year=latest_date.year,
        spark=sparkline(series, standard),
        series=[[d.isoformat(), float(v)] for d, v in series],
    )


def site_hub(cur, site_code, staff=True):
    cur.execute(
        """SELECT s.site_id, s.site_code, w.name, s.description, s.latitude, s.longitude, s.is_active,
                  s.site_type::text, s.property_type::text, s.habitat_type::text, s.notes,
                  s.walking_directions, s.parking_details, s.water_access, s.environmental_hazards
           FROM site s LEFT JOIN waterbody w ON w.waterbody_id = s.waterbody_id
           WHERE s.site_code = %s""",
        (site_code,),
    )
    row = cur.fetchone()
    if not row:
        return None
    keys = ["site_id", "site_code", "waterbody", "description", "latitude", "longitude", "is_active",
            "site_type", "property_type", "habitat_type", "notes",
            "walking_directions", "parking_details", "water_access", "environmental_hazards"]
    site = dict(zip(keys, row))
    for k in ("latitude", "longitude"):
        try:
            f = float(site[k]) if site[k] is not None else None
            site[k] = f if f is not None and math.isfinite(f) else None
        except (TypeError, ValueError):
            site[k] = None
    site_id = site["site_id"]

    cur.execute("""SELECT m.name FROM junc_site_municipality j JOIN municipality m USING (municipality_id)
                   WHERE j.site_id = %s ORDER BY m.name""", (site_id,))
    site["municipalities"] = [r[0] for r in cur.fetchall()]
    cur.execute("""SELECT sw.name FROM junc_site_subwatershed j JOIN subwatershed sw USING (subwatershed_id)
                   WHERE j.site_id = %s ORDER BY sw.name""", (site_id,))
    site["subwatersheds"] = [r[0] for r in cur.fetchall()]

    # Parameter series, oldest first.
    chem_keys = [k for k, _, _, t in PARAMS if t == "chemical"]
    cur.execute(
        f"""SELECT v.sample_date, {", ".join("c." + k for k in chem_keys)}
            FROM chemical c JOIN visit v ON v.visit_id = c.visit_id
            WHERE v.site_id = %s AND v.sample_date IS NOT NULL ORDER BY v.sample_date, c.chemical_id""",
        (site_id,),
    )
    series = {k: [] for k, *_ in PARAMS}
    for r in cur.fetchall():
        for i, k in enumerate(chem_keys, start=1):
            if r[i] is not None:
                series[k].append((r[0], r[i]))
    cur.execute(
        """SELECT v.sample_date, b.e_coli_mpn_100ml FROM bacteria b JOIN visit v ON v.visit_id = b.visit_id
           WHERE v.site_id = %s AND v.sample_date IS NOT NULL AND b.e_coli_mpn_100ml IS NOT NULL
           ORDER BY v.sample_date, b.bacteria_id""",
        (site_id,),
    )
    series["e_coli_mpn_100ml"] = [(d, v) for d, v in cur.fetchall()]
    params = [_param_tile(k, label, unit, series[k]) for k, label, unit, _ in PARAMS if series[k]]

    # Every visit with what was recorded on it.
    cur.execute(
        """SELECT v.visit_id, v.sample_date, v.sample_time, v.sample_code, m.name,
                  EXISTS (SELECT 1 FROM chemical c WHERE c.visit_id = v.visit_id),
                  EXISTS (SELECT 1 FROM bacteria b WHERE b.visit_id = v.visit_id),
                  EXISTS (SELECT 1 FROM macro_analysis ma WHERE ma.visit_id = v.visit_id),
                  EXISTS (SELECT 1 FROM habitat_assessment h WHERE h.visit_id = v.visit_id)
           FROM visit v LEFT JOIN lst_method m ON m.method_id = v.method_id
           WHERE v.site_id = %s ORDER BY v.sample_date DESC NULLS LAST, v.visit_id DESC""",
        (site_id,),
    )
    visits = [dict(visit_id=r[0], sample_date=r[1], sample_time=r[2], sample_code=r[3], method=r[4],
                   chemistry=r[5], bacteria=r[6], biology=r[7], habitat=r[8], open_notes=0)
              for r in cur.fetchall()]
    if staff and visits:
        try:
            cur.execute("SAVEPOINT site_notes")
            cur.execute("""SELECT visit_id, count(*) FROM record_note
                           WHERE status = 'open' AND visit_id = ANY(%s) GROUP BY visit_id""",
                        ([v["visit_id"] for v in visits],))
            notes = dict(cur.fetchall())
            cur.execute("RELEASE SAVEPOINT site_notes")
            for v in visits:
                v["open_notes"] = notes.get(v["visit_id"], 0)
        except Exception:
            cur.execute("ROLLBACK TO SAVEPOINT site_notes")

    cur.execute(
        """SELECT v.visit_id, v.sample_date, ma.njis_score, ma.njis_rating, ma.hgmi_genus, ma.hgmi_family,
                  ma.hgmi_rating, ma.cpmi_score, ma.cpmi_rating
           FROM macro_analysis ma JOIN visit v ON v.visit_id = ma.visit_id
           WHERE v.site_id = %s AND (ma.njis_score IS NOT NULL OR ma.hgmi_genus IS NOT NULL
                                     OR ma.hgmi_family IS NOT NULL OR ma.cpmi_score IS NOT NULL)
           ORDER BY v.sample_date DESC""",
        (site_id,),
    )
    bug_keys = ["visit_id", "date", "njis", "njis_rating", "hgmi_genus", "hgmi_family", "hgmi_rating", "cpmi", "cpmi_rating"]
    bugs = [dict(zip(bug_keys, r)) for r in cur.fetchall()]

    people = []
    if staff:
        cur.execute(
            """SELECT vol.volunteer_id, vol.first_name, vol.last_name, r.name, a.start_date
               FROM junc_assignments a JOIN volunteer vol ON vol.volunteer_id = a.volunteer_id
               LEFT JOIN lst_role r ON r.role_id = a.role_id
               WHERE a.site_id = %s AND (a.end_date IS NULL OR a.end_date >= CURRENT_DATE)
               ORDER BY vol.last_name, vol.first_name""",
            (site_id,),
        )
        people = [dict(volunteer_id=r[0], name=f"{r[1]} {r[2] or ''}".strip(), role=r[3], start_date=r[4])
                  for r in cur.fetchall()]

    dated = [v["sample_date"] for v in visits if v["sample_date"]]
    years = sorted({d.year for d in dated}, reverse=True)
    return dict(
        site=site, params=params, visits=visits,
        chart=[dict(key=p["key"], label=p["label"], unit=p["unit"], standard=p["standard"], series=p["series"]) for p in params], bugs=bugs, people=people, years=years,
        visit_count=len(visits), first=min(dated) if dated else None, last=max(dated) if dated else None,
        over_total=sum(p["over"] for p in params),
        days_since=(date.today() - max(dated)).days if dated else None,
    )


def visit_context(cur, visit):
    """For the visit page: the visits before and after this one at the same site, and the
    site's median for each parameter so each result can be read against what's normal there."""
    site_id, vid, d = visit["site_id"], visit["visit_id"], visit.get("sample_date")
    nav = {"prev": None, "next": None, "position": None, "total": None}
    cur.execute(
        """SELECT visit_id, sample_date,
                  row_number() OVER (ORDER BY sample_date NULLS FIRST, visit_id) AS pos,
                  count(*) OVER () AS total
           FROM visit WHERE site_id = %s ORDER BY sample_date NULLS FIRST, visit_id""",
        (site_id,),
    )
    rows = cur.fetchall()
    for i, (rid, rdate, pos, total) in enumerate(rows):
        if rid == vid:
            nav["position"], nav["total"] = pos, total
            if i > 0:
                nav["prev"] = dict(visit_id=rows[i - 1][0], sample_date=rows[i - 1][1])
            if i + 1 < len(rows):
                nav["next"] = dict(visit_id=rows[i + 1][0], sample_date=rows[i + 1][1])
            break
    chem_keys = [k for k, _, _, t in PARAMS if t == "chemical"]
    cur.execute(
        "SELECT " + ", ".join(f"percentile_cont(0.5) WITHIN GROUP (ORDER BY c.{k})" for k in chem_keys)
        + " FROM chemical c JOIN visit v ON v.visit_id = c.visit_id WHERE v.site_id = %s",
        (site_id,),
    )
    row = cur.fetchone() or [None] * len(chem_keys)
    medians = {k: row[i] for i, k in enumerate(chem_keys)}
    cur.execute(
        """SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY b.e_coli_mpn_100ml)
           FROM bacteria b JOIN visit v ON v.visit_id = b.visit_id WHERE v.site_id = %s""",
        (site_id,),
    )
    medians["e_coli_mpn_100ml"] = (cur.fetchone() or [None])[0]
    return dict(nav=nav, medians={k: fmt_value(v) for k, v in medians.items() if v is not None},
                standards=STANDARDS)
