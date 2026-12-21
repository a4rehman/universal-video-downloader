"""Tests for PC mode, web mode and the rules that protect a shared server."""

import os
import socket
import time

import pytest

from src import downloader, runtime
from src.errors import map_exception_to_user_message
from src.library import SessionLibrary
from src.media import AdvancedOptions, JobStatus, MediaMetadata, PlaylistItem
from src.queue import QueueManager


def _resolve_to(monkeypatch, address):
    family = socket.AF_INET6 if ":" in address else socket.AF_INET
    monkeypatch.setattr(
        socket, "getaddrinfo",
        lambda *a, **k: [(family, socket.SOCK_STREAM, 6, "", (address, 0))],
    )


@pytest.fixture
def web(monkeypatch, tmp_path):
    monkeypatch.setenv("OMNISTREAM_MODE", "web")
    monkeypatch.setattr(runtime, "WEB_ROOT", str(tmp_path / "web"))
    _resolve_to(monkeypatch, "93.184.216.34")
    return runtime.new_session_dir()


@pytest.fixture
def pc(monkeypatch):
    monkeypatch.setenv("OMNISTREAM_MODE", "pc")


def _fake_download(size=10, ok=True):
    def fake(url, media_type, quality_key, output_dir, *args):
        path = os.path.join(output_dir, "clip.mp4")
        with open(path, "wb") as fh:
            fh.write(b"x" * size)
        return (True, path) if ok else (False, "boom")
    return fake


def test_mode_comes_from_the_environment(monkeypatch):
    monkeypatch.setenv("OMNISTREAM_MODE", "web")
    assert runtime.is_web_mode()
    monkeypatch.setenv("OMNISTREAM_MODE", "PC")
    assert not runtime.is_web_mode()


def test_misspelled_mode_falls_back_to_detection(monkeypatch):
    monkeypatch.setenv("OMNISTREAM_MODE", "wbe")
    monkeypatch.setattr(runtime, "_on_streamlit_cloud", lambda: True)
    assert runtime.is_web_mode()


def test_pc_mode_has_no_limits(pc, monkeypatch, tmp_path):
    monkeypatch.setattr(downloader, "_download_media", _fake_download())
    runtime.check_file_size(10 ** 12)
    runtime.check_url_allowed("http://192.168.1.10/movie.mp4")
    ok, path = downloader.download_media("https://e.com/a", "Video", "720p", str(tmp_path))
    # PC files land directly in the chosen folder and are never deleted.
    assert ok and os.path.dirname(path) == str(tmp_path)
    runtime.delete_result(path)
    assert os.path.isfile(path)


@pytest.mark.parametrize("address", ["127.0.0.1", "10.0.0.5", "169.254.169.254", "::1"])
def test_web_refuses_internal_addresses(web, monkeypatch, address):
    _resolve_to(monkeypatch, address)
    with pytest.raises(runtime.WebLimitError):
        runtime.check_url_allowed("https://innocent.example/video")


def test_web_download_is_isolated_and_deletable(web, monkeypatch):
    monkeypatch.setattr(downloader, "_download_media", _fake_download())
    folder = runtime.files_dir(web)
    ok, path = downloader.download_media("https://e.com/a", "Video", "720p", folder)
    assert ok and os.path.isfile(path)
    runtime.delete_result(path)
    assert os.listdir(folder) == []


def test_failed_web_download_leaves_nothing(web, monkeypatch):
    monkeypatch.setattr(downloader, "_download_media", _fake_download(ok=False))
    folder = runtime.files_dir(web)
    assert downloader.download_media("https://e.com/a", "Video", "720p", folder) == (False, "boom")
    assert os.listdir(folder) == []


def test_oversized_web_file_is_refused_with_a_clear_message(web, monkeypatch):
    monkeypatch.setenv("WEB_MAX_FILE_MB", "1")
    monkeypatch.setattr(downloader, "_download_media", _fake_download(size=1024 * 1024 + 1))
    folder = runtime.files_dir(web)
    ok, error = downloader.download_media("https://e.com/a", "Video", "720p", folder)
    assert not ok and os.listdir(folder) == []
    info = map_exception_to_user_message(Exception(error))
    assert "bigger than 1 MB" in info["user_message"]


def test_web_cannot_write_outside_its_folder(web, monkeypatch, tmp_path):
    monkeypatch.setattr(downloader, "_download_media", _fake_download())
    ok, _ = downloader.download_media("https://e.com/a", "Video", "720p", str(tmp_path / "other"))
    assert not ok and not (tmp_path / "other").exists()


def test_full_session_is_refused(web, monkeypatch):
    monkeypatch.setattr(runtime, "SESSION_QUOTA_BYTES", 5)
    with open(os.path.join(runtime.files_dir(web), "a.bin"), "wb") as fh:
        fh.write(b"123456")
    with pytest.raises(runtime.WebLimitError):
        runtime.new_job_dir(runtime.files_dir(web))


def test_sweep_deletes_only_expired_sessions(web):
    old = runtime.new_session_dir()
    runtime.save_cookies(old, b"secret")
    past = time.time() - runtime.SESSION_TTL_SECONDS - 60
    for path in (os.path.join(old, "cookies.txt"), runtime.files_dir(old), old):
        os.utime(path, (past, past))
    assert runtime.sweep_expired_sessions(force=True) == 1
    assert not os.path.exists(old) and os.path.isdir(web)


def test_blocked_site_advice_depends_on_mode(monkeypatch):
    error = Exception("Sign in to confirm you're not a bot")
    monkeypatch.setenv("OMNISTREAM_MODE", "web")
    assert "on your PC" in map_exception_to_user_message(error)["tip"]
    monkeypatch.setenv("OMNISTREAM_MODE", "pc")
    assert "on your PC" not in map_exception_to_user_message(error)["tip"]


def test_password(monkeypatch):
    monkeypatch.setenv("APP_PASSWORD", "pässword")
    assert runtime.password_matches("pässword")
    assert not runtime.password_matches("wrong") and not runtime.password_matches("")


def test_session_libraries_are_separate():
    first, second = SessionLibrary(), SessionLibrary()
    first.add_history_record("https://e.com/a", "Song", "YouTube", "Audio", "Best", "1 MB")
    first.add_favorite("https://e.com/a", "Song")
    assert second.search_history() == [] and second.load_favorites() == []
    assert len(first.search_history(query="song", type_filter="Audio")) == 1
    assert first.search_history(type_filter="Video") == []


def test_web_queue_uses_own_history_and_playlist_cap(web, monkeypatch):
    library = SessionLibrary()
    monkeypatch.setattr(downloader, "_download_media", _fake_download())
    manager = QueueManager(history_writer=library.add_history_record, playlist_limit=2)
    meta = MediaMetadata(
        url="https://e.com/list", title="List", is_playlist=True,
        playlist_items=[PlaylistItem(f"https://e.com/{i}", f"V{i}", i) for i in range(5)],
    )
    jobs = manager.enqueue_metadata(meta, output_dir=runtime.files_dir(web), options=AdvancedOptions())
    assert len(jobs) == 2
    deadline = time.time() + 15
    while time.time() < deadline and any(j.status != JobStatus.COMPLETED for j in jobs):
        time.sleep(0.05)
    assert len(library.search_history()) == 2
    manager.clear_completed()
    assert not any(os.path.exists(j.result_file) for j in jobs)
