"""0.4.0b2: what Mercer Island's real feeder showed, as tests.

``MI`` is recorded from the live MI app's state (2026-12-10, read at about 4:40 pm PT): a Fresh Element
Solo (``d4``) with one Dinner at 17:22 for 5 portions every day, and Stefan's 4:16 pm feed of 1 portion,
logged as a remote record with no name. Its manual-feed POST answered ``None`` (no record id).
"""

import json
import logging
import sqlite3
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

from bdh_sdk import appliances as ap
from django.test import SimpleTestCase
from pypetkitapi.containers import Device
from pypetkitapi.feeder_container import Feeder, FeederRecord, FeedPlan

from petkit.connector import domain, history
from petkit.ui import views

PT = ZoneInfo("America/Los_Angeles")
DAY = "20261210"
DINNER = 17 * 3600 + 22 * 60
REMOTE_AT = 16 * 3600 + 16 * 60


def mi_plan():
    return [{"repeats": day, "suspended": 0, "totalAmount": 50, "count": 1,
             "items": [{"id": DINNER, "time": DINNER, "name": "Dinner", "amount": 50,
                        "petAmount": [], "deviceId": 123, "deviceType": 4}]}
            for day in range(1, 8)]


def mi_feeder(items=None, day=DAY):
    items = items if items is not None else [
        {"id": "mi-remote", "name": None, "time": REMOTE_AT, "amount": 10, "src": 3,
         "state": {"errCode": 0, "result": 0, "realAmount": 10}},
        {"id": "mi-dinner", "name": "Dinner", "time": DINNER, "amount": 50, "src": 1},
    ]
    return Feeder(
        id=123, name="Fresh Element Solo", firmware="1", hardware=1, sn="private-serial",
        secret="private-device-secret", locale="America/Los_Angeles",
        state={"pim": 1, "overall": 0, "food": 1, "feeding": 0, "desiccantLeftDays": 24},
        device_nfo=Device(createdAt=0, deviceId=123, deviceName="Fresh Element Solo",
                          deviceType="d4", groupId=1, type=4, typeCode=0, uniqueId="private-unique"),
        feed_plan=FeedPlan(feedDailyList=mi_plan()),
        device_records=FeederRecord(feed=[{"day": int(day), "items": items}]),
    )


def mi_device(**kw):
    return domain.describe(mi_feeder(**kw), {"feedDailyList": mi_plan()})


def at(hour, minute, day=10):
    return datetime(2026, 12, day, hour, minute, tzinfo=PT)


def outcomes(device):
    return {(row["date"], row["time"], row["name"]): row["outcome"] for row in device["history"]}


class PlannedMealTests(SimpleTestCase):
    """Item 1: a meal later today is never "Unconfirmed" (UX: grey "Later today")."""

    def test_the_mi_dinner_at_4_40_pm_is_later_today_and_the_4_16_feed_is_dispensed(self):
        shown = outcomes(domain.live(mi_device(), now=at(16, 40)))
        self.assertEqual(shown[(DAY, "17:22", "Dinner")], domain.UPCOMING)
        self.assertEqual(domain.UPCOMING, "Later today")
        self.assertEqual(shown[(DAY, "16:16", "Feeding")], domain.DISPENSED)

    def test_once_its_time_passes_with_no_result_it_is_due_then_not_recorded(self):
        for now, word in ((at(17, 22), domain.DUE), (at(17, 30), domain.DUE), (at(17, 37), domain.DUE),
                          (at(17, 38), domain.NOT_RECORDED), (at(23, 0), domain.NOT_RECORDED)):
            with self.subTest(now=now):
                shown = outcomes(domain.live(mi_device(), now=now))
                self.assertEqual(shown[(DAY, "17:22", "Dinner")], word)
        self.assertEqual((domain.DUE, domain.NOT_RECORDED), ("Due", "Not recorded"))

    def test_a_planned_meal_is_never_unconfirmed(self):
        for minutes in range(0, 24 * 60 * 2, 7):
            now = at(0, 0) + timedelta(minutes=minutes)
            with self.subTest(now=now):
                shown = outcomes(domain.live(mi_device(), now=now))
                self.assertNotEqual(shown[(DAY, "17:22", "Dinner")], domain.UNCONFIRMED)

    def test_a_row_saved_while_upcoming_is_reworded_when_read_later(self):
        # The snapshot and the week store keep rows as described: no word may stick.
        saved = domain.live(mi_device(), now=at(16, 40))
        shown = outcomes(domain.live(saved, now=at(17, 30)))
        self.assertEqual(shown[(DAY, "17:22", "Dinner")], domain.DUE)
        shown = outcomes(domain.live(domain.live(saved, now=at(17, 30)), now=at(18, 0)))
        self.assertEqual(shown[(DAY, "17:22", "Dinner")], domain.NOT_RECORDED)

    def test_a_past_days_unresolved_meal_is_not_recorded(self):
        shown = outcomes(domain.live(mi_device(), now=at(8, 0, day=11)))
        self.assertEqual(shown[(DAY, "17:22", "Dinner")], domain.NOT_RECORDED)

    def test_an_unresolved_remote_feed_stays_unconfirmed(self):
        items = [{"id": "r", "name": None, "time": REMOTE_AT, "amount": 10, "src": 3}]
        shown = outcomes(domain.live(mi_device(items=items), now=at(17, 0)))
        self.assertEqual(shown[(DAY, "16:16", "Feeding")], domain.UNCONFIRMED)

    def test_due_and_not_recorded_meals_dont_count_as_done(self):
        for now in (at(17, 30), at(18, 0)):
            self.assertEqual(domain.live(mi_device(), now=now)["today"], {"done": 0, "planned": 1})

    def test_only_unresolved_rows_turn_later_today(self):
        items = [{"id": "c", "name": "Dinner", "time": DINNER, "amount": 50, "src": 1, "status": 1},
                 {"id": "s", "name": "Dinner", "time": DINNER + 60, "amount": 50, "src": 1,
                  "state": {"errCode": 10, "result": 8}}]
        shown = outcomes(domain.live(mi_device(items=items), now=at(16, 40)))
        self.assertEqual(sorted(shown.values()), ["Cancelled", "Skipped"])

    def test_the_meals_count_is_unchanged_by_it(self):
        device = domain.live(mi_device(), now=at(16, 40))
        self.assertEqual(device["today"], {"done": 0, "planned": 1})


class WeekTests(SimpleTestCase):
    """Item 2: a rolling 7 days, kept by the app, deduped by record id."""

    def setUp(self):
        self.path = Path(tempfile.mkdtemp(prefix="petkit-hist-")) / "h.sqlite3"
        self.store = history.History(self.path)

    def rows(self, day="20261210", **over):
        row = {"date": day, "time": "16:16", "name": "Feeding", "amount": "1 portion", "portions": 1,
               "cups": "0.1 cup", "outcome": domain.DISPENSED, "source": "Remote", "record_id": "mi-remote",
               "completed_at": None}
        row.update(over)
        return [row]

    def test_a_record_is_kept_once_and_its_newest_read_wins(self):
        self.store.merge("123", self.rows(outcome=domain.UNCONFIRMED), at(16, 17))
        week = self.store.merge("123", self.rows(), at(16, 20))
        self.assertEqual([r["outcome"] for r in week], [domain.DISPENSED])

    def test_past_days_stay_after_petkit_stops_returning_them_and_after_a_restart(self):
        self.store.merge("123", self.rows(day="20261209", record_id="y"), at(20, 0, day=9))
        again = history.History(self.path)  # a new process
        week = again.merge("123", self.rows(), at(16, 20))
        self.assertEqual([r["date"] for r in week], ["20261210", "20261209"])  # newest first

    def test_days_before_the_last_seven_are_pruned(self):
        for day in range(1, 11):
            self.store.merge("123", self.rows(day=f"202612{day:02d}", record_id=f"r{day}"), at(9, 0, day=day))
        week = self.store.merge("123", [], at(9, 0))
        self.assertEqual([r["date"] for r in week], [f"202612{d:02d}" for d in range(10, 3, -1)])

    def test_rows_with_no_id_are_kept_by_what_they_say(self):
        self.store.merge("123", self.rows(record_id=None), at(16, 20))
        week = self.store.merge("123", self.rows(record_id=None), at(16, 30))
        self.assertEqual(len(week), 1)

    def test_the_same_record_id_on_different_days_keeps_both_rows(self):
        # PetKit's ids are per day: MI's scheduled Dinner is "s62520" every day (live, 2026-12-11: today's
        # "Later today" Dinner replaced yesterday's dispensed one). Every kind of id, each its own row.
        for record_id, source in (("s62520", "Schedule"), ("r58560-1", "Remote")):
            with self.subTest(record_id):
                self.setUp()
                self.store.merge("123", self.rows(day="20261210", record_id=record_id, source=source), at(18, 0))
                week = self.store.merge("123", self.rows(day="20261211", record_id=record_id, source=source,
                                                         outcome=domain.UPCOMING), at(16, 10, day=11))
                self.assertEqual([(r["date"], r["outcome"]) for r in week],
                                 [("20261211", domain.UPCOMING), ("20261210", domain.DISPENSED)])
                # Read again: still one row a day.
                week = self.store.merge("123", self.rows(day="20261211", record_id=record_id, source=source),
                                        at(18, 0, day=11))
                self.assertEqual([(r["date"], r["outcome"]) for r in week],
                                 [("20261211", domain.DISPENSED), ("20261210", domain.DISPENSED)])

    def test_rows_kept_under_0_4_0b2s_key_are_rekeyed_never_shown_twice(self):
        old = self.rows(day="20261210", record_id="s62520")[0]
        conn = sqlite3.connect(self.path)
        try:
            conn.executescript(history._SCHEMA)
            with conn:
                conn.execute("INSERT INTO rows (device_id, rkey, date, time, row) VALUES (?, ?, ?, ?, ?)",
                             ("123", "id:s62520", old["date"], old["time"], json.dumps(old, sort_keys=True)))
        finally:
            conn.close()
        store = history.History(self.path)  # 0.4.0b3 opens 0.4.0b2's store
        week = store.merge("123", [old], at(16, 20))  # the same row read again
        self.assertEqual(len(week), 1)
        week = store.merge("123", self.rows(day="20261211", record_id="s62520"), at(16, 20, day=11))
        self.assertEqual([r["date"] for r in week], ["20261211", "20261210"])

    def test_feeders_never_share_a_week(self):
        self.store.merge("123", self.rows(), at(16, 20))
        self.assertEqual(self.store.merge("456", [], at(16, 20)), [])

    def test_an_unusable_store_still_shows_todays_log(self):
        blocked = Path(tempfile.mkdtemp(prefix="petkit-hist-")) / "file"
        blocked.write_text("not a directory")
        broken = history.History(blocked / "h.sqlite3")
        with self.assertLogs("petkit.connector.history", logging.WARNING):
            self.assertEqual(broken.merge("123", self.rows(), at(16, 20)), self.rows())

    def test_past_days_read_as_relative_dates(self):
        week = self.store.merge("123", self.rows(day="20261209", record_id="y") + self.rows(), at(16, 20))
        with mock.patch.object(views, "hub_zone", return_value="America/Los_Angeles"):
            dated = views.dated({"history": week, "zone": {"name": "America/Los_Angeles"}}, True, now=at(16, 40))
        self.assertEqual([r["when"] for r in dated["history"]], ["Today 4:16 PM", "Yesterday 4:16 PM"])


class RefusalWordTests(SimpleTestCase):
    """Item 3: a feeder with no Allow control (hub reason control_not_approved)."""

    def test_an_admin_is_told_what_and_where_in_amber(self):
        text = views.words("feed", "refused", "control_not_approved", 1, {"feeder": "Fresh Element Solo"},
                           admin=True, final=True)
        self.assertEqual(text, {"tone": "warn", "words": "Not available",
                                "detail": "Feeding needs “Allow control” for Fresh Element Solo in "
                                          "Settings\u00a0→\u00a0Connectors."})

    def test_a_guest_gets_the_grey_line_only(self):
        text = views.words("feed", "refused", "control_not_approved", 1, {"feeder": "Fresh Element Solo"},
                           admin=False, final=True)
        self.assertEqual(text, {"tone": "neutral", "words": "Feeding isn't available right now.", "detail": ""})

    def test_it_never_points_at_the_apps_settings(self):
        for admin in (True, False):
            for kind in views.KINDS:
                text = views.words(kind, "refused", "control_not_approved", 1, {}, admin=admin, final=True)
                self.assertNotIn("Settings → Apps", text["detail"] + text["words"])

    def test_the_feeder_name_is_the_apps_own(self):
        with mock.patch.object(views.reads, "status", return_value={"feeders": [{"key": "k1", "name": "Solo"}]}):
            self.assertEqual(views._feeder_name("k1"), "Solo")
            self.assertIsNone(views._feeder_name("k2"))


class EndingTests(SimpleTestCase):
    """Item 4: every feed PetKit took ends Fed or Sent, never an endless wait or an alarm."""

    def test_a_feed_petkit_took_that_times_out_is_sent_check_the_bowl(self):
        text = views.words("feed", "timed_out", None, 1, {}, admin=True, final=True, sent=True)
        self.assertEqual(text, {"tone": "sent", "words": "Sent", "detail": "Check the bowl to be sure."})

    def test_one_that_may_not_have_reached_petkit_stays_not_confirmed(self):
        text = views.words("feed", "timed_out", None, 1, {}, admin=True, final=True)
        self.assertEqual((text["tone"], text["words"]), ("warn", "Not confirmed"))

    def test_a_missing_hub_feed_state_is_logged_once(self):
        views._hub_said.clear()
        err = ap.HubError("no", code="not_found")
        with mock.patch.object(ap.client, "open_commands", side_effect=err), \
                self.assertLogs("petkit.ui.views", logging.INFO) as logs:
            for _ in range(5):
                self.assertTrue(views._hub("k1")["error"])
        self.assertEqual(sum("Hub feed state unavailable" in line for line in logs.output), 1)


class MatchWindowTests(SimpleTestCase):
    """The log keeps whole minutes: a record in the send's own minute is the feed's."""

    def test_the_same_minute_as_the_send_matches(self):
        from petkit.connector import worker

        sent = at(16, 16).timestamp() + 45  # 4:16:45 pm; the log says 16:16
        item = {"record_id": None, "portions": 1, "sent_at": sent, "before": frozenset()}
        row = {"date": DAY, "time": "16:16", "source": "Remote", "outcome": domain.DISPENSED, "portions": 1,
               "name": "Feeding", "record_id": "mi-remote"}
        self.assertIs(worker._match(item, [row], PT, set()), row)
        self.assertIsNone(worker._match(item, [row], PT, {history.row_key(row)}))
        self.assertEqual(worker.MEASURED_SKEW_S, 0)

    def test_a_record_a_minute_before_the_send_is_never_the_feeds(self):
        from petkit.connector import worker

        sent = at(16, 16).timestamp()  # 4:16:00 pm exactly
        item = {"record_id": None, "portions": 1, "sent_at": sent, "before": frozenset()}
        row = {"date": DAY, "time": "16:15", "source": "Remote", "outcome": domain.DISPENSED, "portions": 1,
               "name": "Feeding", "record_id": "phone"}
        self.assertIsNone(worker._match(item, [row], PT, set()))

    def test_two_same_amount_records_at_once_take_the_first(self):
        from petkit.connector import worker

        item = {"record_id": None, "portions": 1, "sent_at": at(16, 16).timestamp(), "before": frozenset()}
        ours = {"date": DAY, "time": "16:16", "source": "Remote", "outcome": domain.DISPENSED, "portions": 1,
                "name": "Feeding", "record_id": "bdh"}
        phone = {**ours, "time": "16:17", "record_id": "phone"}
        self.assertIs(worker._match(item, [phone, ours], PT, set()), ours)

    def test_a_different_amount_phone_feed_leaves_ours_matched(self):
        from petkit.connector import worker

        item = {"record_id": None, "portions": 1, "sent_at": at(16, 16).timestamp(), "before": frozenset()}
        ours = {"date": DAY, "time": "16:16", "source": "Remote", "outcome": domain.DISPENSED, "portions": 1,
                "name": "Feeding", "record_id": "bdh"}
        phone = {**ours, "time": "16:17", "record_id": "phone", "portions": 2}
        self.assertIs(worker._match(item, [phone, ours], PT, set()), ours)
