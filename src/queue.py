"""
Download Queue Manager and Concurrent Job Dispatcher for OmniStream.
"""

import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Dict, List, Optional, Callable, Any

from .media import DownloadJob, JobStatus, AdvancedOptions, MediaMetadata
from .downloader import download_media
from .history import add_history_record
from .runtime import delete_result
from .errors import map_exception_to_user_message
from .filesystem import format_bytes, get_default_download_directory
from .validators import sanitize_filename

logger = logging.getLogger("omnistream.queue")

# Upper bound on worker threads. The number of downloads that actually run at
# the same time is `max_concurrency`, which can be changed while the app runs.
MAX_WORKER_THREADS = 8

# Instagram answers "429 Too Many Requests" when several reels are requested at
# once, so its downloads run one by one with a pause in between. Shared by every
# visitor, because Instagram sees one address for the whole server.
INSTAGRAM_GAP_SECONDS = 5.0
_instagram_lock = threading.Lock()
_instagram_last_end = 0.0

ACTIVE_STATUSES = (JobStatus.QUEUED, JobStatus.DOWNLOADING, JobStatus.PROCESSING)


class QueueManager:
    """
    Thread-safe Queue Manager governing media download tasks.
    """
    def __init__(self, max_concurrency: int = 2, cookies_browser: Optional[str] = None,
                 cookies_file: Optional[str] = None,
                 history_writer: Optional[Callable[..., bool]] = None,
                 playlist_limit: Optional[int] = None):
        # None means the permanent history in history.py.
        self.history_writer = history_writer
        # Caps how many videos one playlist link may add. None means all.
        self.playlist_limit = playlist_limit
        self.max_concurrency = self._clamp_concurrency(max_concurrency)
        self.cookies_browser = cookies_browser
        self.cookies_file = cookies_file
        self.jobs: Dict[str, DownloadJob] = {}
        # Re-entrant: cancel_job() is called from remove_job() while the lock is
        # already held. A plain Lock deadlocked there and froze every download.
        self.lock = threading.RLock()
        self.cancel_events: Dict[str, threading.Event] = {}
        # The executor size is fixed, so the real concurrency limit is enforced
        # with this condition. That lets the Settings slider take effect live.
        self._slot_cond = threading.Condition()
        self._active_count = 0
        self._running_ids: set = set()
        self.executor = ThreadPoolExecutor(max_workers=MAX_WORKER_THREADS, thread_name_prefix="omnistream_worker")
        self.listeners: List[Callable[[DownloadJob], None]] = []

    @staticmethod
    def _clamp_concurrency(value: Any) -> int:
        try:
            value = int(value)
        except (TypeError, ValueError):
            value = 2
        return max(1, min(MAX_WORKER_THREADS, value))

    def set_concurrency(self, max_concurrency: int):
        with self._slot_cond:
            self.max_concurrency = self._clamp_concurrency(max_concurrency)
            self._slot_cond.notify_all()

    def set_cookies(self, cookies_browser: Optional[str] = None,
                    cookies_file: Optional[str] = None):
        """Updates the cookie sources used by subsequently started jobs."""
        with self.lock:
            self.cookies_browser = cookies_browser
            self.cookies_file = cookies_file

    def add_listener(self, callback: Callable[[DownloadJob], None]):
        self.listeners.append(callback)

    def _notify(self, job: DownloadJob):
        for callback in self.listeners:
            try:
                callback(job)
            except Exception:
                pass

    def add_job(
        self,
        url: str,
        title: str = "Media Download",
        media_type: str = "Video",
        quality_key: str = "Best Available",
        audio_codec: str = "MP3",
        audio_quality: str = "192 kbps",
        output_dir: Optional[str] = None,
        options: Optional[AdvancedOptions] = None,
        thumbnail: Optional[str] = None,
        platform: str = "Web"
    ) -> DownloadJob:
        from .validators import is_instagram_collection_url
        if is_instagram_collection_url(url):
            raise ValueError(
                "Cannot add an Instagram collection (profile or reels listing) directly to the download queue. "
                "Analyze the collection and queue individual Reel URLs instead."
            )

        output_dir = output_dir or get_default_download_directory()

        with self.lock:
            # Check for existing active job for the exact same URL to prevent duplicates
            for existing_job in self.jobs.values():
                if existing_job.url == url and existing_job.status in ACTIVE_STATUSES:
                    return existing_job

            job = DownloadJob(
                url=url,
                title=title,
                media_type=media_type,
                quality_key=quality_key,
                audio_codec=audio_codec,
                audio_quality=audio_quality,
                output_dir=output_dir,
                status=JobStatus.QUEUED,
                thumbnail=thumbnail,
                platform=platform,
                options=options or AdvancedOptions(),
            )
            self.jobs[job.job_id] = job
            self.cancel_events[job.job_id] = threading.Event()

        self._notify(job)
        self.executor.submit(self._run_job, job)
        return job

    def enqueue_metadata(
        self,
        meta: MediaMetadata,
        media_type: str = "Video",
        quality_key: str = "Best Available",
        audio_codec: str = "MP3",
        audio_quality: str = "192 kbps",
        output_dir: Optional[str] = None,
        options: Optional[AdvancedOptions] = None,
        limit: Optional[int] = None,
    ) -> List[DownloadJob]:
        """
        Enqueues one job per video.

        Channel, Shorts-tab and playlist links expand into every selected entry,
        each producing its own single merged file with independent progress,
        retry and cancel handling.
        """
        output_dir = output_dir or get_default_download_directory()
        limit = limit or self.playlist_limit

        if meta.is_playlist:
            entries = [p for p in (meta.playlist_items or []) if getattr(p, "selected", True)]
            if not entries:
                return []
            if limit and limit > 0:
                entries = entries[:limit]

            # Detect if this is a collection of shows/playlists or a single playlist
            is_shows_collection = any("list=" in p.url for p in (meta.playlist_items or [])) and (meta.platform == "YouTube")

            jobs = []
            for entry in entries:
                if self.playlist_limit and len(jobs) >= self.playlist_limit:
                    break
                # If this entry is itself a playlist/show, expand its episodes into jobs
                if "list=" in entry.url:
                    try:
                        from .extractor import extract_media_info
                        sub_meta = extract_media_info(
                            entry.url,
                            playlist_limit=limit,
                            cookies_browser=self.cookies_browser,
                            cookies_file=self.cookies_file,
                        )
                        if sub_meta and sub_meta.playlist_items:
                            show_prefix = entry.title.split(" (")[0].strip()
                            show_folder = sanitize_filename(show_prefix, fallback="Show")
                            show_dir = os.path.join(output_dir, show_folder)
                            os.makedirs(show_dir, exist_ok=True)
                            for sub_item in sub_meta.playlist_items[:limit and max(0, limit - len(jobs))]:
                                jobs.append(self.add_job(
                                    url=sub_item.url,
                                    title=f"{show_prefix} - {sub_item.title}",
                                    media_type=media_type,
                                    quality_key=quality_key,
                                    audio_codec=audio_codec,
                                    audio_quality=audio_quality,
                                    output_dir=show_dir,
                                    options=options,
                                    thumbnail=sub_item.thumbnail or entry.thumbnail or meta.thumbnail,
                                    platform=meta.platform,
                                ))
                            continue
                    except Exception:
                        pass

                # If this is a single playlist of videos, save each episode into the playlist folder
                entry_output_dir = output_dir
                if not is_shows_collection and meta.playlist_title:
                    clean_folder = sanitize_filename(meta.playlist_title.split(" (")[0].strip(), fallback="Playlist")
                    if clean_folder and clean_folder.lower() not in ("playlist", "videos"):
                        entry_output_dir = os.path.join(output_dir, clean_folder)
                        os.makedirs(entry_output_dir, exist_ok=True)

                jobs.append(self.add_job(
                    url=entry.url,
                    title=entry.title,
                    media_type=media_type,
                    quality_key=quality_key,
                    audio_codec=audio_codec,
                    audio_quality=audio_quality,
                    output_dir=entry_output_dir,
                    options=options,
                    thumbnail=entry.thumbnail or meta.thumbnail,
                    platform=meta.platform,
                ))
            return jobs

        # Single media item
        return [self.add_job(
            url=meta.url,
            title=meta.title,
            media_type=media_type,
            quality_key=quality_key,
            audio_codec=audio_codec,
            audio_quality=audio_quality,
            output_dir=output_dir,
            options=options,
            thumbnail=meta.thumbnail,
            platform=meta.platform,
        )]

    def _run_job(self, job: DownloadJob):
        with self.lock:
            # A queued job may have been cancelled before a worker picked it up.
            if job.status == JobStatus.CANCELLED:
                return
            self._running_ids.add(job.job_id)
            cancel_evt = self.cancel_events.get(job.job_id)

        holds_instagram = False
        try:
            if "instagram.com" in job.url.lower():
                holds_instagram = self._wait_for_instagram_turn(cancel_evt)
                if not holds_instagram:
                    return
            # Wait for a free download slot (respects the live concurrency setting).
            with self._slot_cond:
                while self._active_count >= self.max_concurrency:
                    if cancel_evt is not None and cancel_evt.is_set():
                        return
                    self._slot_cond.wait(timeout=0.5)
                self._active_count += 1
            try:
                self._execute_job(job, cancel_evt)
            finally:
                with self._slot_cond:
                    self._active_count -= 1
                    self._slot_cond.notify_all()
        finally:
            if holds_instagram:
                global _instagram_last_end
                _instagram_last_end = time.monotonic()
                _instagram_lock.release()
            with self.lock:
                self._running_ids.discard(job.job_id)

    @staticmethod
    def _wait_for_instagram_turn(cancel_evt: Optional[threading.Event]) -> bool:
        """Takes the Instagram lock after the pause. False if the job was cancelled."""
        def cancelled() -> bool:
            return cancel_evt is not None and cancel_evt.is_set()

        while not _instagram_lock.acquire(timeout=0.5):
            if cancelled():
                return False
        while not cancelled():
            left = _instagram_last_end + INSTAGRAM_GAP_SECONDS - time.monotonic()
            if _instagram_last_end == 0.0 or left <= 0:
                return True
            time.sleep(min(left, 0.5))
        _instagram_lock.release()
        return False

    def _execute_job(self, job: DownloadJob, cancel_evt: Optional[threading.Event]):
        with self.lock:
            if job.status == JobStatus.CANCELLED or (cancel_evt is not None and cancel_evt.is_set()):
                return
            job.status = JobStatus.DOWNLOADING

        self._notify(job)

        def progress_hook(d):
            if d.get('status') == 'downloading':
                with self.lock:
                    job.status = JobStatus.DOWNLOADING
                    p_str = d.get('_percent_str', '0%').strip()
                    try:
                        raw_pct = float(p_str.replace('%', ''))
                        # The audio track of a video is a separate, second download.
                        # Judge by the stream itself: WebM files can be video too.
                        is_audio_track = (d.get('info_dict') or {}).get('vcodec') == 'none'

                        if job.media_type != "Video":
                            job.progress = min(0.98, raw_pct / 100.0)
                            job.percent_str = f"{int(job.progress * 100)}%"
                        elif is_audio_track:
                            job.progress = min(0.98, 0.85 + (raw_pct / 100.0) * 0.13)
                            job.percent_str = f"{int(job.progress * 100)}% (Audio)"
                        else:
                            job.progress = min(0.85, (raw_pct / 100.0) * 0.85)
                            job.percent_str = f"{int(job.progress * 100)}% (Video)"
                    except Exception:
                        job.percent_str = p_str

                    job.speed_str = d.get('_speed_str', 'N/A')
                    job.eta_str = d.get('_eta_str', 'N/A')
                    job.downloaded_bytes = d.get('downloaded_bytes', 0) or 0
                    job.total_bytes = d.get('total_bytes') or d.get('total_bytes_estimate')
                self._notify(job)
            elif d.get('status') == 'finished':
                with self.lock:
                    job.status = JobStatus.PROCESSING
                    job.progress = 0.99
                    job.percent_str = "Merging Video & Audio (FFmpeg)..."
                self._notify(job)
            elif d.get('status') == 'processing':
                with self.lock:
                    job.status = JobStatus.PROCESSING
                    job.progress = 0.99
                    job.percent_str = d.get('message') or "Finishing up..."
                self._notify(job)

        try:
            success, result = download_media(
                url=job.url,
                media_type=job.media_type,
                quality_key=job.quality_key,
                output_dir=job.output_dir,
                audio_codec=job.audio_codec,
                audio_quality=job.audio_quality,
                options=job.options,
                cookies_browser=self.cookies_browser,
                cookies_file=self.cookies_file,
                progress_callback=progress_hook,
                cancel_event=cancel_evt,
            )

            if success and not (cancel_evt and cancel_evt.is_set()):
                self._save_history(job, result)

            with self.lock:
                if cancel_evt and cancel_evt.is_set():
                    job.status = JobStatus.CANCELLED
                elif success:
                    job.status = JobStatus.COMPLETED
                    job.result_file = result
                    job.finished_at = time.time()
                else:
                    job.status = JobStatus.FAILED
                    job.error_info = map_exception_to_user_message(Exception(result))
                    job.finished_at = time.time()

        except Exception as e:
            with self.lock:
                job.status = JobStatus.FAILED
                job.error_info = map_exception_to_user_message(e)
                job.finished_at = time.time()

        self._notify(job)

    def _save_history(self, job: DownloadJob, file_path: str):
        """
        Records a finished download. Runs without the queue lock, because a slow
        cloud database would otherwise freeze the page and every other download.
        """
        try:
            # The size on disk. The progress counters only cover the last stream,
            # which for a merged video is just its audio track.
            size = os.path.getsize(file_path)
        except OSError:
            size = job.downloaded_bytes or job.total_bytes or None
        try:
            (self.history_writer or add_history_record)(
                url=job.url,
                title=job.title,
                platform=job.platform,
                format_type=job.media_type,
                resolution=job.quality_key,
                size_str=format_bytes(size),
                file_path=file_path,
                thumbnail=job.thumbnail,
                status="Completed",
            )
        except Exception:
            # The file is saved, so a history problem must not mark it as failed.
            logger.warning("Could not save the download history record", exc_info=True)

    def cancel_job(self, job_id: str) -> bool:
        with self.lock:
            if job_id in self.cancel_events:
                self.cancel_events[job_id].set()
            job = self.jobs.get(job_id)
            if job and job.status in ACTIVE_STATUSES:
                job.status = JobStatus.CANCELLED
                self._notify(job)
                return True
        return False

    def cancel_all(self) -> int:
        """Cancels every queued or running job. Returns the number stopped."""
        cancelled_jobs = []
        with self.lock:
            for job_id, job in self.jobs.items():
                if job.status in ACTIVE_STATUSES:
                    event = self.cancel_events.get(job_id)
                    if event:
                        event.set()
                    job.status = JobStatus.CANCELLED
                    cancelled_jobs.append(job)

        for job in cancelled_jobs:
            self._notify(job)
        return len(cancelled_jobs)

    def retry_job(self, job_id: str) -> bool:
        with self.lock:
            job = self.jobs.get(job_id)
            if not job:
                return False
            # Never start a second worker on a job that is still running (for
            # example right after "Stop", while yt-dlp is still shutting down).
            if job.status in ACTIVE_STATUSES or job_id in self._running_ids:
                return False
            job.status = JobStatus.QUEUED
            job.result_file = None
            job.finished_at = None
            job.progress = 0.0
            job.percent_str = "0%"
            job.error_info = None
            self.cancel_events[job_id] = threading.Event()

        self._notify(job)
        self.executor.submit(self._run_job, job)
        return True

    def remove_job(self, job_id: str) -> bool:
        with self.lock:
            if job_id in self.jobs:
                self.cancel_job(job_id)
                delete_result(self.jobs[job_id].result_file)
                del self.jobs[job_id]
                if job_id in self.cancel_events:
                    del self.cancel_events[job_id]
                return True
        return False

    def get_all_jobs(self) -> List[DownloadJob]:
        with self.lock:
            return list(self.jobs.values())

    def clear_completed(self):
        with self.lock:
            completed_ids = [jid for jid, j in self.jobs.items() if j.status in (JobStatus.COMPLETED, JobStatus.FAILED, JobStatus.CANCELLED)]
            for jid in completed_ids:
                delete_result(self.jobs[jid].result_file)
                del self.jobs[jid]
                if jid in self.cancel_events:
                    del self.cancel_events[jid]
