"""Persistent latest HamQTH DX spot per watched callsign.

The collector runs outside slash-command handling. Its database is intentionally
independent of the generic API response cache (whose keys include call batches).
"""
import json
from contextlib import closing
import sqlite3
import threading
import time
from pathlib import Path


class HamQTHSpotStore:
    def __init__(self, path):
        self.path = Path(path)
        self.lock = threading.Lock()

    def connect(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.path, timeout=5)
        db.execute("""CREATE TABLE IF NOT EXISTS hamqth_latest (
            callsign TEXT PRIMARY KEY, stamp REAL NOT NULL, data TEXT NOT NULL)""")
        db.execute("""CREATE TABLE IF NOT EXISTS hamqth_refresh (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            attempted REAL NOT NULL, succeeded REAL,
            successful_batches INTEGER NOT NULL, failed_batches INTEGER NOT NULL,
            incomplete INTEGER NOT NULL)""")
        return db

    def save(self, reports, successful_batches, failed_batches, incomplete=False, now=None):
        """Keep only newer spots, and report the health of the last poll cycle."""
        now = time.time() if now is None else now
        with self.lock:
            with closing(self.connect()) as db, db:
                db.executemany("""INSERT INTO hamqth_latest VALUES (?, ?, ?)
                    ON CONFLICT(callsign) DO UPDATE SET
                        stamp=excluded.stamp, data=excluded.data
                    WHERE excluded.stamp > hamqth_latest.stamp""",
                    [(call, stamp, json.dumps(spot)) for call, stamp, spot in reports])
                db.execute("DELETE FROM hamqth_latest WHERE stamp < ?", (now - 86400,))
                db.execute("""INSERT INTO hamqth_refresh VALUES (1, ?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        attempted=excluded.attempted,
                        succeeded=COALESCE(excluded.succeeded,hamqth_refresh.succeeded),
                        successful_batches=excluded.successful_batches,
                        failed_batches=excluded.failed_batches,
                        incomplete=excluded.incomplete""",
                    (now, now if successful_batches else None, successful_batches,
                     failed_batches, int(incomplete)))

    def latest(self, calls, cutoff):
        """Read only local SQLite. No API requests or network operations."""
        calls = set(calls)
        if not calls:
            return []
        with self.lock:
            with closing(self.connect()) as db:
                rows = db.execute(
                    "SELECT callsign, data FROM hamqth_latest WHERE stamp >= ?",
                    (cutoff,)).fetchall()
        return [(call, json.loads(data)) for call, data in rows if call in calls]

    def status(self, now=None, refresh_seconds=300):
        now = time.time() if now is None else now
        with self.lock:
            with closing(self.connect()) as db:
                row = db.execute(
                    "SELECT attempted,succeeded,successful_batches,failed_batches,"
                    "incomplete FROM hamqth_refresh WHERE id=1").fetchone()
        if row is None:
            return "HamQTH spot cache is warming up; no background refresh has completed yet."
        attempted, succeeded, successful, failed, incomplete = row
        warnings = []
        if succeeded is None:
            warnings.append("HamQTH spot cache has not had a successful refresh.")
        elif now - succeeded > max(2 * refresh_seconds, 900):
            warnings.append(f"HamQTH cache last refreshed {int((now - succeeded) / 60)} min ago.")
        if failed:
            warnings.append(f"HamQTH cache: {failed} upstream batch(es) failed.")
        if incomplete:
            warnings.append("HamQTH returned a full batch; some callsigns may be missing.")
        return " ".join(warnings) or None
