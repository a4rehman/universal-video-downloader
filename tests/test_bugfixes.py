"""Regression tests for the crash/freeze fixes in the code review."""

import threading
import time

import pytest

from src import downloader as dl_mod
from src import queue as queue_mod
from src.instagram_scraper import InstagramReelsScraper
from src.media import JobStatus
from src.queue import QueueManager
from src.validators import detect_platform


def _slow_download(release: threading.Event, started: list):
    def fake(**kwargs):
        started.append(kwargs["url"])
        cancel = kwargs.get("cancel_event")
        while not release.is_set():
            if cancel is not None and cancel.is_set():
                return False, "Download cancelled by user."
            time.sleep(0.01)
        return False, "boom"
    return fake


def test_remove_job_does_not_deadlock(monkeypatch):
    release, started = threading.Event(), []
    monkeypatch.setattr(queue_mod, "download_media", _slow_download(release, started))
    qm = QueueManager(max_concurrency=1)
    job = qm.add_job(url="https://example.com/v1", output_dir="/tmp")

    done = threading.Event()
    threading.Thread(target=lambda: (qm.remove_job(job.job_id), done.set()), daemon=True).start()
    assert done.wait(3), "remove_job() froze (lock is not re-entrant)"
    assert qm.get_all_jobs() == []
    release.set()


def test_concurrency_limit_is_respected_and_can_change(monkeypatch):
    release, started = threading.Event(), []
    monkeypatch.setattr(queue_mod, "download_media", _slow_download(release, started))
    qm = QueueManager(max_concurrency=1)
    for i in range(3):
        qm.add_job(url=f"https://example.com/v{i}", output_dir="/tmp")
    time.sleep(0.3)
    assert len(started) == 1

    qm.set_concurrency(3)
    deadline = time.time() + 3
    while len(started) < 3 and time.time() < deadline:
        time.sleep(0.02)
    assert len(started) == 3
    release.set()


def test_retry_refused_while_job_still_running(monkeypatch):
    release, started = threading.Event(), []
    monkeypatch.setattr(queue_mod, "download_media", _slow_download(release, started))
    qm = QueueManager(max_concurrency=1)
    job = qm.add_job(url="https://example.com/v1", output_dir="/tmp")
    time.sleep(0.1)
    assert qm.retry_job(job.job_id) is False
    release.set()
    deadline = time.time() + 3
    while job.status != JobStatus.FAILED and time.time() < deadline:
        time.sleep(0.02)
    time.sleep(0.05)
    assert qm.retry_job(job.job_id) is True


def test_playwright_failure_does_not_raise(monkeypatch):
    import playwright.sync_api as pw

    def broken():
        raise RuntimeError("Executable doesn't exist at /ms-playwright/chromium")

    monkeypatch.setattr(pw, "sync_playwright", broken)
    scraper = InstagramReelsScraper()
    assert scraper._extract_with_playwright("https://www.instagram.com/someone/", 10) == []
    assert "playwright install chromium" in scraper.last_error


def test_httponly_cookies_are_loaded(tmp_path, monkeypatch):
    cookie_file = tmp_path / "cookies.txt"
    cookie_file.write_text(
        "# Netscape HTTP Cookie File\n"
        "#HttpOnly_.instagram.com\tTRUE\t/\tTRUE\t1999999999\tsessionid\tabc\n"
        ".instagram.com\tTRUE\t/\tTRUE\t0\tcsrftoken\txyz\n"
    )
    captured = {}

    class FakeContext:
        def add_cookies(self, cookies):
            captured["cookies"] = cookies
            raise RuntimeError("stop here")

    class FakeBrowser:
        def new_context(self, **kw):
            return FakeContext()

    class FakePW:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        class chromium:
            executable_path = __file__

            @staticmethod
            def launch(headless=True):
                return FakeBrowser()

    import playwright.sync_api as pw
    monkeypatch.setattr(pw, "sync_playwright", lambda: FakePW())
    scraper = InstagramReelsScraper(cookies_file=f'"{cookie_file}"')
    scraper._extract_with_playwright("https://www.instagram.com/someone/", 5)
    names = {c["name"]: c for c in captured["cookies"]}
    assert "sessionid" in names and names["sessionid"]["httpOnly"] is True
    assert "csrftoken" in names


@pytest.mark.parametrize("url,expected", [
    ("https://www.netflix.com/watch/1", "Web Platform"),
    ("https://www.dropbox.com/s/clip.mp4", "Web Platform"),
    ("https://x.com/user/status/1", "Twitter / X"),
    ("https://mobile.twitter.com/user/status/1", "Twitter / X"),
    ("https://m.youtube.com/watch?v=abcdefghijk", "YouTube"),
])
def test_detect_platform_matches_whole_domains(url, expected):
    assert detect_platform(url) == expected


def test_ffmpeg_error_not_reported_as_missing_when_installed(monkeypatch, tmp_path):
    class FakeYDL:
        def __init__(self, opts):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def extract_info(self, url, download=True):
            raise Exception("ERROR: Postprocessing: ffmpeg exited with code 1")

    monkeypatch.setattr(dl_mod.yt_dlp, "YoutubeDL", FakeYDL)
    monkeypatch.setattr(dl_mod, "get_ffmpeg_location", lambda: "/usr/bin/ffmpeg")
    monkeypatch.setattr(dl_mod, "has_ffmpeg", lambda: True)
    ok, msg = dl_mod.download_media(
        "https://example.com/video", "Video", "720p", str(tmp_path),
    )
    assert not ok
    assert msg != dl_mod.FFMPEG_MISSING_MESSAGE
    assert "exited with code 1" in msg
