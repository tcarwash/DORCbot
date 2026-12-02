"""Bounded persistent JSON cache for upstream radio data."""
import json
import logging
import sqlite3
import threading
import time
from collections import Counter
from concurrent.futures import Future
from contextvars import ContextVar
from pathlib import Path

import requests

logger = logging.getLogger("dorcbot.cache")
warnings = ContextVar("cache_warnings", default=None)


class DataCache:
    def __init__(self, path, max_entries=2048, max_bytes=32 * 1024 * 1024, clock=time.time):
        self.path = str(path)
        self.max_entries = max_entries
        self.max_bytes = max_bytes
        self.clock = clock
        self.lock = threading.Lock()
        self.pending = {}
        self.stats = Counter()
        self.initialized = False

    def connect(self):
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.path, timeout=5)
        if not self.initialized:
            with conn:
                conn.execute("""CREATE TABLE IF NOT EXISTS api_cache (
                    key TEXT PRIMARY KEY, value TEXT NOT NULL,
                    fetched REAL NOT NULL, expires REAL NOT NULL,
                    stale_until REAL NOT NULL)""")
            self.initialized = True
        return conn

    def read(self, key):
        try:
            with self.lock:
                conn = self.connect()
                try:
                    row = conn.execute("SELECT value,fetched,expires,stale_until FROM api_cache WHERE key=?", (key,)).fetchone()
                finally:
                    conn.close()
            if row:
                return (json.loads(row[0]), *row[1:])
        except (sqlite3.Error, OSError, ValueError):
            logger.warning("Cache read failed; using upstream", exc_info=True)
        return None

    def write(self, key, value, ttl, stale):
        encoded = json.dumps(value, separators=(",", ":"))
        if len(encoded.encode()) > self.max_bytes:
            return
        now = self.clock()
        try:
            with self.lock:
                conn = self.connect()
                try:
                    with conn:
                        conn.execute("INSERT OR REPLACE INTO api_cache VALUES (?,?,?,?,?)",
                                     (key, encoded, now, now + ttl, now + ttl + stale))
                        self.prune(conn, now)
                finally:
                    conn.close()
        except (sqlite3.Error, OSError):
            logger.warning("Cache write failed; continuing", exc_info=True)

    def prune(self, conn, now):
        conn.execute("DELETE FROM api_cache WHERE stale_until <= ?", (now,))
        rows = conn.execute("SELECT key,length(CAST(value AS BLOB)) FROM api_cache ORDER BY fetched DESC").fetchall()
        total = 0
        remove = []
        for i, (key, size) in enumerate(rows):
            total += size
            if i >= self.max_entries or total > self.max_bytes:
                remove.append((key,))
        conn.executemany("DELETE FROM api_cache WHERE key=?", remove)

    def maintenance(self):
        with self.lock:
            conn = self.connect()
            try:
                with conn:
                    self.prune(conn, self.clock())
                count, size = conn.execute("SELECT count(*),coalesce(sum(length(CAST(value AS BLOB))),0) FROM api_cache").fetchone()
                logger.info("API cache entries=%s bytes=%s stats=%s", count, size, dict(self.stats))
            finally:
                conn.close()

    def clear(self):
        with self.lock:
            conn = self.connect()
            try:
                with conn:
                    conn.execute("DELETE FROM api_cache")
            finally:
                conn.close()

    def count(self, key):
        with self.lock:
            self.stats[key] += 1

    def get(self, key, fetch, ttl, stale=0, negative_ttl=None):
        row = self.read(key)
        if row and row[2] > self.clock():
            self.count("hit")
            return row[0]
        with self.lock:
            future = self.pending.get(key)
            leader = future is None
            if leader:
                future = self.pending[key] = Future()
            else:
                self.stats["coalesced"] += 1
        if leader:
            try:
                # Another request may have completed between the first read and lock.
                row = self.read(key)
                if row and row[2] > self.clock():
                    result = (row[0], None)
                else:
                    self.count("miss")
                    started = time.monotonic()
                    try:
                        value = fetch()
                    except (requests.RequestException, ValueError) as exc:
                        self.count("failure")
                        response = getattr(exc, "response", None)
                        status = getattr(response, "status_code", None)
                        transient = status is None or status == 429 or status >= 500
                        if not transient or not row or row[0] is None or row[3] <= self.clock():
                            raise
                        age = int((self.clock() - row[1]) / 60)
                        self.count("stale")
                        result = (row[0], f"{key.split(':')[0]} cached data is {age} min old (upstream unavailable)")
                    else:
                        logger.debug("API %s completed in %.3fs", key.split(":")[0], time.monotonic() - started)
                        self.write(key, value, negative_ttl if value is None and negative_ttl is not None else ttl,
                                   0 if value is None else stale)
                        result = (value, None)
                future.set_result(result)
            except BaseException as exc:
                future.set_exception(exc)
            finally:
                with self.lock:
                    self.pending.pop(key, None)
        value, warning = future.result()
        current = warnings.get()
        if warning and current is not None:
            current.add(warning)
        return value
