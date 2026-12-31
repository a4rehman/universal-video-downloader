"""Cloudflare D1: runs the real repositories against SQLite, the engine D1 uses."""

import sqlite3
from unittest.mock import MagicMock, patch

import pytest

from src import database as db
from src.d1 import D1Connection, D1Error

TOKEN = "secret-token-value"


@pytest.fixture
def d1(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "LOCAL_HIST_FILE", str(tmp_path / "h.json"))
    monkeypatch.setattr(db, "LOCAL_FAV_FILE", str(tmp_path / "f.json"))
    monkeypatch.setenv("D1_ACCOUNT_ID", "acc")
    monkeypatch.setenv("D1_DATABASE_ID", "database-id")
    monkeypatch.setenv("D1_API_TOKEN", TOKEN)
    lite = sqlite3.connect(":memory:")
    lite.row_factory = sqlite3.Row

    def post(url, json, timeout):
        assert url.endswith("/accounts/acc/d1/database/database-id/query")
        assert all(isinstance(p, str) for p in json["params"])
        rows = [dict(r) for r in lite.execute(json["sql"], json["params"]).fetchall()]
        return MagicMock(ok=True, status_code=200, json=lambda: {"success": True, "result": [{"results": rows}]})

    with patch("requests.Session.post", side_effect=post):
        yield lite


def test_setup_and_status(d1):
    assert db.is_db_configured()
    assert db.get_database_status()["status"] == "Migration required"
    assert db.apply_migrations()[0] and db.apply_migrations()[0]
    status = db.get_database_status()
    assert status["status"] == "Connected" and "Cloudflare D1" in status["label"]


def test_history(d1):
    db.apply_migrations()
    repo = db.CloudHistoryRepository
    for title in ("Old 100%", "New"):
        repo.add_record("https://a.com/1", title, "TikTok", "Video", "720p", "5 MB")
    repo.add_record("https://a.com/2", "Another", "YouTube", "Audio", "Best", "1 MB")
    assert d1.execute("SELECT COUNT(*) FROM download_history").fetchone()[0] == 2
    rows = repo.search_records(query="new", platform_filter="TikTok", type_filter="Video")
    assert [r["title"] for r in rows] == ["New"]
    assert isinstance(rows[0]["timestamp"], float) and len(rows[0]["date"]) == 19
    assert [r["title"] for r in repo.search_records(sort_by="Title (A-Z)")] == ["Another", "New"]
    repo.delete_record(rows[0]["id"])
    assert len(repo.search_records()) == 1
    repo.clear_all()
    assert d1.execute("SELECT COUNT(*) FROM download_history").fetchone()[0] == 0


def test_favorites_and_settings(d1):
    db.apply_migrations()
    db.CloudFavoritesRepository.add_favorite("https://a.com", "A")
    favs = db.CloudFavoritesRepository.load_favorites()
    assert favs[0]["title"] == "A" and len(favs[0]["added_at"]) == 19
    for value in (1, {"a": 2}):
        db.CloudSettingsRepository.save_setting("k", value)
    assert db.CloudSettingsRepository.get_setting("k") == {"a": 2}


def test_sync_uploads_once(d1):
    db._save_local_history_record("h1", "https://a.com", "A", "Web", "Video", "Best", "1", "", "", "Completed", 1.0)
    db._save_local_favorite("f1", "https://b.com", "B", "Web", "", 1.0)
    assert db.sync_local_to_cloud() == (1, 1)
    assert db.sync_local_to_cloud() == (0, 0)


def test_api_error_is_reported_without_token(monkeypatch):
    for name, value in (("D1_ACCOUNT_ID", "a"), ("D1_DATABASE_ID", "b"), ("D1_API_TOKEN", TOKEN)):
        monkeypatch.setenv(name, value)
    reply = MagicMock(ok=False, status_code=401,
                      json=lambda: {"success": False, "errors": [{"message": f"bad {TOKEN}"}]})
    with patch("requests.Session.post", return_value=reply):
        with pytest.raises(D1Error):
            D1Connection("a", "b", TOKEN).query("SELECT 1", ())
        status = db.get_database_status()
    assert status["status"] == "Connection failed" and TOKEN not in str(status)
