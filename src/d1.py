"""
Cloudflare D1 connection for OmniStream.

D1 has no MySQL port, so queries go over HTTPS to Cloudflare's API. The classes
here offer the small part of the PyMySQL interface that database.py uses, and
translate its few MySQL-only statements into SQLite, which D1 runs.
"""

import re
from typing import Any, Dict, List, Optional

import requests

API_ROOT = "https://api.cloudflare.com/client/v4"

SCHEMA_V1 = [
    """
    CREATE TABLE IF NOT EXISTS schema_migrations (
        version INTEGER PRIMARY KEY,
        applied_at TEXT DEFAULT CURRENT_TIMESTAMP,
        description TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS download_history (
        id TEXT PRIMARY KEY,
        url TEXT NOT NULL,
        title TEXT DEFAULT 'Downloaded Media',
        platform TEXT DEFAULT 'Web',
        format_type TEXT DEFAULT 'Video',
        resolution TEXT DEFAULT 'Best',
        size_str TEXT DEFAULT '?',
        file_path TEXT DEFAULT '',
        thumbnail TEXT DEFAULT '',
        status TEXT DEFAULT 'Completed',
        downloaded_at TEXT DEFAULT CURRENT_TIMESTAMP,
        created_timestamp REAL NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_hist_url ON download_history (url)",
    "CREATE INDEX IF NOT EXISTS idx_hist_time ON download_history (created_timestamp)",
    """
    CREATE TABLE IF NOT EXISTS favorites (
        id TEXT PRIMARY KEY,
        url TEXT NOT NULL UNIQUE,
        title TEXT DEFAULT '',
        name TEXT DEFAULT '',
        platform TEXT DEFAULT 'Web',
        added_at TEXT DEFAULT CURRENT_TIMESTAMP,
        created_timestamp REAL NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS user_settings (
        setting_key TEXT PRIMARY KEY,
        setting_value TEXT NOT NULL,
        updated_at TEXT DEFAULT CURRENT_TIMESTAMP
    )
    """,
]


class D1Error(Exception):
    """Cloudflare refused a query. The message never contains the API token."""


def to_sqlite(sql: str) -> str:
    """Rewrites the MySQL statements used in database.py for SQLite."""
    sql = sql.replace("%%", "%")
    sql = re.sub(r"DATE_FORMAT\((\w+), '%Y-%m-%d %H:%i:%s'\)", r"\1", sql)
    sql = re.sub(r"\bTRUNCATE TABLE\b", "DELETE FROM", sql)
    sql = sql.replace("information_schema.tables", "sqlite_master")
    sql = sql.replace("table_schema = DATABASE() AND table_name =", "type = 'table' AND name =")
    sql = re.sub(
        r"ON DUPLICATE KEY UPDATE setting_value = VALUES\(setting_value\)",
        "ON CONFLICT(setting_key) DO UPDATE SET setting_value = excluded.setting_value, "
        "updated_at = CURRENT_TIMESTAMP",
        sql,
    )
    return sql.replace("%s", "?").strip()


class D1Cursor:
    def __init__(self, connection: "D1Connection"):
        self._connection = connection
        self._rows: List[Dict[str, Any]] = []

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def execute(self, sql: str, params: Optional[Any] = None) -> None:
        self._rows = self._connection.query(to_sqlite(sql), params or ())

    def fetchone(self) -> Optional[Dict[str, Any]]:
        return self._rows.pop(0) if self._rows else None

    def fetchall(self) -> List[Dict[str, Any]]:
        rows, self._rows = self._rows, []
        return rows


class D1Connection:
    def __init__(self, account_id: str, database_id: str, api_token: str, timeout: int = 5):
        self._url = f"{API_ROOT}/accounts/{account_id}/d1/database/{database_id}/query"
        self._timeout = timeout
        self._http = requests.Session()
        self._http.headers["Authorization"] = f"Bearer {api_token}"

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self._http.close()
        return False

    def cursor(self) -> D1Cursor:
        return D1Cursor(self)

    def commit(self) -> None:
        """D1 saves every statement as it runs."""

    def query(self, sql: str, params: Any) -> List[Dict[str, Any]]:
        # The API takes parameters as text. Column types turn numbers back.
        body = {"sql": sql, "params": [str(value) for value in params]}
        response = self._http.post(self._url, json=body, timeout=self._timeout)
        try:
            data = response.json()
        except ValueError:
            raise D1Error(f"Cloudflare answered with HTTP {response.status_code}.") from None
        if not response.ok or not data.get("success"):
            reasons = "; ".join(str(e.get("message", "")) for e in data.get("errors") or [])
            raise D1Error(f"Cloudflare D1 (HTTP {response.status_code}): {reasons or 'unknown error'}")
        results = data.get("result") or []
        return list(results[-1].get("results") or []) if results else []
