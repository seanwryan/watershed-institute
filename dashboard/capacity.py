"""
Storage & limits panel (bottom of the Data browser overview): how close each free
service StreamWatch runs on is to its cap.

  Neon (database)   storage: read live from the database. Compute hours: only when
                    NEON_API_KEY and NEON_PROJECT_ID are set (Render environment).
  Render (web app)  instance hours: one free service can't use more than the hours
                    in a month, so this shows the month so far against the 750-hour cap.
  GitHub (code)     repository size from the public GitHub API (cached for an hour).

Plan limits were checked against each service's documentation on 2026-12-02 and
can be overridden with environment variables if a plan changes.
"""
from __future__ import annotations

import json
import os
import time
import urllib.request
from calendar import monthrange
from datetime import datetime, timezone

CHECKED = "December 2026"


def _env_float(name, default):
    try:
        return float(os.getenv(name, "") or default)
    except ValueError:
        return float(default)


def limits():
    return {
        # Neon Free plan: 1 GB storage per project, 100 CU-hours per project per month.
        "neon_storage_mb": _env_float("NEON_STORAGE_LIMIT_MB", 1024),
        "neon_compute_hours": _env_float("NEON_COMPUTE_LIMIT_HOURS", 100),
        # Render Free: 750 instance hours per workspace per calendar month.
        "render_hours": _env_float("RENDER_HOURS_LIMIT", 750),
        # GitHub recommends keeping repositories under 1 GB.
        "github_mb": _env_float("GITHUB_REPO_LIMIT_MB", 1024),
    }


def level(pct):
    if pct is None:
        return "unknown"
    return "ok" if pct < 60 else "watch" if pct < 85 else "high"


def _item(name, what, used, limit, unit, note, detail=None):
    pct = None if used is None or not limit else min(100.0, used / limit * 100)
    return dict(name=name, what=what, used=used, limit=limit, unit=unit, pct=pct, level=level(pct),
                note=note, detail=detail or [])


_cache: dict[str, tuple[float, object]] = {}


def _cached(key, ttl, fn):
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    try:
        value = fn()
    except Exception:
        value = None
    _cache[key] = (time.time(), value)
    return value


def _get_json(url, headers=None):
    req = urllib.request.Request(url, headers={"User-Agent": "streamwatch-dashboard", **(headers or {})})
    with urllib.request.urlopen(req, timeout=4) as r:  # noqa: S310 (fixed https URLs)
        return json.load(r)


def neon_storage(cur, lim):
    cur.execute("SELECT pg_database_size(current_database())")
    size_mb = cur.fetchone()[0] / 1024 / 1024
    cur.execute("""SELECT c.relname, pg_total_relation_size(c.oid) FROM pg_class c
                   JOIN pg_namespace n ON n.oid = c.relnamespace
                   WHERE n.nspname = 'public' AND c.relkind = 'r'
                   ORDER BY 2 DESC LIMIT 4""")
    detail = [f"{t}: {b / 1024 / 1024:.1f} MB" for t, b in cur.fetchall()]
    return _item("Neon", "Database storage", size_mb, lim["neon_storage_mb"], "MB",
                 "Free plan: 1 GB per project. Writes that grow the database stop at the cap.", detail)


def neon_compute(lim):
    key, project = os.getenv("NEON_API_KEY"), os.getenv("NEON_PROJECT_ID")
    if not key or not project:
        return _item("Neon", "Compute this month", None, lim["neon_compute_hours"], "hours",
                     "Free plan: 100 compute-hours a month; the database sleeps when idle. "
                     "Usage shows here once NEON_API_KEY and NEON_PROJECT_ID are set on Render.")
    data = _cached("neon", 900, lambda: _get_json(f"https://console.neon.tech/api/v2/projects/{project}",
                                                  {"Authorization": f"Bearer {key}", "Accept": "application/json"}))
    seconds = (data or {}).get("project", {}).get("compute_time_seconds")
    hours = None if seconds is None else seconds / 3600
    return _item("Neon", "Compute this month", hours, lim["neon_compute_hours"], "hours",
                 "Free plan: 100 compute-hours a month, reset monthly; the database sleeps after 5 idle minutes.")


def render_hours(lim, now=None):
    now = now or datetime.now(timezone.utc)
    elapsed = (now.day - 1) * 24 + now.hour + now.minute / 60
    month_hours = monthrange(now.year, now.month)[1] * 24
    return _item("Render", "Web app hours this month (at most)", elapsed, lim["render_hours"], "hours",
                 f"Free plan: 750 hours a month. One always-on app uses at most {month_hours} "
                 "(the hours in this month), so it can't run out; it sleeps after 15 idle minutes.")


def github_size(lim):
    repo = os.getenv("GITHUB_REPO", "seanwryan/watershed-institute")
    data = _cached("github", 3600, lambda: _get_json(f"https://api.github.com/repos/{repo}"))
    kb = (data or {}).get("size")
    return _item("GitHub", "Code repository", None if kb is None else kb / 1024, lim["github_mb"], "MB",
                 "GitHub recommends keeping repositories under 1 GB.")


def usage(cur):
    lim = limits()
    return dict(items=[neon_storage(cur, lim), neon_compute(lim), render_hours(lim), github_size(lim)],
                checked=CHECKED)
