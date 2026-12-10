import asyncio
import copy
import inspect
import json
import re
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from zoneinfo import ZoneInfo

from django.test import SimpleTestCase
from pypetkitapi.client import PetKitClient, PrepReq
from pypetkitapi.containers import Device
from pypetkitapi.exceptions import PypetkitError
from pypetkitapi.feeder_container import Feeder, FeederRecord, FeedPlan

from petkit.connector import cloud, config, domain, worker
from petkit.ui import homepage, views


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
            self.assertIn("PetKit units", domain.amount_label(30, model))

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
        self.assertEqual(domain.zone_from({"name": "Not/AZone"}), ZoneInfo(config.hub_zone_name()))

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
        current = {"account": "signed_in", "error": "", "stale": False}
        self.assertEqual(homepage.subtitle(current, device, twelve=True), "Kitchen feeder · Next\u00a0meal\u00a08:00\u00a0AM")
        self.assertEqual(homepage.subtitle(current, device, twelve=False), "Kitchen feeder · Next\u00a0meal\u00a008:00")
        for state, text in (({"online": False}, "Kitchen feeder · Offline"),
                            ({"food_low": True}, "Kitchen feeder · Food low"),
                            ({"next_meal": None}, "Kitchen feeder · No meals scheduled")):
            with self.subTest(state=state):
                shown = homepage.subtitle(current, {**device, **state})
                self.assertEqual(shown.replace("\u00a0", " "), text)
                self.assertNotIn(" ", shown.split(" · ")[1])  # the state never wraps mid-phrase
        for broken, shown_device in (({"error": "PetKit sign-in failed."}, device), ({"stale": True}, device),
                                     ({}, None)):
            with self.subTest(broken=broken):
                self.assertEqual(homepage.subtitle({**current, **broken}, shown_device), homepage.UNAVAILABLE)
        self.assertEqual(homepage.subtitle({**current, "account": "not_configured"}, device), "Not set up")

    def test_no_device_name_is_shown_in_capitals(self):
        model = "Fresh Element Solo"
        cases = {"FRESH ELEMENT SOLO": model, "fresh element solo": model, "": model, None: model,
                 "KITCHEN FEEDER": "Kitchen Feeder", "MILO'S BOWL": "Milo's Bowl",
                 "Kitchen feeder": "Kitchen feeder", "  Kitchen   feeder ": "Kitchen feeder"}
        for raw, shown in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(domain.display_name(raw, model), shown)
        # PetKit's default name is the model in capitals; cached snapshots get the rule when read.
        device = domain.live({**entry()["public"], "name": "FRESH ELEMENT SOLO"})
        self.assertEqual(device["name"], model)
        self.assertTrue(homepage.subtitle({"account": "signed_in", "error": "", "stale": False}, device,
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
        public = entry()["public"]
        # The serial stays in the connector: it pins the hub's local_id and its identity.
        # The pages drop it (test_views); nothing else private gets this far.
        self.assertEqual(public.pop("sn"), "private-serial")
        result = json.dumps(public)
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
            client.req = SimpleNamespace(request=AsyncMock(return_value={}), feed_responses={})
            await cloud.feed(client, "123", 20, cloud.SendGate(AsyncMock()))
            client.req.request.assert_awaited_once()
            self.assertEqual(client.req.request.call_args.kwargs["data"]["amount"], 20)
            client.req.request.reset_mock()
            await cloud.save_plan(client, "123", plan(), cloud.SendGate(AsyncMock()))
            client.req.request.assert_awaited_once()
            sent = json.loads(client.req.request.call_args.kwargs["data"]["feedDailyList"])
            self.assertEqual(sent[0]["items"][0]["amount"], 20)
            self.assertEqual(len(sent), 7)
        asyncio.run(run())

    def test_only_a_json_success_acknowledges_a_plan_save(self):
        self.assertTrue(cloud.plan_acknowledged((True, "success")))
        self.assertTrue(cloud.plan_acknowledged((True, " Success ")))
        for answer in (None, (False, "success"), (True, None), (True, True), (True, ""), (True, "f1"),
                       (True, {"result": "success"}), (False, {"result": "success"}), ("yes", "success"), ()):
            with self.subTest(answer=answer):
                self.assertFalse(cloud.plan_acknowledged(answer))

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
              self.assertLogs("petkit.connector.cloud", level="WARNING") as logs,
              self.assertRaises(cloud.CloudError) as error):
            asyncio.run(bridge._run(operation, ("fixture", "fixture", "US")))
        self.assertNotIn("private-account-password", str(error.exception))
        self.assertNotIn("private-account-password", " ".join(logs.output))
        operation.assert_awaited_once()

    def test_worker_runs_only_inside_the_petkit_container(self):
        for value in (None, "", "other", "petkit2"):
            with self.subTest(app=value), patch.dict("os.environ", {} if value is None else {"BDH_APP_ID": value}):
                if value is None:
                    __import__("os").environ.pop("BDH_APP_ID", None)
                self.assertFalse(worker.should_start())
        with patch.dict("os.environ", {"BDH_APP_ID": "petkit"}):
            self.assertTrue(worker.should_start())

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


class PageGuardTests(SimpleTestCase):
    """Guards for the class of bug, not one instance of it."""
    root = Path(__file__).resolve().parent.parent
    # bdh-hold is the SDK's own hold button (bdh/hold.css), not Bootstrap's.
    allowed = frozenset({"lbl", "sub", "visually-hidden", "bdh-hold"})

    def sources(self):
        return {path.name: path.read_text() for path in (
            self.root / "templates/petkit/index.html", self.root / "static/petkit/app.js")}

    def test_every_class_is_app_prefixed_so_bootstrap_cannot_restyle_it(self):
        # The runtime loads Bootstrap: a bare .badge made the Online pill invisible.
        for name, text in self.sources().items():
            names = re.findall(r'class="([^"{]*)"', text) + re.findall(r'className = "([^"]*)"', text)
            names += re.findall(r'node\("\w+", [^,]+, "([^"]+)"\)', text)
            for token in " ".join(names).split():
                with self.subTest(file=name, token=token):
                    # Font Awesome icon classes are the runtime's own icon set, which Bootstrap doesn't style.
                    self.assertTrue(token.startswith(("pk", "fa-")) or token in self.allowed, token)
        css = (self.root / "static/petkit/app.css").read_text()
        for token in set(re.findall(r"\.([a-zA-Z][\w-]*)", re.sub(r"/\*.*?\*/", "", css, flags=re.DOTALL))):
            with self.subTest(css=token):
                self.assertTrue(token.startswith("pk") or token in {"content-wrapper", "petkit-page", "theme-night"},
                                token)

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
