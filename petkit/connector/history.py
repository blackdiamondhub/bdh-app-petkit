"""A rolling week of each feeder's PetKit log, on disk.

PetKit's log read covers only the feeder's today. Each poll's rows are kept in
``/data/.petkit/history.sqlite3`` (the connector runs without Django), deduped by
the day and PetKit's record id (or, without one, by day, time, name and source), with a
newer read of a row replacing the older one. Days before the last
:data:`DAYS` (the feeder's today and the six before it) are pruned. A store
that can't be used costs only the past days: the poll's own rows still show.
"""

import json
import logging
import os
import sqlite3
import threading
from datetime import datetime, timedelta
from pathlib import Path

log = logging.getLogger(__name__)

DAYS = 7
#: Rows kept per feeder at most (a week of a busy feeder is far fewer).
LIMIT = 500

_SCHEMA = """
CREATE TABLE IF NOT EXISTS rows (
    device_id TEXT NOT NULL,
    rkey TEXT NOT NULL,
    date TEXT NOT NULL,
    time TEXT NOT NULL,
    row TEXT NOT NULL,
    PRIMARY KEY (device_id, rkey)
);
"""


def default_path():
    return Path(os.environ.get("BDH_DATA_DIR", "/data")) / ".petkit" / "history.sqlite3"


def row_key(row):
    """The row's day and PetKit's record id when it has one; otherwise what the row says it was.

    PetKit's record ids are only unique within a day: a scheduled meal is ``s<seconds of day>`` every
    day and a remote feed ``r<seconds of day>-N``. Keyed on the id alone, today's Dinner replaced
    yesterday's.
    """
    if row.get("record_id"):
        return f"rec:{row.get('date') or ''}:{row['record_id']}"
    return "at:" + "|".join(str(row.get(k) or "") for k in ("date", "time", "name", "source"))


# 0.4.0b2 keyed rows ``id:<record id>`` (no day). Each kept row has its own day, so it's re-keyed in
# place; a row an older key already overwrote is gone and can't be brought back.
_REKEY = "UPDATE OR REPLACE rows SET rkey = 'rec:' || date || ':' || substr(rkey, 4) WHERE rkey LIKE 'id:%'"


def newest_first(rows):
    return sorted(rows, key=lambda row: (row.get("date") or "", row.get("time") or ""), reverse=True)


class History:
    def __init__(self, path=None):
        self.path = Path(path) if path is not None else default_path()
        self._lock = threading.Lock()
        self._ready = False

    def _conn(self):
        if not self._ready:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(self.path, timeout=5)
            try:
                conn.executescript(_SCHEMA)
                with conn:
                    conn.execute(_REKEY)
            finally:
                conn.close()
            self._ready = True
        return sqlite3.connect(self.path, timeout=5)

    def merge(self, device_id, rows, now):
        """Keep this read's ``rows`` and return the feeder's week, newest first.

        ``now`` is an aware datetime in the feeder's zone (its "today").
        """
        cutoff = (now.date() - timedelta(days=DAYS - 1)).strftime("%Y%m%d")
        try:
            with self._lock:
                conn = self._conn()
                try:
                    with conn:
                        conn.executemany(
                            "INSERT OR REPLACE INTO rows (device_id, rkey, date, time, row) VALUES (?, ?, ?, ?, ?)",
                            [(device_id, row_key(row), str(row.get("date") or ""), str(row.get("time") or ""),
                              json.dumps(row, sort_keys=True)) for row in rows])
                        conn.execute("DELETE FROM rows WHERE device_id = ? AND date < ?", (device_id, cutoff))
                    kept = [json.loads(text) for (text,) in conn.execute(
                        "SELECT row FROM rows WHERE device_id = ? ORDER BY date DESC, time DESC LIMIT ?",
                        (device_id, LIMIT))]
                finally:
                    conn.close()
        except (OSError, ValueError, sqlite3.Error) as exc:
            log.warning("PetKit history store unavailable (%s); showing today's log only", type(exc).__name__)
            return newest_first(rows)
        return newest_first(kept)


store = History()


def week(device_id, rows, zone, now=None):
    """``store.merge`` with the feeder's today worked out from ``zone``."""
    return store.merge(device_id, rows, (now or datetime.now(zone)).astimezone(zone))
