"""The PetKit connector against the SDK's fake hub, through the runtime's real signed execute endpoint.

PetKit's cloud is replaced by ``FakeCloud`` (feeder state, feed log, plan),
which reports every vendor read and write to a ``VendorDouble``: a write
without a passed ``ap.preflight`` fails the test. The real ``cloud.Bridge``
event-loop thread carries each call, as in the container.
"""

import ast
import asyncio
import tempfile
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import mock, skipUnless
from zoneinfo import ZoneInfo

import aiohttp
from aiohttp import web
from bdh_sdk import appliances as ap
from bdh_sdk.runtime import commands
from bdh_sdk.testing import (
    ExecuteHarness,
    FakeAppliances,
    VendorDouble,
    assert_plugin_importable,
)
from django.test import SimpleTestCase
from pypetkitapi.command import (
    FeederCommand,
    get_endpoint_manual_feed,
    get_endpoint_save_feed,
)
from pypetkitapi.const import DEVICES_FEEDER, PetkitEndpoint
from pypetkitapi.containers import Device, SessionInfo
from pypetkitapi.feeder_container import Feeder, FeederRecord, FeedPlan

from petkit.connector import (
    cloud,
    contract,
    domain,
    gate,
    history,
    reads,
    snapshot,
    worker,
    write,
)
from petkit.connector.errors import AppError
from petkit.plugin import spec

PACKAGE = Path(__file__).resolve().parents[1]
REAL_FEED, REAL_SAVE_PLAN = cloud.feed, cloud.save_plan
CREDENTIALS = ("fixture@example.invalid", "private-account-password", "US")
ZONE = ZoneInfo("America/Los_Angeles")
# What a saved schedule edit reads as: PetKit's own word is `confirmed` on SDK 0.67, else dispatched.
SAVED = "confirmed" if hasattr(ap, "Confirmed") else "dispatched"


def plan():
    return [{"repeats": day, "suspended": 0, "totalAmount": 20, "count": 1,
             "items": [{"id": 28800, "time": 28800, "name": "Breakfast", "amount": 20,
                        "petAmount": [], "deviceId": 123, "deviceType": 4}]}
            for day in range(1, 8)]


def record(record_id, seconds, amount=10, src=3, dispensed=True, day=None):
    item = {"id": record_id, "name": "Extra", "time": seconds, "amount": amount, "src": src}
    if dispensed:
        item["state"] = {"errCode": 0, "result": 0, "realAmount": amount}
    return day or datetime.now(ZONE).strftime("%Y%m%d"), item


class FakeCloud:
    """PetKit's cloud for one D4 feeder: what ``cloud.read`` / ``feed`` / ``save_plan`` see."""

    def __init__(self, vendor):
        self.vendor = vendor
        self.model = "d4"
        self.sn = "private-serial"
        self.device_id = 123
        self.name = "Kitchen feeder"
        self.state = {}
        self.records = [record("old1", 30000, day="20261130")]
        self.days = plan()
        self.feed_answer = "f1"  # the record id PetKit answers with (None: no id)
        self.dispense = True  # a sent feed shows up in the log as dispensed
        self.fail_feed = None
        self.feeds = []
        self.saves = []
        self.plan_ack = True  # PetKit answered the plan save with its "success"

    def entries(self):
        raw = {"feedDailyList": [dict(d) for d in self.days], "userId": "private-user-id"}
        return [{"public": domain.describe(self.feeder(), raw), "plan": raw}]

    def feeder(self):
        blocks = {}
        for day, item in self.records:
            blocks.setdefault(day, []).append(item)
        return Feeder(
            id=self.device_id, name=self.name, firmware="1", hardware=1, sn=self.sn,
            secret="private-device-secret", locale="America/Los_Angeles",
            state={"pim": 1, "overall": 0, "food": 1, "feeding": 0, "desiccantLeftDays": 24, **self.state},
            device_nfo=Device(createdAt=0, deviceId=self.device_id, deviceName=self.name,
                              deviceType=self.model, groupId=1, type=4, typeCode=0, uniqueId="private-unique"),
            feed_plan=FeedPlan(feedDailyList=self.days),
            device_records=FeederRecord(feed=[{"day": int(d), "items": items} for d, items in blocks.items()]),
        )

    async def read(self, client):
        self.vendor.read("devices")
        return self.entries()

    async def feed(self, client, device_id, amount, send):
        await send.open()  # the real gate's check; the transport tests below run the real request too
        self.vendor.write("feed", amount)
        self.feeds.append((device_id, amount))
        if self.fail_feed is not None:
            raise self.fail_feed
        if self.dispense:
            if self.feed_answer is None:
                # As the MI Fresh Element Solo (2026-12-10): no id in the answer; the log's own record
                # (with an id of its own) is a remote feed with no name, at the feeder's current minute.
                at = datetime.now(ZONE)
                day, item = record(f"log{len(self.feeds)}", at.hour * 3600 + at.minute * 60, amount)
                item["name"] = None
                self.records.append((day, item))
            else:
                self.records.append(record(self.feed_answer, 30000 + 60 * len(self.feeds), amount))
        return self.feed_answer

    async def save_plan(self, client, device_id, days, send):
        await send.open()
        self.vendor.write("plan", days)
        self.saves.append(days)
        self.days = days
        return self.plan_ack


class ConnectorCase(SimpleTestCase):
    """A connected D4 feeder: proposed by ``sync_once``, connected by an admin, reported once."""

    def setUp(self):
        self.vendor = VendorDouble()
        self.cloud = FakeCloud(self.vendor)
        self.clock = [0.0]
        self.gate = gate.Gate(Path(tempfile.mkdtemp(prefix="petkit-gate-")) / "gate.sqlite3",
                              clock=lambda: self.clock[0])
        self.gate.left("init")  # the store's creation starts its 2-minute floor
        self.clock[0] = 10_000.0
        bridge = cloud.Bridge()
        bridge._connect = mock.AsyncMock(return_value=SimpleNamespace())
        for target, attr, value in (
            (cloud, "bridge", bridge), (cloud, "credentials", lambda: CREDENTIALS),
            (cloud, "read", self.cloud.read), (cloud, "feed", self.cloud.feed),
            (cloud, "save_plan", self.cloud.save_plan), (gate, "gate", self.gate),
            (history, "store", history.History(Path(tempfile.mkdtemp(prefix="petkit-hist-")) / "h.sqlite3")),
        ):
            patcher = mock.patch.object(target, attr, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        worker._claimed.clear()
        self.addCleanup(worker._claimed.clear)
        bridge.call(lambda client: _noop(), CREDENTIALS)  # start the bridge loop outside any test timing
        self.addCleanup(bridge._loop.call_soon_threadsafe, bridge._loop.stop)
        snapshot.clear()
        worker._said.clear()
        worker._pending.clear()
        self.addCleanup(worker._pending.clear)
        self.hub = FakeAppliances("petkit")
        self.harness = ExecuteHarness(spec, self.hub, vendor=self.vendor)
        self.addCleanup(self.harness.close)
        self.account = cloud.account_hash(CREDENTIALS)
        self.local_id = reads.local_id(self.account, {"id": "123", "sn": "private-serial"})

    def connect(self):
        self.assertEqual(worker.sync_once(), [])
        self.key = self.hub.connect(self.local_id, "kitchen_feeder")
        self.assertEqual(worker.sync_once(), [self.key])
        return self.key

    def share_feed(self):
        self.hub.share(self.key)
        self.hub.appliances[self.key]["guests_can"] = ("feed",)

    def feed(self, portions=1, principal="admin"):
        return self.hub.confirm(self.key, "feed", portions, principal=principal)

    def state(self, res):
        out = self.hub.status(res["command_id"])
        return out.state, out.reason


async def _noop():
    return None


class ProposalTests(ConnectorCase):
    def test_plugin_imports_cleanly(self):
        assert_plugin_importable("petkit.plugin")

    def test_feeders_are_proposed_until_an_admin_connects_them(self):
        self.assertEqual(worker.sync_once(), [])
        proposal = self.hub.proposals[("petkit", self.local_id)]
        self.assertEqual((proposal["type"], proposal.get("extends")), ("pet_feeder/1", contract.ID))
        self.assertEqual(self.hub.reports, [])  # nothing reported, described or signalled yet
        self.assertEqual(reads.status()["feeders"][0]["hub"], "proposed")

    def test_a_connected_feeder_is_reported_and_described_once(self):
        key = self.connect()
        values = self.hub.appliances[key]["values"]
        self.assertIs(values["online"], True)
        self.assertEqual(values["petkit_desiccant_days"], 24)
        self.assertEqual(self.hub.appliances[key]["descriptor"], {"feed": {"max": 5}})
        worker.sync_once()
        self.assertEqual(sum(1 for r in self.hub.reports if r["op"] == "describe"), 1)

    def test_the_local_id_pins_the_account_and_serial_but_never_the_email(self):
        self.assertNotIn("fixture", self.local_id)
        self.assertEqual(reads.parse_local_id(self.local_id), (self.account, "123", "privateserial"))

    def test_signals_follow_the_feeder_and_are_sent_on_change_only(self):
        # The first poll after a (re)start clears what an earlier process may have left raised.
        key = self.connect()
        self.cloud.state = {"pim": 0}
        worker.sync_once()
        worker.sync_once()
        offline = [r for r in self.hub.reports if r["op"] == "signal" and r["signal"]["code"] == "offline"]
        self.assertEqual([r["signal"]["active"] for r in offline], [False, True])
        self.cloud.state = {}
        worker.sync_once()
        offline = [r for r in self.hub.reports if r["op"] == "signal" and r["signal"]["code"] == "offline"]
        self.assertEqual([r["signal"]["active"] for r in offline], [False, True, False])
        self.assertTrue(all(r["key"] == key for r in offline))

    def test_a_failed_sign_in_raises_login_expired_for_known_feeders(self):
        key = self.connect()

        async def refused(client):
            raise cloud.AuthenticationError("PetKit sign-in failed.")

        with mock.patch.object(cloud, "read", refused):
            self.assertEqual(worker.sync_once(), [])
        login = [r for r in self.hub.reports if r["op"] == "signal" and r["signal"]["code"] == "login_expired"]
        self.assertEqual([(r["key"], r["signal"]["active"]) for r in login], [(key, False), (key, True)])

    def test_the_poll_starts_only_in_its_own_container(self):
        with mock.patch.dict("os.environ", {"BDH_APP_ID": "someone_else"}):
            self.assertFalse(worker.should_start())
            self.assertIsNone(worker.start())


class FeedTests(ConnectorCase):
    def setUp(self):
        super().setUp()
        self.connect()

    def test_a_feed_is_one_write_and_fed_only_on_its_own_record(self):
        res = self.feed(2)
        self.assertEqual(self.state(res), ("dispatched", None))
        self.assertEqual(self.cloud.feeds, [("123", 20)])
        self.assertEqual(self.hub.writes_permitted(res["command_id"]), 1)
        self.assertEqual(self.gate.last_portions("123"), 2)
        worker.sync_once()
        self.assertEqual(self.state(res), ("observed", None))
        self.assertEqual(self.hub.appliances[self.key]["values"]["last_fed_portions"], 2)

    def test_a_same_amount_feed_from_elsewhere_never_counts(self):
        # Negative control: PetKit answers "f1", but the only new dispensed record is another
        # one of the same amount (the PetKit app, the button). That is never "Fed".
        self.cloud.feed_answer = "f1"
        self.cloud.dispense = False
        res = self.feed(1)
        self.cloud.records.append(record("elsewhere", 30100, 10))
        worker.sync_once()
        self.assertEqual(self.state(res), ("dispatched", None))
        self.assertFalse(any(r.get("command_id") for r in self.hub.reports if r["op"] == "report"))
        self.hub.advance(400)
        self.assertEqual(self.state(res), ("timed_out", None))

    def test_a_feed_without_a_record_id_is_fed_by_its_own_new_remote_record(self):
        # The MI Fresh Element Solo answers a manual feed with nothing (live, 2026-12-10 4:16 pm): its
        # own log record, remote and of the amount sent, is what makes it "Fed".
        self.cloud.feed_answer = None
        res = self.feed(2)
        self.assertEqual(self.state(res), ("dispatched", None))
        self.assertTrue(self.gate.in_flight("123"))
        worker.sync_once()
        self.assertEqual(self.state(res), ("observed", None))
        self.assertEqual(self.hub.appliances[self.key]["values"]["last_fed_portions"], 2)
        self.assertFalse(self.gate.in_flight("123"))  # settled: the feeder is free at once
        self.assertEqual(worker.pending(), {})

    def test_a_feed_without_a_record_id_never_takes_a_record_that_isnt_its_own(self):
        # Negative controls, one at a time: each new record differs from the sent feed in one way.
        now = datetime.now(ZONE)
        at = now.hour * 3600 + now.minute * 60
        cases = {
            "other amount": {"seconds": at, "amount": 30},
            "schedule": {"seconds": at, "src": 1},
            "feeder button": {"seconds": at, "src": 4},
            "before the send": {"seconds": max(0, at - 600)},
            "not dispensed": {"seconds": at, "dispensed": False},
        }
        for name, kw in cases.items():
            with self.subTest(name):
                self.setUp()
                self.cloud.feed_answer, self.cloud.dispense = None, False
                res = self.feed(2)
                kw.setdefault("amount", 20)
                self.cloud.records.append(record(f"x-{name}", **kw))
                worker.sync_once()
                self.assertEqual(self.state(res), ("dispatched", None))
                self.assertFalse(any(r.get("command_id") for r in self.hub.reports if r["op"] == "report"))
                self.assertTrue(self.gate.in_flight("123"))  # held until the window: never a double feed

    def test_a_record_already_in_the_log_at_the_send_is_never_the_feeds(self):
        now = datetime.now(ZONE)
        self.cloud.records.append(record("earlier", now.hour * 3600 + now.minute * 60, 20))
        worker.sync_once()
        self.cloud.feed_answer, self.cloud.dispense = None, False
        res = self.feed(2)
        worker.sync_once()
        self.assertEqual(self.state(res), ("dispatched", None))

    def test_a_record_one_feed_matched_is_never_matched_to_the_next(self):
        self.cloud.feed_answer = None
        first = self.feed(2)
        worker.sync_once()
        self.assertEqual(self.state(first), ("observed", None))
        self.cloud.dispense = False
        self.clock[0] += 300  # past base feed's two-minute floor
        self.hub.advance(300)
        # PetKit's log lags: the read before the second feed doesn't show the first one's record yet.
        with mock.patch.object(write, "history", SimpleNamespace(row_key=lambda row: "lagged")):
            second = self.feed(2)
        self.assertEqual(self.state(second), ("dispatched", None))
        found, real = [], worker._match

        def match(*args):
            found.append(real(*args))
            return found[-1]

        # (The fake hub's clock ran ahead for its rate floor, so check the match itself, not the hub.)
        with mock.patch.object(worker, "_match", match):
            worker.sync_once()
        self.assertEqual(found, [None])
        self.assertEqual(self.state(second), ("dispatched", None))

    def test_the_poll_is_fast_while_a_feed_waits(self):
        self.assertLessEqual(worker.FAST_POLL_S, 10)
        self.assertGreaterEqual(worker.FAST_POLL_S, 5)

    def test_the_page_keeps_past_days_after_petkits_log_moves_on(self):
        # PetKit's log covers only the feeder's today: yesterday's rows must come from the app's own store.
        yesterday = (datetime.now(ZONE) - timedelta(days=1)).strftime("%Y%m%d")
        self.cloud.records = [record("y1", 30000, day=yesterday)]
        worker.sync_once()
        self.cloud.records = [record("t1", 30000)]  # the next day's read: yesterday is gone from PetKit
        worker.sync_once()
        shown = {(row["date"], row["record_id"]) for row in reads.status()["feeders"][0]["history"]}
        self.assertIn((yesterday, "y1"), shown)
        self.assertEqual(len([r for r in shown if r[1] == "t1"]), 1)
        worker.sync_once()  # read again: still one row each
        rows = reads.status()["feeders"][0]["history"]
        self.assertEqual(sorted(r["record_id"] for r in rows), ["t1", "y1"])

    def test_the_same_record_id_on_different_days_keeps_both_rows(self):
        # Live MI, 2026-12-11: PetKit's ids are per day, and today's planned Dinner (s62520) took the
        # place of yesterday's dispensed one. Both days' rows stay, through every read.
        today = datetime.now(ZONE).strftime("%Y%m%d")
        yesterday = (datetime.now(ZONE) - timedelta(days=1)).strftime("%Y%m%d")
        self.cloud.records = [record("s62520", 62520, src=1, day=yesterday)]
        worker.sync_once()
        self.cloud.records = [record("s62520", 62520, src=1, dispensed=False)]
        worker.sync_once()
        worker.sync_once()
        rows = reads.status()["feeders"][0]["history"]
        self.assertEqual(sorted((r["date"], r["record_id"]) for r in rows),
                         [(yesterday, "s62520"), (today, "s62520")])

    def test_a_feeds_record_id_on_another_day_is_never_its_record(self):
        # PetKit answers "f1"; yesterday's log (kept by the app) has an "f1" too (ids repeat by time of
        # day). That one is never this feed's: only today's own "f1" makes it Fed.
        yesterday = (datetime.now(ZONE) - timedelta(days=1)).strftime("%Y%m%d")
        self.cloud.records = [record("f1", 30060, 20, day=yesterday)]
        worker.sync_once()
        self.cloud.records, self.cloud.dispense = [], False
        res = self.feed(2)
        worker.sync_once()
        self.assertEqual(self.state(res), ("dispatched", None))
        self.assertTrue(self.gate.in_flight("123"))
        self.cloud.records.append(record("f1", 30060, 20))
        worker.sync_once()
        self.assertEqual(self.state(res), ("observed", None))

    def test_a_feed_with_no_id_takes_todays_record_even_if_yesterdays_was_claimed_under_its_id(self):
        # The MI feeder answers no id; its log record "log1" today is the feed's, though a feed
        # yesterday was matched to that day's "log1" (the claims outlive the day).
        yesterday = (datetime.now(ZONE) - timedelta(days=1)).strftime("%Y%m%d")
        worker._claimed.setdefault("123", {})[history.row_key({"date": yesterday, "record_id": "log1"})] = -1
        self.cloud.feed_answer = None
        res = self.feed(2)  # the fake logs it today as "log1"
        worker.sync_once()
        self.assertEqual(self.state(res), ("observed", None))

    def test_a_feeder_that_cant_feed_refuses_without_writing_and_gives_the_cooldown_back(self):
        cases = (
            ({"pim": 0}, "d4", "offline"),
            ({"feeding": 1}, "d4", "busy"),
            ({"errorCode": "E7", "errorMsg": "jam"}, "d4", "device_refused"),
            ({}, "d3", "device_refused"),
        )
        for state, model, reason in cases:
            with self.subTest(reason=reason, model=model, state=state):
                self.cloud.state, self.cloud.model = state, model
                res = self.feed(1)
                self.assertEqual(self.state(res), ("refused", reason))
                self.assertEqual(self.vendor.writes, [])
                self.assertEqual(self.gate.left("123"), 0)
        self.cloud.state, self.cloud.model = {}, "d4"
        res = self.feed(1)  # and the next one goes straight through
        self.assertEqual(self.state(res), ("dispatched", None))

    def test_the_cooldown_holds_across_principals_even_when_the_hub_allows_it(self):
        self.share_feed()
        first = self.feed(1, principal="admin")
        self.assertEqual(self.state(first), ("dispatched", None))
        self.hub.advance(130)  # the hub's own interval has passed; the feeder's hasn't
        self.clock[0] += 60
        second = self.feed(1, principal="guest")
        self.assertEqual(self.state(second), ("refused", "busy"))
        self.assertEqual(len(self.vendor.writes), 1)
        self.clock[0] += 61
        self.hub.advance(130)
        worker.sync_once()  # 0.4: the first feed's own record settles its in-flight lock
        third = self.feed(1, principal="guest")
        self.assertEqual(self.state(third), ("dispatched", None))

    def test_an_uncertain_send_keeps_the_cooldown(self):
        self.cloud.fail_feed = TimeoutError()
        self.harness.strict = False  # the runtime logs the exception and answers uncertain
        res = self.feed(1)
        self.assertNotIn(self.state(res)[0], ("refused", "observed"))
        self.assertEqual(len(self.vendor.writes), 1)
        self.assertEqual(self.vendor.violations, [])
        self.assertGreater(self.gate.left("123"), 0)
        self.cloud.fail_feed = None
        self.hub.advance(130)
        again = self.feed(1)
        self.assertEqual(self.state(again), ("refused", "busy"))
        self.assertEqual(len(self.vendor.writes), 1)

    def test_a_second_attempt_never_writes_again(self):
        self.hub.auto_dispatch = False
        res = self.feed(1)
        self.hub.dispatch(res["command_id"])
        ref = self.hub.appliances[self.key]["ref"]
        # The runtime's own claim store answers a repeat from the first attempt.
        self.assertEqual(self.harness.send(ref, self.hub.begin(res["command_id"], force=True))["result"],
                         "accepted")
        # With that store lost and the cooldown over, the hub's permit refuses it, and the
        # claim is given back. (0.4: past the observe window too, so the in-flight lock is over.)
        self.clock[0] = self.hub.now() + 10_000
        with mock.patch.object(commands, "_store",
                               commands.ClaimStore(Path(self.harness._dir) / "lost.sqlite")):
            answer = self.harness.send(ref, self.hub.begin(res["command_id"], force=True))
        self.assertEqual(answer.get("reason"), "already_permitted")
        self.assertEqual(len(self.vendor.writes), 1)
        self.assertEqual(self.gate.left("123"), 0)

    def test_write_without_preflight_fails_the_test(self):
        # Negative control: if execute skipped the permit, these tests must notice.
        with mock.patch.object(ap, "preflight", return_value=None), self.assertRaises(AssertionError) as caught:
            self.feed(1)
        self.assertIn("without a passed ap.preflight", str(caught.exception))

    def test_a_refused_permit_sends_nothing_and_gives_the_cooldown_back(self):
        self.hub.on_preflight = lambda payload: self.hub.bump_epoch(self.key)
        res = self.feed(1)
        self.assertEqual(self.state(res), ("refused", "authority_changed"))
        self.assertEqual(self.vendor.writes, [])
        self.assertEqual(self.gate.left("123"), 0)

    def test_a_changed_account_or_feeder_is_refused_before_any_write(self):
        with self.subTest("another account"):
            with mock.patch.object(cloud, "credentials", lambda: ("other@example.invalid", "pw", "US")):
                res = self.feed(1)
            self.assertEqual(self.state(res), ("refused", "connector_changed"))
            self.assertEqual(self.vendor.reads, 0 + self._sync_reads)
        with self.subTest("signed out"):
            with mock.patch.object(cloud, "credentials", lambda: ("", "", "US")):
                res = self.feed(1)
            self.assertEqual(self.state(res), ("refused", "connector_changed"))
        with self.subTest("the feeder was swapped"):
            self.cloud.sn = "another-serial"
            res = self.feed(1)
            self.assertEqual(self.state(res), ("refused", "connector_changed"))
        with self.subTest("the feeder left the account"):
            self.cloud.sn, self.cloud.device_id = "private-serial", 456
            res = self.feed(1)
            self.assertEqual(self.state(res), ("refused", "connector_changed"))
        self.assertEqual(self.vendor.writes, [])
        self.assertEqual(self.gate.left("123"), 0)

    def at_write(self, *, second):
        """``cloud.credentials`` answers as saved at the first look; ``second()`` is the look at the write."""
        calls = []

        def credentials():
            calls.append(1)
            return CREDENTIALS if len(calls) == 1 else second()

        patcher = mock.patch.object(cloud, "credentials", credentials)
        patcher.start()
        self.addCleanup(patcher.stop)
        return calls

    def assert_not_sent_after_the_permit(self, res):
        self.assertNotIn(self.state(res)[0], ("refused", "dispatched", "observed"))  # no answer: uncertain
        self.assertEqual(self.vendor.writes, [])
        self.assertEqual(self.hub.writes_permitted(res["command_id"]), 1)
        self.assertEqual(self.gate.left("123"), 0)  # nothing went out: the cooldown is given back

    def test_an_account_change_while_the_hub_answers_sends_nothing(self):
        calls = self.at_write(second=lambda: ("other@example.invalid", "pw", "US"))
        res = self.feed(1)
        self.assertEqual(len(calls), 2)
        self.assert_not_sent_after_the_permit(res)

    def test_signed_out_or_unreadable_at_the_write_sends_nothing(self):
        def unreadable():
            raise AppError("the hub didn't answer")

        for name, second in (("signed out", lambda: ("", "", "US")), ("unreadable", unreadable)):
            with self.subTest(name):
                self.at_write(second=second)
                res = self.feed(1)
                self.assert_not_sent_after_the_permit(res)
                self.hub.advance(130)

    def test_a_new_password_for_the_same_account_still_feeds(self):
        self.at_write(second=lambda: (CREDENTIALS[0], "new-password", CREDENTIALS[2]))
        res = self.feed(1)
        self.assertEqual(self.state(res), ("dispatched", None))
        self.assertEqual(len(self.vendor.writes), 1)

    def test_the_send_by_time_is_checked_at_the_write_itself(self):
        late = mock.patch.object(ap, "_clock", lambda: 4e12)
        self.addCleanup(mock.patch.stopall)

        def second():
            late.start()  # time passes after the permit, before the write
            return CREDENTIALS

        self.at_write(second=second)
        res = self.feed(1)
        late.stop()
        self.assertEqual(self.vendor.writes, [])
        self.assertEqual(self.gate.left("123"), 0)
        self.assertNotIn(self.state(res)[0], ("dispatched", "observed"))

    def test_a_schedule_save_checks_the_account_at_the_write_too(self):
        self.at_write(second=lambda: ("other@example.invalid", "pw", "US"))
        res = self.hub.confirm(self.key, "petkit_schedule_edit", {
            "change": {"operation": "pause", "day": 1, "paused": True}, "revision": domain.revision(plan())})
        self.assertEqual(self.cloud.saves, [])
        self.assertEqual(self.vendor.writes, [])
        self.assertNotIn(self.state(res)[0], ("refused", "dispatched", "observed"))

    @property
    def _sync_reads(self):
        return 2  # the two polls in connect()

    def test_more_than_the_feeder_takes_is_refused_by_the_hub_and_the_connector(self):
        res = self.feed(6)  # within pet_feeder/1's 10, above the feeder's described 5
        self.assertEqual(res["state"], "refused")
        self.assertEqual(self.vendor.writes, [])
        for bad in (6, 0, "1", True, 1.0):
            with self.subTest(value=bad):
                answer = write.execute(SimpleNamespace(local_id=self.local_id, key=self.key),
                                         SimpleNamespace(control="feed", value=bad))
                self.assertEqual(answer.reason, "invalid_value")
        self.assertEqual(self.vendor.reads, self._sync_reads)

    def test_two_feeds_at_once_claim_the_cooldown_once(self):
        start = threading.Barrier(8)
        won = []

        def claim():
            start.wait()
            won.append(self.gate.claim("123"))

        threads = [threading.Thread(target=claim) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sum(1 for w in won if w is not None), 1)


class LoopbackPetKit:
    """PetKit's API on 127.0.0.1, on its own loop: records every request; answers writes as told."""

    def __init__(self):
        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self.loop.run_forever, name="loopback-petkit", daemon=True).start()
        self.hits = []
        self.delay = 0.0
        self.redirect = None  # 307 or 308: answer every write with that redirect
        self.plan_reply = lambda: web.json_response({"result": "success"})  # the plan save's answer
        self.url = self._run(self._start())

    def _run(self, coro):
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(10)

    async def _start(self):
        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", self._handle)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        return f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}/latest/"

    async def _handle(self, request):
        self.hits.append((request.method, request.path))
        if request.path.endswith("/moved"):
            return web.json_response({"result": "moved"})
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.redirect:
            return web.Response(status=self.redirect, headers={"Location": "/latest/moved"})
        if request.path.endswith("/" + PetkitEndpoint.SAVE_FEED):
            return self.plan_reply()
        return web.json_response({"result": "f1"})

    def posts(self):
        return [path for method, path in self.hits if method == "POST"]

    def close(self):
        self._run(self.runner.cleanup())
        self.loop.call_soon_threadsafe(self.loop.stop)


def _live_session():
    now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f%z")
    return SessionInfo(id="loopback-session", userId="u", expiresIn=86400, createdAt=now)


class TransportTests(ConnectorCase):
    """Feed and schedule through the real ``cloud.feed``/``save_plan``, the real client and
    ``SingleAttemptRequest`` with its send gate, and aiohttp, to a loopback PetKit."""

    FEED_PATH = "/latest/d4/" + PetkitEndpoint.MANUAL_FEED_NEW
    PLAN_PATH = "/latest/d4/" + PetkitEndpoint.SAVE_FEED

    def setUp(self):
        super().setUp()
        self.connect()
        for name, real in (("feed", REAL_FEED), ("save_plan", REAL_SAVE_PLAN)):
            patcher = mock.patch.object(cloud, name, real)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.server = LoopbackPetKit()
        self.addCleanup(self.server.close)
        self.release = threading.Event()
        self.addCleanup(self.release.set)

        async def make():
            client = cloud.make_client(CREDENTIALS, aiohttp.ClientSession(), "America/Los_Angeles")
            client.req.base_url = self.server.url
            client._session = _live_session()
            client.petkit_entities = {123: self.cloud.feeder()}
            return client

        self.client = self.on_bridge(make())
        self.addCleanup(lambda: self.on_bridge(self.client.req.session.close()))
        cloud.bridge._connect = mock.AsyncMock(return_value=self.client)

    def on_bridge(self, coro):
        return asyncio.run_coroutine_threadsafe(coro, cloud.bridge._loop).result(10)

    def send(self, control):
        if control == "feed":
            return self.feed(2)
        return self.hub.confirm(self.key, "petkit_schedule_edit", {
            "change": {"operation": "pause", "day": 1, "paused": True}, "revision": domain.revision(plan())})

    def path(self, control):
        return self.FEED_PATH if control == "feed" else self.PLAN_PATH

    def relogin(self, during):
        """The session has expired: the real ``validate_session`` signs in again, slowly, inside the write."""
        calls = []

        async def login(valid_code=None):
            calls.append(1)
            await asyncio.sleep(0.05)
            during()
            self.client._session = _live_session()

        self.client._session = None
        patcher = mock.patch.object(self.client, "login", login)
        patcher.start()
        self.addCleanup(patcher.stop)
        return calls

    def assert_uncertain(self, res):
        self.assertNotIn(self.state(res)[0], ("refused", "dispatched", "observed"))

    def test_a_feed_and_a_schedule_save_each_post_once(self):
        # Positive control for everything below: the real path reaches the loopback PetKit.
        res = self.feed(2)
        self.assertEqual(self.state(res), ("dispatched", None))
        self.assertEqual(self.server.posts(), [self.FEED_PATH])
        self.assertGreater(self.gate.left("123"), 0)
        res = self.send("schedule")
        self.assertEqual(self.state(res)[0], SAVED)
        self.assertEqual(self.server.posts(), [self.FEED_PATH, self.PLAN_PATH])

    def test_a_relogin_inside_the_write_still_posts_once_when_nothing_changed(self):
        # Negative control: the slow relogin alone doesn't stop the write; only a failed check does.
        calls = self.relogin(lambda: None)
        res = self.feed(2)
        self.assertEqual(calls, [1])
        self.assertEqual(self.state(res), ("dispatched", None))
        self.assertEqual(self.server.posts(), [self.FEED_PATH])

    def test_a_relogin_that_crosses_send_by_or_the_account_change_sends_nothing(self):
        late = mock.patch.object(ap, "_clock", lambda: 4e12)
        other = mock.patch.object(cloud, "credentials", lambda: ("other@example.invalid", "pw", "US"))
        for control in ("feed", "schedule"):
            for cause, patcher in (("send_by passes", late), ("the account changes", other)):
                with self.subTest(control=control, cause=cause):
                    calls = self.relogin(patcher.start)
                    try:
                        res = self.send(control)
                    finally:
                        patcher.stop()
                    self.assertEqual(calls, [1])  # the relogin ran, inside the write's window
                    self.assertEqual(self.server.posts(), [])
                    self.assert_uncertain(res)
                    self.assertEqual(self.gate.left("123"), 0)
                    self.assertEqual(self.hub.writes_permitted(res["command_id"]), 1)
                    self.hub.advance(130)

    def test_an_outer_timeout_during_the_account_read_gives_the_cooldown_back(self):
        calls = []

        def credentials():
            calls.append(1)
            if len(calls) > 1:  # the send gate's read, after the permit
                self.release.wait(5)
            return CREDENTIALS

        with mock.patch.object(cloud, "credentials", credentials), \
                mock.patch.object(cloud.bridge, "timeout", 0.5):
            res = self.feed(2)
        self.release.set()
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.server.posts(), [])
        self.assert_uncertain(res)
        self.assertEqual(self.hub.writes_permitted(res["command_id"]), 1)
        self.assertEqual(self.gate.left("123"), 0)

    def test_an_outer_timeout_after_the_post_started_keeps_the_cooldown(self):
        self.server.delay = 2.0
        self.harness.strict = False  # the runtime logs the exception and answers uncertain
        with mock.patch.object(cloud.bridge, "timeout", 0.5):
            res = self.feed(2)
        self.assertEqual(self.server.posts(), [self.FEED_PATH])
        self.assert_uncertain(res)
        self.assertGreater(self.gate.left("123"), 0)

    def test_a_redirected_write_is_posted_once_and_ends_uncertain(self):
        self.harness.strict = False
        for status in (307, 308):
            for control in ("feed", "schedule"):
                with self.subTest(status=status, control=control):
                    self.server.hits.clear()
                    self.server.redirect = status
                    res = self.send(control)
                    self.assertEqual(self.server.posts(), [self.path(control)])
                    self.assert_uncertain(res)
                    if control == "feed":
                        self.assertGreater(self.gate.left("123"), 0)
                        # 0.4: an uncertain feed holds the in-flight lock to its observe window (on the
                        # hub's clock); move the gate's test clock past it for the next case.
                        self.clock[0] = self.hub.now() + 10_000
                    self.clock[0] += 200
                    self.hub.advance(130)

    def test_an_ambiguous_plan_answer_is_posted_once_and_never_confirmed(self):
        # pypetkitapi 1.31.1 turns each of these 200s into True; only the reply itself tells.
        replies = {
            "a non-JSON body": lambda: web.Response(text="OK", content_type="text/html"),
            "a JSON null result": lambda: web.json_response({"result": None}),
            "a JSON true result": lambda: web.json_response({"result": True}),
            "another JSON word": lambda: web.json_response({"result": "f1"}),
            "success as text, not JSON": lambda: web.Response(text="success", content_type="text/plain"),
        }
        for label, reply in replies.items():
            with self.subTest(reply=label):
                self.server.hits.clear()
                self.server.plan_reply = reply
                res = self.send("schedule")
                self.assertEqual(self.server.posts(), [self.PLAN_PATH])  # exactly one POST, no retry
                self.assertEqual(self.state(res)[0], "dispatched")
                self.assertNotEqual(self.hub.status(res["command_id"]).state, "confirmed")
                self.hub.advance(600)
                self.hub.sweep()  # the hub's confirm window runs out
                got = self.hub.status(res["command_id"])
                self.assertEqual(got.state, "dispatched")
                if hasattr(ap, "Confirmed"):
                    self.assertTrue(got.final)  # SDK 0.67: a final Sent, not "Not confirmed"

    def test_a_success_plan_answer_is_confirmed(self):
        # Positive control for the test above: PetKit's JSON "success" is the acknowledgment.
        res = self.send("schedule")
        self.assertEqual(self.server.posts(), [self.PLAN_PATH])
        self.assertEqual(self.state(res)[0], SAVED)

    def test_the_loopback_would_see_a_followed_redirect(self):
        # Negative control: aiohttp's default follows a 307 and POSTs again, which the test would catch.
        self.server.redirect = 307

        async def post():
            async with aiohttp.ClientSession() as session, session.post(self.server.url + "d4/x", data={"a": 1}):
                pass

        self.on_bridge(post())
        self.assertEqual(self.server.posts(), ["/latest/d4/x", "/latest/moved"])

    def test_a_write_outside_a_send_gate_never_leaves(self):
        with self.assertRaises(cloud.NotSent):
            self.on_bridge(self.client.send_api_request(123, FeederCommand.MANUAL_FEED, {"amount": 10}))
        self.assertEqual(self.server.posts(), [])

    def test_every_feeder_write_endpoint_is_gated_and_session_set_up_is_not(self):
        for model in DEVICES_FEEDER:
            device = SimpleNamespace(device_nfo=SimpleNamespace(device_type=model))
            for endpoint in (get_endpoint_manual_feed(device), get_endpoint_save_feed(device)):
                with self.subTest(model=model, endpoint=endpoint):
                    self.assertTrue(cloud.is_write(f"{model}/{endpoint}", None))
        armed = object()
        for endpoint in cloud.SESSION_ENDPOINTS:
            self.assertFalse(cloud.is_write(endpoint, armed))
        self.assertTrue(cloud.is_write("d4/anything", armed))
        self.assertFalse(cloud.is_write("d4/feed", None))


class GateTests(SimpleTestCase):
    def setUp(self):
        self.clock = [0.0]
        self.gate = gate.Gate(Path(tempfile.mkdtemp(prefix="petkit-gate-")) / "g.sqlite3",
                              clock=lambda: self.clock[0])
        self.gate.left("init")  # the store is created at 0, so its floor ends at COOLDOWN

    def test_a_new_store_starts_cooling_down(self):
        # The 0.2.x cooldown was in the app database: a feed just before the upgrade still counts.
        self.assertEqual(self.gate.left("123"), gate.COOLDOWN)
        self.assertIsNone(self.gate.claim("123"))
        self.clock[0] = gate.COOLDOWN
        self.assertIsNotNone(self.gate.claim("123"))

    def test_release_never_undoes_a_newer_claim(self):
        self.clock[0] = 1000
        first = self.gate.claim("123")
        self.gate.release("123", first)
        self.assertEqual(self.gate.left("123"), 0)
        stale = self.gate.claim("123")
        self.clock[0] = 1200
        newer = self.gate.claim("123")
        self.assertIsNotNone(newer)
        self.gate.release("123", stale)  # a late release of the older claim
        self.assertEqual(self.gate.left("123"), gate.COOLDOWN)

    def test_the_cooldown_survives_a_restart(self):
        self.clock[0] = 1000
        self.assertIsNotNone(self.gate.claim("123"))
        again = gate.Gate(self.gate.path, clock=lambda: self.clock[0])
        self.assertEqual(again.left("123"), gate.COOLDOWN)

    def test_an_unusable_store_fails_closed(self):
        blocker = Path(tempfile.mkdtemp()) / "file"
        blocker.write_text("not a directory", encoding="utf-8")
        for path in (blocker / "gate.sqlite3", Path(tempfile.mkdtemp()) / "bad\0name"):
            with self.subTest(path=str(path)):
                broken = gate.Gate(path, clock=lambda: 1000)
                for method in (broken.claim, broken.left):
                    with self.assertRaises(gate.GateError):
                        method("123")


class ScheduleTests(ConnectorCase):
    def setUp(self):
        super().setUp()
        self.connect()

    def change(self, revision):
        return {"change": {"operation": "pause", "day": 1, "paused": True}, "revision": revision}

    def test_a_schedule_edit_is_saved_once_against_the_revision_the_admin_saw(self):
        res = self.hub.confirm(self.key, "petkit_schedule_edit", self.change(domain.revision(plan())))
        self.assertEqual(self.state(res)[0], SAVED)
        self.assertEqual(len(self.cloud.saves), 1)
        self.assertEqual(self.cloud.saves[0][0]["suspended"], 1)

    def test_a_stale_revision_saves_nothing(self):
        res = self.hub.confirm(self.key, "petkit_schedule_edit", self.change("stale"))
        self.assertEqual(self.state(res), ("refused", "invalid_value"))
        self.assertEqual(self.vendor.writes, [])

    def test_guests_cant_edit_the_schedule(self):
        self.share_feed()
        res = self.hub.confirm(self.key, "petkit_schedule_edit", self.change(domain.revision(plan())),
                               principal="guest")
        self.assertEqual(res["state"], "refused")
        self.assertEqual(self.vendor.writes, [])


@skipUnless(hasattr(ap, "Confirmed"), "SDK 0.67")
class Sdk067Tests(ConnectorCase):
    """plan-delta-h2 §13.7: a confirmed schedule edit, a feed that is only Fed on its own
    attempt-bound record, and every report saying when PetKit was asked."""

    def setUp(self):
        super().setUp()
        self.connect()

    def reports(self):
        return [r for r in self.hub.reports if r["op"] == "report"]

    def test_a_schedule_edit_petkit_saved_is_confirmed_and_final(self):
        res = self.hub.confirm(self.key, "petkit_schedule_edit", {
            "change": {"operation": "pause", "day": 1, "paused": True}, "revision": domain.revision(plan())})
        out = self.hub.status(res["command_id"])
        self.assertEqual((out.state, out.reason), ("confirmed", None))
        self.assertTrue(out.final)
        self.assertEqual(len(self.cloud.saves), 1)

    def test_a_feed_is_never_confirmed_only_dispatched_until_its_record(self):
        res = self.feed(1)
        out = self.hub.status(res["command_id"])
        self.assertEqual(out.state, "dispatched")
        self.assertFalse(out.final)

    def test_every_report_says_when_petkit_was_asked(self):
        # sampled_at is when the poll asked PetKit, not when the report went out: a slow answer must
        # not look fresher than it is.
        asked = []
        read = cloud.read

        async def slow_read(client):
            asked.append(time.time())
            await asyncio.sleep(0.05)
            return await read(client)

        before = time.time()
        with mock.patch.object(cloud, "read", slow_read):
            worker.sync_once()
        reps = self.reports()
        self.assertTrue(reps)
        for rep in reps:
            with self.subTest(rep=rep.get("command_id")):
                self.assertIn("sampled_at", rep)
        self.assertTrue(before <= reps[-1]["sampled_at"] <= asked[-1])

    def test_the_feed_record_is_reported_with_the_polls_read_time(self):
        res = self.feed(2)
        sent = time.time()
        worker.sync_once()
        self.assertEqual(self.state(res), ("observed", None))
        tied = [r for r in self.reports() if r.get("command_id") == res["command_id"]]
        self.assertEqual(len(tied), 1)
        self.assertGreaterEqual(tied[0]["sampled_at"], sent)

    def test_a_read_that_started_before_the_send_doesnt_settle_the_feed(self):
        # The class of bug: an answer PetKit gave before the feed was sent is not evidence of it.
        earlier = time.time()
        res = self.feed(2)
        device = self.cloud.entries()[0]["public"]
        worker._settle(device, self.key, earlier)
        self.assertEqual(self.state(res), ("dispatched", None))
        self.assertEqual(sum(len(v) for v in worker.pending().values()), 1)
        # Positive control: the same record, read after the send, settles it.
        worker._settle(device, self.key, time.time())
        self.assertEqual(self.state(res), ("observed", None))
        self.assertEqual(worker.pending(), {})


class SourceGuardTests(SimpleTestCase):
    """Only ``connector/write.py`` sends to PetKit, and only through ``cloud``'s two write functions."""

    WRITES = frozenset({"feed", "save_plan", "send_api_request"})

    def calls(self, path):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                fn = node.func
                name = fn.attr if isinstance(fn, ast.Attribute) else getattr(fn, "id", None)
                if name in self.WRITES:
                    yield name

    def test_no_vendor_write_outside_execute(self):
        allowed = {PACKAGE / "connector" / "write.py": {"feed", "save_plan"},
                   PACKAGE / "connector" / "cloud.py": {"send_api_request"}}
        for path in sorted(PACKAGE.rglob("*.py")):
            if "tests" in path.parts or "migrations" in path.parts:
                continue
            with self.subTest(path=path.relative_to(PACKAGE).as_posix()):
                self.assertLessEqual(set(self.calls(path)), allowed.get(path, set()))

    def test_the_guard_sees_a_write(self):
        # Negative control: the walker finds a write call in a module.
        probe = Path(tempfile.mkdtemp()) / "probe.py"
        probe.write_text("from petkit.connector import cloud\ncloud.feed(None, '1', 10)\n", encoding="utf-8")
        self.assertEqual(list(self.calls(probe)), ["feed"])

    def test_requests_leave_only_through_the_gated_transport(self):
        # Every request goes out from SingleAttemptRequest._request_with_retry, where the send
        # gate sits; nothing else in the connector calls an aiohttp session or follows redirects.
        tree = ast.parse((PACKAGE / "connector" / "cloud.py").read_text(encoding="utf-8"))
        owners = []
        for fn in ast.walk(tree):
            if isinstance(fn, ast.AsyncFunctionDef | ast.FunctionDef):
                for node in ast.walk(fn):
                    if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                            and node.func.attr in {"request", "post", "get", "put"}
                            and isinstance(node.func.value, ast.Attribute)
                            and node.func.value.attr in {"session", "_session"}):
                        owners.append(fn.name)
        self.assertEqual(owners, ["_request_with_retry"])
        for path in (PACKAGE / "connector").glob("*.py"):
            text = path.read_text(encoding="utf-8")
            self.assertNotIn("allow_redirects=True", text)
            if path.name != "cloud.py":
                self.assertNotIn("ClientSession", text)

    def test_execute_is_the_spec_connector_and_the_ui_has_no_feed_path(self):
        self.assertEqual(spec.connector, "petkit.connector.write")
        import importlib
        self.assertTrue(callable(importlib.import_module(spec.connector).execute))
        ui = "\n".join(p.read_text(encoding="utf-8") for p in (PACKAGE / "ui").glob("*.py"))
        self.assertNotIn("connector.write", ui)
        self.assertNotIn("connector import write", ui)
        self.assertNotIn("gate.claim", ui)
