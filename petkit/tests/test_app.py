import asyncio
import copy
import inspect
import json
import re
import threading
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, Mock, patch
from zoneinfo import ZoneInfo

from bdh_sdk import ADMIN, GUEST, rpc
from bdh_sdk.testing import FakeBroker, assert_plugin_importable
from bdh_sdk.tools import ToolError, ToolResult
from django.db import close_old_connections
from django.test import Client, SimpleTestCase, TransactionTestCase
from django.urls import reverse
from django.utils import timezone
from pypetkitapi.client import PetKitClient, PrepReq
from pypetkitapi.containers import Device
from pypetkitapi.exceptions import PypetkitError
from pypetkitapi.feeder_container import Feeder, FeederRecord, FeedPlan

from petkit import assistant, cloud, domain, homepage, service, views, worker
from petkit.models import ActionDraft, DeviceGate
from petkit.plugin import spec


def plan():
    return [{"repeats": day, "suspended": 0, "totalAmount": 20, "count": 1,
             "items": [{"id": 28800, "time": 28800, "name": "Breakfast", "amount": 20,
                        "petAmount": [], "deviceId": 123, "deviceType": 4}]}
            for day in range(1, 8)]


def feeder(model="d4", **state):
    return Feeder(
        id=123, name="Kitchen feeder", firmware="1", hardware=1, sn="private-serial",
        secret="private-device-secret", locale="America/Los_Angeles",
        state={"pim": 1, "overall": 0, "food": 1, "feeding": 0, "desiccantLeftDays": 24, **state},
        device_nfo=Device(createdAt=0, deviceId=123, deviceName="Kitchen feeder",
                          deviceType=model, groupId=1, type=4, typeCode=0, uniqueId="private-unique"),
        feed_plan=FeedPlan(feedDailyList=plan()),
        device_records=FeederRecord(feed=[{
            "day": 20261130,
            "items": [
                {"id": "m1", "name": "Extra", "time": 30000, "amount": 10, "src": 3,
                 "aesKey": "private-media-key", "state": {"errCode": 0, "result": 0, "realAmount": 10}},
                {"id": "s1", "name": "Breakfast", "time": 28800, "amount": 20,
                 "isExecuted": 1, "status": 2},
            ],
        }]),
    )


def entry(model="d4", **state):
    device = feeder(model, **state)
    raw = {"feedDailyList": plan(), "userId": "private-user-id"}
    return {"public": domain.describe(device, raw), "plan": raw}


def configure(broker, guest=False):
    broker.secrets[("petkit", "email")] = "fixture@example.invalid"
    broker.secrets[("petkit", "password")] = "private-account-password"
    broker.settings[("petkit", "device_id")] = "123"
    broker.settings[("petkit", "guest_control")] = guest


def cache(devices=None, **extra):
    service.state.set("snapshot", {
        "binding": service.binding(), "devices": [entry()] if devices is None else devices,
        "updated_at": timezone.now().timestamp(), "error": "", **extra,
    })


class DomainTests(SimpleTestCase):
    def test_pim_not_overall_determines_connectivity(self):
        self.assertTrue(domain.describe(feeder(overall=0), {"feedDailyList": plan()})["online"])
        self.assertFalse(domain.describe(feeder(pim=0, overall=1), {})["online"])
        self.assertIsNone(domain.describe(feeder(pim=9), {})["online"])

    def test_model_units_and_unknown_models_are_not_guessed(self):
        self.assertEqual(domain.amount_label(30, "d4"), "3 portions")
        for model in ("d3", "d4h", "d4s", "feedermini"):
            self.assertFalse(entry(model)["public"]["supported"])
            self.assertFalse(entry(model)["public"]["can_feed"])
            self.assertIn("PETKIT units", domain.amount_label(30, model))

    def test_busy_offline_and_faults_disable_feeding_but_unknown_food_does_not(self):
        for state in ({"pim": None}, {"feeding": None}, {"feeding": 1},
                      {"block": 1}, {"errorCode": "1"}):
            with self.subTest(state=state):
                self.assertFalse(entry(**state)["public"]["can_feed"])
        for state in ({"food": None}, {"food": 99}):
            with self.subTest(state=state):
                device = entry(**state)["public"]
                self.assertTrue(device["can_feed"])
                self.assertIsNone(device["food_low"])
                self.assertNotIn("food level", device["control_note"])

    def test_zone_label_uses_letters_only_when_the_zone_has_them(self):
        winter = datetime(2026, 12, 4, 12, tzinfo=ZoneInfo("UTC"))
        cases = {ZoneInfo("America/Los_Angeles"): "PST (UTC-8)", ZoneInfo("Asia/Tokyo"): "JST (UTC+9)",
                 ZoneInfo("Asia/Kolkata"): "IST (UTC+5:30)", ZoneInfo("America/Sao_Paulo"): "UTC-3",
                 ZoneInfo("UTC"): "UTC", domain.timezone(timedelta(hours=9)): "UTC+9"}
        for zone, label in cases.items():
            with self.subTest(zone=str(zone)):
                self.assertEqual(domain.zone_label(zone, winter), label)
        self.assertEqual(entry()["public"]["zone"], {"name": "America/Los_Angeles"})
        self.assertEqual(domain.zone_from({"offset_minutes": 540}).utcoffset(None), timedelta(hours=9))
        self.assertEqual(domain.zone_from({"name": "Not/AZone"}), ZoneInfo(domain.settings.TIME_ZONE))

    def test_today_and_next_meal_are_the_feeders_day_not_the_hubs(self):
        # 20:00 UTC on Friday 4 Dec: Friday noon in Los Angeles, already Saturday 05:00 in Tokyo.
        moment = datetime(2026, 12, 4, 20, tzinfo=ZoneInfo("UTC"))
        device = entry()["public"]
        tokyo = domain.live({**device, "zone": {"name": "Asia/Tokyo"}}, moment)
        local = domain.live(device, moment)
        self.assertEqual((tokyo["next_meal"]["date"], tokyo["next_meal"]["is_today"]), ("2026-12-05", True))
        self.assertEqual((local["next_meal"]["date"], local["next_meal"]["is_today"]), ("2026-12-05", False))
        self.assertEqual(tokyo["zone_label"], "JST (UTC+9)")
        self.assertEqual(local["zone_label"], "PST (UTC-8)")

    def test_low_food_still_feeds_and_is_reported_low(self):
        device = entry(food=0)["public"]
        self.assertTrue(device["can_feed"])
        self.assertIs(device["food_low"], True)

    def test_cups_are_one_decimal_per_model_and_never_guessed(self):
        self.assertEqual([domain.cups_label(count, "d4") for count in domain.FEED_CHOICES],
                         ["0.1 cup", "0.2 cup", "0.3 cup", "0.4 cup", "0.5 cup"])
        self.assertEqual(domain.cups_label(10, "d4"), "1.0 cup")
        self.assertEqual(domain.cups_label(12, "d4"), "1.2 cups")
        for count, model in ((2, "d3"), (2, None), (None, "d4"), (True, "d4"), (-1, "d4"), (1.5, "d4")):
            self.assertIsNone(domain.cups_label(count, model))
        device = entry()["public"]
        self.assertEqual(device["portion_cups"], "0.1 cup")
        self.assertEqual(device["schedule"][0]["cups"], "0.2 cup")
        self.assertEqual({row["cups"] for row in device["history"]}, {"0.1 cup", "0.2 cup"})
        self.assertIsNone(entry("d3")["public"]["portion_cups"])

    def test_model_is_named_once_with_a_fallback_name(self):
        device = entry()["public"]
        self.assertEqual(device["model"], "Fresh Element Solo")
        self.assertEqual(device["name"], "Kitchen feeder")

    def test_clock_text_follows_the_hub_time_format(self):
        cases = {0: ("12:00 AM", "00:00"), 28800: ("8:00 AM", "08:00"), 43200: ("12:00 PM", "12:00"),
                 62520: ("5:22 PM", "17:22"), 86340: ("11:59 PM", "23:59")}
        for seconds, (twelve, twenty_four) in cases.items():
            with self.subTest(seconds=seconds):
                self.assertEqual(domain.clock_text(seconds, True), twelve)
                self.assertEqual(domain.clock_text(seconds, False), twenty_four)
        from bdh_sdk.units import IMPERIAL, METRIC
        for system in (IMPERIAL, METRIC):  # the clock is not tied to units (Canada: metric, 12-hour)
            with patch("bdh_sdk.units.system", return_value=system):
                self.assertIs(domain.twelve_hour(), True)

    def test_tile_subtitle_is_name_dot_next_meal_in_the_hub_time_format(self):
        device = domain.live(entry()["public"], datetime(2026, 12, 4, 6, tzinfo=ZoneInfo("America/Los_Angeles")))
        current = {"device": device, "error": "", "stale": False}
        self.assertEqual(homepage.subtitle(current, twelve=True), "Kitchen feeder · Next\u00a0meal\u00a08:00\u00a0AM")
        self.assertEqual(homepage.subtitle(current, twelve=False), "Kitchen feeder · Next\u00a0meal\u00a008:00")
        for state, text in (({"online": False}, "Kitchen feeder · Offline"),
                            ({"food_low": True}, "Kitchen feeder · Food low"),
                            ({"next_meal": None}, "Kitchen feeder · No meals scheduled")):
            with self.subTest(state=state):
                shown = homepage.subtitle({**current, "device": {**device, **state}})
                self.assertEqual(shown.replace("\u00a0", " "), text)
                self.assertNotIn(" ", shown.split(" · ")[1])  # the state never wraps mid-phrase
        for broken in ({"error": "PETKIT sign-in failed. Check the account in admin settings."},
                       {"stale": True}, {"device": None}):
            with self.subTest(broken=broken):
                self.assertEqual(homepage.subtitle({**current, **broken}), homepage.UNAVAILABLE)
        self.assertEqual(homepage.subtitle(current, configured=False), "Not set up")

    def test_no_device_name_is_shown_in_capitals(self):
        model = "Fresh Element Solo"
        cases = {"FRESH ELEMENT SOLO": model, "fresh element solo": model, "": model, None: model,
                 "KITCHEN FEEDER": "Kitchen Feeder", "MILO'S BOWL": "Milo's Bowl",
                 "Kitchen feeder": "Kitchen feeder", "  Kitchen   feeder ": "Kitchen feeder"}
        for raw, shown in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(domain.display_name(raw, model), shown)
        # PETKIT's default name is the model in capitals; cached snapshots get the rule when read.
        device = domain.live({**entry()["public"], "name": "FRESH ELEMENT SOLO"})
        self.assertEqual(device["name"], model)
        self.assertTrue(homepage.subtitle({"device": device, "error": "", "stale": False},
                                          twelve=True).startswith("Fresh Element Solo · "))

    def test_every_schedule_amount_shows_portions_and_cups(self):
        device = domain.live(entry()["public"])
        self.assertEqual([choice["label"] for choice in device["amount_choices"]],
                         ["1 portion · 0.1 cup", "2 portions · 0.2 cup", "3 portions · 0.3 cup",
                          "4 portions · 0.4 cup", "5 portions · 0.5 cup"])
        # The same formatter as the feed chips (one decimal).
        for choice in device["amount_choices"]:
            self.assertTrue(choice["label"].endswith(domain.cups_label(choice["portions"], "d4")))
        for row in device["schedule"]:
            with self.subTest(row=row["day"]):
                self.assertEqual((row["amount"], row["cups"]), ("2 portions", "0.2 cup"))
        # A model without a published cup size shows portions only, never a guess.
        self.assertEqual(domain.amount_choices("d3")[1]["label"], "2 portions")

    def test_history_dates_are_relative_in_the_hub_zone(self):
        pacific, tokyo, utc = ZoneInfo("America/Los_Angeles"), ZoneInfo("Asia/Tokyo"), ZoneInfo("UTC")
        now = datetime(2026, 12, 1, 0, 30, tzinfo=pacific)  # Tuesday 00:30, just past midnight
        when = lambda date, hhmm, twelve=True, zone=pacific, hub=pacific: domain.when_text(
            date, hhmm, zone, hub, now, twelve)
        self.assertEqual(when("20261201", "00:10"), "Today 12:10 AM")
        self.assertEqual(when("20261130", "23:50"), "Yesterday 11:50 PM")
        self.assertEqual(when("20261130", "08:20"), "Yesterday 8:20 AM")
        self.assertEqual(when("20261129", "08:20"), "Sun, Nov 29 8:20 AM")
        self.assertEqual(when("20261124", "17:22", twelve=False), "Tue, Nov 24 17:22")
        # A Tokyo feeder's Tuesday 16:10 is Monday 23:10 on a Pacific hub: the hub's day decides.
        self.assertEqual(when("20261201", "16:10", zone=tokyo), "Yesterday 11:10 PM")
        # The same record on a UTC hub, where it's already 08:30 Tuesday.
        self.assertEqual(when("20261201", "16:10", zone=tokyo, hub=utc), "Today 7:10 AM")
        self.assertEqual(when("20261201", "Unknown time"), "Today")
        self.assertEqual(when("garbage", "08:00"), "Unknown date")
        with patch.object(views, "hub_zone", return_value="America/Los_Angeles"):
            rows = views.dated({**entry()["public"], "zone": {"name": "America/Los_Angeles"}}, True,
                               now=datetime(2026, 11, 30, 23, 59, tzinfo=pacific))["history"]
        self.assertEqual([row["when"] for row in rows], ["Today 8:20 AM", "Today 8:00 AM"])

    def test_meals_today_counts_dispensed_scheduled_meals_on_the_feeder_day(self):
        rows = [{"day": 2, "paused": False}, {"day": 2, "paused": False}, {"day": 3, "paused": False}]
        history = [
            {"date": "20261130", "source": "Schedule", "outcome": domain.DISPENSED},
            {"date": "20261130", "source": "Remote", "outcome": domain.DISPENSED},
            {"date": "20261130", "source": "Schedule", "outcome": "Unconfirmed"},
            {"date": "20261129", "source": "Schedule", "outcome": domain.DISPENSED},
        ]
        monday = datetime(2026, 11, 30, 12, tzinfo=ZoneInfo("America/Los_Angeles"))
        self.assertEqual(domain.meals_today(rows, history, monday), {"done": 1, "planned": 2})
        self.assertIsNone(domain.meals_today([{"day": 2, "paused": True}], history, monday))

    def test_sanitized_device_never_contains_raw_credentials_or_media(self):
        result = json.dumps(entry()["public"])
        for private in ("private-", "fixture@example", "userId", "petAmount"):
            self.assertNotIn(private, result)

    def test_accepted_or_executed_without_success_state_is_not_dispensed(self):
        records = domain.history_rows(feeder())
        self.assertEqual(records[0]["outcome"], "Dispensed")
        self.assertEqual(records[1]["outcome"], "Unconfirmed")

    def test_next_meal_uses_sunday_week_number_and_feeder_timezone(self):
        rows = domain.schedule_rows(plan(), "d4")
        now = datetime(2026, 11, 28, 23, 55, tzinfo=ZoneInfo("America/Los_Angeles"))
        meal = domain.next_meal(rows, now)
        self.assertEqual((meal["day"], meal["date"], meal["time"]), (1, "2026-11-29", "08:00"))

    def test_paused_days_are_not_upcoming(self):
        days = plan()
        days[0]["suspended"] = 1
        now = datetime(2026, 11, 29, 6, tzinfo=ZoneInfo("America/Los_Angeles"))
        self.assertEqual(domain.next_meal(domain.schedule_rows(days, "d4"), now)["day"], 2)

    def test_calendar_schedule_survives_dst_weekend(self):
        now = datetime(2026, 10, 31, 23, 55, tzinfo=ZoneInfo("America/Los_Angeles"))
        meal = domain.next_meal(domain.schedule_rows(plan(), "d4"), now)
        self.assertEqual((meal["date"], meal["time"]), ("2026-11-01", "08:00"))

    def test_schedule_edit_preserves_other_days_pet_amount_and_metadata(self):
        days = plan()
        days[1]["items"][0]["petAmount"] = [{"id": "pet-1", "amount": 20}]
        days[1]["customDayMetadata"] = "preserve"
        original = copy.deepcopy(days)
        updated = domain.apply_change(days, {"operation": "edit", "day": 2, "original_seconds": 28800,
                                             "time": "09:30", "name": "Later breakfast", "portions": 3})
        self.assertEqual(days, original)
        self.assertEqual(updated[0], original[0])
        self.assertEqual(updated[2:], original[2:])
        self.assertEqual(updated[1]["customDayMetadata"], "preserve")
        self.assertEqual(updated[1]["items"][0]["petAmount"], original[1]["items"][0]["petAmount"])
        self.assertEqual(updated[1]["items"][0]["id"], 34200)
        self.assertEqual(updated[1]["totalAmount"], 30)

    def test_schedule_add_remove_pause_and_duplicate_guard(self):
        days = domain.apply_change(plan(), {"operation": "add", "day": 1, "time": "18:00",
                                            "name": "Dinner", "portions": 1})
        self.assertEqual(len(days[0]["items"]), 2)
        with self.assertRaises(domain.InvalidPlan):
            domain.apply_change(days, {"operation": "add", "day": 1, "time": "18:00",
                                       "name": "Duplicate", "portions": 1})
        days = domain.apply_change(days, {"operation": "remove", "day": 1, "original_seconds": 28800})
        self.assertEqual(days[0]["items"][0]["time"], 64800)
        days = domain.apply_change(days, {"operation": "pause", "day": 1, "paused": True})
        self.assertEqual(days[0]["suspended"], 1)

    def test_unrecognized_plan_fields_are_read_only_instead_of_discarded(self):
        days = plan()
        days[0]["items"][0]["newSafetySetting"] = True
        self.assertFalse(domain.editable_plan(days))
        with self.assertRaises(domain.InvalidPlan):
            domain.apply_change(days, {"operation": "pause", "day": 1, "paused": True})

    def test_invalid_times_days_amounts_and_extra_fields_fail_closed(self):
        good = {"operation": "add", "day": 1, "time": "18:00", "name": "Dinner", "portions": 1}
        for extra in ({"day": True}, {"day": 8}, {"time": "24:00"}, {"portions": True},
                      {"portions": 6}, {"name": ""}, {"ignored": 1}):
            with self.subTest(extra=extra), self.assertRaises(domain.InvalidPlan):
                domain.apply_change(plan(), {**good, **extra})


class CloudTests(SimpleTestCase):
    def test_pinned_library_encodes_feed_and_full_plan_as_one_post_each(self):
        async def run():
            client = cloud.StrictClient("fixture", "fixture", region="US", timezone="UTC")
            client.petkit_entities = {123: feeder()}
            client.get_session_id = AsyncMock(return_value={})
            client.req = SimpleNamespace(request=AsyncMock(return_value={}))
            await cloud.feed(client, "123", 20)
            client.req.request.assert_awaited_once()
            self.assertEqual(client.req.request.call_args.kwargs["data"]["amount"], 20)
            client.req.request.reset_mock()
            await cloud.save_plan(client, "123", plan())
            client.req.request.assert_awaited_once()
            sent = json.loads(client.req.request.call_args.kwargs["data"]["feedDailyList"])
            self.assertEqual(sent[0]["items"][0]["amount"], 20)
            self.assertEqual(len(sent), 7)
        asyncio.run(run())

    def test_transport_timeout_makes_exactly_one_http_attempt(self):
        session = SimpleNamespace(request=Mock(side_effect=TimeoutError("private-device-secret")))
        req = cloud.SingleAttemptRequest(base_url="https://unused.invalid", session=session, timezone="UTC")
        req.base_headers = {"test": "header"}
        with self.assertRaises(PypetkitError):
            asyncio.run(req.request(method="POST", url="d4/manualFeed", params={"amount": 10}))
        self.assertEqual(session.request.call_count, 1)
        self.assertEqual(PrepReq._request_with_retry.retry.stop.max_attempt_number, 5)

    def test_partial_gather_is_an_error_not_a_fresh_snapshot(self):
        async def run():
            client = cloud.StrictClient("fixture", "fixture", region="US", timezone="UTC")
            return await client._safe_gather([AsyncMock(return_value=None)(),
                                             AsyncMock(side_effect=ValueError("private-data"))()], "test")
        with self.assertRaises(cloud.IncompleteRefresh):
            asyncio.run(run())

    def test_raw_plan_capture_and_single_attempt_transport_are_wired_at_login(self):
        async def run():
            bridge = cloud.Bridge()
            client = cloud.StrictClient("fixture", "fixture", region="US", timezone="UTC")
            client.login = AsyncMock()
            with patch.object(cloud, "StrictClient", return_value=client):
                try:
                    await bridge._connect(("fixture", "fixture", "US"))
                    self.assertIsInstance(client.req, cloud.SingleAttemptRequest)
                    self.assertIs(client.req.on_session_expired.__self__, client)
                    self.assertEqual(client.req.raw_plans, {})
                finally:
                    await bridge._session.close()
        asyncio.run(run())

    def test_errors_are_redacted_and_not_replayed(self):
        bridge = cloud.Bridge()
        operation = AsyncMock(side_effect=PypetkitError("private-account-password"))
        with (patch.object(bridge, "_connect", new=AsyncMock(return_value=object())),
              self.assertLogs("petkit.cloud", level="WARNING") as logs,
              self.assertRaises(cloud.CloudError) as error):
            asyncio.run(bridge._run(operation, ("fixture", "fixture", "US")))
        self.assertNotIn("private-account-password", str(error.exception))
        self.assertNotIn("private-account-password", " ".join(logs.output))
        operation.assert_awaited_once()

    def test_worker_does_not_run_during_tests_migrations_or_import(self):
        self.assertFalse(worker.should_start(["manage.py", "test"]))
        self.assertFalse(worker.should_start(["manage.py", "migrate"]))
        self.assertFalse(worker.should_start(["python", "-c", "anything"]))
        self.assertTrue(worker.should_start(["/site-packages/bdh_sdk/runtime/__main__.py"]))

    def test_overrides_accept_every_call_the_pinned_library_makes(self):
        # pypetkitapi calls these hooks itself; a signature drift is a TypeError
        # on every sync that no mocked-client test sees.
        for ours, upstream in ((cloud.StrictClient, PetKitClient), (cloud.SingleAttemptRequest, PrepReq),
                               (cloud.LocalFeederRecord, FeederRecord)):
            for name in vars(ours):
                if name.startswith("__") or not callable(getattr(upstream, name, None)):
                    continue
                with self.subTest(f"{ours.__name__}.{name}"):
                    args, kwargs = [], {}
                    for param in inspect.signature(getattr(upstream, name)).parameters.values():
                        if param.kind in (param.POSITIONAL_ONLY, param.POSITIONAL_OR_KEYWORD):
                            args.append(None)
                        elif param.kind == param.KEYWORD_ONLY:
                            kwargs[param.name] = None
                    inspect.signature(getattr(ours, name)).bind(*args, **kwargs)

    def test_upstream_refresh_drives_our_feeder_tasks(self):
        async def run():
            client = cloud.StrictClient("fixture", "fixture", region="US", timezone="UTC")
            client.account_data = [SimpleNamespace(device_list=[feeder().device_nfo])]
            fetched = []

            async def fetch(device, data_class):
                fetched.append(data_class)
            with patch.object(client, "_fetch_device_data", side_effect=fetch):
                await client.get_devices_data()
            return fetched
        self.assertCountEqual(asyncio.run(run()), [Feeder, cloud.LocalFeederRecord, FeedPlan])


class AppTests(TransactionTestCase):
    def setUp(self):
        self.broker = FakeBroker.for_plugin(spec, install=True).start()
        self.addCleanup(self.broker.stop)
        configure(self.broker)
        cache()
        self.no_network = patch.object(cloud.bridge, "call", side_effect=AssertionError("Unexpected cloud I/O"))
        self.no_network.start()
        self.addCleanup(self.no_network.stop)
        wake = patch.object(worker, "poke")
        self.wake = wake.start()
        self.addCleanup(wake.stop)

    def run_confirmation(self, draft, *, fresh=None, feed_error=None, before_send=None):
        async def read(_client):
            if before_send:
                before_send()
            return [entry()] if fresh is None else fresh

        def run(operation, current, *args):
            return asyncio.run(operation(object(), *args))

        with patch.object(cloud.bridge, "call", side_effect=run), \
                patch.object(cloud, "read", side_effect=read), \
                patch.object(cloud, "feed", new=AsyncMock(side_effect=feed_error)) as feed_mock, \
                patch.object(cloud, "save_plan", new=AsyncMock()) as plan_mock:
            result = service.confirm(draft.pk, draft.mode, draft.actor)
        return result, feed_mock, plan_mock

    def test_plugin_import_and_fast_cached_tile_status(self):
        assert_plugin_importable("petkit.plugin")
        self.assertIn("Kitchen feeder", homepage.status().text)

    def test_unconfigured_tile_says_not_set_up_without_instructions(self):
        for missing in (("petkit", "device_id"), ("petkit", "email")):
            with self.subTest(missing=missing):
                configure(self.broker)
                (self.broker.settings if missing[1] == "device_id" else self.broker.secrets)[missing] = ""
                text = homepage.status().text
                self.assertEqual(text, "Not set up")
                for instruction in ("admin", "settings", "Connect", "Choose", "Check"):
                    self.assertNotIn(instruction, text)

    def test_tile_page_and_voice_use_the_12_hour_hub_clock_on_metric_and_imperial_hubs(self):
        for units in ("imperial", "metric"):
            with self.subTest(units=units), patch("bdh_sdk.units.system", return_value=units):
                self.assertEqual(homepage.status().text, "Kitchen feeder · Next\u00a0meal\u00a08:00\u00a0AM")
                body = self.client.get(reverse("petkit_state")).json()
                self.assertIs(body["clock_24h"], False)
                self.assertTrue(body["device"]["history"])
                self.assertTrue(all(row["when"].endswith(("AM", "PM")) for row in body["device"]["history"]))
                spoken = assistant.run_tool("next_meal", {}, mode=GUEST)
                self.assertIn(" at 8:00 AM, ", spoken)
                self.assertNotRegex(spoken, r"\b\d{2}:\d{2}\b")  # never "08:00" or "17:22"

    def test_voice_says_no_upcoming_meal_for_an_empty_or_all_paused_schedule(self):
        for name, daily in (("empty", [{**day, "items": []} for day in plan()]),
                            ("all paused", [{**day, "suspended": 1} for day in plan()])):
            with self.subTest(name):
                device = feeder()
                device.feed_plan = FeedPlan(feedDailyList=daily)
                raw = {"feedDailyList": daily, "userId": "private-user-id"}
                public = domain.describe(device, raw)
                cache([{"public": public, "plan": raw}])
                self.assertIsNone(service.snapshot()["device"]["next_meal"])
                self.assertEqual(assistant.run_tool("next_meal", {}, mode=GUEST),
                                 "No upcoming meal is listed in the PETKIT schedule.")

    def test_state_lists_every_schedule_amount_with_cups(self):
        device = self.client.get(reverse("petkit_state")).json()["device"]
        self.assertTrue(device["amount_choices"])
        for choice in device["amount_choices"]:
            self.assertRegex(choice["label"], r"^\d portions? · 0\.\d cup$")
        for row in device["schedule"]:
            self.assertTrue(row["cups"])
        self.assertNotIn("cloud report", json.dumps(device))

    def test_first_read_after_wake_waits_for_a_fresh_sync(self):
        cache(updated_at=timezone.now().timestamp() - 3600)
        sync = lambda: threading.Thread(target=worker.tick)        .start()
        with patch.object(worker, "_started", True), patch.object(service, "poll", side_effect=cache), \
                patch.object(worker._wake, "set", side_effect=sync):
            self.assertIn("Next\u00a0meal", homepage.status().text)

    def test_recent_failed_sync_or_fresh_status_does_not_wait(self):
        old = timezone.now().timestamp() - 3600
        for extra in ({}, {"updated_at": old, "attempted_at": timezone.now().timestamp(), "error": "Down"}):
            cache(**extra)
            with patch.object(worker, "_started", True), patch.object(worker._wake, "set") as wake:
                worker.refresh(5)
            wake.assert_not_called()

    def test_ui_state_and_voice_do_not_expose_secrets(self):
        response = self.client.get(reverse("petkit_state"))
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()["can_control"])
        combined = response.content.decode() + str(assistant.run_tool("feeding_history", {}, mode=GUEST))
        for secret in ("private-", "fixture@example.invalid", "binding", "petAmount"):
            self.assertNotIn(secret, combined)
        self.assertEqual(self.client.get(reverse("petkit_index")).status_code, 200)

    def test_guest_feed_is_denied_in_both_entry_points(self):
        response = self.client.post(reverse("petkit_prepare"), {"portions": 1}, content_type="application/json")
        self.assertEqual(response.status_code, 403)
        with self.assertRaises(ToolError):
            assistant.run_tool("prepare_feed", {"portions": 1}, mode=GUEST)
        self.assertFalse(ActionDraft.objects.exists())

    def test_voice_only_prepares_a_screen_confirmation(self):
        result = assistant.run_tool("prepare_feed", {"portions": 2}, mode=ADMIN)
        self.assertIsInstance(result, ToolResult)
        self.assertTrue(result.show.startswith("/confirm/"))
        self.assertIn("two portions", result.answer)
        self.assertIn("Hold the Feed button for three seconds", result.answer)
        self.assertNotIn("tap Confirm", result.answer + next(tool for tool in assistant.tools() if tool.id == "prepare_feed").description)
        self.assertEqual(ActionDraft.objects.get().state, "draft")
        self.assertEqual(ActionDraft.objects.get().payload, {"portions": 2})
        self.assertTrue(all(tool.readonly for tool in assistant.tools() if tool.id != "prepare_feed"))
        self.assertNotIn("dispense", {tool.id for tool in assistant.tools()})

    def test_guest_setting_is_rechecked_when_confirming(self):
        self.broker.settings[("petkit", "guest_control")] = True
        draft = service.prepare_feed(1, GUEST)
        self.broker.settings[("petkit", "guest_control")] = False
        with self.assertRaises(service.PermissionDenied):
            service.confirm(draft.pk, GUEST)
        self.assertEqual(ActionDraft.objects.get().state, "draft")

    def test_confirmation_csrf_post_input_and_role_checks(self):
        self.broker.settings[("petkit", "guest_control")] = True
        draft = service.prepare_feed(1, GUEST)
        url = reverse("petkit_confirm", args=[draft.pk])
        self.assertEqual(self.client.get(url).status_code, 405)
        self.assertEqual(Client(enforce_csrf_checks=True).post(
            url, {}, content_type="application/json").status_code, 403)
        self.assertEqual(self.client.post(url, {"extra": True}, content_type="application/json").status_code, 400)
        for value in (True, "1", 0, 6, 1.5):
            response = self.client.post(reverse("petkit_prepare"), {"portions": value}, content_type="application/json")
            self.assertEqual(response.status_code, 400)
        self.assertFalse(DeviceGate.objects.exists())

    def test_http_draft_cannot_be_confirmed_by_another_screen(self):
        self.broker.settings[("petkit", "guest_control")] = True
        created = self.client.post(reverse("petkit_prepare"), {"portions": 1}, content_type="application/json").json()
        other = Client()
        result = other.post(created["confirm_url"], {}, content_type="application/json")
        self.assertEqual(result.status_code, 403)
        self.assertEqual(ActionDraft.objects.get().state, "draft")

    def test_account_selected_device_mode_and_actor_are_bound_to_draft(self):
        draft = service.prepare_feed(1, ADMIN, "screen-a")
        for mode, actor in ((GUEST, "screen-a"), (ADMIN, "screen-b")):
            with self.assertRaises(service.PermissionDenied):
                service.get_draft(draft.pk, mode, actor)
        self.broker.settings[("petkit", "device_id")] = "456"
        with self.assertRaises(service.Conflict):
            service.get_draft(draft.pk, ADMIN, "screen-a")
        self.broker.settings[("petkit", "device_id")] = "123"
        self.broker.secrets[("petkit", "password")] = "changed"
        with self.assertRaises(service.Conflict):
            service.get_draft(draft.pk, ADMIN, "screen-a")
        self.assertIsNone(service.snapshot()["device"])

    def test_expired_replayed_and_parallel_claims_do_not_send(self):
        draft = service.prepare_feed(1, ADMIN)
        ActionDraft.objects.filter(pk=draft.pk).update(expires_at=timezone.now() - timedelta(seconds=1))
        with self.assertRaises(service.Conflict):
            service.confirm(draft.pk, ADMIN)
        ActionDraft.objects.filter(pk=draft.pk).update(expires_at=timezone.now() + timedelta(minutes=3))
        service._claim(draft.pk)
        with self.assertRaises(service.Conflict):
            service._claim(draft.pk)
        another = service.prepare_feed(1, ADMIN)
        with self.assertRaises(service.Conflict):
            service._claim(another.pk)

    def test_two_concurrent_confirmations_cannot_both_claim_the_device(self):
        drafts = [service.prepare_feed(1, ADMIN), service.prepare_feed(1, ADMIN)]
        DeviceGate.objects.create(device_id="123")
        barrier = threading.Barrier(2)
        def claim(draft):
            close_old_connections()
            try:
                barrier.wait(timeout=5)
                service._claim(draft.pk)
                return "claimed"
            except service.Conflict:
                return "refused"
            finally:
                close_old_connections()
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(claim, drafts))
        self.assertLessEqual(results.count("claimed"), 1)
        self.assertGreaterEqual(results.count("refused"), 1)

    def test_broker_failure_cannot_authorize_from_cached_guest_permissions(self):
        self.broker.settings[("petkit", "guest_control")] = True
        draft = service.prepare_feed(1, GUEST)
        with (patch.object(rpc.client(), "call", side_effect=rpc.BrokerError("fixture outage")),
              self.assertRaises(service.Unavailable)):
            service.confirm(draft.pk, GUEST)
        self.assertEqual(ActionDraft.objects.get().state, "draft")

    def test_success_is_accepted_not_physical_confirmation_and_cannot_replay(self):
        draft = service.prepare_feed(2, ADMIN)
        result, send, _ = self.run_confirmation(draft)
        send.assert_awaited_once_with(ANY, "123", 20)
        self.assertEqual(result["state"], "accepted")
        self.assertIn("not yet confirmed", result["message"])
        self.assertTrue(service.snapshot()["stale"])
        cache()
        with self.assertRaises(service.Conflict):
            service.confirm(draft.pk, ADMIN)

    def test_transport_uncertainty_is_durable_and_not_replayed_after_restart(self):
        draft = service.prepare_feed(1, ADMIN)
        result, send, _ = self.run_confirmation(draft, feed_error=cloud.CloudError("safe error"))
        self.assertEqual(result["state"], "uncertain")
        send.assert_awaited_once()
        draft.refresh_from_db()
        self.assertEqual(draft.state, "uncertain")
        cache()
        with self.assertRaises(service.Conflict):
            service.confirm(draft.pk, ADMIN)

    def test_selected_model_offline_busy_and_permissions_are_rechecked_live(self):
        for fresh in ([entry("d4h")], [entry(pim=0)], [entry(feeding=1)], [entry(errorCode="1")], []):
            with self.subTest(fresh=fresh):
                cache()
                DeviceGate.objects.all().delete()
                draft = service.prepare_feed(1, ADMIN)
                with self.assertRaises(service.AppError):
                    self.run_confirmation(draft, fresh=fresh)
                draft.refresh_from_db()
                self.assertEqual(draft.state, "rejected")

    def test_unknown_food_in_the_live_preflight_still_sends(self):
        draft = service.prepare_feed(1, ADMIN)
        result, send, _ = self.run_confirmation(draft, fresh=[entry(food=None)])
        self.assertEqual(result["state"], "accepted")
        send.assert_awaited_once()

    def test_a_refusal_after_the_send_stage_is_uncertain_not_sent_false(self):
        draft = service.prepare_feed(1, ADMIN)
        result, _send, _ = self.run_confirmation(draft, feed_error=service.Unavailable("late", reason="Busy"))
        self.assertEqual((result["state"], result["sent"]), ("uncertain", None))
        draft.refresh_from_db()
        self.assertEqual(draft.state, "uncertain")

    def test_snapshot_recomputes_time_dependent_fields_when_read(self):
        device = entry()
        device["public"]["next_meal"] = {"stale": True}
        device["public"]["today"] = {"done": 9, "planned": 9}
        cache([device])
        current = service.snapshot()["device"]
        self.assertNotIn("stale", current["next_meal"])
        self.assertIn("is_today", current["next_meal"])
        self.assertNotEqual(current["today"], {"done": 9, "planned": 9})
        self.assertIn(current["zone_label"], ("PST (UTC-8)", "PDT (UTC-7)"))

    def test_revocation_while_preflight_is_inflight_blocks_the_command(self):
        self.broker.settings[("petkit", "guest_control")] = True
        draft = service.prepare_feed(1, GUEST)
        def revoke():
            self.broker.settings[("petkit", "guest_control")] = False
        with self.assertRaises(service.PermissionDenied):
            self.run_confirmation(draft, before_send=revoke)
        draft.refresh_from_db()
        self.assertEqual(draft.state, "rejected")

    def test_stale_partial_or_unconfigured_status_cannot_create_a_draft(self):
        for extra in ({"updated_at": timezone.now().timestamp() - 301}, {"error": "Partial sync"}):
            cache(**extra)
            with self.assertRaises(service.Unavailable):
                service.prepare_feed(1, ADMIN)
        self.broker.secrets[("petkit", "password")] = ""
        self.assertFalse(service.snapshot()["configured"])

    def test_poll_failure_retains_timestamp_and_explicitly_marks_stale(self):
        original = service.snapshot()["updated_at"]
        with patch.object(cloud.bridge, "call", side_effect=cloud.IncompleteRefresh("Incomplete update")):
            service.poll()
        result = service.snapshot()
        self.assertEqual(result["updated_at"], original)
        self.assertTrue(result["stale"])
        self.assertEqual(result["error"], "Incomplete update")

    def test_settings_discovery_uses_cache_and_retains_missing_selection(self):
        self.assertIn(("123", "Kitchen feeder - Fresh Element Solo"), service.device_choices())
        self.broker.settings[("petkit", "device_id")] = "999"
        self.assertTrue(any(value == "999" for value, _ in service.device_choices()))

    def test_sign_in_result_is_shown_in_settings_and_on_the_page(self):
        def account():
            label = service.device_choices()[0][1]
            body = self.client.get(reverse("petkit_state")).json()
            return label, body["account"], body["error"]

        self.assertEqual(account()[:2], ("Signed in. Select a feeder", "signed_in"))
        with patch.object(cloud.bridge, "call",
                          side_effect=cloud.AuthenticationError("PETKIT sign-in failed. Check the account.")):
            service.poll()
        label, state, error = account()
        self.assertEqual(state, "signed_out")
        self.assertTrue(label.startswith("Not signed in: PETKIT sign-in failed"), label)
        self.assertIn("sign-in failed", error)
        # An unexpected crash with nothing cached must still say what happened,
        # even with no feeder selected yet.
        service.state.set("snapshot", {})
        self.broker.settings[("petkit", "device_id")] = ""
        with patch.object(service, "poll", side_effect=TypeError("boom")), \
                self.assertLogs("petkit.worker", level="ERROR"):
            worker.tick()
        self.assertIn("failed unexpectedly", account()[2])
        self.broker.secrets[("petkit", "password")] = ""
        self.assertEqual(account()[:2], (
            "Not signed in: enter the PETKIT email and password, then Save", "not_configured"))

    def test_email_is_a_visible_setting_that_falls_back_to_the_old_secret(self):
        self.assertEqual(next(s for s in spec.settings if s.key == "email").type, "str")
        self.assertEqual(cloud.credentials()[0], "fixture@example.invalid")
        self.broker.settings[("petkit", "email")] = " plain@example.invalid "
        self.assertEqual(cloud.credentials()[0], "plain@example.invalid")

    def test_schedule_requires_admin_and_conflict_check_preserves_mobile_edit(self):
        change = {"operation": "add", "day": 1, "time": "18:00", "name": "Dinner", "portions": 1}
        self.broker.settings[("petkit", "guest_control")] = True
        with self.assertRaises(service.PermissionDenied):
            service.prepare_plan(change, entry()["public"]["plan_revision"], GUEST)
        draft = service.prepare_plan(change, entry()["public"]["plan_revision"], ADMIN)
        fresh = entry()
        fresh["plan"]["feedDailyList"][0]["items"][0]["name"] = "Mobile changed it"
        with self.assertRaises(service.Conflict):
            self.run_confirmation(draft, fresh=[fresh])

    def test_schedule_sends_one_complete_preserved_plan(self):
        change = {"operation": "add", "day": 1, "time": "18:00", "name": "Dinner", "portions": 1}
        draft = service.prepare_plan(change, entry()["public"]["plan_revision"], ADMIN)
        result, feed_mock, save_mock = self.run_confirmation(draft)
        feed_mock.assert_not_called()
        save_mock.assert_awaited_once()
        days = save_mock.call_args.args[2]
        self.assertEqual(days[1:], plan()[1:])
        self.assertEqual(days[0]["items"][1]["amount"], 10)
        self.assertEqual(result["state"], "accepted")

    def test_interrupted_actions_become_uncertain_never_replayed_by_worker(self):
        draft = service.prepare_feed(1, ADMIN)
        ActionDraft.objects.filter(pk=draft.pk).update(state="sending",
                                                      attempted_at=timezone.now() - timedelta(minutes=4))
        with patch.object(service, "poll"):
            worker.tick()
        draft.refresh_from_db()
        self.assertEqual(draft.state, "uncertain")


class PageGuardTests(SimpleTestCase):
    """Guards for the class of bug, not one instance of it."""
    root = Path(__file__).resolve().parent.parent
    # Font Awesome glyph classes come from the runtime's FA sheet; Bootstrap doesn't style them.
    allowed = frozenset({"bdh-hold", "lbl", "sub", "visually-hidden", "fa-solid", "fa-triangle-exclamation"})

    def sources(self):
        return {path.name: path.read_text() for path in (
            self.root / "templates/petkit/index.html", self.root / "templates/petkit/confirm.html",
            self.root / "static/petkit/app.js")}

    def test_every_class_is_app_prefixed_so_bootstrap_cannot_restyle_it(self):
        # The runtime loads Bootstrap: a bare .badge made the Online pill invisible.
        for name, text in self.sources().items():
            names = re.findall(r'class="([^"{]*)"', text) + re.findall(r'className = "([^"]*)"', text)
            names += re.findall(r'node\("\w+", [^,]+, "([^"]+)"\)', text)
            for token in " ".join(names).split():
                with self.subTest(file=name, token=token):
                    self.assertTrue(token.startswith("pk") or token in self.allowed, token)
        css = (self.root / "static/petkit/app.css").read_text()
        for token in set(re.findall(r"\.([a-zA-Z][\w-]*)", re.sub(r"/\*.*?\*/", "", css, flags=re.DOTALL))):
            with self.subTest(css=token):
                self.assertTrue(token.startswith("pk") or token in {"content-wrapper", "petkit-page", "theme-night"},
                                token)
        # The hold button keeps the SDK's own colours (hub blue by day).
        self.assertNotIn("--bdh-hold", css)

    def test_no_instructional_or_unit_less_text(self):
        for name, text in self.sources().items():
            for phrase in ("Not measured", "grams", "Hold to", "hold to", "Press and hold", "press and hold",
                           "Tap Confirm", "Review feeding", "owner"):
                with self.subTest(file=name, phrase=phrase):
                    self.assertNotIn(phrase, text)

    def test_kiosk_text_is_never_below_16px(self):
        css = (self.root / "static/petkit/app.css").read_text()
        kiosk = css.split("@media")[0]
        sizes = [int(size) for size in re.findall(r"font-size:\s*(\d+)px", kiosk)]
        self.assertTrue(sizes)
        self.assertGreaterEqual(min(sizes), 16)

    def test_night_runs_from_six_pm_to_six_am_in_the_hub_zone(self):
        zone = ZoneInfo("America/Los_Angeles")
        with patch.object(views.location, "location", return_value={"time_zone": "America/Los_Angeles"}), \
                patch.object(views.location, "tzinfo", return_value=zone):
            for hour, night in ((5, True), (6, False), (12, False), (17, False), (18, True), (23, True), (0, True)):
                with self.subTest(hour=hour):
                    self.assertIs(views.is_night(datetime(2026, 12, 4, hour, 30, tzinfo=zone)), night)
            # A moment given in another zone is judged in the hub's zone: 02:30 UTC is 18:30 here.
            self.assertIs(views.is_night(datetime(2026, 12, 5, 2, 30, tzinfo=ZoneInfo("UTC"))), True)
        with patch.object(views.location, "location", side_effect=RuntimeError("no broker")):
            self.assertIn(views.is_night(), (True, False))


class FeedHoldTests(TransactionTestCase):
    def setUp(self):
        self.broker = FakeBroker.for_plugin(spec, install=True).start()
        self.addCleanup(self.broker.stop)
        configure(self.broker, guest=True)
        cache()
        wake = patch.object(worker, "poke")
        wake.start()
        self.addCleanup(wake.stop)

        async def read(_client):
            return [entry()]

        def run(operation, current, *args):
            return asyncio.run(operation(object(), *args))

        self.sent = AsyncMock()
        for target in (patch.object(cloud.bridge, "call", side_effect=run),
                       patch.object(cloud, "read", side_effect=read),
                       patch.object(cloud, "feed", new=self.sent)):
            target.start()
            self.addCleanup(target.stop)

    def post(self, portions, client=None, intent=None, scope=None):
        body = {"intent": intent or str(uuid.uuid4()), "portions": portions,
                "scope": service.feed_scope() if scope is None else scope}
        return (client or self.client).post(reverse("petkit_feed"), body, content_type="application/json")

    def state(self):
        cache()
        return self.client.get(reverse("petkit_state")).json()["feed"]

    def test_hold_sends_once_and_the_next_default_is_that_amount(self):
        self.assertEqual(self.state()["last_portions"], 1)
        response = self.post(3)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["state"], "accepted")
        self.sent.assert_awaited_once_with(ANY, "123", 30)
        self.assertEqual(response.json()["feed"]["last_portions"], 3)
        feed = self.state()
        self.assertEqual(feed["last_portions"], 3)
        self.assertEqual([choice["cups"] for choice in feed["choices"]],
                         ["0.1 cup", "0.2 cup", "0.3 cup", "0.4 cup", "0.5 cup"])
        # The voice assistant offers the same amount when none is spoken.
        DeviceGate.objects.update(last_attempt=timezone.now() - timedelta(minutes=3))
        result = assistant.run_tool("prepare_feed", {}, mode=GUEST)
        self.assertIn("three portions", result.answer)
        self.assertEqual(ActionDraft.objects.latest("created_at").payload, {"portions": 3})

    def test_cooldown_is_reported_counts_down_and_rejects_without_sending(self):
        self.assertEqual(self.post(2).status_code, 200)
        feed = self.state()
        self.assertTrue(100 < feed["cooldown_seconds"] <= 120)
        self.assertIsNotNone(feed["cooldown_until"])
        again = self.post(2)
        self.assertEqual(again.status_code, 409)
        self.assertEqual(again.json()["reason"], "Too soon")
        self.assertGreater(again.json()["feed"]["cooldown_seconds"], 0)
        self.sent.assert_awaited_once()
        DeviceGate.objects.update(last_attempt=timezone.now() - timedelta(seconds=121))
        self.assertEqual(self.state()["cooldown_seconds"], 0)
        self.assertIsNone(self.state()["cooldown_until"])
        self.assertEqual(self.post(2).status_code, 200)
        self.assertEqual(self.sent.await_count, 2)

    def test_server_cooldown_holds_even_if_the_early_check_is_skipped(self):
        self.assertEqual(self.post(1).status_code, 200)
        cache()  # the next sync; a send marks the cached status out of date
        with patch.object(service, "cooldown_left", return_value=0):
            response = self.post(1)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["reason"], "Too soon")
        self.sent.assert_awaited_once()

    def test_a_voice_request_is_single_use(self):
        draft = service.prepare_feed(2, GUEST)
        url = reverse("petkit_confirm", args=[draft.pk])
        page = self.client.get(reverse("petkit_confirmation", args=[draft.pk])).content.decode()
        self.assertIn("data-bdh-hold", page)
        self.assertIn("0.2 cup", page)
        self.assertEqual(self.client.post(url, {}, content_type="application/json").status_code, 200)
        cache()
        reused = self.client.post(url, {}, content_type="application/json")
        self.assertEqual(reused.status_code, 409)
        self.assertEqual(reused.json()["reason"], "Already used")
        self.sent.assert_awaited_once()
        ended = self.client.get(reverse("petkit_confirmation", args=[draft.pk])).content.decode()
        self.assertNotIn("data-bdh-hold", ended)

    def test_feed_endpoint_checks_csrf_fields_amount_and_permission(self):
        self.assertEqual(self.post(1, Client(enforce_csrf_checks=True)).status_code, 403)
        self.assertEqual(self.client.get(reverse("petkit_feed")).status_code, 405)
        extra = self.client.post(reverse("petkit_feed"), {"portions": 1, "extra": 1}, content_type="application/json")
        self.assertEqual(extra.status_code, 400)
        for value in (True, "1", 0, 6, 1.5, None):
            with self.subTest(value=value):
                self.assertEqual(self.post(value).status_code, 400)
        self.broker.settings[("petkit", "guest_control")] = False
        denied = self.post(1)
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(denied.json()["reason"], "Admins only")
        self.sent.assert_not_awaited()
        self.assertFalse(DeviceGate.objects.exists())

    def test_not_ready_feeder_is_refused_with_a_short_reason(self):
        for devices, reason in (([entry(pim=0)], "Feeder offline"), ([entry(feeding=1)], "Feeding now"),
                                ([entry(errorCode="1")], "Feeder not ready")):
            with self.subTest(reason=reason):
                cache(devices)
                response = self.post(1)
                self.assertEqual(response.status_code, 503)
                self.assertEqual(response.json()["reason"], reason)
                self.assertEqual((response.json()["app"], response.json()["sent"]), ("petkit", False))
        self.sent.assert_not_awaited()

    def test_unknown_food_warns_and_still_feeds(self):
        cache([entry(food=None)])
        with patch.object(cloud, "read", new=AsyncMock(return_value=[entry(food=None)])):
            response = self.post(1)
        self.assertEqual(response.status_code, 200)
        self.sent.assert_awaited_once()

    def test_replayed_hold_never_sends_twice_even_after_the_cooldown(self):
        intent = str(uuid.uuid4())
        self.assertEqual(self.post(2, intent=intent).status_code, 200)
        cache()
        # The cooldown is over and the worker restarted: only the database remembers.
        DeviceGate.objects.update(last_attempt=timezone.now() - timedelta(minutes=10))
        with patch.object(service, "cooldown_left", return_value=0):
            replay = self.post(2, intent=intent)
        self.assertEqual(replay.status_code, 409)
        self.assertEqual((replay.json()["reason"], replay.json()["sent"]), ("Already used", False))
        self.sent.assert_awaited_once()
        for bad in ("", "not-a-uuid", None, 7):
            with self.subTest(intent=bad):
                response = self.client.post(reverse("petkit_feed"),
                                            {"intent": bad, "portions": 1, "scope": service.feed_scope()},
                                            content_type="application/json")
                self.assertEqual(response.status_code, 400)
        self.sent.assert_awaited_once()

    def test_a_hold_for_another_account_or_feeder_is_refused(self):
        scope = service.feed_scope()
        self.assertEqual(len(scope), 32)
        for change in (("device_id", "456"), ("password", "changed")):
            with self.subTest(change=change[0]):
                if change[0] == "device_id":
                    self.broker.settings[("petkit", "device_id")] = change[1]
                else:
                    self.broker.secrets[("petkit", "password")] = change[1]
                self.assertNotEqual(service.feed_scope(), scope)
                response = self.post(1, scope=scope)
                self.assertEqual(response.status_code, 409)
                self.assertEqual((response.json()["reason"], response.json()["sent"]), ("Settings changed", False))
                configure(self.broker, guest=True)
        self.assertEqual(self.post(1, scope="").status_code, 409)
        self.sent.assert_not_awaited()

    def test_today_and_voice_cannot_both_send(self):
        voice = service.prepare_feed(2, GUEST)
        self.assertEqual(self.post(1).status_code, 200)
        cache()
        with self.assertRaises(service.Conflict) as refused:
            service.confirm(voice.pk, GUEST)
        self.assertEqual(refused.exception.reason, "Too soon")
        self.sent.assert_awaited_once()

    def test_racing_surfaces_send_at_most_once(self):
        voice = service.prepare_feed(2, GUEST)
        barrier = threading.Barrier(2)

        def run(job):
            close_old_connections()
            try:
                barrier.wait(timeout=5)
                return job()
            except Exception as exc:  # noqa: BLE001 - a refusal or a locked database both mean "not sent"
                return exc
            finally:
                close_old_connections()

        jobs = (lambda: service.feed_now(1, GUEST, "", intent=str(uuid.uuid4()), scope=service.feed_scope()),
                lambda: service.confirm(voice.pk, GUEST))
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(run, jobs))
        self.assertLessEqual(self.sent.await_count, 1)
        self.assertLessEqual(sum(1 for result in results if isinstance(result, dict)), 1)

    def test_the_default_amount_changes_only_when_a_feed_is_sent(self):
        self.assertEqual(self.post(2).status_code, 200)
        cache()
        DeviceGate.objects.update(last_attempt=timezone.now() - timedelta(minutes=3))
        with patch.object(cloud, "read", new=AsyncMock(return_value=[entry(pim=0)])):
            refused = self.post(5)
        self.assertEqual((refused.status_code, refused.json()["sent"]), (503, False))
        self.assertEqual(self.state()["last_portions"], 2)
        DeviceGate.objects.update(last_attempt=timezone.now() - timedelta(minutes=3))
        self.sent.side_effect = cloud.CloudError("timeout after sending")
        unsure = self.post(4)
        self.assertEqual((unsure.json()["state"], unsure.json()["sent"]), ("uncertain", None))
        # It may have dispensed, so it is the amount offered next.
        self.assertEqual(self.state()["last_portions"], 4)

    def test_a_definite_preflight_refusal_gives_the_cooldown_back(self):
        failing_read = AsyncMock(side_effect=cloud.CloudError("read failed"))
        for name, read in (("offline", AsyncMock(return_value=[entry(pim=0)])), ("read failed", failing_read)):
            with self.subTest(name):
                cache()
                with patch.object(cloud, "read", new=read):
                    refused = self.post(2)
                self.assertEqual(refused.json()["sent"], False)
                self.assertEqual(self.state()["cooldown_seconds"], 0)
                # An immediate retry is allowed.
                before = self.sent.await_count
                self.assertEqual(self.post(2).status_code, 200)
                self.assertEqual(self.sent.await_count, before + 1)
                DeviceGate.objects.update(last_attempt=timezone.now() - timedelta(minutes=3))
        # After a refusal, racing retries still send at most once.
        with patch.object(cloud, "read", new=AsyncMock(return_value=[entry(pim=0)])):
            self.assertEqual(self.post(2).json()["sent"], False)
        sent_before = self.sent.await_count
        barrier = threading.Barrier(2)

        def hold():
            close_old_connections()
            try:
                barrier.wait(timeout=5)
                return service.feed_now(2, GUEST, "", intent=str(uuid.uuid4()), scope=service.feed_scope())
            except Exception as exc:  # noqa: BLE001 - a refusal or a locked database both mean "not sent"
                return exc
            finally:
                close_old_connections()

        cache()
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: hold(), range(2)))
        self.assertLessEqual(sum(1 for result in results if isinstance(result, dict)), 1, results)
        self.assertLessEqual(self.sent.await_count - sent_before, 1)
        # A sent or possibly-sent feed keeps its cooldown.
        DeviceGate.objects.update(last_attempt=timezone.now() - timedelta(minutes=3))
        cache()
        self.assertEqual(self.post(1).status_code, 200)
        self.assertGreater(self.state()["cooldown_seconds"], 100)
        DeviceGate.objects.update(last_attempt=timezone.now() - timedelta(minutes=3))
        self.sent.side_effect = cloud.CloudError("timeout after sending")
        self.assertEqual(self.post(1).json()["sent"], None)
        self.assertGreater(self.state()["cooldown_seconds"], 100)

    def test_a_late_release_never_undoes_a_newer_claim(self):
        draft = service._claim(service.prepare_feed(1, GUEST).pk)
        newer = timezone.now() + timedelta(seconds=5)
        DeviceGate.objects.update(last_attempt=newer)
        service._release(draft)
        self.assertEqual(DeviceGate.objects.get().last_attempt, newer)

    def test_a_cloud_error_on_an_already_uncertain_request_keeps_the_cooldown(self):
        async def marked_uncertain_then_failed(_client):
            # Something else marked this claim uncertain while the preflight was still running.
            await asyncio.to_thread(lambda: (close_old_connections(), ActionDraft.objects.filter(
                state="checking").update(state="uncertain"), close_old_connections()))
            raise cloud.CloudError("late failure")

        with patch.object(cloud, "read", side_effect=marked_uncertain_then_failed):
            body = self.post(2).json()
        self.assertEqual((body["state"], body["sent"]), ("uncertain", None))
        self.assertEqual(ActionDraft.objects.get().state, "uncertain")
        self.assertGreater(service.cooldown_left(), 100)
        self.sent.assert_not_awaited()

    def test_the_cooldown_is_for_feeds_only(self):
        change = {"operation": "add", "day": 1, "time": "18:00", "name": "Dinner", "portions": 1}

        def save_schedule():
            cache()
            draft = service.prepare_plan(change, entry()["public"]["plan_revision"], ADMIN)
            return service.confirm(draft.pk, ADMIN)

        with patch.object(cloud, "save_plan", new=AsyncMock()) as saved:
            self.assertEqual(save_schedule()["state"], "accepted")
            # A schedule save neither starts the cooldown nor blocks a feed.
            self.assertEqual(self.state()["cooldown_seconds"], 0)
            self.assertEqual(self.post(2).status_code, 200)
            # A feed's cooldown doesn't block a schedule save...
            self.assertGreater(self.state()["cooldown_seconds"], 100)
            self.assertEqual(save_schedule()["state"], "accepted")
            self.assertEqual(saved.await_count, 2)
        # ...but still blocks a second feed for two minutes.
        cache()
        again = self.post(2)
        self.assertEqual((again.status_code, again.json()["reason"]), (409, "Too soon"))
        self.sent.assert_awaited_once()
        draft = service.prepare_plan(change, entry()["public"]["plan_revision"], ADMIN)
        self.assertEqual(self.client.get(reverse("petkit_confirmation", args=[draft.pk])).status_code, 403)
        with patch.object(views, "is_admin", return_value=True):
            page = self.client.get(reverse("petkit_confirmation", args=[draft.pk])).content.decode()
        self.assertIn('data-cooldown="0"', page)

    def test_every_reply_says_whether_anything_was_sent(self):
        ok = self.post(1).json()
        self.assertEqual((ok["app"], ok["sent"], ok["state"]), ("petkit", True, "accepted"))
        self.assertIn("as_of", ok["feed"])
        cache()
        busy = self.post(1).json()
        self.assertEqual((busy["app"], busy["sent"]), ("petkit", False))
        draft = service.prepare_feed(1, GUEST)
        self.client.get(reverse("petkit_confirmation", args=[draft.pk]))
        refused = self.client.post(reverse("petkit_confirm", args=[draft.pk]), {}, content_type="application/json")
        self.assertEqual((refused.status_code, refused.json()["sent"]), (409, False))

    def test_voice_request_belongs_to_the_first_screen_that_opens_it(self):
        draft = service.prepare_feed(2, GUEST)
        page = reverse("petkit_confirmation", args=[draft.pk])
        send = reverse("petkit_confirm", args=[draft.pk])
        # Not opened anywhere yet: a POST can't claim it.
        early = Client().post(send, {}, content_type="application/json")
        self.assertEqual(early.status_code, 403)
        self.assertIn("data-bdh-hold", self.client.get(page).content.decode())
        other = Client()
        stolen = other.get(page)
        self.assertEqual(stolen.status_code, 403)
        self.assertNotIn("data-bdh-hold", stolen.content.decode())
        self.assertEqual(other.post(send, {}, content_type="application/json").status_code, 403)
        self.sent.assert_not_awaited()
        self.assertEqual(self.client.post(send, {}, content_type="application/json").status_code, 200)
        self.sent.assert_awaited_once()

    def test_feed_status_reports_readiness_without_syncing(self):
        url = reverse("petkit_feed_status")
        with patch.object(worker, "refresh") as refresh:
            body = self.client.get(url).json()
        refresh.assert_not_called()
        self.assertEqual((body["app"], body["ready"], body["reason"]), ("petkit", True, None))
        self.assertEqual(body["feed"]["cooldown_seconds"], 0)
        cache([entry(pim=0)])
        self.assertEqual(self.client.get(url).json()["reason"], "Feeder offline")
        cache()
        self.assertEqual(self.post(1).status_code, 200)
        cache()
        self.assertGreater(self.client.get(url).json()["feed"]["cooldown_seconds"], 100)
        self.broker.settings[("petkit", "guest_control")] = False
        self.assertEqual(self.client.get(url).json()["reason"], "Admins only")

    def test_voice_page_and_answer_warn_about_low_or_unknown_food(self):
        for food, line, spoken in ((0, "Food low", "The feeder says its food is low."),
                                   (None, "Food level unknown", "The feeder isn't reporting its food level."),
                                   (1, None, None)):
            with self.subTest(food=food):
                cache([entry(food=food)])
                result = assistant.run_tool("prepare_feed", {"portions": 1}, mode=GUEST)
                draft = ActionDraft.objects.latest("created_at")
                page = self.client.get(reverse("petkit_confirmation", args=[draft.pk])).content.decode()
                if line:
                    self.assertIn(spoken, result.answer)
                    self.assertIn(f"</svg>{line}</p>", page)
                else:
                    self.assertNotIn("food", result.answer.lower())
                    self.assertNotIn('id="voice-food"', page)


# 0.2.1 is the rollback floor for 0.3.0 and refuses every PETKIT write (errors.WritesMoved).
# These 0.2.0 tests exercise a send, so they can't pass here; test_writes_refused drives
# the same entry points and asserts nothing is written. 0.3.0 replaces them.
WRITES_REFUSED = "0.2.1 refuses every PETKIT write; see test_writes_refused"
SENDING_TESTS = {
    AppTests: (
        "test_account_selected_device_mode_and_actor_are_bound_to_draft",
        "test_a_refusal_after_the_send_stage_is_uncertain_not_sent_false",
        "test_broker_failure_cannot_authorize_from_cached_guest_permissions",
        "test_confirmation_csrf_post_input_and_role_checks",
        "test_expired_replayed_and_parallel_claims_do_not_send",
        "test_guest_feed_is_denied_in_both_entry_points",
        "test_guest_setting_is_rechecked_when_confirming",
        "test_http_draft_cannot_be_confirmed_by_another_screen",
        "test_interrupted_actions_become_uncertain_never_replayed_by_worker",
        "test_revocation_while_preflight_is_inflight_blocks_the_command",
        "test_schedule_requires_admin_and_conflict_check_preserves_mobile_edit",
        "test_schedule_sends_one_complete_preserved_plan",
        "test_selected_model_offline_busy_and_permissions_are_rechecked_live",
        "test_success_is_accepted_not_physical_confirmation_and_cannot_replay",
        "test_transport_uncertainty_is_durable_and_not_replayed_after_restart",
        "test_two_concurrent_confirmations_cannot_both_claim_the_device",
        "test_unknown_food_in_the_live_preflight_still_sends",
        "test_voice_only_prepares_a_screen_confirmation",
    ),
    CloudTests: ("test_pinned_library_encodes_feed_and_full_plan_as_one_post_each",),
    FeedHoldTests: tuple(name for name in dir(FeedHoldTests) if name.startswith("test_")),
}
for _cls, _names in SENDING_TESTS.items():
    for _name in _names:
        setattr(_cls, _name, unittest.skip(WRITES_REFUSED)(getattr(_cls, _name)))
