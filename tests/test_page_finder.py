"""page_finder against a real local website, including real headless Chromium."""
import functools
import http.server
import os
import shutil
import subprocess
import threading

import pytest

from src import downloader, page_finder, runtime
from src.errors import map_exception_to_user_message
from src.extractor import extract_media_info
from src.system import get_ffmpeg_location

JS_PAGE = """<html><head><title>My Clip</title></head><body><div id=box></div><script>
const name = ['stream', 'master'].join('/') + '.m3' + 'u8';
document.getElementById('box').innerHTML = '<button class="play-button">go</button>';
document.querySelector('button').onclick = () => { window.open('/ad.html'); fetch(name); };
</script></body></html>"""


@pytest.fixture(scope="module")
def site(tmp_path_factory):
    ffmpeg = get_ffmpeg_location() or shutil.which("ffmpeg")
    if not ffmpeg:
        pytest.skip("ffmpeg is needed to make the sample video")
    root = tmp_path_factory.mktemp("site")
    (root / "stream").mkdir()
    subprocess.run(
        [ffmpeg, "-loglevel", "error", "-f", "lavfi", "-i", "testsrc2=s=640x360:d=6",
         "-f", "lavfi", "-i", "sine=d=6", "-c:v", "libx264", "-b:v", "1M", "-c:a", "aac",
         "-f", "hls", "-hls_time", "2", "-hls_list_size", "0", str(root / "stream" / "low.m3u8")],
        check=True)
    (root / "stream" / "master.m3u8").write_text(
        "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1200000,RESOLUTION=640x360\nlow.m3u8\n")
    (root / "js.html").write_text(JS_PAGE)
    (root / "outer.html").write_text(
        "<title>Outer &amp; Title</title><iframe src='inner.html'></iframe>")
    (root / "inner.html").write_text(
        "<script>var c={file:\"stream\\/master.m3u8\"}; setup('http:\\/\\/HOST\\/stream\\/master.m3u8')</script>")
    (root / "empty.html").write_text("<title>Nothing</title><p>Hello</p>")
    (root / "ad.html").write_text("advert")

    class Handler(http.server.SimpleHTTPRequestHandler):
        extensions_map = {**http.server.SimpleHTTPRequestHandler.extensions_map,
                          ".m3u8": "application/vnd.apple.mpegurl", ".ts": "video/mp2t"}

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(
        ("127.0.0.1", 0), functools.partial(Handler, directory=str(root)))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}"
    inner = root / "inner.html"
    inner.write_text(inner.read_text().replace("HOST", base[7:]))
    yield base
    server.shutdown()


@pytest.fixture(autouse=True)
def pc_mode(monkeypatch):
    monkeypatch.setenv("OMNISTREAM_MODE", "pc")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    page_finder._cache.clear()


def _need_browser():
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            page_finder._launch(p).close()
    except Exception as exc:
        pytest.skip(f"Chromium is not installed: {exc}")


def test_javascript_player_is_previewed_and_downloaded(site, tmp_path):
    _need_browser()
    url = f"{site}/js.html"
    meta = extract_media_info(url)
    assert (meta.url, meta.title) == (url, "My Clip")
    assert "360p" in " ".join(meta.available_resolutions)
    ok, path = downloader.download_media(url, "Video", "Best Available", str(tmp_path))
    assert ok, path
    assert os.path.basename(path).startswith("My Clip") and "[master]" not in path
    ok, other = downloader.download_media(url + "?v=2", "Video", "Best Available", str(tmp_path))
    assert ok and other != path
    assert downloader.probe_audio_codec(path) == "aac"


def test_private_link_is_not_opened_by_the_browser_on_the_web(site, monkeypatch):
    _need_browser()
    monkeypatch.setenv("OMNISTREAM_MODE", "web")
    assert page_finder._find_with_browser(f"{site}/js.html", None) is None


def test_iframe_is_read_without_a_browser(site, tmp_path, monkeypatch):
    monkeypatch.setattr(page_finder, "_find_with_browser", lambda *a: pytest.fail("browser used"))
    ok, path = downloader.download_media(f"{site}/outer.html", "Audio", "Best Available", str(tmp_path))
    assert ok, path
    assert path.endswith(".mp3") and "Outer & Title" in path


def test_page_without_video_keeps_the_clear_error(site, tmp_path):
    ok, error = downloader.download_media(f"{site}/empty.html", "Video", "Best Available", str(tmp_path))
    assert not ok
    assert map_exception_to_user_message(Exception(error))["title"] == "No Video Found"


def test_private_addresses_stay_blocked_on_the_web(site, monkeypatch):
    monkeypatch.setenv("OMNISTREAM_MODE", "web")
    with pytest.raises(runtime.WebLimitError):
        page_finder.find_media(f"{site}/js.html")
    assert not page_finder._is_media(f"{site}/stream/master.m3u8", site)


def test_expired_stream_is_searched_again(monkeypatch, tmp_path):
    url = "https://example.com/watch"
    page_finder._cache[page_finder._cache_key(url, None)] = (
        page_finder.time.time(), page_finder.FoundMedia("https://cdn.example.com/old.m3u8"))
    fresh = page_finder.FoundMedia("https://cdn.example.com/new.m3u8")
    monkeypatch.setattr(page_finder, "find_media", lambda *a: fresh)
    tried = []

    def fake(address, *args, found=None):
        tried.append(address)
        return ("new" in address), "HTTP Error 403: Forbidden"

    monkeypatch.setattr(downloader, "_download_with_ytdlp", fake)
    assert downloader.download_media(url, "Video", "Best Available", str(tmp_path))[0]
    assert tried == ["https://cdn.example.com/old.m3u8", fresh.url]


def test_when_the_page_is_searched():
    search = page_finder.should_search_page
    assert search("https://site.example/login-video", "Unsupported URL: https://site.example/login-video")
    assert not search("https://site.example/v", "This video is DRM protected")
    assert not search("https://site.example/v", "Download cancelled by user.")
    assert not search("https://www.youtube.com/watch?v=x", "Unsupported URL")


def test_drm_is_explained(monkeypatch, tmp_path):
    def locked(*args):
        raise page_finder.DRMProtectedError()

    monkeypatch.setattr(page_finder, "find_media", locked)
    monkeypatch.setattr(downloader, "_download_with_ytdlp", lambda *a, **k: (False, "Unsupported URL"))
    ok, error = downloader.download_media("https://a.example/v", "Video", "Best Available", str(tmp_path))
    assert not ok
    assert map_exception_to_user_message(Exception(error))["title"] == "Protected Video"


def test_adverts_rank_below_the_video():
    html = '"https://x.example/ads/a.m3u8" "https:\\/\\/x.example\\/v\\/720.mp4?t=1" "https://x.example/v/480.mp4"'
    links = page_finder.streams_in_html(html, "https://x.example/")
    assert links[0] == "https://x.example/v/720.mp4?t=1"
    assert links[-1] == "https://x.example/ads/a.m3u8"
