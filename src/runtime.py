"""
Where OmniStream is running, and the rules that follow from it.

One codebase serves two situations:

* "pc"  - the app runs on the user's own computer. Files go to any folder they
          choose, and settings/history are kept in their home folder.
* "web" - the app runs on a shared server (Streamlit Community Cloud, Docker).
          Visitors must not see each other's files, history or cookies, must
          not pick server paths, and must not fill the server's disk.

The mode comes from OMNISTREAM_MODE ("pc" or "web", as an environment variable
or a Streamlit secret). Without it, Streamlit Community Cloud is detected
automatically and everything else is treated as a PC.
"""

import hmac
import ipaddress
import os
import secrets
import shutil
import socket
import tempfile
import threading
import time
from contextlib import contextmanager
from typing import Any, Dict, Optional
from urllib.parse import urlparse

WEB_ROOT = os.path.join(tempfile.gettempdir(), "omnistream_web")

# Community Cloud guarantees only about 690 MB of memory, and Streamlit loads a
# file into memory when a visitor saves it, so large files would crash the app.
DEFAULT_MAX_FILE_MB = 300
SESSION_QUOTA_BYTES = 1024 ** 3
MIN_FREE_DISK_BYTES = 1024 ** 3
MAX_PARALLEL_WEB_DOWNLOADS = 3
MAX_WEB_PLAYLIST_ITEMS = 50
SESSION_TTL_SECONDS = 60 * 60
SWEEP_INTERVAL_SECONDS = 5 * 60

# Present in every message raised by a web-only rule, so errors.py can show the
# message as it is instead of guessing at a cause.
WEB_LIMIT_MARKER = "Web version limit:"


class WebLimitError(Exception):
    """A download was refused by a rule that only applies on the web."""

    def __init__(self, message: str):
        super().__init__(f"{WEB_LIMIT_MARKER} {message}")


# ---------------------------------------------------------------------------
# Mode and configuration
# ---------------------------------------------------------------------------
def get_config(name: str, default: str = "") -> str:
    """Reads a value from the environment, then from Streamlit secrets."""
    value = os.environ.get(name)
    if value:
        return value
    try:
        import streamlit as st

        return str(st.secrets.get(name, default) or default)
    except Exception:
        # No secrets file exists. That is normal on a PC.
        return default


def _on_streamlit_cloud() -> bool:
    # Community Cloud checks the repository out under /mount/src.
    return os.name != "nt" and os.path.abspath(__file__).startswith("/mount/src/")


def is_web_mode() -> bool:
    # A misspelled value must not open the PC features on a public server, so
    # it falls through to detection instead of meaning "pc".
    mode = get_config("OMNISTREAM_MODE").strip().lower()
    if mode in ("web", "pc"):
        return mode == "web"
    return _on_streamlit_cloud()


def get_app_password() -> str:
    return get_config("APP_PASSWORD")


def password_matches(entered: str) -> bool:
    expected = get_app_password()
    return bool(expected) and hmac.compare_digest(
        (entered or "").encode("utf-8"), expected.encode("utf-8")
    )


def max_file_bytes() -> Optional[int]:
    """Largest file allowed on the web, or None on a PC (no limit)."""
    if not is_web_mode():
        return None
    try:
        megabytes = int(get_config("WEB_MAX_FILE_MB", str(DEFAULT_MAX_FILE_MB)))
    except ValueError:
        megabytes = DEFAULT_MAX_FILE_MB
    return max(1, megabytes) * 1024 * 1024


def check_file_size(size: Optional[float]) -> None:
    limit = max_file_bytes()
    if limit and size and size > limit:
        raise WebLimitError(
            f"this file is bigger than {limit // (1024 * 1024)} MB. "
            "Choose a lower quality, or use OmniStream on your PC, which has no size limit."
        )


# ---------------------------------------------------------------------------
# Address check
# ---------------------------------------------------------------------------
def check_url_allowed(url: str) -> None:
    """
    On the web, refuses links that point into the server's own network, so a
    visitor cannot use the app to read internal services. No effect on a PC.
    """
    if not is_web_mode():
        return
    host = urlparse(url.strip()).hostname
    if not host:
        raise WebLimitError("this link has no website address.")
    try:
        addresses = {info[4][0] for info in socket.getaddrinfo(host, None)}
    except (OSError, UnicodeError):
        raise WebLimitError(f"the website '{host}' could not be found.") from None
    for address in addresses:
        if not ipaddress.ip_address(address.split("%", 1)[0]).is_global:
            raise WebLimitError("links to private or local network addresses are not allowed.")


# ---------------------------------------------------------------------------
# Per-visitor storage
# ---------------------------------------------------------------------------
_sweep_lock = threading.Lock()
_last_sweep = 0.0


def new_session_dir() -> str:
    """Creates a private folder with an unguessable name for one visitor."""
    path = os.path.join(WEB_ROOT, secrets.token_hex(16))
    touch_session(path)
    return path


def touch_session(session_dir: str) -> None:
    """Marks a visitor as active, recreating the folder if it had expired."""
    os.makedirs(files_dir(session_dir), mode=0o700, exist_ok=True)
    os.utime(session_dir, None)


def files_dir(session_dir: str) -> str:
    return os.path.join(session_dir, "files")


def save_cookies(session_dir: str, content: bytes) -> str:
    """Stores a visitor's cookies.txt outside their downloads folder."""
    path = os.path.join(session_dir, "cookies.txt")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(content)
    return path


def has_instagram_login(content: bytes) -> bool:
    """True when a cookies.txt holds Instagram's login cookie."""
    for line in content.decode("utf-8", errors="ignore").splitlines():
        parts = line.strip().split("\t")
        if len(parts) >= 7 and "instagram.com" in parts[0] and parts[5] == "sessionid" and parts[6]:
            return True
    return False


def delete_cookies(session_dir: str) -> None:
    try:
        os.remove(os.path.join(session_dir, "cookies.txt"))
    except OSError:
        pass


def _tree_stats(path: str) -> tuple:
    """Returns (total bytes, newest modification time) for a folder."""
    total, newest = 0, 0.0
    for folder, _dirs, names in os.walk(path):
        for entry in [folder] + [os.path.join(folder, name) for name in names]:
            try:
                info = os.stat(entry)
            except OSError:
                continue
            newest = max(newest, info.st_mtime)
            if entry != folder:
                total += info.st_size
    return total, newest


def sweep_expired_sessions(force: bool = False) -> int:
    """Deletes the files of visitors who have been gone for an hour."""
    global _last_sweep
    now = time.time()
    with _sweep_lock:
        if not force and now - _last_sweep < SWEEP_INTERVAL_SECONDS:
            return 0
        _last_sweep = now
        removed = 0
        try:
            entries = [e.path for e in os.scandir(WEB_ROOT) if e.is_dir(follow_symlinks=False)]
        except OSError:
            return 0
        for path in entries:
            # A running download keeps writing, so its folder stays recent.
            if now - _tree_stats(path)[1] > SESSION_TTL_SECONDS:
                shutil.rmtree(path, ignore_errors=True)
                removed += 1
        return removed


def _session_dir_of(path: str) -> Optional[str]:
    """The visitor folder containing `path`, or None if it is outside WEB_ROOT."""
    root = os.path.realpath(WEB_ROOT)
    target = os.path.realpath(path)
    if not target.startswith(root + os.sep):
        return None
    return os.path.join(root, os.path.relpath(target, root).split(os.sep)[0])


def new_job_dir(output_dir: str) -> str:
    """
    Gives one web download its own folder, so a failed download can be removed
    completely without touching the visitor's other files.
    """
    session_dir = _session_dir_of(output_dir)
    if not session_dir:
        raise WebLimitError("files can only be saved in your temporary web folder.")
    if _tree_stats(session_dir)[0] >= SESSION_QUOTA_BYTES:
        raise WebLimitError(
            "your temporary space is full. Save your finished files, "
            "remove them from My Downloads, then try again."
        )
    if shutil.disk_usage(WEB_ROOT).free < MIN_FREE_DISK_BYTES:
        raise WebLimitError("the server is out of space right now. Try again in an hour.")
    path = os.path.join(output_dir, "job_" + secrets.token_hex(6))
    os.makedirs(path)
    return path


def delete_result(file_path: Optional[str]) -> None:
    """Frees the space of a finished web download. Never deletes files on a PC."""
    if not file_path or not is_web_mode():
        return
    job_dir = os.path.dirname(os.path.realpath(file_path))
    if _session_dir_of(job_dir) and os.path.basename(job_dir).startswith("job_"):
        shutil.rmtree(job_dir, ignore_errors=True)


# ---------------------------------------------------------------------------
# Shared download slots
# ---------------------------------------------------------------------------
_slots = threading.BoundedSemaphore(MAX_PARALLEL_WEB_DOWNLOADS)


@contextmanager
def download_slot(cancel_event: Optional[Any] = None):
    """Limits how many downloads run at once across all visitors."""
    while not _slots.acquire(timeout=0.5):
        if cancel_event is not None and cancel_event.is_set():
            raise WebLimitError("Download cancelled by user.")
    try:
        yield
    finally:
        _slots.release()


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------
def web_settings(defaults: Dict[str, Any], session_dir: str) -> Dict[str, Any]:
    """Starting settings for one visitor. They are never written to disk."""
    settings = dict(defaults)
    settings.update({
        "download_path": files_dir(session_dir),
        "default_quality": "720p",
        "max_concurrency": 1,
        "playlist_limit": MAX_WEB_PLAYLIST_ITEMS,
        "cookies_browser": None,
        "cookies_file": "",
    })
    return settings
