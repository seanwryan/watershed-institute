"""Storage & limits panel. No database or network needed."""
from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

from dashboard import capacity as cap


def test_levels():
    assert [cap.level(p) for p in (None, 10, 60, 84.9, 85, 100)] == ["unknown", "ok", "watch", "watch", "high", "high"]


def test_limits_can_be_overridden(monkeypatch):
    assert cap.limits()["neon_storage_mb"] == 1024
    monkeypatch.setenv("NEON_STORAGE_LIMIT_MB", "512")
    monkeypatch.setenv("RENDER_HOURS_LIMIT", "oops")
    lim = cap.limits()
    assert lim["neon_storage_mb"] == 512 and lim["render_hours"] == 750


def test_render_hours_is_month_so_far():
    item = cap.render_hours(cap.limits(), now=datetime(2026, 12, 3, 12, 30, tzinfo=timezone.utc))
    assert item["used"] == 2 * 24 + 12.5 and item["limit"] == 750 and "744" in item["note"]


def test_neon_storage_reads_database_size():
    cur = MagicMock()
    cur.fetchone.return_value = (35 * 1024 * 1024,)
    cur.fetchall.return_value = [("chemical", 3 * 1024 * 1024)]
    item = cap.neon_storage(cur, cap.limits())
    assert round(item["used"]) == 35 and item["level"] == "ok" and item["detail"] == ["chemical: 3.0 MB"]


def test_compute_without_api_key_is_unknown(monkeypatch):
    monkeypatch.delenv("NEON_API_KEY", raising=False)
    item = cap.neon_compute(cap.limits())
    assert item["used"] is None and item["level"] == "unknown"


def test_github_failure_is_unknown_not_an_error(monkeypatch):
    cap._cache.clear()
    with patch.object(cap, "_get_json", side_effect=OSError("offline")):
        assert cap.github_size(cap.limits())["used"] is None
    cap._cache.clear()
    with patch.object(cap, "_get_json", return_value={"size": 2048}):
        assert cap.github_size(cap.limits())["used"] == 2
    cap._cache.clear()
