import logging
import os
import sys
import threading
from datetime import timedelta

from django.db import close_old_connections
from django.utils import timezone

from . import service
from .models import ActionDraft

log = logging.getLogger(__name__)
_wake = threading.Event()
_start_lock = threading.Lock()
_started = False
_synced = threading.Condition()
_ticks = 0


def should_start(argv=None):
    if os.environ.get("BDH_PETKIT_WORKER", "").lower() in ("0", "false", "off"):
        return False
    argv = sys.argv if argv is None else argv
    if not argv:
        return False
    parts = argv[0].replace("\\", "/").split("/")
    if parts[-3:] == ["bdh_sdk", "runtime", "__main__.py"]:
        return True
    if "daphne" in os.path.basename(argv[0]):
        return True
    return (len(argv) > 1 and argv[1] == "runserver"
            and (os.environ.get("RUN_MAIN") == "true" or "--noreload" in argv))


def tick():
    close_old_connections()
    try:
        # A terminated process must never resume or replay a claimed physical action.
        ActionDraft.objects.filter(
            state__in=("checking", "sending"),
            attempted_at__lt=timezone.now() - timedelta(minutes=3),
        ).update(state="uncertain", message="The app restarted or lost the result. Check PETKIT before trying again.")
        ActionDraft.objects.filter(
            state__in=("draft", "rejected", "accepted", "uncertain"),
            created_at__lt=timezone.now() - timedelta(days=30),
        ).delete()
        service.poll()
    except Exception as exc:  # noqa: BLE001
        # Keep the worker alive without emitting upstream exception text/secrets.
        log.error("PETKIT worker failed (%s)", type(exc).__name__)
        try:
            saved = service.state.get("snapshot", {})
            service.state.set("snapshot", {**saved, "error": "PETKIT sync failed. Controls are unavailable."})
        except Exception as cache_exc:  # noqa: BLE001
            log.error("PETKIT could not publish the sync error (%s)", type(cache_exc).__name__)
    finally:
        close_old_connections()
        _done()


def _done():
    global _ticks
    with _synced:
        _ticks += 1
        _synced.notify_all()


def refresh(timeout):
    """Wait up to ``timeout`` seconds for a sync when the cached status is out of date.

    The app sleeps when idle, so the first page, tile or voice question after a
    wake would otherwise only see the snapshot from before it slept.
    """
    if not _started or timeout <= 0 or not service.needs_sync():
        return
    with _synced:
        seen = _ticks
        _wake.set()
        _synced.wait_for(lambda: _ticks > seen, timeout)


def _loop():
    _wake.wait(10)
    while True:
        _wake.clear()
        tick()
        _wake.wait(120)


def poke():
    _wake.set()


def start():
    global _started
    with _start_lock:
        if _started:
            return
        _started = True
    threading.Thread(target=_loop, name="petkit-poller", daemon=True).start()
