"""The shared table component (static/js/table_enhance.js) and the list pages built on it."""
from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from dashboard.app import SITE_STATUSES, app, list_sites

JS = Path(__file__).parent / "static" / "js" / "table_enhance.js"


@pytest.fixture(autouse=True)
def modes(monkeypatch):
    monkeypatch.setenv("READ_ONLY_MODE", "false")
    monkeypatch.setenv("PUBLIC_DEMO_MODE", "false")
    monkeypatch.delenv("STAFF_PASSWORD", raising=False)


def conn_returning(rows):
    conn = MagicMock()
    cur = conn.cursor.return_value
    cur.fetchall.return_value = rows
    return conn, cur


SITE_ROWS = [
    (1, "AC1", "Assunpink Creek", 40.1, -74.6, "Below the dam", "2025-12-20", 82, True, "Low Gradient"),
    (2, "NEW1", None, None, None, None, None, 0, True, None),
]


def test_component_features_are_in_the_asset():
    js = JS.read_text(encoding="utf-8")
    for feature in ("StreamWatchTables", "data-filter", "data-panel", "data-server", "data-url-state",
                    "data-csv", "data-search-help", "swt-panel", "replaceState", "aria-sort"):
        assert feature in js, feature
    # Spreadsheet formulas in exported cells are neutralised.
    assert "keep spreadsheet formulas inert" in js


def test_list_sites_shared_by_page_and_api():
    _, cur = conn_returning(SITE_ROWS)
    sites = list_sites(cur, "due")
    assert "make_date" in cur.execute.call_args[0][0]
    assert sites[0]["site_code"] == "AC1" and sites[0]["latitude"] == 40.1
    assert sites[1]["last_sample_date"] is None
    list_sites(cur, "nonsense")
    assert SITE_STATUSES["active"] in cur.execute.call_args[0][0]


def test_sites_page_is_rendered_on_the_server():
    conn, _ = conn_returning(SITE_ROWS)
    with patch("dashboard.app.get_db", return_value=conn):
        resp = app.test_client().get("/sites?status=all")
    html = resp.get_data(as_text=True)
    assert resp.status_code == 200
    assert "Loading" not in html
    assert '<tr data-href="/site/AC1">' in html and 'href="/site/NEW1"' in html
    assert 'data-enhance="table"' in html and "data-url-state" in html
    assert 'data-key="habitat" data-filter' in html and 'data-key="status" data-filter' in html
    assert 'data-swt-toolbar="sites-table"' in html
    assert '<option value="all" selected>All sites</option>' in html
    assert "Dec 20, 2025" in html and "Never" in html
    conn.close.assert_called_once()


def test_sites_page_unknown_status_and_failure():
    conn, cur = conn_returning([])
    with patch("dashboard.app.get_db", return_value=conn):
        html = app.test_client().get("/sites?status=bogus").get_data(as_text=True)
    assert '<option value="active" selected>' in html
    assert "No active sites" in html
    with patch("dashboard.app.get_db", side_effect=Exception("down")):
        html = app.test_client().get("/sites").get_data(as_text=True)
    assert "Sites couldn" in html and "<table" not in html


def test_volunteers_page_is_rendered_on_the_server():
    row = (7, "Ada", "Lovelace", None, False, "ada@example.org", None, None, None, None,
           None, "Princeton", "NJ", None, True, False, True, "Active", None)
    conn, _ = conn_returning([row])
    with patch("dashboard.app.get_db", return_value=conn):
        html = app.test_client().get("/volunteers").get_data(as_text=True)
    assert '<tr data-href="/volunteers/7">' in html
    assert "Ada Lovelace" in html and 'data-sort-value="Lovelace Ada"' in html
    assert 'data-value="CAT, BACT"' in html
    assert 'data-key="city" data-filter data-hide' in html


def test_equipment_page_is_rendered_on_the_server():
    conn, _ = conn_returning([(3, "TWI004", "YSI", "SN-1", "Active", "2025-04-02")])
    with patch("dashboard.app.get_db", return_value=conn):
        html = app.test_client().get("/equipment").get_data(as_text=True)
    assert '<tr data-href="/equipment/TWI004">' in html and "Apr 2, 2025" in html
    assert 'badge badge-success' in html

