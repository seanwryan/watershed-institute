"""
Home page: what needs attention, then what happened recently.

home_hub(cur, staff=True) -> dict
  latest        newest sample date in the database ("data through …")
  season        the year of that newest sample; "due" sites are active sites with
                no visit in that season
  over          results over a standard in the 12 months up to the newest sample,
                with the sites that have the most
  notes         open review notes (staff only; None if the notes table isn't installed)
  due           active sites not sampled this season, most recently lapsed first
  edits         the latest edits from the edit history (staff only)
  visits        the newest visits with which results they have
"""
from __future__ import annotations

from datetime import timedelta

from dashboard.qa_review import STANDARDS


def _over_sql():
    parts = []
    for key in STANDARDS:
        table, alias = ("bacteria", "b") if key == "e_coli_mpn_100ml" else ("chemical", "c")
        parts.append(f"""SELECT s.site_code, %s AS key FROM {table} {alias}
                         JOIN visit v ON v.visit_id = {alias}.visit_id JOIN site s ON s.site_id = v.site_id
                         WHERE {alias}.{key} > %s AND v.sample_date > %s""")
    return " UNION ALL ".join(parts)


def _probe(cur, name, sql, params=()):
    """Run a query that depends on an optional table; None if that table isn't there."""
    try:
        cur.execute(f"SAVEPOINT {name}")
        cur.execute(sql, params)
        rows = cur.fetchall()
        cur.execute(f"RELEASE SAVEPOINT {name}")
        return rows
    except Exception:
        cur.execute(f"ROLLBACK TO SAVEPOINT {name}")
        return None


def home_hub(cur, staff=True):
    cur.execute("SELECT max(sample_date) FROM visit")
    latest = cur.fetchone()[0]
    out = dict(latest=latest, season=latest.year if latest else None, over=None, notes=None, due=None,
               edits=None, visits=[])
    if not latest:
        return out

    since = latest - timedelta(days=365)
    params = []
    for key, limit in STANDARDS.items():
        params += [key, limit, since]
    cur.execute(f"SELECT site_code, key, count(*) FROM ({_over_sql()}) x GROUP BY 1, 2 ORDER BY 3 DESC, 1", params)
    rows = cur.fetchall()
    by_site = {}
    for code, key, n in rows:
        by_site.setdefault(code, []).append((key, n))
    top = sorted(by_site.items(), key=lambda kv: -sum(n for _, n in kv[1]))[:5]
    out["over"] = dict(total=sum(n for *_, n in rows), sites=len(by_site), since=since,
                       top=[dict(site_code=c, total=sum(n for _, n in ks), params=[k for k, _ in ks]) for c, ks in top])

    cur.execute(
        """SELECT s.site_code, w.name, max(v.sample_date) AS last
           FROM site s LEFT JOIN waterbody w ON w.waterbody_id = s.waterbody_id
           LEFT JOIN visit v ON v.site_id = s.site_id
           WHERE s.is_active
           GROUP BY s.site_id, s.site_code, w.name
           HAVING max(v.sample_date) IS NULL OR max(v.sample_date) < make_date(%s, 1, 1)
           ORDER BY max(v.sample_date) DESC NULLS LAST, s.site_code""",
        (out["season"],),
    )
    due = cur.fetchall()
    out["due"] = dict(total=len(due), never=sum(1 for r in due if r[2] is None),
                      top=[dict(site_code=c, waterbody=w, last=d) for c, w, d in due[:6]])

    if staff:
        notes = _probe(cur, "home_notes",
                       """SELECT n.note_id, n.visit_id, s.site_code, v.sample_date, n.body, n.author, n.created_at
                          FROM record_note n JOIN visit v ON v.visit_id = n.visit_id JOIN site s ON s.site_id = v.site_id
                          WHERE n.status = 'open' ORDER BY n.created_at DESC""")
        if notes is not None:
            out["notes"] = dict(total=len(notes), top=[
                dict(visit_id=vid, site_code=c, sample_date=d, body=b, author=a, created=t)
                for _, vid, c, d, b, a, t in notes[:4]])
        edits = _probe(cur, "home_edits",
                       """SELECT changed_at, changed_by, source, table_name, action, summary, record_key
                          FROM data_change ORDER BY changed_at DESC LIMIT 6""")
        if edits is not None:
            out["edits"] = [dict(at=a, by=b, source=src, table=t, action=act, summary=s, key=k)
                            for a, b, src, t, act, s, k in edits]

    cur.execute(
        """SELECT v.visit_id, s.site_code, w.name, v.sample_date, m.name,
                  EXISTS (SELECT 1 FROM chemical c WHERE c.visit_id = v.visit_id),
                  EXISTS (SELECT 1 FROM bacteria b WHERE b.visit_id = v.visit_id),
                  EXISTS (SELECT 1 FROM macro_analysis ma WHERE ma.visit_id = v.visit_id),
                  EXISTS (SELECT 1 FROM habitat_assessment h WHERE h.visit_id = v.visit_id)
           FROM visit v JOIN site s ON s.site_id = v.site_id
           LEFT JOIN waterbody w ON w.waterbody_id = s.waterbody_id
           LEFT JOIN lst_method m ON m.method_id = v.method_id
           WHERE v.sample_date IS NOT NULL
           ORDER BY v.sample_date DESC, v.visit_id DESC LIMIT 8""")
    out["visits"] = [dict(visit_id=r[0], site_code=r[1], waterbody=r[2], sample_date=r[3], method=r[4],
                          chemistry=r[5], bacteria=r[6], biology=r[7], habitat=r[8]) for r in cur.fetchall()]
    return out
