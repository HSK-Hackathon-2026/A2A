"""Tiny SQLite helper (WAL, dict rows, JSON columns, thread-safe)."""
from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any


def dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)


def loads(value: str | None, default: Any = None) -> Any:
    if value is None or value == "":
        return default
    return json.loads(value)


class Database:
    def __init__(self, path: str | Path, schema: str = ""):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False, isolation_level=None, timeout=30)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.execute("PRAGMA foreign_keys=ON")
            if schema:
                self._conn.executescript(schema)

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def execute(self, sql: str, params: Sequence[Any] | dict[str, Any] = ()) -> int:
        """INSERT/REPLACE → lastrowid; every other statement → number of affected rows.

        (sqlite3 keeps ``lastrowid`` of the previous INSERT on UPDATE/DELETE, so it must not be
        used as an "affected" signal — single-use checks such as ``Paywall.consume`` rely on this.)
        """
        with self._lock:
            cur = self._conn.execute(sql, params)
            verb = sql.lstrip().split(None, 1)[0].upper() if sql.strip() else ""
            if verb in ("INSERT", "REPLACE"):
                return int(cur.lastrowid or 0)
            return int(cur.rowcount)

    def executemany(self, sql: str, rows: list[Sequence[Any]]) -> None:
        with self._lock:
            self._conn.executemany(sql, rows)

    def query(self, sql: str, params: Sequence[Any] | dict[str, Any] = ()) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(r) for r in self._conn.execute(sql, params).fetchall()]

    def one(self, sql: str, params: Sequence[Any] | dict[str, Any] = ()) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(sql, params).fetchone()
            return dict(row) if row else None

    def scalar(self, sql: str, params: Sequence[Any] | dict[str, Any] = ()) -> Any:
        with self._lock:
            row = self._conn.execute(sql, params).fetchone()
            return row[0] if row else None

    def insert(self, table: str, values: dict[str, Any], *, or_replace: bool = False) -> int:
        cols = ", ".join(values)
        marks = ", ".join("?" for _ in values)
        verb = "INSERT OR REPLACE" if or_replace else "INSERT"
        return self.execute(f"{verb} INTO {table} ({cols}) VALUES ({marks})", list(values.values()))

    def update(self, table: str, key: str, key_value: Any, values: dict[str, Any]) -> int:
        if not values:
            return 0
        sets = ", ".join(f"{k} = ?" for k in values)
        with self._lock:
            cur = self._conn.execute(f"UPDATE {table} SET {sets} WHERE {key} = ?", [*values.values(), key_value])
            return cur.rowcount

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
            else:
                self._conn.execute("COMMIT")
