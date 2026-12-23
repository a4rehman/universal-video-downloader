"""
Finds the video on pages yt-dlp has no extractor for.

yt-dlp only reads a page's HTML. Many sites build the player with JavaScript or
hide it in an unknown iframe, so there is nothing for it to find. This module:

1. reads the page and its iframes, looking for stream links in the markup;
2. if that fails, opens the page in headless Chromium, presses play, and notes
   the stream the site's own player requests.

It never tries to get past DRM, logins or bot checks.

The browser runs in a child process ("python -m src.page_finder"). Streamlit
sets an event loop policy on Windows that Playwright cannot start under, and a
child can always be killed if a page hangs.
"""

import hashlib
import html as html_lib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from dataclasses import asdict, dataclass
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

from . import runtime
from .cookies import resolve_cookies_file
from .validators import detect_platform, is_valid_url

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)
DRM_MESSAGE = "This video is DRM protected, so it cannot be downloaded."

MAX_HTML_BYTES = 5 * 1024 * 1024
MAX_IFRAMES = 6
MIN_FILE_BYTES = 300 * 1024      # Anything smaller is a UI sound or a teaser.
BROWSER_SECONDS = 45             # Time the page gets to reveal its video.
BROWSER_KILL_SECONDS = 80        # Hard stop for the child process.
CACHE_SECONDS = 5 * 60           # Stream links are often signed and expire.

STREAM_RE = re.compile(
    r"""(?:https?:)?//[^\s"'<>\\]+?\.(?:m3u8|mpd|mp4|webm|m4v|mov)(?:\?[^\s"'<>\\]*)?(?=["'\s<>\\]|$)""",
    re.IGNORECASE,
)
AD_RE = re.compile(
    r"(doubleclick|googlesyndication|adservice|/ads?[/_.-]|[/_.-]ads?[/_.-]|vast|preroll|"
    r"preview|teaser|trailer|thumb|sprite|promo|banner)",
    re.IGNORECASE,
)
SEGMENT_RE = re.compile(r"\.(ts|m4s|aac|vtt|key|jpg|png)$", re.IGNORECASE)


class DRMProtectedError(Exception):
    def __init__(self):
        super().__init__(DRM_MESSAGE)


@dataclass
class FoundMedia:
    url: str
    title: str = ""
    thumbnail: Optional[str] = None
    referer: str = ""
    cookie: str = ""
    is_embed: bool = False       # A page yt-dlp supports, not a stream.
    media_id: str = ""           # Unique per page; most streams are just "master".

    def http_headers(self) -> Dict[str, str]:
        headers = {}
        if self.referer:
            headers["Referer"] = self.referer
        if self.cookie:
            headers["Cookie"] = self.cookie
        return headers


# ---------------------------------------------------------------------------
# When to use the fallback
# ---------------------------------------------------------------------------
_FINAL_ERRORS = (
    "drm", "login", "log in", "sign in", "private video", "password", "cancelled",
    "ffmpeg", "no space left", "permission denied", "getaddrinfo", "name resolution",
    "http error 404", "http error 410",
)


def should_search_page(url: str, error: Any) -> bool:
    """True when opening the page could find a video that yt-dlp missed."""
    low = str(error or "").lower()
    if runtime.WEB_LIMIT_MARKER.lower() in low or detect_platform(url) != "Web Platform":
        return False
    # The link is inside most messages, and its words say nothing about the cause.
    low = low.replace(url.lower(), "")
    return not any(marker in low for marker in _FINAL_ERRORS)


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------
_cache: Dict[Tuple[str, str], Tuple[float, FoundMedia]] = {}
_cache_lock = threading.Lock()
# Chromium is heavy: Community Cloud has under 1 GB of memory for everyone.
_browser_slot = threading.BoundedSemaphore(1)


def _cache_key(url: str, cookies_file: Optional[str]) -> Tuple[str, str]:
    # The cookie path keeps one visitor's signed-in result from another visitor.
    return url, resolve_cookies_file(cookies_file) or ""


def cached_media(url: str, cookies_file: Optional[str] = None) -> Optional[FoundMedia]:
    with _cache_lock:
        saved = _cache.get(_cache_key(url, cookies_file))
    return saved[1] if saved and time.time() - saved[0] < CACHE_SECONDS else None


def forget_media(url: str, cookies_file: Optional[str] = None) -> None:
    with _cache_lock:
        _cache.pop(_cache_key(url, cookies_file), None)


def find_media(url: str, cookies_file: Optional[str] = None) -> Optional[FoundMedia]:
    """Returns the page's main video, or None. Raises DRMProtectedError."""
    found = cached_media(url, cookies_file)
    if found:
        return found
    runtime.check_url_allowed(url)
    found = _find_in_html(url) or _find_with_browser(url, cookies_file)
    if not found or not is_valid_url(found.url):
        return None
    runtime.check_url_allowed(found.url)
    found.media_id = hashlib.sha256(url.encode()).hexdigest()[:10]
    with _cache_lock:
        now = time.time()
        for key in [k for k, v in _cache.items() if now - v[0] >= CACHE_SECONDS]:
            del _cache[key]
        _cache[_cache_key(url, cookies_file)] = (now, found)
    return found


# ---------------------------------------------------------------------------
# Step 1: read the markup
# ---------------------------------------------------------------------------
def _fetch_html(url: str, referer: str = "") -> Tuple[str, str]:
    """Returns (final address, HTML), checking every redirect on the web."""
    headers = {"User-Agent": USER_AGENT, "Accept-Language": "en-US,en;q=0.9"}
    if referer:
        headers["Referer"] = referer
    for _ in range(6):
        runtime.check_url_allowed(url)
        with requests.get(url, headers=headers, timeout=15, stream=True,
                          allow_redirects=False) as response:
            location = response.headers.get("location")
            if response.is_redirect and location:
                url = urljoin(url, location)
                continue
            if response.status_code != 200 or "html" not in response.headers.get("content-type", ""):
                return url, ""
            body = b""
            for chunk in response.iter_content(65536):
                body += chunk
                if len(body) > MAX_HTML_BYTES:
                    break
            return url, body.decode(response.encoding or "utf-8", errors="replace")
    return url, ""


def page_details(soup: BeautifulSoup) -> Tuple[str, Optional[str]]:
    def meta(name: str) -> str:
        tag = soup.find("meta", attrs={"property": name}) or soup.find("meta", attrs={"name": name})
        return ((tag.get("content") if tag else "") or "").strip()

    title = meta("og:title") or (soup.title.get_text(strip=True) if soup.title else "")
    return title, meta("og:image") or None


def streams_in_html(html: str, base_url: str) -> List[str]:
    """Stream links written anywhere in the markup or inline scripts, best first."""
    text = html_lib.unescape(html).replace("\\/", "/").replace("\\u0026", "&").replace("\\u002F", "/")
    links = [m.group(0) for m in STREAM_RE.finditer(text)]
    # Relative links only appear in real player tags.
    for tag in BeautifulSoup(html, "html.parser").select("video[src], video source[src], video[data-src]"):
        links.append(tag.get("src") or tag.get("data-src"))
    unique = dict.fromkeys(urljoin(base_url, link) for link in links if link and not link.startswith("blob:"))
    return sorted((u for u in unique if is_valid_url(u)), key=_score_link, reverse=True)


def _score_link(link: str) -> int:
    path = urlparse(link).path.lower()
    score = 30 if path.endswith(".m3u8") else 25 if path.endswith(".mpd") else 10
    if AD_RE.search(link):
        score -= 50
    quality = re.search(r"(2160|1440|1080|720|480|360|240)p?", path)
    return score + (int(quality.group(1)) // 240 if quality else 0)


def _find_in_html(url: str) -> Optional[FoundMedia]:
    try:
        final_url, html = _fetch_html(url)
    except runtime.WebLimitError:
        raise
    except requests.RequestException:
        return None
    if not html:
        return None

    soup = BeautifulSoup(html, "html.parser")
    title, thumbnail = page_details(soup)

    pages = [(final_url, html)]
    for frame in soup.select("iframe[src], iframe[data-src]")[:MAX_IFRAMES]:
        address = urljoin(final_url, frame.get("data-src") or frame.get("src"))
        if not is_valid_url(address) or AD_RE.search(address):
            continue
        try:
            pages.append(_fetch_html(address, referer=final_url))
        except (requests.RequestException, runtime.WebLimitError):
            continue

    for page_url, markup in pages:
        for link in streams_in_html(markup, page_url)[:3]:
            if _score_link(link) > 0 and _is_media(link, page_url):
                return FoundMedia(link, title, thumbnail, referer=page_url)
    return None


def _is_media(link: str, referer: str) -> bool:
    """Checks that a link really serves a video before it is offered."""
    headers = {"User-Agent": USER_AGENT, "Referer": referer, "Range": "bytes=0-2047"}
    try:
        for _ in range(4):
            runtime.check_url_allowed(link)
            with requests.get(link, headers=headers, timeout=15, stream=True,
                              allow_redirects=False) as response:
                location = response.headers.get("location")
                if response.is_redirect and location:
                    link = urljoin(link, location)
                    continue
                if response.status_code not in (200, 206):
                    return False
                start = next(response.iter_content(2048), b"")
                if start.lstrip().startswith(b"#EXTM3U") or b"<MPD" in start:
                    return True
                size = _total_size(response.headers)
                kind = response.headers.get("content-type", "").lower()
                return kind.startswith(("video/", "application/octet-stream")) and (
                    size is None or size >= MIN_FILE_BYTES)
    except (requests.RequestException, runtime.WebLimitError):
        pass
    return False


def _total_size(headers: Any) -> Optional[int]:
    span = re.search(r"/(\d+)$", headers.get("content-range") or "")
    value = span.group(1) if span else headers.get("content-length")
    return int(value) if value and str(value).isdigit() else None


# ---------------------------------------------------------------------------
# Step 2: watch what the site's own player loads
# ---------------------------------------------------------------------------
def _find_with_browser(url: str, cookies_file: Optional[str]) -> Optional[FoundMedia]:
    env = dict(os.environ, OMNISTREAM_MODE="web" if runtime.is_web_mode() else "pc",
               PYTHONIOENCODING="utf-8")
    request = json.dumps({"url": url, "cookies_file": resolve_cookies_file(cookies_file)})
    with _browser_slot:
        process = subprocess.Popen(
            [sys.executable, "-m", "src.page_finder"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            env=env, text=True, encoding="utf-8",
            start_new_session=(os.name == "posix"),
        )
        try:
            output, _ = process.communicate(request, timeout=BROWSER_KILL_SECONDS)
        except subprocess.TimeoutExpired:
            _kill_tree(process)
            return None
    try:
        reply = json.loads(output.strip().splitlines()[-1])
    except (IndexError, ValueError):
        return None
    if reply.get("drm"):
        raise DRMProtectedError()
    return FoundMedia(**reply["media"]) if reply.get("media") else None


def _kill_tree(process: subprocess.Popen) -> None:
    if os.name == "posix":
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except OSError:
            pass
    else:
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(process.pid)], capture_output=True)
    process.kill()
    process.communicate()


# Reports real use of DRM. Players often only *ask* whether it is available.
_WATCH_DRM_JS = """(() => {
    const original = HTMLMediaElement.prototype.setMediaKeys;
    if (original) HTMLMediaElement.prototype.setMediaKeys = function (keys) {
        if (keys) window.__omniDrm = true;
        return original.apply(this, arguments);
    };
})()"""

_PLAY_JS = """() => {
    for (const v of document.querySelectorAll('video')) {
        v.muted = true;
        const p = v.play();
        if (p) p.catch(() => {});
    }
}"""

_PLAY_BUTTONS = (
    ".vjs-big-play-button, .jw-display-icon-display, .jw-icon-display, .plyr__control--overlaid, "
    ".fp-play, .mejs__overlay-button, .play-button, .btn-play, .play-btn, #play, #play-button, "
    "button[aria-label*='play' i], [class*='big-play' i], video"
)


def _launch(playwright: Any) -> Any:
    options: Dict[str, Any] = {"headless": True, "args": ["--mute-audio", "--disable-dev-shm-usage"]}
    if os.name == "posix" and not os.path.exists(playwright.chromium.executable_path):
        # Streamlit Cloud uses the Chromium from packages.txt.
        system = shutil.which("chromium") or shutil.which("chromium-browser")
        if system:
            options["executable_path"] = system
    try:
        return playwright.chromium.launch(chromium_sandbox=True, **options)
    except Exception:
        # Most containers do not allow Chromium's own sandbox.
        return playwright.chromium.launch(**options)


def _browser_cookies(cookies_file: Optional[str], host: str) -> List[Dict[str, Any]]:
    """The visitor's cookies for this one website."""
    if not cookies_file:
        return []
    from yt_dlp.cookies import YoutubeDLCookieJar

    jar = YoutubeDLCookieJar(cookies_file)
    try:
        jar.load(ignore_discard=True, ignore_expires=True)
    except Exception:
        return []
    return [
        {"name": c.name, "value": c.value or "", "domain": c.domain, "path": c.path or "/",
         "secure": bool(c.secure)}
        for c in jar
        if host == c.domain.lstrip(".") or host.endswith("." + c.domain.lstrip("."))
    ]


def _supported_embed(url: str) -> bool:
    """True when an iframe is a player yt-dlp already knows, such as YouTube."""
    from yt_dlp.extractor import gen_extractor_classes

    return is_valid_url(url) and any(
        ie.IE_NAME != "generic" and ie.suitable(url) for ie in gen_extractor_classes())


def _browse(url: str, cookies_file: Optional[str]) -> Dict[str, Any]:
    from playwright.sync_api import sync_playwright

    deadline = time.time() + BROWSER_SECONDS
    web = runtime.is_web_mode()
    host_ok: Dict[str, bool] = {}
    responses: List[Any] = []
    state = {"loaded": False}

    def allowed(address: str) -> bool:
        if not web or not address.startswith(("http://", "https://")):
            return True
        host = urlparse(address).hostname or ""
        if host not in host_ok:
            try:
                runtime.check_url_allowed(address)
                host_ok[host] = True
            except runtime.WebLimitError:
                host_ok[host] = False
        return host_ok[host]

    with sync_playwright() as playwright:
        browser = _launch(playwright)
        context = browser.new_context(user_agent=USER_AGENT, viewport={"width": 1280, "height": 800},
                                      service_workers="block", accept_downloads=False)
        cookies = _browser_cookies(cookies_file, urlparse(url).hostname or "")
        if cookies:
            context.add_cookies(cookies)
        context.add_init_script(_WATCH_DRM_JS)
        page = context.new_page()

        def on_route(route: Any) -> None:
            request = route.request
            # Images and fonts cost memory. A click must not lead to an advert.
            leaving = state["loaded"] and request.is_navigation_request()
            if leaving:
                try:
                    leaving = request.frame == page.main_frame
                except Exception:
                    pass  # A popup that has no frame yet: always unwanted.
            blocked = request.resource_type in ("image", "font") or leaving or not allowed(request.url)
            try:
                route.abort() if blocked else route.continue_()
            except Exception:
                pass  # The popup was closed in the meantime.

        context.route("**/*", on_route)
        if web:
            context.route_web_socket("**/*", lambda socket: socket.close())
        context.on("page", lambda popup: popup.close() if popup != page else None)
        page.on("response", lambda r: responses.append(r) if _looks_like_stream(r) else None)

        try:
            page.goto(url, wait_until="domcontentloaded", timeout=25000)
        except Exception:
            pass  # A slow page may still have started its player.
        state["loaded"] = True

        first_seen = None
        attempt = 0
        while time.time() < deadline:
            if not allowed(page.url):
                raise runtime.WebLimitError("this link leads to a private network address.")
            page.wait_for_timeout(1500)
            if responses and first_seen is None:
                first_seen = time.time()
            # A little longer after the first stream, which can be an advert.
            if first_seen and time.time() - first_seen > 5:
                break
            if attempt < 6 and not first_seen:
                _press_play(page)
            attempt += 1
            if attempt >= 14:
                break

        media = _choose(page, context, responses)
        drm = any(_in_frame(frame, "() => !!window.__omniDrm") for frame in page.frames)
        browser.close()
    if drm:
        return {"drm": True}
    return {"media": asdict(media) if media else None}


def _in_frame(frame: Any, script: str) -> Any:
    try:
        return frame.evaluate(script)
    except Exception:
        return None  # The frame was closed or has not loaded.


def _press_play(page: Any) -> None:
    for frame in page.frames:
        if AD_RE.search(frame.url):
            continue
        _in_frame(frame, _PLAY_JS)
        try:
            button = frame.locator(_PLAY_BUTTONS).filter(visible=True).first
            if button.count():
                button.click(timeout=800)
        except Exception:
            pass


def _header(response: Any, name: str) -> str:
    return (response.headers.get(name) or "").lower()


def _is_hls(response: Any) -> bool:
    return "mpegurl" in _header(response, "content-type") or urlparse(response.url).path.lower().endswith(".m3u8")


def _is_dash(response: Any) -> bool:
    return "dash+xml" in _header(response, "content-type") or urlparse(response.url).path.lower().endswith(".mpd")


def _looks_like_stream(response: Any) -> bool:
    if response.status not in (200, 206):
        return False
    if _is_hls(response) or _is_dash(response):
        return True
    path = urlparse(response.url).path
    if not _header(response, "content-type").startswith("video/") or SEGMENT_RE.search(path):
        return False
    size = _total_size(response.headers)
    return "mp2t" not in _header(response, "content-type") and (size is None or size >= MIN_FILE_BYTES)


def _score_response(response: Any) -> float:
    score = -200.0 if AD_RE.search(response.url) else 0.0
    if _is_hls(response):
        try:
            body = response.text()
        except Exception:
            body = ""
        if "#EXT-X-STREAM-INF" in body:
            return score + 1000  # The master list, with every quality in it.
        seconds = sum(float(s) for s in re.findall(r"#EXTINF:([\d.]+)", body))
        return score + 300 + min(seconds / 10, 400)
    if _is_dash(response):
        return score + 900
    return score + min((_total_size(response.headers) or 0) / 1e6, 250)


def _choose(page: Any, context: Any, responses: List[Any]) -> Optional[FoundMedia]:
    try:
        title, thumbnail = page_details(BeautifulSoup(page.content(), "html.parser"))
    except Exception:
        title, thumbnail = "", None

    embeds = [f.url for f in page.frames[1:] if _supported_embed(f.url)]

    def frame_url(response: Any) -> str:
        try:
            return response.frame.url
        except Exception:
            return page.url

    # Streams inside a known player are better fetched through that player.
    own = [r for r in responses if frame_url(r) not in embeds]
    if own:
        best = max(own, key=_score_response)
        cookie = "; ".join(f"{c['name']}={c['value']}" for c in context.cookies(best.url))
        referer = best.request.headers.get("referer") or frame_url(best)
        return FoundMedia(best.url, title, thumbnail, referer=referer, cookie=cookie)
    if embeds:
        return FoundMedia(embeds[0], title, thumbnail, referer=page.url, is_embed=True)
    return None


if __name__ == "__main__":
    job = json.loads(sys.stdin.read())
    try:
        result = _browse(job["url"], job.get("cookies_file"))
    except Exception as exc:  # The parent reports yt-dlp's original error.
        result = {"error": str(exc)}
    print(json.dumps(result))
