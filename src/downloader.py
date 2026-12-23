"""
Core Downloader Service for OmniStream using yt-dlp & FFmpeg.
"""

import os
import shutil
import subprocess
import time
import requests
import yt_dlp
from dataclasses import replace
from typing import Callable, Optional, Tuple, Dict, Any, Set
from urllib.parse import urljoin
from .validators import sanitize_filename

# Patch yt_dlp filename sanitization to replace vertical bar and its full-width variant before Windows sanitization.
import yt_dlp.utils as _yt_utils
_original_sanitize = _yt_utils.sanitize_filename

def _patched_sanitize(name: str, restricted: bool = False, is_id=_yt_utils.NO_DEFAULT) -> str:
    # Replace characters that cause FFmpeg failures.
    name = name.replace('|', '-').replace('\uff5c', '-')
    return _original_sanitize(name, restricted=restricted, is_id=is_id)

_yt_utils.sanitize_filename = _patched_sanitize
from .formats import build_ytdlp_format_string
from .media import AdvancedOptions, JobStatus
from .errors import FFmpegError  # noqa: F401  (re-exported for callers/tests)
from .extractor import DESKTOP_USER_AGENT
from .system import get_ffmpeg_location, has_ffmpeg, resolve_js_runtime
from .filesystem import cleanup_stream_artifacts, is_stream_artifact, output_stem
from .cookies import apply_cookie_opts
from . import page_finder, runtime

YOUTUBE_CLIENT_CHAINS = [
    ['visionos', 'web_embedded'],
    ['android_vr', 'tv', 'web_safari'],
    ['web', 'android', 'mweb'],
    None,
]

FFMPEG_MISSING_MESSAGE = (
    "FFmpeg was not found, so separate audio-only and video-only streams cannot be "
    "merged into one playable video file. Install FFmpeg (winget install ffmpeg) "
    "or install the bundled build (pip install imageio-ffmpeg), then try again."
)


def should_retry_client(msg: str) -> bool:
    """
    Decides whether a failure looks like a YouTube client/PO-token rejection,
    where trying a different player client chain is worthwhile.

    Hard failures such as "video unavailable" or "removed by the uploader" are
    deliberately excluded so they surface immediately instead of being masked
    by three pointless retries.
    """
    low = str(msg).lower()
    fatal_markers = (
        "video unavailable",
        "has been removed",
        "removed by the uploader",
        "private video",
        "members-only",
        "this account has been terminated",
        "does not exist",
        "no video formats found",
    )
    if any(m in low for m in fatal_markers):
        return False

    return any(k in low for k in (
        "sign in to confirm", "not a bot", "login_required",
        "po_token", "po token",
        "confirm your age", "unplayable result",
        "playback on other websites", "requested format is not available",
        "http error 403", "403 forbidden",
        # YouTube sometimes serves a client that returns empty fragment
        # responses (0 bytes read) while another client works normally.
        # Treat these as client problems so the next chain is tried.
        "0 bytes read", "giving up after",
        "incomplete read", "connection reset",
        "unable to download video data", "unable to download webpage",
    ))


# Files that sit next to a download but are never the download itself.
SIDECAR_EXTENSIONS = ('.webp', '.jpg', '.jpeg', '.png', '.vtt', '.srt', '.ass', '.lrc', '.json', '.description')


def locate_output_file(output_dir: str, filename_hint: Optional[str] = None, files_before: Optional[set] = None) -> Optional[str]:
    """
    Robustly identifies the actual final output file generated on disk.

    Per-stream intermediates ("title.f251.webm") and 0-byte corrupted files are
    never accepted as the result, otherwise a failed merge would be reported as a successful download.
    """
    if filename_hint and os.path.isfile(filename_hint) and os.path.getsize(filename_hint) > 0 and not is_stream_artifact(filename_hint):
        return filename_hint

    # Same name, different extension (an audio download ends as .mp3, not .webm).
    # Checked before "newest file", which could belong to a parallel download.
    if filename_hint:
        stem = os.path.splitext(os.path.basename(filename_hint))[0]
        folder = os.path.dirname(filename_hint) or output_dir
        try:
            matches = [
                os.path.join(folder, f) for f in os.listdir(folder)
                if os.path.splitext(f)[0] == stem
                and not is_stream_artifact(f)
                and not f.lower().endswith(SIDECAR_EXTENSIONS + ('.part', '.ytdl', '.tmp'))
                and os.path.getsize(os.path.join(folder, f)) > 0
            ]
            if matches:
                return max(matches, key=os.path.getmtime)
        except OSError:
            pass

    # Check newly created files in directory
    try:
        if files_before is not None:
            files_after = set(os.listdir(output_dir))
            new_files = files_after - files_before
            candidates = [
                os.path.join(output_dir, f) for f in new_files
                if not f.endswith(('.part', '.ytdl', '.tmp'))
                and not is_stream_artifact(f)
                and os.path.isfile(os.path.join(output_dir, f))
                and os.path.getsize(os.path.join(output_dir, f)) > 0
            ]
            if candidates:
                return max(candidates, key=os.path.getmtime)
    except Exception:
        pass

    # Look for matching base title filename
    if filename_hint:
        base = os.path.splitext(filename_hint)[0]
        base_name = os.path.basename(base)
        try:
            for f in os.listdir(output_dir):
                if f.startswith(base_name) and not f.endswith(('.part', '.ytdl', '.tmp')) \
                        and not is_stream_artifact(f):
                    full_p = os.path.join(output_dir, f)
                    if os.path.isfile(full_p) and os.path.getsize(full_p) > 0:
                        return full_p
        except Exception:
            pass

    return None


DEFAULT_OUTPUT_TEMPLATE = "%(title).120s [%(id)s].%(ext)s"


def apply_common_opts(
    ydl_opts: dict,
    url: str,
    cookies_browser: Optional[str] = None,
    cookies_file: Optional[str] = None,
) -> dict:
    """
    Applies the yt-dlp options that both the desktop and web UIs must share:
    desktop User-Agent, FFmpeg location, YouTube JS runtime, and cookies.

    Centralising these here keeps the two front-ends in sync; previously each
    built its own copy and a fix in one did not reach the other.
    """
    from .validators import detect_platform

    # Desktop UA: a mobile UA breaks YouTube channel/tab listings.
    ydl_opts.setdefault('http_headers', {})['User-Agent'] = DESKTOP_USER_AGENT
    # Always produce Windows-safe file names, even when the server runs elsewhere.
    ydl_opts['windowsfilenames'] = True
    ydl_opts['trim_file_name'] = 180

    ffmpeg_location = get_ffmpeg_location()
    if ffmpeg_location:
        ydl_opts['ffmpeg_location'] = ffmpeg_location

    if detect_platform(url) == "YouTube":
        # Without a JS runtime YouTube's signature challenge is never solved and
        # every download fails with "This video is not available".
        js_runtime = resolve_js_runtime()
        if js_runtime:
            # Copy: yt-dlp edits this dict in place, and the detected value is cached.
            ydl_opts['js_runtimes'] = {k: dict(v or {}) for k, v in js_runtime.items()}
            ydl_opts['remote_components'] = {'ejs:github'}

    apply_cookie_opts(ydl_opts, cookies_browser, cookies_file)
    return ydl_opts


def format_selector_needs_merge(format_selector: str) -> bool:
    """
    True when the selector combines multiple streams ("bestvideo+bestaudio"),
    which yt-dlp can only satisfy by downloading parts and merging them.
    """
    return "+" in (format_selector or "")


# MP4 audio codecs that common players (Windows Media Player, Movies & TV,
# phones) can decode. Anything else (Opus, Vorbis, FLAC) is re-encoded to AAC.
MP4_SAFE_AUDIO_CODECS = {"aac", "mp3", "ac3", "eac3", "alac"}


def probe_audio_codec(file_path: str) -> Optional[str]:
    """
    Returns the first audio codec name reported by ffmpeg, or None when the
    file has no audio track or cannot be inspected.
    """
    ffmpeg = get_ffmpeg_location()
    if not ffmpeg or not os.path.isfile(file_path):
        return None
    try:
        proc = subprocess.run(
            [ffmpeg, "-hide_banner", "-i", file_path],
            capture_output=True,
            text=True,
            timeout=30,
            encoding="utf-8",
            errors="replace",
        )
    except Exception:
        return None

    for line in (proc.stderr or "").splitlines():
        if "Audio:" not in line:
            continue
        after = line.split("Audio:", 1)[1].strip()
        codec = after.split(",", 1)[0].strip().split(" ", 1)[0].lower()
        if codec:
            return codec
    return None


def ensure_compatible_audio(file_path: str, progress_callback=None) -> str:
    """
    Makes the audio track of an MP4 playable in common players.

    A merged MP4 can contain Opus/Vorbis audio when a site only offers those
    codecs. Many players then show video with no sound. This re-encodes just
    the audio track to AAC while copying the video stream unchanged, so it is
    fast even for large 4K files.

    Returns the (possibly replaced) file path. On any failure the original
    file is returned untouched.
    """
    if not file_path.lower().endswith(".mp4"):
        return file_path

    codec = probe_audio_codec(file_path)
    if not codec or codec in MP4_SAFE_AUDIO_CODECS:
        return file_path

    ffmpeg = get_ffmpeg_location()
    if not ffmpeg:
        return file_path

    if progress_callback:
        try:
            progress_callback({
                "status": "processing",
                "message": "Converting audio to AAC for compatibility…",
            })
        except Exception:
            pass

    base, ext = os.path.splitext(file_path)
    tmp_path = f"{base}.audiofix{ext}"
    try:
        proc = subprocess.run(
            [
                ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                "-i", file_path,
                "-map", "0:v:0", "-map", "0:a?",
                "-c:v", "copy",
                "-c:a", "aac", "-b:a", "192k",
                "-movflags", "+faststart",
                "-map_metadata", "0",
                tmp_path,
            ],
            capture_output=True,
            text=True,
            timeout=1800,
            encoding="utf-8",
            errors="replace",
        )
        if proc.returncode == 0 and os.path.isfile(tmp_path) and os.path.getsize(tmp_path) > 0:
            os.replace(tmp_path, file_path)
            return file_path
    except Exception:
        pass
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except Exception:
                pass

    return file_path


def build_output_template(options: AdvancedOptions) -> str:
    """
    Resolves the yt-dlp output template for a job.

    Path separators and parent-directory references are stripped so a custom
    template cannot escape the chosen output directory.
    """
    if options.custom_filename:
        return f"{sanitize_filename(options.custom_filename, fallback='download')}.%(ext)s"

    template = (options.filename_template or "").strip()
    if not template:
        return DEFAULT_OUTPUT_TEMPLATE

    # Legacy default used "/" as the fallback when channel/playlist was unknown,
    # which silently created stray subdirectories. Fall back to "_" instead.
    template = template.replace("&{}/", "&{}_").replace("&{}/|", "&{}_|")

    # Reject directory traversal while allowing intentional subfolders.
    normalized = template.replace("\\", "/")
    if ".." in normalized:
        normalized = normalized.replace("..", "")
    # A template must not start with a separator, otherwise it escapes the
    # chosen output directory (os.path.join would drop the base path).
    normalized = normalized.lstrip("/")
    template = normalized

    if not template.endswith(".%(ext)s"):
        template = f"{template}.%(ext)s"

    return template


def unique_stem(output_dir: str, stem: str) -> str:
    """
    Returns `stem`, or "stem (2)" and so on when a file already has that name.

    yt-dlp treats an existing file as "already downloaded", so reusing a custom
    name returned the old file as if it were the new video.
    """
    try:
        taken = {os.path.splitext(f)[0].lower() for f in os.listdir(output_dir)}
    except OSError:
        return stem
    candidate, number = stem, 2
    while candidate.lower() in taken:
        candidate = f"{stem} ({number})"
        number += 1
    return candidate


def download_media(
    url: str,
    media_type: str,
    quality_key: str,
    output_dir: str,
    audio_codec: str = "MP3",
    audio_quality: str = "192 kbps",
    options: Optional[AdvancedOptions] = None,
    cookies_browser: Optional[str] = None,
    cookies_file: Optional[str] = None,
    progress_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
    cancel_event: Optional[Any] = None,
) -> Tuple[bool, str]:
    """
    Downloads one item and returns (success: bool, file_path_or_error: str).

    On the web this also applies the shared-server rules from runtime.py.
    """
    args = (audio_codec, audio_quality, options, cookies_browser, cookies_file,
            progress_callback, cancel_event)
    if not runtime.is_web_mode():
        return _download_media(url, media_type, quality_key, output_dir, *args)

    job_dir = None
    success = False
    try:
        runtime.check_url_allowed(url)
        with runtime.download_slot(cancel_event):
            job_dir = runtime.new_job_dir(output_dir)
            success, result = _download_media(url, media_type, quality_key, job_dir, *args)
            if success:
                try:
                    # Catches files whose size the site did not announce.
                    runtime.check_file_size(os.path.getsize(result))
                except runtime.WebLimitError:
                    success = False
                    raise
            return success, result
    except runtime.WebLimitError as exc:
        return False, str(exc)
    finally:
        if job_dir and not success:
            shutil.rmtree(job_dir, ignore_errors=True)


def _download_media(
    url: str,
    media_type: str,
    quality_key: str,
    output_dir: str,
    audio_codec: str = "MP3",
    audio_quality: str = "192 kbps",
    options: Optional[AdvancedOptions] = None,
    cookies_browser: Optional[str] = None,
    cookies_file: Optional[str] = None,
    progress_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
    cancel_event: Optional[Any] = None,
) -> Tuple[bool, str]:
    """Downloads with yt-dlp, then searches the page itself if that fails."""
    def attempt(address, found=None):
        return _download_with_ytdlp(
            address, media_type, quality_key, output_dir, audio_codec, audio_quality, options,
            cookies_browser, cookies_file, progress_callback, cancel_event, found=found,
        )

    # The preview has usually found the stream already.
    known = page_finder.cached_media(url, cookies_file) if media_type != "Image" else None
    if known:
        success, result = attempt(known.url, known)
        if success or not page_finder.should_search_page(url, result):
            return success, result
        page_finder.forget_media(url, cookies_file)  # The link has expired.
    else:
        success, result = attempt(url)
        if success or media_type == "Image" or not page_finder.should_search_page(url, result):
            return success, result

    if cancel_event and getattr(cancel_event, "is_set", lambda: False)():
        return False, "Download cancelled by user."
    if progress_callback:
        try:
            progress_callback({"status": "processing", "message": "Searching the page for its video…"})
        except Exception:
            pass
    try:
        found = page_finder.find_media(url, cookies_file)
    except page_finder.DRMProtectedError as exc:
        return False, str(exc)
    if cancel_event and getattr(cancel_event, "is_set", lambda: False)():
        return False, "Download cancelled by user."
    return attempt(found.url, found) if found else (False, result)


def _download_with_ytdlp(
    url: str,
    media_type: str,  # "Video", "Audio", "Image"
    quality_key: str,  # "Best Available", "1080p", etc.
    output_dir: str,
    audio_codec: str = "MP3",
    audio_quality: str = "192 kbps",
    options: Optional[AdvancedOptions] = None,
    cookies_browser: Optional[str] = None,
    cookies_file: Optional[str] = None,
    progress_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
    cancel_event: Optional[Any] = None,
    found: Optional[page_finder.FoundMedia] = None,
) -> Tuple[bool, str]:
    """
    Executes a media download task and returns (success: bool, file_path_or_error: str).

    Video downloads always resolve to a single, fully merged, playable file.
    """
    options = options or AdvancedOptions()
    os.makedirs(output_dir, exist_ok=True)

    from .validators import is_instagram_collection_url
    if is_instagram_collection_url(url):
        return False, (
            "Instagram profile and reels listing URLs cannot be downloaded directly as a single video. "
            "Please analyze the URL to discover and select individual Reels, or provide a direct Reel URL."
        )

    if media_type == "Image":
        return download_direct_image(url, output_dir, options, progress_callback, cancel_event)

    try:
        files_before = set(os.listdir(output_dir))
    except Exception:
        files_before = set()

    # Names used by this download only, so cleanup never touches other jobs.
    own_stems: Set[str] = set()

    def cleanup_own(keep: Optional[str] = None):
        cleanup_stream_artifacts(output_dir, keep={keep} if keep else None, stems=own_stems)

    def internal_progress_hook(d):
        if d.get('filename'):
            own_stems.add(output_stem(d['filename']))
        if cancel_event and getattr(cancel_event, "is_set", lambda: False)():
            raise Exception("Download cancelled by user.")
        # Stops an oversized web download early. No effect on a PC.
        runtime.check_file_size(max(d.get('downloaded_bytes') or 0, d.get('total_bytes') or 0))
        if progress_callback:
            try:
                progress_callback(d)
            except Exception:
                pass

    format_selector = build_ytdlp_format_string(media_type, quality_key, options.raw_format_id)

    ffmpeg_location = get_ffmpeg_location()

    # Video merging and audio conversion are impossible without ffmpeg. Fail fast
    # with an actionable message instead of leaving orphan stream files behind.
    if media_type == "Video" and format_selector_needs_merge(format_selector) and not ffmpeg_location:
        return False, FFMPEG_MISSING_MESSAGE
    if media_type == "Audio" and audio_codec.lower() not in ("m4a", "copy") and not ffmpeg_location:
        return False, FFMPEG_MISSING_MESSAGE

    if options.custom_filename:
        stem = sanitize_filename(options.custom_filename, fallback='download')
        options = replace(options, custom_filename=unique_stem(output_dir, stem))
    outtmpl_pattern = build_output_template(options)
    from .validators import detect_platform
    is_youtube = (detect_platform(url) == "YouTube")

    def build_opts(client_chain):
        ydl_opts: dict = {
            'outtmpl': os.path.join(output_dir, outtmpl_pattern),
            'nooverwrites': (options.overwrite_behavior == "no_overwrite"),
            'continuedl': True,
            'retries': 12,
            'fragment_retries': 12,
            'file_access_retries': 5,
            'extractor_retries': 3,
            # A failed fragment must fail the download instead of silently
            # producing a video with holes in it.
            'skip_unavailable_fragments': False,
            'noplaylist': True,
            'ignoreerrors': False,
            'no_warnings': False,
            'quiet': True,
            'format': format_selector,
            'progress_hooks': [internal_progress_hook],
            # YouTube throttles aggressive parallel fragment requests. Two
            # connections are a good balance between speed and reliability.
            'concurrent_fragment_downloads': 2,
            # Smaller HTTP chunks avoid the long-lived connections that
            # YouTube sometimes throttles to a few KiB/s.
            'http_chunk_size': 1024 * 1024,
            'socket_timeout': 30,
            'retry_sleep_functions': {
                'http': lambda n: min(2 ** n, 10),
                'fragment': lambda n: min(2 ** n, 10),
                'file_access': lambda n: min(2 ** n, 5),
            },
        }

        # Shared UA / FFmpeg / JS-runtime / cookies handling lives in one place
        # so the desktop and web front-ends cannot drift apart again.
        apply_common_opts(ydl_opts, url, cookies_browser, cookies_file)
        if found:
            ydl_opts['http_headers'].update(found.http_headers())

        if is_youtube and client_chain:
            ydl_opts['extractor_args'] = {
                'youtube': {
                    'player_client': client_chain,
                }
            }

        postprocessors = []

        if media_type == "Video":
            ydl_opts['merge_output_format'] = 'mp4'
            if options.embed_metadata:
                postprocessors.append({'key': 'FFmpegMetadata'})
            if options.embed_thumbnail:
                postprocessors.append({'key': 'FFmpegThumbnailsConvertor', 'format': 'jpg', 'when': 'before_dl'})
                postprocessors.append({'key': 'EmbedThumbnail', 'already_have_thumbnail': False})
                ydl_opts['writethumbnail'] = True
        elif media_type == "Audio":
            q_clean = "".join(filter(str.isdigit, audio_quality)) or "192"
            postprocessors.append({
                'key': 'FFmpegExtractAudio',
                'preferredcodec': audio_codec.lower(),
                'preferredquality': q_clean,
            })
            # Metadata first: rewriting the tags afterwards can drop the cover.
            if options.embed_metadata:
                postprocessors.append({'key': 'FFmpegMetadata'})
            # WAV cannot hold a cover, and yt-dlp fails the whole download if asked.
            if options.embed_thumbnail and audio_codec.lower() != "wav":
                postprocessors.append({'key': 'EmbedThumbnail'})
                ydl_opts['writethumbnail'] = True

        # Subtitles handling
        if options.subtitles_enabled:
            ydl_opts['writesubtitles'] = True
            ydl_opts['subtitleslangs'] = [options.subtitle_language or 'en']
            if options.auto_subtitles:
                ydl_opts['writeautomaticsub'] = True
            if options.embed_subtitles and media_type == "Video":
                postprocessors.append({'key': 'FFmpegEmbedSubtitle'})

        if postprocessors:
            ydl_opts['postprocessors'] = postprocessors

        return ydl_opts

    last_error_msg = None
    client_chains = YOUTUBE_CLIENT_CHAINS if is_youtube else [None]

    for chain in client_chains:
        filename_hint = None
        opts = build_opts(chain)
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                if found and not found.is_embed:
                    # A bare stream is called "master" or "index". Use the page's title,
                    # and its own id so two pages never share one file name.
                    info = ydl.extract_info(url, download=False, process=False)
                    info['title'] = found.title or info.get('title') or 'Video'
                    info['id'] = found.media_id or info['id']
                    info = ydl.process_ie_result(info, download=True)
                else:
                    info = ydl.extract_info(url, download=True)
                if info:
                    entries = info.get('entries')
                    if entries:
                        info = next((e for e in entries if e), None)
                    if info:
                        # yt-dlp reports the exact final path after merging/converting.
                        finals = [r.get('filepath') for r in info.get('requested_downloads') or []]
                        filename_hint = next(
                            (p for p in finals if p and os.path.isfile(p)), None
                        ) or ydl.prepare_filename(info)
                        own_stems.add(output_stem(filename_hint))
        except Exception as e:
            last_error_msg = str(e)
            # Remove per-stream intermediates left behind by the aborted attempt.
            cleanup_own(keep=filename_hint)

            low_err = last_error_msg.lower()
            if "cancelled by user" in low_err:
                return False, "Download cancelled by user."
            if "ffmpeg" in low_err or "ffprobe" in low_err:
                # Only claim FFmpeg is missing when it really is. When it is
                # installed, the real problem is a failed merge/convert, and
                # hiding that behind "install FFmpeg" sends users in circles.
                if not has_ffmpeg():
                    return False, FFMPEG_MISSING_MESSAGE
                return False, f"FFmpeg could not process this file: {last_error_msg}"
            if is_youtube and should_retry_client(last_error_msg) and chain is not client_chains[-1]:
                continue
            return False, last_error_msg

        located = locate_output_file(output_dir, filename_hint, files_before)
        if located and os.path.isfile(located) and os.path.getsize(located) > 0:
            # Some sites only offer Opus/Vorbis audio. Re-encode it to AAC so
            # the merged MP4 is not silent in common players.
            if media_type == "Video":
                located = ensure_compatible_audio(located, progress_callback)
            # Best-effort sweep of any leftovers from partial merges.
            cleanup_own(keep=located)
            # Remove stray thumbnails this download left behind, but never an
            # image that was in the folder before it started.
            base_hint = os.path.splitext(located)[0]
            for ext in ('.webp', '.jpg', '.jpeg', '.png'):
                thumb_f = base_hint + ext
                if (
                    os.path.isfile(thumb_f)
                    and thumb_f != located
                    and os.path.abspath(os.path.dirname(thumb_f)) == os.path.abspath(output_dir)
                    and os.path.basename(thumb_f) not in files_before
                ):
                    try:
                        os.remove(thumb_f)
                    except Exception:
                        pass
            return True, located

        # No final file: the streams were downloaded but never merged.
        cleanup_own()
        last_error_msg = (
            "Downloaded streams were not merged into a single file. "
            + (FFMPEG_MISSING_MESSAGE if not has_ffmpeg() else "Please try 'Best Available' quality.")
        )
        break

    return False, last_error_msg or "File download completed but target output file could not be verified on disk."


def _open_image(url: str, max_redirects: int = 5):
    """
    Opens an image link, following redirects one at a time so that each new
    address passes the web version's private-network check.
    """
    for _ in range(max_redirects + 1):
        runtime.check_url_allowed(url)
        response = requests.get(
            url,
            stream=True,
            timeout=30,
            allow_redirects=False,
            # Many image CDNs reject the default python-requests user agent.
            headers={'User-Agent': DESKTOP_USER_AGENT},
        )
        location = response.headers.get('location')
        if response.status_code not in (301, 302, 303, 307, 308) or not location:
            return response
        response.close()
        url = urljoin(url, location)
    raise requests.TooManyRedirects("This image link redirects too many times.")


def download_direct_image(
    url: str,
    output_dir: str,
    options: AdvancedOptions,
    progress_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
    cancel_event: Optional[Any] = None,
) -> Tuple[bool, str]:
    """Downloads a direct image file via HTTP GET."""
    full_path = None
    try:
        r = _open_image(url)
        if r.status_code != 200:
            return False, f"HTTP Error {r.status_code}"

        ct = r.headers.get('content-type', '')
        if ct and not ct.lower().startswith(('image/', 'application/octet-stream', 'binary/')):
            return False, f"This link does not point to an image (server sent '{ct.split(';')[0]}')."
        ext = ct.split('/')[-1].split(';')[0] or 'jpg'
        if len(ext) > 5 or not ext.isalnum():
            ext = 'jpg'

        if ext == 'jpeg':
            ext = 'jpg'
        if options.custom_filename:
            stem = sanitize_filename(options.custom_filename)
        else:
            stem = f"image_{int(time.time())}"

        # Never overwrite an image that is already there.
        full_path = os.path.join(output_dir, f"{unique_stem(output_dir, stem)}.{ext}")
        total_len = int(r.headers.get('content-length') or 0)
        downloaded = 0

        with open(full_path, 'wb') as f:
            for chunk in r.iter_content(chunk_size=8192):
                if cancel_event and getattr(cancel_event, "is_set", lambda: False)():
                    f.close()
                    if os.path.exists(full_path):
                        os.remove(full_path)
                    return False, "Image download cancelled."

                if not chunk:
                    continue
                f.write(chunk)
                downloaded += len(chunk)
                runtime.check_file_size(max(downloaded, total_len))

                if progress_callback and total_len:
                    percent_str = f"{(downloaded / float(total_len)) * 100:.1f}%"
                    progress_callback({
                        'status': 'downloading',
                        'downloaded_bytes': downloaded,
                        'total_bytes': total_len,
                        '_percent_str': percent_str,
                    })

        if progress_callback:
            progress_callback({'status': 'finished'})

        return True, full_path
    except Exception as e:
        # Do not leave a half-written image behind.
        if full_path and os.path.exists(full_path):
            try:
                os.remove(full_path)
            except Exception:
                pass
        return False, str(e)
