"""One feed in flight per feeder, and base ``feed``'s two-minute floor: compare-and-set on disk.

Every principal (an admin's screen, a guest's, the hub itself) claims the
feeder atomically before the single vendor write, because the hub doesn't
serialise feeds across principals or controls. It lives in
``/data/.petkit/gate.sqlite3`` (the connector runs without Django), so it
survives restarts.

A claim takes the feeder's **lock** until ``hold_until`` (the command's
``observe_by``). The worker frees it early with :meth:`Gate.settle` when the
feed's own dispensed record arrives; :meth:`Gate.release` frees it when the
POST never started. Anything uncertain keeps it until ``hold_until``: a second
feed can't follow a send that may have reached PetKit. ``gap`` adds base
``feed``'s old floor on top (seconds since the last claim); the one-hold
``petkit_feed`` claims with no gap.

A settle or release only frees the claim it names: a later claim is never undone.

Upgrades. A new store starts with every feeder inside the floor from its
creation (the 0.2.x cutover). A 0.3.x store has no lock: on first start the
last attempt it recorded becomes a held lock for that feed's observe window,
counted from the attempt (:data:`LEGACY_HOLD`), so a feed sent just before the
upgrade can't be followed by a one-hold feed straight after it.
"""

import os
import sqlite3
import threading
import time
from pathlib import Path

COOLDOWN = 120
#: An attempt's observe window measured from its claim: base feed's ``within`` (180 s) plus the hub's
#: longest send-by deadline (30 s) and its close grace (5 s). Never shorter than the real ``observe_by``.
LEGACY_HOLD = 180 + 30 + 5

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v REAL NOT NULL);
CREATE TABLE IF NOT EXISTS gate (
    device_id TEXT PRIMARY KEY,
    last_attempt REAL,
    last_portions INTEGER,
    locked_until REAL,
    lock_at REAL
);
"""


class GateError(Exception):
    """The store can't be used; the caller refuses (``busy``) before any vendor I/O."""


def default_path():
    return Path(os.environ.get("BDH_DATA_DIR", "/data")) / ".petkit" / "gate.sqlite3"


def _migrate(conn, now):
    """A 0.3.x store: add the lock and hold each recent attempt for its window. Runs once, atomically."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(gate)")}
        if "locked_until" not in columns:
            conn.execute("ALTER TABLE gate ADD COLUMN locked_until REAL")
            conn.execute("ALTER TABLE gate ADD COLUMN lock_at REAL")
            conn.execute("UPDATE gate SET locked_until = last_attempt + ?, lock_at = last_attempt "
                         "WHERE last_attempt IS NOT NULL AND last_attempt + ? > ?",
                         (LEGACY_HOLD, LEGACY_HOLD, now))
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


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
                            _migrate(conn, self.clock())
                        finally:
                            conn.close()
                        self._ready = True
            return sqlite3.connect(self.path, timeout=5, isolation_level=None)
        except (OSError, ValueError, sqlite3.Error) as exc:
            raise GateError(type(exc).__name__) from None

    def _floor(self, conn):
        row = conn.execute("SELECT v FROM meta WHERE k = 'created'").fetchone()
        return row[0] if row else 0.0

    def _write(self, sql, args):
        conn = self._conn()
        try:
            conn.execute(sql, args)
        except sqlite3.Error as exc:
            raise GateError(type(exc).__name__) from None
        finally:
            conn.close()

    def claim(self, device_id, *, hold_until=None, gap=COOLDOWN):
        """Take ``device_id``: ``(claimed_at, previous)``, or None while a feed is in flight or inside ``gap``.

        ``hold_until`` is when the lock lapses on its own (None: no lock, only the gap).
        """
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
                    "UPDATE gate SET last_attempt = ?, locked_until = ?, lock_at = ? WHERE device_id = ? "
                    "AND (locked_until IS NULL OR locked_until <= ?) "
                    "AND (? <= 0 OR last_attempt IS NULL OR last_attempt <= ?)",
                    (now, hold_until, now, device_id, now, gap, now - gap)).rowcount == 1
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            return (now, previous) if won else None
        except sqlite3.Error as exc:
            raise GateError(type(exc).__name__) from None
        finally:
            conn.close()

    def settle(self, device_id, claim):
        """The feed ``claim`` sent has settled (its own record): free the lock, if it's still that claim's."""
        self._write("UPDATE gate SET locked_until = NULL WHERE device_id = ? AND lock_at = ?",
                    (device_id, claim[0]))

    def release(self, device_id, claim):
        """Give back ``claim`` when nothing was sent: its lock, and its attempt time, if nobody claimed since."""
        claimed_at, previous = claim
        conn = self._conn()
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute("UPDATE gate SET locked_until = NULL WHERE device_id = ? AND lock_at = ?",
                             (device_id, claimed_at))
                conn.execute("UPDATE gate SET last_attempt = ? WHERE device_id = ? AND last_attempt = ?",
                             (previous, device_id, claimed_at))
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
        except sqlite3.Error as exc:
            raise GateError(type(exc).__name__) from None
        finally:
            conn.close()

    def in_flight(self, device_id):
        """True while a feed to ``device_id`` holds the lock."""
        conn = self._conn()
        try:
            row = conn.execute("SELECT locked_until FROM gate WHERE device_id = ?", (device_id,)).fetchone()
        except sqlite3.Error as exc:
            raise GateError(type(exc).__name__) from None
        finally:
            conn.close()
        return bool(row and row[0] is not None and row[0] > self.clock())

    def sent(self, device_id, portions):
        """Remember the amount actually sent: the page's default next time."""
        self._write("UPDATE gate SET last_portions = ? WHERE device_id = ?", (portions, device_id))

    def left(self, device_id):
        """Whole seconds until base ``feed``'s floor lets ``device_id`` take another feed (0 when it can)."""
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
