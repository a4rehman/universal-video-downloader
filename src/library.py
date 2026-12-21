"""
History and saved links behind one interface.

SavedLibrary keeps them permanently (home folder or TiDB Cloud). SessionLibrary
keeps them in memory for a single visitor, so people sharing a public web app
never see what others downloaded.
"""

import threading
import time
import uuid
from typing import Any, Dict, List

from . import favorites, history


class SavedLibrary:
    def add_history_record(self, **record) -> bool:
        return history.add_history_record(**record)

    def search_history(self, **filters) -> List[Dict[str, Any]]:
        return history.search_history(**filters)

    def delete_history_item(self, record_id: str) -> bool:
        return history.delete_history_item(record_id)

    def clear_history(self) -> bool:
        return history.clear_history()

    def load_favorites(self) -> List[Dict[str, Any]]:
        return favorites.load_favorites()

    def add_favorite(self, url: str, title: str, platform: str = "Web") -> bool:
        return favorites.add_favorite(url, title, platform)

    def remove_favorite(self, favorite_id: str) -> bool:
        return favorites.remove_favorite(favorite_id)

    def clear_favorites(self) -> bool:
        return favorites.clear_favorites()


class SessionLibrary:
    def __init__(self):
        # Download workers add history from their own threads.
        self._lock = threading.Lock()
        self._history: List[Dict[str, Any]] = []
        self._favorites: List[Dict[str, Any]] = []

    def add_history_record(self, url, title, platform, format_type, resolution, size_str,
                           file_path=None, thumbnail=None, status="Completed") -> bool:
        now = time.time()
        record = {
            "id": f"hist_{uuid.uuid4().hex}",
            "url": url,
            "title": title or "Downloaded Media",
            "platform": platform or "Web",
            "format": format_type or "Video",
            "resolution": resolution or "Best",
            "size": size_str or "?",
            "file_path": file_path or "",
            "thumbnail": thumbnail or "",
            "date": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)),
            "timestamp": now,
            "status": status,
        }
        with self._lock:
            self._history = [record] + [r for r in self._history if r["url"] != url][:499]
        return True

    def search_history(self, query="", platform_filter="All", type_filter="All",
                       sort_by="Newest") -> List[Dict[str, Any]]:
        with self._lock:
            records = list(self._history)
        needle = query.strip().lower()
        if needle:
            records = [
                r for r in records
                if any(needle in str(r[key]).lower() for key in ("title", "url", "platform"))
            ]
        if platform_filter != "All":
            records = [r for r in records if r["platform"].lower() == platform_filter.lower()]
        if type_filter != "All":
            records = [r for r in records if r["format"].lower() == type_filter.lower()]
        if sort_by == "Title (A-Z)":
            return sorted(records, key=lambda r: r["title"].lower())
        return sorted(records, key=lambda r: r["timestamp"], reverse=sort_by != "Oldest")

    def delete_history_item(self, record_id: str) -> bool:
        with self._lock:
            self._history = [r for r in self._history if r["id"] != record_id]
        return True

    def clear_history(self) -> bool:
        with self._lock:
            self._history = []
        return True

    def load_favorites(self) -> List[Dict[str, Any]]:
        with self._lock:
            return list(self._favorites)

    def add_favorite(self, url: str, title: str, platform: str = "Web") -> bool:
        if not url:
            return False
        entry = {
            "id": f"fav_{uuid.uuid4().hex}",
            "url": url,
            "title": title or url,
            "name": title or url,
            "platform": platform or "Web",
            "added_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        with self._lock:
            self._favorites = [entry] + [f for f in self._favorites if f["url"] != url]
        return True

    def remove_favorite(self, favorite_id: str) -> bool:
        with self._lock:
            self._favorites = [f for f in self._favorites if f["id"] != favorite_id]
        return True

    def clear_favorites(self) -> bool:
        with self._lock:
            self._favorites = []
        return True
