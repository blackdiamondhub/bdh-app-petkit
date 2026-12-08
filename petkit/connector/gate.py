"""The feeder's two-minute cooldown: one compare-and-set per feed, kept on disk.

Every principal (an admin's screen, a guest's, the hub itself) claims it
atomically before the single vendor write, because the hub doesn't serialise
feeds across principals. It lives in ``/data/.petkit/gate.sqlite3`` (the
connector runs without Django), so it survives restarts.

A new store starts with every feeder cooling down for two minutes from its
creation. That covers the cutover from 0.2.x, whose own cooldown was in the
app database: a feed made just before the upgrade can't be followed by a
second one straight after it.

``release`` gives a claim back only after a refusal that sent nothing, and
only while the gate still holds that claim's time: a later claim is never
undone. An uncertain send keeps the cooldown.
"""

import os
import sqlite3
import threading
import time
from pathlib import Path

COOLDOWN = 120

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v REAL NOT NULL);
CREATE TABLE IF NOT EXISTS gate (
    device_id TEXT PRIMARY KEY,
    last_attempt REAL,
    last_portions INTEGER
);
"""


class GateError(Exception):
    """The store can't be used; the caller refuses (``busy``) before any vendor I/O."""


def default_path():
    return Path(os.environ.get("BDH_DATA_DIR", "/data")) / ".petkit" / "gate.sqlite3"


class Gate:
    def __init__(self, path=None, clock=time.time):
        self.path = Path(path) if path is not None else default_path()
        self.clock = clock
        self._init_lock = threading.Lock()
        self._ready = False

    def _conn(self):
        try:
            if not self._ready:
                with self._init_lock:
                    if not self._ready:
                        self.path.parent.mkdir(parents=True, exist_ok=True)
                        conn = sqlite3.connect(self.path, timeout=5, isolation_level=None)
                        try:
                            conn.executescript(_SCHEMA)
                            conn.execute("INSERT OR IGNORE INTO meta (k, v) VALUES ('created', ?)",
                                         (self.clock(),))
                        finally:
                            conn.close()
                        self._ready = True
            return sqlite3.connect(self.path, timeout=5, isolation_level=None)
        except (OSError, ValueError, sqlite3.Error) as exc:
            raise GateError(type(exc).__name__) from None

    def _floor(self, conn):
        row = conn.execute("SELECT v FROM meta WHERE k = 'created'").fetchone()
        return row[0] if row else 0.0

    def claim(self, device_id):
        """Take the cooldown for ``device_id``; ``(claimed_at, previous)`` or None when it's cooling down."""
        conn = self._conn()
        try:
            now = self.clock()
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute("INSERT OR IGNORE INTO gate (device_id, last_attempt) VALUES (?, ?)",
                             (device_id, self._floor(conn)))
                previous = conn.execute("SELECT last_attempt FROM gate WHERE device_id = ?",
                                        (device_id,)).fetchone()[0]
                won = conn.execute(
                    "UPDATE gate SET last_attempt = ? WHERE device_id = ? "
                    "AND (last_attempt IS NULL OR last_attempt <= ?)",
                    (now, device_id, now - COOLDOWN)).rowcount == 1
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            return (now, previous) if won else None
        except sqlite3.Error as exc:
            raise GateError(type(exc).__name__) from None
        finally:
            conn.close()

    def release(self, device_id, claim):
        """Give back ``claim`` (from :meth:`claim`) when nothing was sent and nobody claimed since."""
        claimed_at, previous = claim
        conn = self._conn()
        try:
            conn.execute("UPDATE gate SET last_attempt = ? WHERE device_id = ? AND last_attempt = ?",
                         (previous, device_id, claimed_at))
        except sqlite3.Error as exc:
            raise GateError(type(exc).__name__) from None
        finally:
            conn.close()

    def sent(self, device_id, portions):
        """Remember the amount actually sent: the page's default next time."""
        conn = self._conn()
        try:
            conn.execute("UPDATE gate SET last_portions = ? WHERE device_id = ?", (portions, device_id))
        except sqlite3.Error as exc:
            raise GateError(type(exc).__name__) from None
        finally:
            conn.close()

    def left(self, device_id):
        """Whole seconds until ``device_id`` takes another feed (0 when it can)."""
        conn = self._conn()
        try:
            row = conn.execute("SELECT last_attempt FROM gate WHERE device_id = ?", (device_id,)).fetchone()
            last = row[0] if row else self._floor(conn)
        except sqlite3.Error as exc:
            raise GateError(type(exc).__name__) from None
        finally:
            conn.close()
        if last is None:
            return 0
        return max(0, int(-(-(last + COOLDOWN - self.clock()) // 1)))

    def last_portions(self, device_id):
        conn = self._conn()
        try:
            row = conn.execute("SELECT last_portions FROM gate WHERE device_id = ?", (device_id,)).fetchone()
        except sqlite3.Error as exc:
            raise GateError(type(exc).__name__) from None
        finally:
            conn.close()
        return row[0] if row else None


gate = Gate()
