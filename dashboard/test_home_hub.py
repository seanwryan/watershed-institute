from __future__ import annotations

from datetime import date, datetime
from unittest.mock import MagicMock, patch

import pytest

from dashboard.app import app
from dashboard.home_hub import home_hub


@pytest.fixture(autouse=True)
def modes(monkeypatch):
    monkeypatch.setenv("READ_ONLY_MODE", "false")
    monkeypatch.setenv("PUBLIC_DEMO_MODE", "false")
    monkeypatch.delenv("STAFF_PASSWORD", raising=False)


LATEST = date(2025, 12, 21)


def scripted_cursor(notes_missing=False):
    cur = MagicMock()
    cur.fetchone.return_value = (LATEST,)
    results = [
        # over a standard: (site, key, count)
        [("GMP1", "e_coli_mpn_100ml", 9), ("AC1", "e_coli_mpn_100ml", 5), ("AC1", "nitrate_ug_l", 4),
         ("HB3", "water_temp_c", 1)],
        # due: (site, waterbody, last)
        [("PR3", "Pike Run", date(2024, 11, 17)), ("NEW1", None, None)],
        # notes
        [(1, 42, "AC1", date(2025, 6, 3), "Check the nitrate value", "jian", datetime(2025, 6, 4))],
        # edits
        [(datetime(2025, 7, 1, 9, 30), "sean", "app", "chemical", "update", "Changed nitrate", "c:7")],
        # visits
        [(42, "AC1", "Stony Brook", date(2025, 12, 21), "Chemistry", True, False, False, False)],
    ]
    calls = []

    def execute(sql, params=None):
        calls.append(sql)
        if notes_missing and "FROM record_note" in sql:
            raise Exception("relation record_note does not exist")

    def fetchall():
        return results.pop(0)

    cur.execute.side_effect = execute
    cur.fetchall.side_effect = fetchall
    if notes_missing:
        results.pop(2)
    return cur, calls


def test_home_hub_groups_attention_items():
    cur, _ = scripted_cursor()
    hub = home_hub(cur, staff=True)
    assert hub["season"] == 2025
    assert hub["over"]["total"] == 19 and hub["over"]["sites"] == 3
    assert hub["over"]["since"] == date(2024, 12, 21)
    top = hub["over"]["top"]
    assert [o["site_code"] for o in top] == ["GMP1", "AC1", "HB3"]
    assert top[1]["total"] == 9 and top[1]["params"] == ["e_coli_mpn_100ml", "nitrate_ug_l"]
    assert hub["due"] == {"total": 2, "never": 1, "top": [
        {"site_code": "PR3", "waterbody": "Pike Run", "last": date(2024, 11, 17)},
        {"site_code": "NEW1", "waterbody": None, "last": None}]}
    assert hub["notes"]["total"] == 1 and hub["notes"]["top"][0]["visit_id"] == 42
    assert hub["edits"][0]["by"] == "sean"
    assert hub["visits"][0]["chemistry"] is True


def test_home_hub_public_skips_staff_queries():
    cur2 = MagicMock()
    cur2.fetchone.return_value = (LATEST,)
    seq = [[], [], []]
    cur2.fetchall.side_effect = lambda: seq.pop(0)
    hub = home_hub(cur2, staff=False)
    sql = " ".join(str(c.args[0]) for c in cur2.execute.call_args_list)
    assert "record_note" not in sql and "data_change" not in sql
    assert hub["notes"] is None and hub["edits"] is None
    assert hub["over"]["total"] == 0 and hub["due"]["total"] == 0


def test_home_hub_without_notes_table():
    cur, calls = scripted_cursor(notes_missing=True)
    hub = home_hub(cur, staff=True)
    assert hub["notes"] is None
    assert any("ROLLBACK TO SAVEPOINT home_notes" in c for c in calls)
    assert hub["edits"][0]["table"] == "chemical"


def test_home_hub_empty_database():
    cur = MagicMock()
    cur.fetchone.return_value = (None,)
    hub = home_hub(cur)
    assert hub["latest"] is None and hub["visits"] == []


def render_home(hub, summary=None):
    summary = summary or {"sites_total": 175, "sampling_visits": 18685, "chemistry_results": 17652,
                          "flagged_chemistry_results": 193}
    with patch("dashboard.app.get_db", return_value=MagicMock()), \
         patch("dashboard.app.home_summary", return_value=summary), \
         patch("dashboard.home_hub.home_hub", return_value=hub):
        return app.test_client().get("/")


def test_home_page_shows_attention_cards():
    cur, _ = scripted_cursor()
    resp = render_home(home_hub(cur, staff=True))
    html = resp.get_data(as_text=True)
    assert resp.status_code == 200
    assert "Data through <strong>Dec 21, 2025</strong>" in html
    assert "Open review notes" in html and "Check the nitrate value" in html
    assert "Over a standard" in html and "E. coli, nitrate" in html
    assert "/qa/review?show=over_standard&site_code=AC1&date_start=2024-12-21" in html.replace("&amp;", "&")
    assert "Not sampled in 2025" in html and 'href="/sites?status=due"' in html
    assert "Never sampled" in html
    assert "Recent edits" in html and "Changed nitrate" in html
    assert 'href="/visits/42"' in html


def test_home_page_public_demo_hides_staff_cards(monkeypatch):
    monkeypatch.setenv("PUBLIC_DEMO_MODE", "true")
    hub = {"latest": LATEST, "season": 2025, "notes": None, "edits": None, "visits": [],
           "over": {"total": 0, "sites": 0, "since": date(2024, 12, 21), "top": []},
           "due": {"total": 0, "never": 0, "top": []}}
    html = render_home(hub).get_data(as_text=True)
    assert "Open review notes" not in html and "Recent edits" not in html
    assert "Every active site has a visit in 2025" in html


def test_home_page_database_failure_shows_state():
    with patch("dashboard.app.get_db", side_effect=Exception("down")):
        resp = app.test_client().get("/")
    assert resp.status_code == 200
    assert "Home couldn" in resp.get_data(as_text=True)
