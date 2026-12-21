"""
System inspection and dynamic dependency detection for OmniStream.
Detects yt-dlp version, FFmpeg/FFprobe availability, Node.js installation, and network status.
"""

import os
import shutil
import subprocess
import requests
import yt_dlp
from typing import Dict, Any, Optional


def is_network_online(timeout: float = 3.0) -> bool:
    """Checks if the network connection is active."""
    for test_url in ["https://1.1.1.1", "https://8.8.8.8", "https://www.google.com"]:
        try:
            res = requests.get(test_url, timeout=timeout)
            if res.status_code == 200:
                return True
        except Exception:
            pass
    return False


def check_ffmpeg() -> bool:
    """Returns True if ffmpeg command is available in PATH."""
    return shutil.which("ffmpeg") is not None


def check_ffprobe() -> bool:
    """Returns True if ffprobe command is available in PATH."""
    return shutil.which("ffprobe") is not None


_FFMPEG_CACHE: Dict[str, Any] = {}


def _verify_executable(path: str) -> bool:
    """Verifies that an executable exists, is executable, and can execute without crashing."""
    if not path or not os.path.exists(path):
        return False
    try:
        startupinfo = None
        if os.name == "nt":
            startupinfo = subprocess.STARTUPINFO()
            startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        res = subprocess.run(
            [path, "-version"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=5,
            startupinfo=startupinfo,
        )
        return res.returncode == 0
    except Exception:
        return False


def resolve_ffmpeg_path() -> Optional[str]:
    """
    Resolves a usable ffmpeg executable path.

    Priority order:
      1. System ffmpeg available on PATH (verified by running).
      2. Bundled static build shipped by the `imageio-ffmpeg` wheel (verified by running).

    yt-dlp cannot merge separate video-only/audio-only streams without ffmpeg,
    so this resolution is mandatory for producing single playable files.
    Returns None when no valid ffmpeg build can be found or verified.
    """
    if "path" in _FFMPEG_CACHE:
        return _FFMPEG_CACHE["path"]

    resolved = None
    system_candidate = shutil.which("ffmpeg")
    if system_candidate and _verify_executable(system_candidate):
        resolved = system_candidate

    if not resolved:
        try:
            import imageio_ffmpeg

            bundled_candidate = imageio_ffmpeg.get_ffmpeg_exe()
            if bundled_candidate and _verify_executable(bundled_candidate):
                resolved = bundled_candidate
        except Exception:
            resolved = None

    if resolved:
        resolved = os.path.abspath(resolved)

    _FFMPEG_CACHE["path"] = resolved
    return resolved


def resolve_ffprobe_path() -> Optional[str]:
    """
    Resolves an ffprobe path.
    Checks system PATH, then checks beside the resolved ffmpeg binary, verifying by running.
    """
    if "probe" in _FFMPEG_CACHE:
        return _FFMPEG_CACHE["probe"]

    resolved = None
    system_probe = shutil.which("ffprobe")
    if system_probe and _verify_executable(system_probe):
        resolved = system_probe

    if not resolved:
        ffmpeg_bin = resolve_ffmpeg_path()
        if ffmpeg_bin:
            ffmpeg_dir = os.path.dirname(ffmpeg_bin)
            for name in ("ffprobe.exe", "ffprobe"):
                candidate = os.path.join(ffmpeg_dir, name)
                if _verify_executable(candidate):
                    resolved = candidate
                    break

    if resolved:
        resolved = os.path.abspath(resolved)

    _FFMPEG_CACHE["probe"] = resolved
    return resolved


def get_ffmpeg_location() -> Optional[str]:
    """
    Returns a value accepted by yt-dlp's `ffmpeg_location` parameter.

    yt-dlp (postprocessor/ffmpeg.py) only accepts a string here - either the
    ffmpeg binary itself or the directory containing it. Passing a dict such as
    {"ffmpeg": ..., "ffprobe": ...} raises
    "TypeError: path should be string, bytes, os.PathLike or integer, not dict"
    inside FFmpegMergerPP, which is what previously left separate
    video-only/audio-only files on disk.
    Returns None when no ffmpeg build can be found.
    """
    return resolve_ffmpeg_path()


def has_ffmpeg() -> bool:
    """True when any usable ffmpeg build (system or bundled) is resolvable."""
    return resolve_ffmpeg_path() is not None


def check_nodejs() -> bool:
    """Returns True if node command is available in PATH."""
    return shutil.which("node") is not None or shutil.which("nodejs") is not None


_JS_RUNTIME_CACHE: Dict[str, Any] = {}

# Extra install locations, because runtimes are frequently installed but absent
# from the PATH of an app launched from Explorer or a .bat file.
_JS_EXTRA_PATHS: Dict[str, list] = {
    "deno": [
        r"%USERPROFILE%\.deno\bin\deno.exe",
        os.path.join("~", ".deno", "bin", "deno"),
    ],
    "node": [
        r"C:\Program Files\nodejs\node.exe",
        r"C:\Program Files (x86)\nodejs\node.exe",
    ],
    "bun": [
        r"%USERPROFILE%\.bun\bin\bun.exe",
        os.path.join("~", ".bun", "bin", "bun"),
    ],
}


def _find_js_runtime_exe(name: str) -> Optional[str]:
    """Locates one JS runtime executable, or returns None."""
    if name == "deno":
        # `pip install yt-dlp[deno]` ships Deno inside the venv. It is not on
        # PATH unless the venv is activated, so ask the package directly.
        try:
            import deno as _deno_pkg  # type: ignore

            candidate = _deno_pkg.find_deno_bin()
            if candidate and os.path.isfile(candidate):
                return candidate
        except Exception:
            pass

    # The interpreter's own Scripts/bin folder (venv or pipx installs).
    try:
        import sysconfig

        scripts_dir = sysconfig.get_path("scripts")
        if scripts_dir:
            for exe_name in (name + ".exe", name):
                candidate = os.path.join(scripts_dir, exe_name)
                if os.path.isfile(candidate):
                    return candidate
    except Exception:
        pass

    exe = shutil.which(name)
    if not exe and name == "node":
        exe = shutil.which("nodejs")
    if exe:
        return exe

    for candidate in _JS_EXTRA_PATHS.get(name, []):
        path = os.path.expanduser(os.path.expandvars(candidate))
        if os.path.isfile(path):
            return path
    return None


def resolve_js_runtime() -> Optional[Dict[str, Dict[str, Any]]]:
    """
    Finds the JavaScript runtimes yt-dlp can use to solve YouTube's `n`/`sig` challenge.

    yt-dlp only enables Deno out of the box. If Deno is missing but Node (or
    Bun/quickjs) is installed, every YouTube video can fail with
    "This video is not available" because the challenge is never solved.

    Returns yt-dlp's `js_runtimes` mapping with every runtime found, in
    priority order, e.g. {'deno': {'path': ...}, 'node': {'path': ...}}.
    yt-dlp uses the first one that meets its minimum version (for example
    Node 22+), so an outdated Node no longer hides a working Deno.
    Returns None when no runtime is installed.
    """
    if "result" in _JS_RUNTIME_CACHE:
        return _JS_RUNTIME_CACHE["result"]

    found: Dict[str, Dict[str, Any]] = {}
    # Order matters: deno is yt-dlp's preferred/default runtime.
    for name in ("deno", "node", "bun", "quickjs"):
        exe = _find_js_runtime_exe(name)
        if exe:
            found[name] = {"path": exe}

    _JS_RUNTIME_CACHE["result"] = found or None
    return _JS_RUNTIME_CACHE["result"]


def get_ytdlp_version() -> str:
    """Returns current version string of yt-dlp."""
    try:
        import yt_dlp.version
        return getattr(yt_dlp.version, "__version__", "Unknown")
    except Exception:
        try:
            return getattr(yt_dlp, "__version__", "Unknown")
        except Exception:
            return "Unknown"


def get_system_status() -> Dict[str, Any]:
    """
    Returns a comprehensive diagnostic report of dependencies and environment.
    """
    ffmpeg_path = resolve_ffmpeg_path()
    has_ffmpeg = bool(ffmpeg_path)
    bundled = has_ffmpeg and shutil.which("ffmpeg") is None
    has_ffprobe = check_ffprobe()
    has_node = check_nodejs() or bool(resolve_js_runtime())
    online = is_network_online()
    ytdlp_ver = get_ytdlp_version()

    if has_ffmpeg:
        ffmpeg_label = "Available" if not bundled else "Bundled (imageio-ffmpeg)"
    else:
        ffmpeg_label = "Not Found - stream merging is disabled"

    return {
        "yt_dlp": {
            "status": True,
            "version": ytdlp_ver,
            "label": f"yt-dlp v{ytdlp_ver}",
        },
        "ffmpeg": {
            "status": has_ffmpeg,
            "label": ffmpeg_label,
            "path": ffmpeg_path or "",
        },
        "ffprobe": {
            "status": has_ffprobe,
            "label": "Available" if has_ffprobe else "Not Found (optional)",
        },
        "nodejs": {
            "status": has_node,
            "label": "Available" if has_node else "Not Found (Optional JS challenge runner)",
        },
        "network": {
            "status": online,
            "label": "Online" if online else "Offline / Restricted Connection",
        },
        "database": _get_db_health(),
    }


def _get_db_health() -> Dict[str, Any]:
    try:
        from .database import get_database_status
        return get_database_status()
    except Exception as exc:
        return {
            "status": "Not configured",
            "connected": False,
            "label": "Not configured",
            "message": str(exc),
            "version": 0,
        }
