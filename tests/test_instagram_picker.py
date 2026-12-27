"""The Instagram profile flow: list the Reels, pick some, download only those."""
import os
import threading
import time

import pytest
from streamlit.testing.v1 import AppTest

from src import queue as queue_module
from src import runtime
from src.errors import map_exception_to_user_message
from src.extractor import extract_media_info
from src.media import JobStatus, MediaMetadata, PlaylistItem
from src.queue import QueueManager

APP = os.path.join(os.path.dirname(os.path.dirname(__file__)), "app.py")
PROFILE = "https://www.instagram.com/some.brand_/reels/"
LOGIN = b"#HttpOnly_.instagram.com\tTRUE\t/\tTRUE\t1999999999\tsessionid\tabc\n"


def listing(count, notice=None):
    items = [
        PlaylistItem(url=f"https://www.instagram.com/reel/R{i}/", title=f"Reel {i}", index=i)
        for i in range(1, count + 1)
    ]
    return MediaMetadata(
        url=PROFILE, title="Instagram Profile", platform="Instagram", is_playlist=True,
        playlist_title="Instagram Reels", playlist_items=items, playlist_count=count, notice=notice,
    )


@pytest.fixture
def web_app(monkeypatch, tmp_path):
    monkeypatch.setenv("OMNISTREAM_MODE", "web")
    monkeypatch.delenv("APP_PASSWORD", raising=False)
    monkeypatch.setattr(runtime, "WEB_ROOT", str(tmp_path))
    monkeypatch.setattr(queue_module, "INSTAGRAM_GAP_SECONDS", 0)
    done = []
    monkeypatch.setattr(
        "src.queue.download_media", lambda **kw: (done.append(kw["url"]), (False, "stub"))[1]
    )
    results, calls = [], []

    def fake(url, **kw):
        calls.append(kw)
        return results.pop(0)

    monkeypatch.setattr("src.extractor.extract_media_info", fake)
    app = AppTest.from_file(APP, default_timeout=30)
    return app, results, calls, done


def press(app, text):
    next(b for b in app.button if text in b.label).click()
    app.run()
    assert not app.exception


def open_profile(app):
    app.run()
    assert not app.exception
    app.text_input(key="media_url_input").set_value(PROFILE)
    press(app, "⬇️ Download")


def test_only_the_first_nine_are_downloaded(web_app):
    app, results, _calls, _done = web_app
    results.append(listing(30))
    open_profile(app)
    assert any("Download all 30 Reels" in b.label for b in app.button)
    press(app, "Select only the first 9")
    press(app, "Download selected (9)")
    urls = [j.url for j in app.session_state["queue_mgr"].get_all_jobs()]
    assert urls == [f"https://www.instagram.com/reel/R{i}/" for i in range(1, 10)]


def test_ticked_reels_and_download_all(web_app):
    app, results, _calls, _done = web_app
    results.append(listing(5))
    open_profile(app)
    press(app, "Clear selection")
    next(c for c in app.checkbox if "Reel 2" in c.label).check()
    next(c for c in app.checkbox if "Reel 4" in c.label).check()
    app.run()
    press(app, "Download selected (2)")
    assert [j.url[-3:] for j in app.session_state["queue_mgr"].get_all_jobs()] == ["R2/", "R4/"]
    press(app, "Download all 5")
    assert len({j.url for j in app.session_state["queue_mgr"].get_all_jobs()}) == 5


def test_blocked_list_is_looked_up_again(web_app):
    app, results, calls, _done = web_app
    results += [listing(0, "Login required"), listing(0, "Login required"), listing(3)]
    open_profile(app)
    assert any("Login required" in c.value for c in app.code)
    press(app, "⬇️ Download")
    assert len(calls) == 2
    press(app, "Show Reels")
    assert len(calls) == 3
    assert any("Download all 3 Reels" in b.label for b in app.button)


def test_login_cookie_check():
    assert runtime.has_instagram_login(LOGIN)
    assert not runtime.has_instagram_login(b".instagram.com\tTRUE\t/\tTRUE\t0\tcsrftoken\tx\n")
    assert not runtime.has_instagram_login(LOGIN.replace(b"instagram.com", b"example.com"))


def test_block_reason_reaches_the_page(monkeypatch):
    class Blocked:
        def __init__(self, **kw):
            self.last_error = "Login required"

        def extract_reel_items(self, url, max_reels=50):
            return []

    monkeypatch.setattr("src.extractor.InstagramReelsScraper", Blocked)
    monkeypatch.setattr("src.extractor._extract_instagram_reels", lambda *a, **kw: None)
    assert extract_media_info(PROFILE).notice == "Login required"


def wait_until(check):
    end = time.time() + 10
    while not check() and time.time() < end:
        time.sleep(0.02)
    assert check()


def test_instagram_downloads_run_one_by_one(monkeypatch):
    monkeypatch.setattr(queue_module, "INSTAGRAM_GAP_SECONDS", 0.2)
    monkeypatch.setattr(queue_module, "_instagram_last_end", 0.0)
    spans = []

    def fake(**kw):
        start = time.monotonic()
        time.sleep(0.05)
        spans.append((start, time.monotonic()))
        return False, "stub"

    monkeypatch.setattr("src.queue.download_media", fake)
    manager = QueueManager(max_concurrency=3)
    for i in range(3):
        manager.add_job(f"https://www.instagram.com/reel/Z{i}/")
    wait_until(lambda: len(spans) == 3)
    spans.sort()
    assert all(b[0] - a[1] >= 0.19 for a, b in zip(spans, spans[1:]))


def test_waiting_instagram_job_can_be_stopped(monkeypatch):
    monkeypatch.setattr(queue_module, "INSTAGRAM_GAP_SECONDS", 0)
    release, started = threading.Event(), []

    def fake(**kw):
        started.append(kw["url"])
        release.wait(5)
        return False, "stub"

    monkeypatch.setattr("src.queue.download_media", fake)
    manager = QueueManager(max_concurrency=2)
    manager.add_job("https://www.instagram.com/reel/A/")
    wait_until(lambda: started)
    second = manager.add_job("https://www.instagram.com/reel/B/")
    manager.cancel_job(second.job_id)
    release.set()
    wait_until(lambda: not manager._running_ids)
    assert second.status == JobStatus.CANCELLED and len(started) == 1
    assert not queue_module._instagram_lock.locked()


def test_429_is_explained():
    info = map_exception_to_user_message(Exception("HTTP Error 429: Too Many Requests"))
    assert info["title"] == "Too Many Requests"
