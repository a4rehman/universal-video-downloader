"""
OmniStream — a simple, friendly media downloader.

The interface is built around one easy flow:
    1. Paste a link
    2. Click Download
    3. Save the finished file to your device

Advanced settings are available but hidden until you open them.
"""

import mimetypes
import os
import time
from functools import partial

import streamlit as st

from src.system import get_system_status
from src.validators import is_valid_url, detect_platform, is_instagram_collection_url
from src.filesystem import format_bytes, get_default_download_directory, ensure_directory_exists
from src.formats import parse_raw_formats, AUDIO_CODECS, AUDIO_QUALITIES
from src.media import AdvancedOptions, JobStatus
from src.extractor import extract_media_info, looks_like_collection
from src.downloader import download_media
from src.queue import QueueManager
from src import runtime
from src.library import SavedLibrary, SessionLibrary
from src.settings import DEFAULT_SETTINGS, load_settings, save_settings
from src.errors import map_exception_to_user_message
from src.ui import inject_custom_css, render_hero, render_legal_notice
from src.database import get_database_status, apply_migrations, is_db_configured, sync_local_to_cloud


# ---------------------------------------------------------------------------
# Page setup & shared state
# ---------------------------------------------------------------------------
st.set_page_config(
    page_title="OmniStream — Easy Video Downloader",
    page_icon="⬇️",
    layout="wide",
    initial_sidebar_state="expanded",
)

inject_custom_css()

# True on a shared server (Streamlit Community Cloud), False on a PC.
WEB = runtime.is_web_mode()


def _require_password():
    """Asks for APP_PASSWORD on the web, when the owner has set one."""
    if not WEB or not runtime.get_app_password() or st.session_state.get("signed_in"):
        return
    st.markdown("## 🔒 OmniStream")
    with st.form("sign_in_form"):
        entered = st.text_input("Password", type="password")
        if st.form_submit_button("Open", type="primary"):
            if runtime.password_matches(entered):
                st.session_state.signed_in = True
                st.rerun()
            time.sleep(1)  # Slows down password guessing.
            st.error("That password is not correct.")
    st.stop()


_require_password()

# History and saved links may only be kept permanently when one person uses the
# app: always on a PC, and on the web only behind a password with a cloud database set up.
KEEP_LIBRARY = not WEB or (bool(runtime.get_app_password()) and is_db_configured())

for _key, _default in {
    "analyzed_meta": None,
    "last_analyzed_url": "",
    "batch_urls_text": "",
    "is_downloading_now": False,
    "last_download": None,
}.items():
    if _key not in st.session_state:
        st.session_state[_key] = _default

if WEB:
    if "session_dir" not in st.session_state:
        st.session_state.session_dir = runtime.new_session_dir()
    runtime.touch_session(st.session_state.session_dir)
    runtime.sweep_expired_sessions()

if "library" not in st.session_state:
    st.session_state.library = SavedLibrary() if KEEP_LIBRARY else SessionLibrary()
library = st.session_state.library

if "settings" not in st.session_state:
    st.session_state.settings = (
        runtime.web_settings(DEFAULT_SETTINGS, st.session_state.session_dir)
        if WEB else load_settings()
    )

if "queue_mgr" not in st.session_state:
    st.session_state.queue_mgr = QueueManager(
        max_concurrency=int(st.session_state.settings.get("max_concurrency", 2)),
        cookies_browser=st.session_state.settings.get("cookies_browser"),
        cookies_file=st.session_state.settings.get("cookies_file"),
        history_writer=library.add_history_record,
        playlist_limit=runtime.MAX_WEB_PLAYLIST_ITEMS if WEB else None,
    )

# Shown in the sidebar "System check" panel. Cached because Streamlit re-runs
# this whole script on every click: probing the network (up to 9 s when a site
# is blocked) and the cloud database on each click made the app feel frozen.
@st.cache_data(ttl=120, show_spinner=False)
def _cached_system_status():
    return get_system_status()


sys_status = _cached_system_status()


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------
QUALITY_CHOICES = ["Best quality", "1080p", "720p", "480p", "360p"]
QUALITY_MAP = {
    "Best quality": "Best Available",
    "1080p": "1080p",
    "720p": "720p",
    "480p": "480p",
    "360p": "360p",
}

MEDIA_LABELS = {"Video": "🎬 Video", "Audio": "🎵 Audio", "Image": "🖼️ Image"}

STATUS_INFO = {
    JobStatus.QUEUED: ("🕓", "Waiting"),
    JobStatus.ANALYZING: ("🔍", "Checking"),
    JobStatus.DOWNLOADING: ("⬇️", "Downloading"),
    JobStatus.PROCESSING: ("⚙️", "Finishing up"),
    JobStatus.COMPLETED: ("✅", "Done"),
    JobStatus.FAILED: ("❌", "Failed"),
    JobStatus.CANCELLED: ("🚫", "Stopped"),
}

PAGE_LABELS = {
    "download": "⬇️  Download",
    "queue": "📥  My Downloads",
    "library": "📚  Library",
    "settings": "⚙️  Settings",
    "help": "❓  Help",
}


def _go(page: str):
    """Switch page from a button callback (safe before the rerun)."""
    st.session_state.nav_v2 = page


def _open_file(path: str):
    return open(path, "rb")


def _save_button(path: str, key: str, mime: str = None):
    """
    Offers a finished file to the browser.

    The file is opened only after the click. Passing an open file instead made
    Streamlit read every finished video into memory on every page refresh.
    """
    st.download_button(
        "💾 Save to my device",
        data=partial(_open_file, path),
        file_name=os.path.basename(path),
        mime=mime or _mime_for("", path),
        key=key,
        width="stretch",
        on_click="ignore",
    )


_last_card = {}


def _forget_last_download():
    """Drops the current result. On the web its file is deleted to free space."""
    last = st.session_state.get("last_download")
    if last:
        runtime.delete_result(last.get("path"))
    st.session_state.last_download = None
    if _last_card.get("slot") is not None:
        _last_card["slot"].empty()


def _reset_download():
    """Clear the current link/result so the user can start fresh."""
    _forget_last_download()
    st.session_state.analyzed_meta = None
    st.session_state.last_analyzed_url = ""
    st.session_state.media_url_input = ""


def _set_all(keys, value):
    for key in keys:
        st.session_state[key] = value


def _default_dir() -> str:
    return st.session_state.settings.get("download_path", get_default_download_directory())


def _folder_input(key: str = "single_folder") -> str:
    """Lets PC users pick a folder. Web visitors always use their own temporary one."""
    if WEB:
        st.caption("Files are kept in your private temporary space until you save them.")
        return _default_dir()
    return st.text_input(
        "Save to folder",
        value=_default_dir(),
        key=key,
        help="The folder on this PC where the file is stored.",
    )


def _duration(seconds) -> str:
    try:
        seconds = int(seconds)
    except Exception:
        return "—"
    hours, rem = divmod(seconds, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}h {minutes}m"
    if minutes:
        return f"{minutes}m {secs}s"
    return f"{secs}s"


def _mime_for(media_type: str, path: str = "") -> str:
    # Use the real file extension: an M4A, WAV or Opus file is not "audio/mpeg".
    guessed = mimetypes.guess_type(path)[0] if path else None
    if guessed:
        return guessed
    if media_type == "Audio":
        return "audio/mpeg"
    if media_type == "Image":
        return "application/octet-stream"
    return "video/mp4"


# ---------------------------------------------------------------------------
# Download result card (persists across reruns)
# ---------------------------------------------------------------------------
def _render_last_download():
    last = st.session_state.get("last_download")
    if not last:
        return

    path = last.get("path")
    if not path or not os.path.isfile(path) or os.path.getsize(path) <= 0:
        st.session_state.last_download = None
        return

    name = os.path.basename(path)
    size = last.get("size") or format_bytes(os.path.getsize(path))

    with st.container(border=True):
        st.markdown("### ✅ Your file is ready")
        st.markdown(f"**{name}**  ·  `{size}`")
        _save_button(path, key=f"save_last_{last.get('ts')}", mime=last.get("mime"))
        if WEB:
            st.caption(
                "Click the button to save the file now. The copy on the web server is "
                "temporary and is deleted when you start another download or leave."
            )
        else:
            st.caption(
                f"Saved on this PC: `{path}`. "
                "Use the button only if you are browsing from another device."
            )
        st.button(
            "⬇️ Download something else",
            on_click=_reset_download,
            width="stretch",
            # Two result cards can be on screen in the same run (the previous
            # download plus the new one). Without a unique key Streamlit raised
            # a duplicate-element error on the second download of a session.
            key=f"reset_last_{last.get('ts')}",
        )


# ---------------------------------------------------------------------------
# Download engine (with simple progress)
# ---------------------------------------------------------------------------
def _start_download(meta, media_type, quality_key, audio_codec, audio_quality, target_dir, options):
    if not target_dir:
        target_dir = _default_dir()
    target_dir = ensure_directory_exists(target_dir)

    if media_type in ("Video", "Audio") and not sys_status["ffmpeg"]["status"]:
        st.error(
            "❌ FFmpeg is missing, so audio and video cannot be combined. "
            "Run `pip install imageio-ffmpeg`, then restart OmniStream."
        )
        return

    _forget_last_download()
    progress = st.progress(0.0, text="Starting download…")
    status_line = st.empty()

    def hook(d):
        status = d.get("status")
        if status == "downloading":
            pct = d.get("_percent_str", "0%").strip()
            try:
                value = float(pct.replace("%", "")) / 100.0
            except Exception:
                value = 0.0
            info = d.get("info_dict") or {}
            if media_type == "Image":
                noun = "image"
            elif info.get("vcodec") == "none":
                noun = "audio track"
            else:
                noun = "video"
            progress.progress(min(value, 1.0), text=f"Downloading {noun}… {pct}")
            status_line.caption(
                f"Speed: {d.get('_speed_str', '—')}   •   Time left: {d.get('_eta_str', '—')}"
            )
        elif status == "finished":
            progress.progress(1.0, text="Combining video and audio…")
        elif status == "processing":
            progress.progress(1.0, text=d.get("message", "Finishing up…"))

    st.session_state.is_downloading_now = True
    try:
        with st.spinner("Downloading. Please keep this page open."):
            success, result = download_media(
                url=meta.url,
                media_type=media_type,
                quality_key=quality_key,
                output_dir=target_dir,
                audio_codec=audio_codec,
                audio_quality=audio_quality,
                options=options,
                cookies_browser=st.session_state.settings.get("cookies_browser"),
                cookies_file=st.session_state.settings.get("cookies_file"),
                progress_callback=hook,
            )
    finally:
        st.session_state.is_downloading_now = False

    progress.empty()
    status_line.empty()

    if success and os.path.isfile(result) and os.path.getsize(result) > 0:
        size = format_bytes(os.path.getsize(result))
        library.add_history_record(
            url=meta.url,
            title=meta.title,
            platform=meta.platform,
            format_type=media_type,
            resolution=quality_key,
            size_str=size,
            file_path=result,
            thumbnail=meta.thumbnail,
            status="Completed",
        )
        st.session_state.last_download = {
            "path": result,
            "title": meta.title,
            "size": size,
            "mime": _mime_for(media_type, result),
            "ts": time.time(),
        }
        _render_last_download()
    else:
        info = map_exception_to_user_message(Exception(result))
        st.error(f"❌ {info['title']}: {info['user_message']}")
        st.info(f"💡 {info['tip']}")
        with st.expander("Technical details"):
            st.code(info["technical_details"])


# ---------------------------------------------------------------------------
# Single media card
# ---------------------------------------------------------------------------
def _media_card(meta, auto_download=False):
    with st.container(border=True):
        left, right = st.columns([1, 2])
        with left:
            if meta.thumbnail:
                try:
                    st.image(meta.thumbnail, width="stretch")
                except Exception:
                    st.markdown("🖼️ *No preview available*")
            else:
                st.markdown("🖼️ *No preview available*")
        with right:
            st.markdown(f"### {meta.title}")
            subtitle = f"**{meta.platform}**"
            if meta.uploader:
                subtitle += f"  ·  {meta.uploader}"
            st.markdown(subtitle)
            details = []
            if meta.duration:
                details.append(f"⏱️ {_duration(meta.duration)}")
            if meta.view_count:
                details.append(f"👁️ {meta.view_count:,} views")
            if details:
                st.caption("   •   ".join(details))
            if st.button("⭐ Save this link", key=f"fav_{abs(hash(meta.url))}"):
                library.add_favorite(meta.url, meta.title, meta.platform)
                st.toast("Saved to your Library", icon="⭐")

    st.markdown("#### What would you like to download?")
    if meta.platform == "Direct Image":
        format_options = ["Image"]
    else:
        format_options = ["Video", "Audio"]

    saved_media = st.session_state.settings.get("default_media_type", "Video")
    media_index = format_options.index(saved_media) if saved_media in format_options else 0

    media_type = st.radio(
        "Format",
        format_options,
        index=media_index,
        horizontal=True,
        format_func=lambda value: MEDIA_LABELS.get(value, value),
        label_visibility="collapsed",
    )

    if media_type == "Video":
        saved_quality = st.session_state.settings.get("default_quality", "1080p")
        quality_index = next(
            (i for i, label in enumerate(QUALITY_CHOICES) if QUALITY_MAP[label] == saved_quality),
            1,
        )
        quality_choice = st.selectbox(
            "Quality",
            QUALITY_CHOICES,
            index=quality_index,
            help="1080p is a good balance of quality and speed. 'Best quality' can download a very large 4K file and take much longer.",
        )
        quality_key = QUALITY_MAP[quality_choice]
        audio_codec, audio_quality = "MP3", "192 kbps"
    elif media_type == "Audio":
        quality_key = "Best Available"
        audio_col1, audio_col2 = st.columns(2)
        with audio_col1:
            audio_codec = st.selectbox("Audio format", AUDIO_CODECS, index=0)
        with audio_col2:
            audio_quality = st.selectbox("Audio quality", AUDIO_QUALITIES, index=2)
    else:
        quality_key = "Original Quality"
        audio_codec, audio_quality = "MP3", "192 kbps"

    with st.expander("🛠️ Advanced options (optional)"):
        target_dir = _folder_input()
        custom_filename = st.text_input(
            "Custom file name (optional)",
            placeholder="Leave empty to use the video title",
        )
        embed_thumb = st.checkbox(
            "Add thumbnail to the file",
            value=bool(st.session_state.settings.get("embed_thumbnail", True)),
        )
        embed_meta = st.checkbox(
            "Add title and artist info",
            value=bool(st.session_state.settings.get("embed_metadata", True)),
        )

        enable_subs = st.checkbox("Download subtitles", value=False)
        sub_lang = st.text_input("Subtitle language", value="en", disabled=not enable_subs)
        auto_subs = st.checkbox(
            "Include auto-generated subtitles", value=False, disabled=not enable_subs
        )
        embed_subs = st.checkbox(
            "Put subtitles inside the video", value=False, disabled=not enable_subs
        )

        raw_fmt_id = None
        if meta.available_formats and media_type == "Video":
            parsed = parse_raw_formats(meta.available_formats)
            labels = ["Automatic (recommended)"] + [fmt["display_label"] for fmt in parsed]
            choice = st.selectbox("Advanced: exact format", labels, index=0)
            if choice != labels[0]:
                raw_fmt_id = choice.split("]")[0].replace("[", "").strip()
                picked = next(
                    (fmt for fmt in meta.available_formats
                     if str(fmt.get("format_id")) == raw_fmt_id),
                    None,
                )
                if (
                    picked
                    and picked.get("vcodec") not in (None, "none")
                    and picked.get("acodec") in (None, "none")
                ):
                    raw_fmt_id = f"{raw_fmt_id}+bestaudio/best"
                    st.caption(
                        "This format has no audio, so the best audio track will be added automatically."
                    )

    options = AdvancedOptions(
        custom_filename=custom_filename or None,
        embed_thumbnail=embed_thumb,
        embed_metadata=embed_meta,
        subtitles_enabled=enable_subs,
        subtitle_language=sub_lang or "en",
        auto_subtitles=auto_subs,
        embed_subtitles=embed_subs,
        raw_format_id=raw_fmt_id,
    )

    st.write("")
    action_col1, action_col2 = st.columns([2, 1])
    with action_col1:
        download_clicked = st.button(
            "⬇️ Download now",
            type="primary",
            width="stretch",
            disabled=st.session_state.is_downloading_now,
        )
    with action_col2:
        queue_clicked = st.button(
            "📥 Add to queue",
            width="stretch",
            disabled=st.session_state.is_downloading_now,
        )

    if queue_clicked:
        try:
            st.session_state.queue_mgr.add_job(
                url=meta.url,
                title=meta.title,
                media_type=media_type,
                quality_key=quality_key,
                audio_codec=audio_codec,
                audio_quality=audio_quality,
                output_dir=ensure_directory_exists(target_dir),
                options=options,
                thumbnail=meta.thumbnail,
                platform=meta.platform,
            )
            st.success("✅ Added to My Downloads. It will start automatically.")
            st.button("Go to My Downloads", on_click=_go, args=("queue",), key="go_after_queue")
        except Exception as exc:
            st.error(f"❌ Could not add this link: {exc}")

    if auto_download or download_clicked:
        _start_download(
            meta=meta,
            media_type=media_type,
            quality_key=quality_key,
            audio_codec=audio_codec,
            audio_quality=audio_quality,
            target_dir=target_dir,
            options=options,
        )


# ---------------------------------------------------------------------------
# Collection (playlist / channel / reels) card
# ---------------------------------------------------------------------------
def _look_up_again():
    """Forgets the last result, so the same link is really looked up again."""
    st.session_state.analyzed_meta = None
    st.session_state.last_analyzed_url = ""
    st.session_state.force_lookup = True


def _instagram_blocked_help(meta):
    """Explains an empty Instagram list and lets the user fix it on the spot."""
    if WEB:
        st.warning(
            "⚠️ Instagram blocks web servers that are not logged in. "
            "Add an Instagram cookies.txt file to try again, or open this link in OmniStream on your PC."
        )
        st.caption(
            "The file works like a password, so use a spare account. It is kept only for "
            "your visit and deleted from the server afterwards."
        )
        uploaded = st.file_uploader("Instagram cookies.txt", type=["txt"], key="ig_cookies")
        if uploaded is not None:
            content = uploaded.getvalue()
            if not runtime.has_instagram_login(content):
                st.error(
                    "This file has no Instagram login in it. Log in to instagram.com first, "
                    "then export cookies.txt from that tab."
                )
            else:
                path = runtime.save_cookies(st.session_state.session_dir, content)
                st.session_state.settings = {
                    **st.session_state.settings, "cookies_browser": None, "cookies_file": path,
                }
                st.session_state.queue_mgr.set_cookies(cookies_browser=None, cookies_file=path)
                st.success("✅ Login file added. Now press Show Reels.")
    else:
        st.warning(
            "⚠️ Instagram wants a login. Open Settings → Private or age-restricted videos, "
            "add your cookies.txt file, then try again."
        )
    st.button("🔄 Show Reels", type="primary", on_click=_look_up_again, width="stretch")
    if meta.notice:
        with st.expander("Technical details"):
            st.code(meta.notice)


def _select_first(keys, count_key):
    count = int(st.session_state.get(count_key, 0) or 0)
    for position, key in enumerate(keys):
        st.session_state[key] = position < count


def _collection_card(meta):
    count = len(meta.playlist_items)
    is_instagram = meta.platform.startswith("Instagram")
    is_shows = meta.platform == "YouTube" and any(
        "list=" in item.url for item in meta.playlist_items
    )
    item_word = "Reels" if is_instagram else ("shows" if is_shows else "videos")

    with st.container(border=True):
        left, right = st.columns([1, 2])
        with left:
            if meta.thumbnail:
                try:
                    st.image(meta.thumbnail, width="stretch")
                except Exception:
                    st.markdown("📦 *Collection*")
            else:
                st.markdown("📦 *Collection*")
        with right:
            st.markdown(f"### {meta.title}")
            if count:
                st.markdown(f"This link contains **{count} {item_word}**.")
                st.caption("Download everything, or pick only the ones you want.")
            else:
                st.markdown(
                    "Instagram did not show its Reels list to this app."
                    if is_instagram else "No items could be found for this link."
                )

        if count == 0:
            if not is_instagram:
                st.warning("⚠️ Nothing was found here.")
            if is_instagram:
                _instagram_blocked_help(meta)
            else:
                st.info("The collection may be private. Try a direct link to a single video.")
            return

        saved_quality = st.session_state.settings.get("default_quality", "1080p")
        quality_index = next(
            (i for i, label in enumerate(QUALITY_CHOICES) if QUALITY_MAP[label] == saved_quality),
            1,
        )
        collection_quality = st.selectbox(
            f"Quality for all {item_word}",
            QUALITY_CHOICES,
            index=quality_index,
            key=f"collection_quality_{abs(hash(meta.url))}",
            help="Lower quality downloads much faster. 720p or 480p is usually enough for dramas on a phone.",
        )
        collection_quality_key = QUALITY_MAP[collection_quality]
        collection_options = AdvancedOptions(
            embed_thumbnail=bool(st.session_state.settings.get("embed_thumbnail", False)),
            embed_metadata=bool(st.session_state.settings.get("embed_metadata", True)),
        )
        st.caption(
            "Tip: 720p or 480p downloads several times faster than 1080p/4K "
            "and is usually enough for dramas on a phone."
        )

        if st.button(
            f"⬇️ Download all {count} {item_word}",
            type="primary",
            width="stretch",
        ):
            for item in meta.playlist_items:
                item.selected = True
            target_dir = ensure_directory_exists(_default_dir())
            jobs = st.session_state.queue_mgr.enqueue_metadata(
                meta=meta,
                media_type="Video",
                quality_key=collection_quality_key,
                audio_codec="MP3",
                audio_quality="192 kbps",
                output_dir=target_dir,
                options=collection_options,
            )
            st.success(
                f"✅ {len(jobs)} {item_word} added to My Downloads. They will download in the background."
            )
            st.button("Go to My Downloads", on_click=_go, args=("queue",), key="go_after_all")

        with st.expander(f"Choose specific {item_word} (optional)", expanded=is_instagram):
            keys = [f"pick_{abs(hash(meta.url))}_{item.index}" for item in meta.playlist_items]
            for key, item in zip(keys, meta.playlist_items):
                st.session_state.setdefault(key, item.selected)
            count_key = f"first_n_{abs(hash(meta.url))}"
            number_col, first_col = st.columns(2, vertical_alignment="bottom")
            with number_col:
                st.number_input(
                    "How many, from the top?", min_value=1, max_value=count,
                    value=min(9, count), step=1, key=count_key,
                )
            with first_col:
                st.button(
                    f"Select only the first {st.session_state[count_key]}",
                    on_click=_select_first, args=(keys, count_key), width="stretch",
                )
            select_col, clear_col = st.columns(2)
            with select_col:
                st.button(
                    f"Select all {item_word}",
                    on_click=_set_all,
                    args=(keys, True),
                    width="stretch",
                )
            with clear_col:
                st.button(
                    "Clear selection",
                    on_click=_set_all,
                    args=(keys, False),
                    width="stretch",
                )

            displayed = meta.playlist_items[:500]
            for item in displayed:
                key = f"pick_{abs(hash(meta.url))}_{item.index}"
                if item.thumbnail:
                    thumb_col, check_col = st.columns([1, 6])
                    with thumb_col:
                        try:
                            st.image(item.thumbnail, width=64)
                        except Exception:
                            st.markdown("🎞️")
                    with check_col:
                        st.checkbox(f"#{item.index}  {item.title}", key=key)
                else:
                    st.checkbox(f"#{item.index}  {item.title}", key=key)

            if len(meta.playlist_items) > 500:
                st.caption(
                    f"Showing the first 500 of {len(meta.playlist_items)} items. "
                    f"'Download all' includes every item."
                )

            # Sync the checkboxes back into the metadata objects.
            for item in displayed:
                key = f"pick_{abs(hash(meta.url))}_{item.index}"
                item.selected = bool(st.session_state.get(key, item.selected))

            selected = [item for item in meta.playlist_items if item.selected]
            if st.button(
                f"📥 Download selected ({len(selected)})", width="stretch", key="add_selected"
            ):
                if not selected:
                    st.warning("Please tick at least one item first.")
                else:
                    target_dir = ensure_directory_exists(_default_dir())
                    jobs = st.session_state.queue_mgr.enqueue_metadata(
                        meta=meta,
                        media_type="Video",
                        quality_key=collection_quality_key,
                        audio_codec="MP3",
                        audio_quality="192 kbps",
                        output_dir=target_dir,
                        options=collection_options,
                    )
                    st.success(f"✅ {len(jobs)} item(s) added to My Downloads.")


# ---------------------------------------------------------------------------
# Page: Download
# ---------------------------------------------------------------------------
def page_download():
    render_hero()
    st.markdown(
        '<div class="omni-steps">'
        '<span class="omni-step">1️⃣ Copy a link</span>'
        '<span class="omni-step">2️⃣ Paste it below</span>'
        '<span class="omni-step">3️⃣ Click Download</span>'
        "</div>",
        unsafe_allow_html=True,
    )

    if WEB:
        limit_mb = runtime.max_file_bytes() // (1024 * 1024)
        st.info(
            f"🌐 **Web version.** Files up to {limit_mb} MB, and up to "
            f"{runtime.MAX_WEB_PLAYLIST_ITEMS} videos from one playlist. YouTube and some other "
            "sites often block web servers. For those, and for long movies, use OmniStream on your PC."
        )

    # A placeholder, so starting a new download can take the old card away.
    _last_card["slot"] = st.empty()
    with _last_card["slot"].container():
        _render_last_download()

    tab_one, tab_many = st.tabs(["🔗 One link", "📋 Many links"])

    with tab_one:
        with st.form("quick_download_form"):
            url = st.text_input(
                "Paste a link",
                key="media_url_input",
                placeholder="Paste any video link here — YouTube, TikTok, Instagram, Facebook…",
                label_visibility="collapsed",
            )
            button_col1, button_col2 = st.columns([1.2, 1])
            with button_col1:
                go = st.form_submit_button(
                    "⬇️ Download",
                    type="primary",
                    width="stretch",
                )
            with button_col2:
                preview = st.form_submit_button(
                    "⚙️ Preview & choose options",
                    width="stretch",
                )

        if url and is_valid_url(url):
            st.caption(f"✅ Link detected: **{detect_platform(url)}**")
        elif url:
            st.caption("⚠️ That doesn't look like a web link. It should start with http:// or https://")

        force = st.session_state.pop("force_lookup", False)
        should_analyze = bool(url) and is_valid_url(url) and (go or preview or force)

        if should_analyze:
            if (
                st.session_state.analyzed_meta is None
                or st.session_state.last_analyzed_url != url
                # An empty list may be a temporary block, so look again.
                or (
                    st.session_state.analyzed_meta.is_playlist
                    and not st.session_state.analyzed_meta.playlist_items
                )
            ):
                with st.spinner("Looking up this link… New websites can take up to a minute."):
                    try:
                        meta = extract_media_info(
                            url,
                            playlist_limit=int(
                                st.session_state.settings.get("playlist_limit", 0) or 0
                            ) or None,
                            shorts_only=False,
                            reels_only=False,
                            cookies_browser=st.session_state.settings.get("cookies_browser"),
                            cookies_file=st.session_state.settings.get("cookies_file"),
                        )
                        st.session_state.analyzed_meta = meta
                        st.session_state.last_analyzed_url = url
                    except Exception as exc:
                        st.session_state.analyzed_meta = None
                        st.session_state.last_analyzed_url = ""
                        info = map_exception_to_user_message(exc)
                        st.error(f"❌ {info['title']}: {info['user_message']}")
                        st.info(f"💡 {info['tip']}")
                        with st.expander("Technical details"):
                            st.code(info["technical_details"])

        meta = st.session_state.analyzed_meta
        if meta and st.session_state.last_analyzed_url == url:
            if meta.is_playlist:
                _collection_card(meta)
            else:
                _media_card(meta, auto_download=bool(go))

    with tab_many:
        _batch_tab()

    render_legal_notice()


# ---------------------------------------------------------------------------
# Batch tab
# ---------------------------------------------------------------------------
def _batch_tab():
    st.markdown("Paste as many links as you like — one per line.")
    text = st.text_area(
        "Links",
        value=st.session_state.batch_urls_text,
        height=180,
        placeholder="https://www.youtube.com/watch?v=…\nhttps://www.tiktok.com/@user/video/…\nhttps://www.instagram.com/reel/…",
        label_visibility="collapsed",
    )

    col1, col2 = st.columns(2)
    with col1:
        media_type = st.radio(
            "Download as",
            ["Video", "Audio"],
            horizontal=True,
            format_func=lambda value: MEDIA_LABELS.get(value, value),
        )
    with col2:
        quality_choice = st.selectbox("Quality", QUALITY_CHOICES, index=0)

    with st.expander("🛠️ Advanced options (optional)"):
        target_dir = _folder_input(key="batch_folder")

    if st.button("⬇️ Add all links to My Downloads", type="primary", width="stretch"):
        urls = [line.strip() for line in text.splitlines() if line.strip()]
        valid = [line for line in urls if is_valid_url(line)]

        if not valid:
            st.error("No valid links found. Make sure each link starts with http:// or https://")
            return

        target_dir = ensure_directory_exists(target_dir)
        queued = 0
        skipped = 0

        quality_key = QUALITY_MAP[quality_choice] if media_type == "Video" else "Best Available"
        skipped_links = []

        for link in valid:
            platform = detect_platform(link)
            try:
                if looks_like_collection(link, platform):
                    # Channels, playlists and Instagram profiles are expanded
                    # into one job per video. Sending them straight to the
                    # downloader made one job silently download a whole
                    # channel (and fail on the first unavailable video).
                    with st.spinner(f"Looking up {link[:60]}…"):
                        meta = extract_media_info(
                            link,
                            playlist_limit=int(
                                st.session_state.settings.get("playlist_limit", 0) or 0
                            ) or None,
                            cookies_browser=st.session_state.settings.get("cookies_browser"),
                            cookies_file=st.session_state.settings.get("cookies_file"),
                        )
                    jobs = st.session_state.queue_mgr.enqueue_metadata(
                        meta=meta,
                        media_type=media_type,
                        quality_key=quality_key,
                        output_dir=target_dir,
                    )
                    if jobs:
                        queued += len(jobs)
                    else:
                        skipped += 1
                        skipped_links.append(link)
                    continue

                st.session_state.queue_mgr.add_job(
                    url=link,
                    title=f"Download {link[:40]}…",
                    media_type=media_type,
                    quality_key=quality_key,
                    output_dir=target_dir,
                    platform=platform,
                )
                queued += 1
            except Exception:
                skipped += 1
                skipped_links.append(link)

        if queued:
            st.success(f"✅ {queued} item(s) added. They will download in the background.")
            st.button("Go to My Downloads", on_click=_go, args=("queue",), key="go_batch")
        if skipped:
            st.warning(
                f"{skipped} link(s) were skipped because nothing downloadable was found. "
                "Try opening them in the 'One link' tab to see the exact error."
            )
            with st.expander("Skipped links"):
                st.code("\n".join(skipped_links))


# ---------------------------------------------------------------------------
# Page: My Downloads
# ---------------------------------------------------------------------------
def page_queue():
    st.markdown("## 📥 My Downloads")
    st.caption("Everything you add is downloaded here, in the background.")
    if WEB:
        st.caption(
            "Save each file when it is done, then remove it to free space. "
            "Keep this page open: files are deleted about an hour after you leave."
        )

    queue_mgr = st.session_state.queue_mgr
    jobs = queue_mgr.get_all_jobs()

    total = len(jobs)
    completed = sum(1 for job in jobs if job.status == JobStatus.COMPLETED)
    failed = sum(1 for job in jobs if job.status == JobStatus.FAILED)
    cancelled = sum(1 for job in jobs if job.status == JobStatus.CANCELLED)
    active = sum(
        1 for job in jobs
        if job.status in (JobStatus.QUEUED, JobStatus.DOWNLOADING, JobStatus.PROCESSING)
    )

    if total:
        finished = completed + failed + cancelled
        summary = f"{completed} of {total} finished successfully"
        if failed:
            summary += f" · {failed} failed"
        if cancelled:
            summary += f" · {cancelled} stopped"
        st.progress(finished / total, text=summary)
        if active:
            st.caption(
                f"{active} active or waiting. "
                "On a slow connection, lower 'downloads at the same time' in Settings."
            )

    refresh_col, clear_col, stop_col = st.columns(3)
    with refresh_col:
        if st.button("🔄 Refresh", width="stretch"):
            st.rerun()
    with clear_col:
        if st.button("🧹 Clear finished", width="stretch"):
            queue_mgr.clear_completed()
            st.rerun()
    with stop_col:
        if st.button("⏹️ Stop all", width="stretch", disabled=active == 0):
            stopped = queue_mgr.cancel_all()
            st.toast(f"Stopped {stopped} download(s)", icon="⏹️")
            st.rerun()

    if not jobs:
        st.info("Nothing here yet. Go to Download and paste a link to get started.")
        st.button("⬇️ Download something", on_click=_go, args=("download",))
        return

    for job in reversed(jobs):
        with st.container(border=True):
            title_col, status_col = st.columns([3, 1])
            with title_col:
                st.markdown(f"**{job.title}**")
                st.caption(f"{job.media_type}  ·  {job.quality_key}  ·  {job.url[:70]}")
            with status_col:
                emoji, label = STATUS_INFO.get(job.status, ("•", job.status.value))
                st.markdown(f"### {emoji} {label}")

            if job.status in (JobStatus.DOWNLOADING, JobStatus.PROCESSING):
                st.progress(min(job.progress, 1.0), text=job.percent_str)
                if job.status == JobStatus.DOWNLOADING:
                    st.caption(f"Speed: {job.speed_str}  ·  Time left: {job.eta_str}")

            if (
                job.status == JobStatus.COMPLETED
                and job.result_file
                and os.path.isfile(job.result_file)
                and os.path.getsize(job.result_file) > 0
            ):
                _save_button(job.result_file, key=f"dl_{job.job_id}")
            elif WEB and job.status == JobStatus.COMPLETED:
                st.caption("This file was removed from the server. Download it again if you need it.")

            if job.status == JobStatus.FAILED and job.error_info:
                st.error(
                    f"{job.error_info.get('title', 'Failed')}: "
                    f"{job.error_info.get('user_message', 'Download failed')}"
                )
                if job.error_info.get("tip"):
                    st.info(f"💡 {job.error_info['tip']}")
                if job.error_info.get("technical_details"):
                    with st.expander("Technical details"):
                        st.code(job.error_info["technical_details"])

            action_cols = st.columns(3)
            with action_cols[0]:
                if job.status in (JobStatus.FAILED, JobStatus.CANCELLED):
                    if st.button("🔄 Try again", key=f"retry_{job.job_id}", width="stretch"):
                        if not queue_mgr.retry_job(job.job_id):
                            st.toast("Still stopping. Try again in a few seconds.", icon="⏳")
                        st.rerun()
            with action_cols[1]:
                if job.status in (JobStatus.QUEUED, JobStatus.DOWNLOADING, JobStatus.PROCESSING):
                    if st.button("⏹️ Stop", key=f"cancel_{job.job_id}", width="stretch"):
                        queue_mgr.cancel_job(job.job_id)
                        st.rerun()
            with action_cols[2]:
                if st.button("🗑️ Remove", key=f"remove_{job.job_id}", width="stretch"):
                    queue_mgr.remove_job(job.job_id)
                    st.rerun()


# ---------------------------------------------------------------------------
# Page: Library (history + saved links)
# ---------------------------------------------------------------------------
def page_library():
    st.markdown("## 📚 Library")
    st.caption(
        "Your past downloads and saved links live here."
        if KEEP_LIBRARY else
        "Your downloads and saved links from this visit. Only you can see them, "
        "and they are cleared when you leave."
    )

    history_tab, saved_tab = st.tabs(["📜 Download history", "⭐ Saved links"])

    with history_tab:
        search_col, platform_col, type_col, sort_col = st.columns([2, 1.2, 1, 1.2])
        with search_col:
            query = st.text_input("Search", placeholder="Search by title or link")
        with platform_col:
            platform_filter = st.selectbox(
                "Platform",
                [
                    "All", "YouTube", "TikTok", "Instagram", "Facebook", "Twitter / X",
                    "Vimeo", "SoundCloud", "Reddit", "Pinterest", "Twitch",
                    "Dailymotion", "LinkedIn", "Snapchat", "Direct Image", "Web Platform",
                ],
            )
        with type_col:
            type_filter = st.selectbox("Type", ["All", "Video", "Audio", "Image"])
        with sort_col:
            sort_by = st.selectbox("Sort", ["Newest", "Oldest", "Title (A-Z)"])

        records = library.search_history(
            query=query,
            platform_filter=platform_filter,
            type_filter=type_filter,
            sort_by=sort_by,
        )

        if records:
            with st.expander("🗑️ Clear history"):
                st.caption(
                    "This removes the list of past downloads. "
                    "The video files themselves are not deleted."
                )
                confirm_clear = st.checkbox(
                    "Yes, delete all history records",
                    key="confirm_clear_history",
                )
                if st.button(
                    "Clear all history",
                    disabled=not confirm_clear,
                    key="clear_history_btn",
                ):
                    if WEB:
                        for record in library.search_history():
                            runtime.delete_result(record.get("file_path"))
                    library.clear_history()
                    st.rerun()

        if not records:
            st.info("No downloads found. Once you download something, it will appear here.")
        else:
            for record in records:
                with st.container(border=True):
                    info_col, save_col, delete_col = st.columns([4, 2, 1])
                    with info_col:
                        st.markdown(f"**{record.get('title')}**")
                        st.caption(
                            f"{record.get('platform')}  ·  {record.get('format')} "
                            f"({record.get('resolution')})  ·  {record.get('size')}"
                        )
                        # A server path means nothing to a web visitor.
                        st.caption(
                            str(record.get("date")) if WEB
                            else f"{record.get('date')}  ·  {record.get('file_path')}"
                        )
                        st.caption(f"🔗 {(record.get('url') or '')[:70]}")
                    with save_col:
                        file_path = record.get("file_path")
                        if file_path and os.path.isfile(file_path) and os.path.getsize(file_path) > 0:
                            _save_button(file_path, key=f"dl_hist_{record.get('id')}")
                    with delete_col:
                        if st.button("🗑️", key=f"del_h_{record.get('id')}", help="Remove from history"):
                            runtime.delete_result(record.get("file_path"))
                            library.delete_history_item(record.get("id"))
                            st.rerun()

    with saved_tab:
        favorites = library.load_favorites()
        if not favorites:
            st.info(
                "No saved links yet. Click '⭐ Save this link' when previewing a video to add it here."
            )
        else:
            with st.expander("🗑️ Clear saved links"):
                st.caption(
                    "This removes all saved links. The video files themselves are not deleted."
                )
                confirm_clear_favs = st.checkbox(
                    "Yes, delete all saved links",
                    key="confirm_clear_favorites",
                )
                if st.button(
                    "Clear all saved links",
                    disabled=not confirm_clear_favs,
                    key="clear_favorites_btn",
                ):
                    library.clear_favorites()
                    st.rerun()

            for favorite in favorites:
                with st.container(border=True):
                    info_col, action_col, remove_col = st.columns([4, 2, 1])
                    with info_col:
                        st.markdown(f"**{favorite.get('name') or favorite.get('title')}**")
                        st.caption(f"🔗 {favorite.get('url')}")
                        st.caption(f"Added: {favorite.get('added_at')}")
                    with action_col:
                        if st.button("⬇️ Download again", key=f"dl_fav_{favorite.get('id')}"):
                            fav_url = favorite.get("url")
                            if is_instagram_collection_url(fav_url):
                                st.warning(
                                    "Instagram profile links should be opened in the Download page."
                                )
                            else:
                                try:
                                    st.session_state.queue_mgr.add_job(
                                        url=fav_url,
                                        title=favorite.get("title") or "Saved link",
                                        quality_key=st.session_state.settings.get("default_quality", "1080p"),
                                        # Use the folder chosen in Settings, not the built-in default.
                                        output_dir=ensure_directory_exists(_default_dir()),
                                        platform=favorite.get("platform") or detect_platform(fav_url),
                                    )
                                    st.toast("Added to My Downloads", icon="🚀")
                                except Exception as exc:
                                    st.error(f"❌ Could not add this link: {exc}")
                    with remove_col:
                        if st.button("🗑️", key=f"del_fav_{favorite.get('id')}", help="Remove"):
                            library.remove_favorite(favorite.get("id"))
                            st.rerun()


# ---------------------------------------------------------------------------
# Page: Settings
# ---------------------------------------------------------------------------
def _pc_cookies_input(settings):
    st.caption(
        "If a site asks you to log in, you can let OmniStream use your browser cookies."
    )
    cookie_options = [
        "None", "chrome", "firefox", "edge", "brave",
        "opera", "vivaldi", "chromium", "safari",
    ]
    saved_browser = settings.get("cookies_browser") or "None"
    browser_index = (
        cookie_options.index(saved_browser.lower())
        if saved_browser and saved_browser.lower() in cookie_options
        else 0
    )
    browser_choice = st.selectbox("Browser cookies", cookie_options, index=browser_index)
    cookies_browser = None if browser_choice == "None" else browser_choice
    cookies_file = st.text_input(
        "Or a cookies.txt file path",
        value=settings.get("cookies_file", "") or "",
        help="Export cookies with a browser extension, then paste the file path here.",
    )
    return cookies_browser, cookies_file


def _web_cookies_input():
    session_dir = st.session_state.session_dir
    current = st.session_state.settings.get("cookies_file") or ""
    st.caption(
        "If a site asks you to log in, you can upload a cookies.txt file. It works like a "
        "password for that site, so use a spare account. It is kept only for your visit, "
        "other visitors cannot use it, and it is deleted from the server after you leave."
    )
    uploaded = st.file_uploader("cookies.txt file", type=["txt"])
    remove = st.checkbox("Remove my cookies file", disabled=not current)
    if remove:
        runtime.delete_cookies(session_dir)
        return None, ""
    if uploaded is not None:
        return None, runtime.save_cookies(session_dir, uploaded.getvalue())
    return None, current


def page_settings():
    st.markdown("## ⚙️ Settings")
    st.caption("Everything here is optional. The defaults work well for most people.")

    settings = st.session_state.settings
    default_media = settings.get("default_media_type", "Video")
    media_index = ["Video", "Audio", "Image"].index(default_media) if default_media in ("Video", "Audio", "Image") else 0

    with st.form("settings_form"):
        if WEB:
            download_path = _default_dir()
        else:
            st.markdown("#### Where to save files")
            download_path = st.text_input(
                "Download folder",
                value=settings.get("download_path", get_default_download_directory()),
                help="Files are saved here on this PC.",
            )

        st.markdown("#### Defaults")
        default_media_choice = st.selectbox(
            "Default format",
            ["Video", "Audio", "Image"],
            index=media_index,
            format_func=lambda value: MEDIA_LABELS.get(value, value),
        )
        saved_quality = settings.get("default_quality", "1080p")
        quality_index = next(
            (i for i, label in enumerate(QUALITY_CHOICES) if QUALITY_MAP[label] == saved_quality),
            1,
        )
        default_quality_choice = st.selectbox(
            "Default quality",
            QUALITY_CHOICES,
            index=quality_index,
            help="1080p keeps files smaller and downloads faster. 'Best quality' can be a very large 4K file.",
        )
        max_parallel = 2 if WEB else 5
        concurrency = st.slider(
            "How many files to download at the same time",
            min_value=1,
            max_value=max_parallel,
            value=max(1, min(max_parallel, int(settings.get("max_concurrency", 2)))),
            help=(
                "On a slow connection use 1 or 2. More parallel downloads split "
                "your bandwidth, so each file finishes later."
            ),
        )
        st.caption("Takes effect right away for downloads that have not started yet.")

        st.markdown("#### Extra options")
        embed_thumbnail = st.checkbox(
            "Add thumbnail to downloaded files",
            value=settings.get("embed_thumbnail", True),
        )
        embed_metadata = st.checkbox(
            "Add title and artist info",
            value=settings.get("embed_metadata", True),
        )

        with st.expander("🔐 Private or age-restricted videos"):
            if WEB:
                cookies_browser, cookies_file = _web_cookies_input()
            else:
                cookies_browser, cookies_file = _pc_cookies_input(settings)

        submitted = st.form_submit_button(
            "💾 Save settings",
            type="primary",
            width="stretch",
        )

        if submitted:
            new_config = {
                "download_path": download_path,
                "default_media_type": default_media_choice,
                "default_quality": QUALITY_MAP[default_quality_choice],
                "max_concurrency": concurrency,
                "embed_thumbnail": embed_thumbnail,
                "embed_metadata": embed_metadata,
                "cookies_browser": cookies_browser,
                "cookies_file": cookies_file,
            }
            if WEB:
                # Kept for this visit only, so visitors never change each other's settings.
                st.session_state.settings = {**settings, **new_config}
            else:
                save_settings(new_config)
                st.session_state.settings = load_settings()
            st.session_state.queue_mgr.set_concurrency(concurrency)
            st.session_state.queue_mgr.set_cookies(
                cookies_browser=cookies_browser,
                cookies_file=cookies_file,
            )
            st.success("✅ Settings saved.")

    if not KEEP_LIBRARY:
        return

    with st.expander("☁️ Cloud sync (optional)"):
        db_health = get_database_status()
        st.markdown(f"**Status:** {db_health.get('label')}")
        st.caption(db_health.get("message", ""))

        db_col1, db_col2, db_col3 = st.columns(3)
        with db_col1:
            if st.button("Test connection", width="stretch"):
                status = get_database_status()
                if status.get("connected"):
                    st.success(f"Connected. Version {status.get('version', 0)}.")
                else:
                    st.warning(f"{status.get('label')}: {status.get('message')}")
        with db_col2:
            if st.button("Set up tables", width="stretch"):
                ok, message = apply_migrations()
                if ok:
                    st.success(message)
                else:
                    st.error(message)
        with db_col3:
            if st.button("Upload local data", width="stretch"):
                history_count, favorite_count = sync_local_to_cloud()
                st.success(
                    f"Uploaded {history_count} history record(s) and {favorite_count} saved link(s)."
                )
        st.caption(
            "Cloud sync shares your history and saved links between your PC and your web app."
            if WEB else
            "OmniStream works without cloud sync. Your history and saved links stay on this computer."
        )


# ---------------------------------------------------------------------------
# Page: Help
# ---------------------------------------------------------------------------
def page_help():
    st.markdown("## ❓ Help")
    st.markdown("### How to download something")
    st.markdown(
        """
        1. **Copy** the link of the video, song or image you want.
        2. **Paste** it into the box on the **Download** page.
        3. Click **⬇️ Download**.
        4. When it finishes, click **💾 Save to my device**.
        """
    )

    st.markdown("### Common questions")
    if WEB:
        with st.expander("Why does YouTube fail here but work on my PC?"):
            st.write(
                "YouTube blocks many requests that come from cloud servers. Your PC uses your "
                "home internet, which is normally not blocked. This is YouTube's choice, so the "
                "web version cannot fully fix it."
            )
    with st.expander("Why do I need to click 'Save to my device'?"):
        st.write(
            "OmniStream first saves the file on the computer or server that is running it. "
            "The green button sends a copy to the device you are browsing from."
        )
    with st.expander("The video plays but I hear no sound"):
        st.write(
            "New downloads use AAC audio inside MP4, which works in common players. "
            "If you have an older file that is silent, download it again."
        )
    with st.expander("It says FFmpeg is missing"):
        st.write(
            "FFmpeg joins the video and audio tracks into one file. Install it by running "
            "`pip install imageio-ffmpeg`, then restart OmniStream."
        )
    with st.expander("A video is private or asks me to log in"):
        st.write(
            "Open **Settings → Private or age-restricted videos** and upload a cookies.txt file. "
            "On the web version it is kept only for your visit."
            if WEB else
            "Open **Settings → Private or age-restricted videos** and choose your browser, "
            "or paste a cookies.txt file path. Close your browser completely before using browser cookies."
        )
    with st.expander("Instagram profile or reels links"):
        st.write(
            "Instagram often blocks automatic access. If a profile link finds nothing, "
            "paste a direct link to a single Reel or Post instead."
        )
    with st.expander("Where are my files saved?"):
        st.write(
            "On the web version, files stay on the server only for a short time. "
            "Click **Save to my device** to keep them."
            if WEB else
            "By default, files go to your Downloads folder inside an OmniStream folder. "
            "You can change this in **Settings**."
        )
    with st.expander("Can I download a whole playlist or channel?"):
        st.write(
            "Yes. Paste the playlist or channel link, then click **Download all**. "
            "Each item is downloaded separately so one failure does not stop the rest."
        )

    st.markdown("### Supported sites")
    st.markdown(
        "YouTube, TikTok, Instagram, Facebook, X/Twitter, Vimeo, SoundCloud, Reddit, "
        "Pinterest, Twitch, Dailymotion, LinkedIn, Snapchat, direct image links, and many more."
    )
    st.caption("Only download content you have permission or the right to download.")


# ---------------------------------------------------------------------------
# Sidebar navigation
# ---------------------------------------------------------------------------
# Older sessions may still hold a page name from the previous interface.
if st.session_state.get("nav_v2") not in PAGE_LABELS:
    st.session_state.nav_v2 = "download"

with st.sidebar:
    st.markdown("## ⚡ **OMNISTREAM**")
    st.caption("Download videos, music and images from almost any website.")
    st.divider()

    nav = st.radio(
        "Menu",
        list(PAGE_LABELS.keys()),
        format_func=lambda key: PAGE_LABELS[key],
        key="nav_v2",
        label_visibility="collapsed",
    )

    st.divider()

    with st.expander("🔧 System check", expanded=not sys_status["ffmpeg"]["status"]):
        st.markdown(f"yt-dlp: {'✅' if sys_status['yt_dlp']['status'] else '❌'}")
        st.markdown(f"FFmpeg: {'✅' if sys_status['ffmpeg']['status'] else '❌'}")
        st.markdown(f"FFprobe: {'✅' if sys_status['ffprobe']['status'] else '❌'}")
        st.markdown(f"Internet: {'✅' if sys_status['network']['status'] else '⚠️'}")
        st.markdown(f"Running on: {'🌐 **Web**' if WEB else '💻 **This PC**'}")
        db_info = sys_status.get("database", {})
        db_state = db_info.get("status", "Not configured")
        if db_state == "Connected":
            st.markdown(f"Cloud storage: 🟢 **Connected**")
        elif db_state == "Migration required":
            st.markdown("Cloud storage: 🟡 **Needs setup**")
        elif db_state == "Connection failed":
            st.markdown("Cloud storage: 🔴 **Offline (local storage)**")
        else:
            st.markdown("Cloud storage: ⚪ **Local storage**")

    if not sys_status["ffmpeg"]["status"]:
        st.error(
            "FFmpeg is missing, so video and audio cannot be combined. "
            "Run `pip install imageio-ffmpeg` and restart."
        )

    st.divider()
    st.caption("Only download content you have the right to download.")


# ---------------------------------------------------------------------------
# Route to the selected page
# ---------------------------------------------------------------------------
PAGES = {
    "download": page_download,
    "queue": page_queue,
    "library": page_library,
    "settings": page_settings,
    "help": page_help,
}

PAGES.get(nav, page_download)()
