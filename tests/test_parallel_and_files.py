"""Regression tests: parallel downloads, file safety, history and web redirects."""

import json
import os
import threading
import time

import pytest

from src import database as db_mod
from src import downloader as dl_mod
from src import queue as queue_mod
from src import runtime
from src.media import AdvancedOptions, DownloadJob, JobStatus
from src.queue import QueueManager
from src.validators import is_instagram_collection_url


def _write(path, data=b"x" * 64):
    with open(path, "wb") as fh:
        fh.write(data)


def _fake_ydl(final_ext="mp4", fail=None, seen=None):
    """A stand-in for yt-dlp that writes "mine.<ext>" like a real download."""
    class FakeYDL:
        def __init__(self, opts):
            self.opts = opts
            if seen is not None:
                seen.append(opts)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def prepare_filename(self, info):
            return self.opts["outtmpl"].replace("%(title).120s [%(id)s]", "mine").replace("%(ext)s", "webm")

        def extract_info(self, url, download=True):
            base = os.path.splitext(self.prepare_filename({}))[0]
            part = f"{base}.f137.mp4"
            _write(part)
            for hook in self.opts["progress_hooks"]:
                hook({"status": "downloading", "filename": part, "downloaded_bytes": 1})
            if fail:
                raise Exception(fail)
            _write(f"{base}.{final_ext}")
            return {"requested_downloads": [{"filepath": f"{base}.{final_ext}"}]}

    return FakeYDL


@pytest.fixture
def fake_media(monkeypatch):
    monkeypatch.setattr(dl_mod, "get_ffmpeg_location", lambda: "ffmpeg")
    monkeypatch.setattr(dl_mod, "has_ffmpeg", lambda: True)
    monkeypatch.setattr(dl_mod, "ensure_compatible_audio", lambda path, cb=None: path)

    def install(**kwargs):
        monkeypatch.setattr(dl_mod.yt_dlp, "YoutubeDL", _fake_ydl(**kwargs))
    return install


def _download(folder, media_type="Video", **kwargs):
    return dl_mod.download_media("https://example.com/v", media_type, "720p", str(folder), **kwargs)


@pytest.mark.parametrize("fail", [None, "boom"])
def test_cleanup_leaves_streams_of_parallel_downloads(tmp_path, fake_media, fail):
    other = tmp_path / "other.f137.mp4"
    _write(other)
    fake_media(fail=fail)

    ok, _ = _download(tmp_path)

    assert ok is (fail is None)
    assert other.exists(), "another job's finished video stream was deleted"
    assert not (tmp_path / "mine.f137.mp4").exists()


def test_audio_result_is_not_taken_from_a_parallel_download(tmp_path, fake_media):
    fake_media(final_ext="mp3")

    def other_job_finishes(_):
        _write(tmp_path / "other.mp3")
        later = time.time() + 60
        os.utime(tmp_path / "other.mp3", (later, later))

    ok, path = _download(tmp_path, "Audio", progress_callback=other_job_finishes)
    assert ok and os.path.basename(path) == "mine.mp3"


def test_locate_prefers_same_name_over_newest_file(tmp_path):
    _write(tmp_path / "mine.mp3")
    _write(tmp_path / "other.mp3")
    later = time.time() + 60
    os.utime(tmp_path / "other.mp3", (later, later))
    found = dl_mod.locate_output_file(str(tmp_path), str(tmp_path / "mine.webm"), set())
    assert os.path.basename(found) == "mine.mp3"


def test_existing_pictures_are_kept_and_custom_name_is_not_reused(tmp_path, fake_media):
    _write(tmp_path / "holiday.jpg", b"family photo")
    _write(tmp_path / "holiday.mp4", b"older video")
    fake_media()
    ok, path = _download(tmp_path, options=AdvancedOptions(custom_filename="holiday"))
    assert ok and os.path.basename(path) == "holiday (2).mp4"
    assert (tmp_path / "holiday.jpg").read_bytes() == b"family photo"
    assert (tmp_path / "holiday.mp4").read_bytes() == b"older video"


def test_picture_with_the_same_title_is_kept(tmp_path, fake_media):
    _write(tmp_path / "mine.jpg", b"photo")
    fake_media()
    assert _download(tmp_path)[0]
    assert (tmp_path / "mine.jpg").read_bytes() == b"photo"


@pytest.mark.parametrize("codec,has_cover", [("WAV", False), ("MP3", True)])
def test_wav_never_asks_for_a_cover(tmp_path, fake_media, codec, has_cover):
    seen = []
    fake_media(final_ext=codec.lower(), seen=seen)
    assert _download(tmp_path, "Audio", audio_codec=codec)[0]
    keys = [p["key"] for p in seen[0]["postprocessors"]]
    assert ("EmbedThumbnail" in keys) is has_cover
    assert seen[0].get("writethumbnail", False) is has_cover


def test_certificates_are_verified():
    from src.extractor import _build_instagram_ydl_opts, _build_ydl_opts
    url = "https://example.com/v"
    for opts in (
        dl_mod.apply_common_opts({}, url),
        _build_ydl_opts(url, "Web Platform", None, None, None),
        _build_instagram_ydl_opts(url, None, None),
    ):
        assert not opts.get("nocheckcertificate")


# --- queue ---------------------------------------------------------------

def _run(monkeypatch, tmp_path, writer, hooks=()):
    out = tmp_path / "v.mp4"
    _write(out, b"x" * 2048)
    snapshots = []

    def fake(progress_callback, **kwargs):
        for hook in hooks:
            progress_callback(hook)
            snapshots.append(next(iter(qm.jobs.values())).percent_str)
        return True, str(out)

    monkeypatch.setattr(queue_mod, "download_media", fake)
    qm = QueueManager(history_writer=writer)
    job = DownloadJob(url="https://example.com/v")
    qm.jobs[job.job_id] = job
    qm._run_job(job)
    return qm, job, snapshots


def test_history_uses_real_file_size_and_does_not_hold_the_lock(monkeypatch, tmp_path):
    seen = {}

    def writer(**record):
        seen.update(record)
        free = threading.Event()
        threading.Thread(target=lambda: (qm_ref[0].get_all_jobs(), free.set()), daemon=True).start()
        seen["lock_free"] = free.wait(2)

    qm_ref = []
    original = QueueManager.__init__

    def remember(self, *args, **kwargs):
        original(self, *args, **kwargs)
        qm_ref.append(self)

    monkeypatch.setattr(QueueManager, "__init__", remember)
    _, job, _ = _run(monkeypatch, tmp_path, writer, [
        {"status": "downloading", "_percent_str": "50%", "downloaded_bytes": 5},
    ])
    assert job.status == JobStatus.COMPLETED
    assert seen["size_str"] == "2.0 KB"
    assert seen["lock_free"], "saving history blocked the whole queue"


def test_history_failure_does_not_fail_the_download(monkeypatch, tmp_path):
    def broken(**record):
        raise RuntimeError("database offline")
    assert _run(monkeypatch, tmp_path, broken)[1].status == JobStatus.COMPLETED


def test_webm_video_is_not_reported_as_audio(monkeypatch, tmp_path):
    _, _, shown = _run(monkeypatch, tmp_path, lambda **r: None, [
        {"status": "downloading", "_percent_str": "10%", "filename": "a.f248.webm",
         "info_dict": {"vcodec": "vp9"}},
        {"status": "downloading", "_percent_str": "10%", "filename": "a.f251.webm",
         "info_dict": {"vcodec": "none"}},
    ])
    assert "Video" in shown[0] and "Audio" in shown[1]


# --- local history file ---------------------------------------------------

def test_parallel_history_writes_lose_nothing(monkeypatch, tmp_path):
    path = tmp_path / "history.json"
    monkeypatch.setattr(db_mod, "LOCAL_HIST_FILE", str(path))
    monkeypatch.setattr(db_mod, "is_db_configured", lambda: False)

    def add(n):
        db_mod.CloudHistoryRepository.add_record(f"https://e.com/{n}", str(n), "Web", "Video", "720p", "1 MB")

    threads = [threading.Thread(target=add, args=(n,)) for n in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    records = json.loads(path.read_text(encoding="utf-8"))
    assert len(records) == 10
    assert len({r["id"] for r in records}) == 10, "ids must be unique (used as widget keys)"


# --- links ----------------------------------------------------------------

@pytest.mark.parametrize("url,expected", [
    ("https://www.instagram.com/someone?igsh=abc123", True),
    ("https://www.instagram.com/someone/reels/?igsh=abc123", True),
    ("https://www.instagram.com/reel/C123abc/?igsh=abc123", False),
])
def test_instagram_share_links(url, expected):
    assert is_instagram_collection_url(url) is expected


def test_image_redirect_to_private_address_is_refused_on_web(monkeypatch, tmp_path):
    asked = []

    class Redirect:
        status_code = 302
        headers = {"location": "http://169.254.169.254/latest/meta-data"}

        def close(self):
            pass

    def fake_get(url, **kwargs):
        assert kwargs["allow_redirects"] is False
        asked.append(url)
        return Redirect()

    monkeypatch.setenv("OMNISTREAM_MODE", "web")
    monkeypatch.setattr(runtime, "WEB_ROOT", str(tmp_path / "web"))
    monkeypatch.setattr(dl_mod.requests, "get", fake_get)
    folder = runtime.files_dir(runtime.new_session_dir())
    ok, message = dl_mod.download_media("http://1.1.1.1/a.jpg", "Image", "Original Quality", folder)
    assert not ok and "private or local network" in message
    assert asked == ["http://1.1.1.1/a.jpg"]
