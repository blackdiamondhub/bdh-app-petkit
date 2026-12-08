"""PetKit's pages, tile, voice tools and settings: readings only, and nothing private leaves the app."""

import json
from datetime import UTC, datetime, timedelta
from unittest import mock

from bdh_sdk.testing import FakeAppliances, VendorDouble, install_fake_appliances
from bdh_sdk.tools import ToolError
from django.apps import apps as django_apps
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import Client, SimpleTestCase, TransactionTestCase
from django.urls import reverse

from petkit.connector import cloud, reads, snapshot
from petkit.tests.test_connector import CREDENTIALS, FakeCloud
from petkit.ui import assistant, homepage, settings, views

KEY = "kitchen_feeder"


class PageCase(SimpleTestCase):
    def setUp(self):
        for target, attr, value in ((cloud, "credentials", lambda: CREDENTIALS),
                                    (views, "is_admin", lambda request: self.admin)):
            patcher = mock.patch.object(target, attr, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.admin = True
        self.cloud = FakeCloud(VendorDouble())
        self.account = cloud.account_hash(CREDENTIALS)
        self.local_id = reads.local_id(self.account, {"id": "123", "sn": "private-serial"})
        snapshot.clear()
        self.addCleanup(snapshot.clear)
        fake = install_fake_appliances(FakeAppliances("petkit", auto_dispatch=False))
        self.hub = fake.__enter__()
        self.addCleanup(fake.__exit__, None, None, None)

    def prime(self, status="connected"):
        snapshot.ok(self.account, self.cloud.entries())
        snapshot.registered(self.account, "123", status, KEY if status == "connected" else None)
        if status == "connected" and KEY not in self.hub.appliances:
            self.hub.add(KEY, "petkit.feeder/1", "Kitchen feeder", local_id=self.local_id, connector="petkit",
                         values={"online": True})

    def state(self):
        response = Client().get(reverse("petkit_state"))
        self.assertEqual(response.status_code, 200)
        return response.json()


class StateTests(PageCase):
    def test_a_connected_feeder_carries_the_hubs_feed_state_and_nothing_private(self):
        self.prime()
        body = self.state()
        device = body["feeders"][0]
        self.assertEqual((device["hub"], device["key"]), ("connected", KEY))
        self.assertIsNone(device["next_feed_at"])
        self.assertEqual(device["open"], [])
        self.assertEqual([c["portions"] for c in device["feed"]["choices"]], [1, 2, 3, 4, 5])
        self.assertEqual(device["feed"]["portion_cups"], "0.1 cup")
        for gone in ("sn", "firmware", "zone"):
            self.assertNotIn(gone, device)
        text = json.dumps(body)
        for private in ("private-", "fixture@example", "userId", "petAmount", CREDENTIALS[1]):
            self.assertNotIn(private, text)
        self.assertTrue(body["is_admin"])

    def test_a_proposed_feeder_has_no_hub_feed_state(self):
        self.prime("proposed")
        device = self.state()["feeders"][0]
        self.assertEqual(device["hub"], "proposed")
        self.assertNotIn("next_feed_at", device)

    def test_an_open_command_shows_in_the_hubs_words(self):
        self.prime()
        self.hub.confirm(KEY, "feed", 2)
        device = self.state()["feeders"][0]
        self.assertEqual(len(device["open"]), 1)
        self.assertFalse(device["open"][0]["final"])
        self.assertTrue(device["open"][0]["text"]["words"])
        self.assertIsNotNone(device["next_feed_at"])

    def test_an_unreachable_hub_still_shows_the_readings(self):
        self.prime()
        self.hub.unreachable = True
        device = self.state()["feeders"][0]
        self.assertTrue(device["error"])
        self.assertIs(device["online"], True)

    def test_a_guest_sees_the_same_readings_without_admin(self):
        self.admin = False
        self.prime()
        body = self.state()
        self.assertFalse(body["is_admin"])
        self.assertEqual(len(body["feeders"]), 1)

    def test_no_account_says_how_to_connect_it(self):
        with mock.patch.object(cloud, "credentials", lambda: ("", "", "US")):
            body = self.state()
        self.assertEqual(body["account"], "not_configured")
        self.assertEqual(body["feeders"], [])
        self.assertIn("Connect your PetKit account", body["error"])


class CommandStatusTests(PageCase):
    def test_a_command_reads_back_in_the_hubs_words(self):
        self.prime()
        res = self.hub.confirm(KEY, "feed", 2)
        response = Client().get(reverse("petkit_command_status", args=[res["command_id"]]), {"portions": "2"})
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["state"], "accepted")
        self.assertFalse(body["final"])
        self.assertTrue(body["text"]["words"])

    def test_fed_names_the_amount_only_once_observed(self):
        self.assertEqual(views.result(_res("observed"), 2)["text"]["words"], "Fed")
        self.assertIn("2 portions", json.dumps(views.result(_res("observed"), 2)["text"]))
        self.assertNotEqual(views.result(_res("timed_out"), 2)["text"]["words"], "Fed")
        self.assertNotEqual(views.result(_res("dispatched"), 2)["text"]["words"], "Fed")

    def test_unknown_and_unavailable(self):
        self.prime()
        self.assertEqual(Client().get(reverse("petkit_command_status", args=["nope"])).status_code, 404)
        self.hub.unreachable = True
        self.assertEqual(Client().get(reverse("petkit_command_status", args=["nope"])).status_code, 503)


def _res(state):
    from bdh_sdk import appliances as ap

    return ap.CommandResult.from_dict({"command_id": "c1", "state": state, "reason": None, "at": 0,
                                       "value_observed": None})


class TileVoiceSettingsTests(PageCase):
    def test_the_tile_names_the_default_feeder(self):
        self.prime()
        self.assertTrue(homepage.status())

    def test_voice_can_read_but_never_feed(self):
        self.prime()
        self.assertEqual({t.id for t in assistant.tools()}, {"feeder_status", "next_meal", "feeding_history"})
        self.assertTrue(all(t.readonly for t in assistant.tools()))
        from bdh_sdk import ALL_MODES

        mode = next(iter(ALL_MODES))
        self.assertTrue(assistant.run_tool("feeder_status", {}, mode))
        with self.assertRaises(ToolError):
            assistant.run_tool("feed", {"portions": 1}, mode)

    def test_settings_list_the_feeders_after_the_sign_in_state(self):
        self.prime()
        choices = settings.device_choices()
        self.assertEqual(choices[0], ("", "Signed in. Select a feeder"))
        self.assertEqual(choices[1][0], "123")
        with mock.patch.object(cloud, "credentials", lambda: ("", "", "US")):
            self.assertTrue(settings.device_choices()[0][1].startswith("Not signed in"))


class DraftMigrationTests(TransactionTestCase):
    """0003 closes every open 0.2.x confirmation, so nothing old can be sent after the update."""

    before = (("petkit", "0002_devicegate_last_portions"),)
    after = (("petkit", "0003_cancel_open_drafts"),)

    def test_open_drafts_are_closed_and_finished_ones_kept(self):
        executor = MigrationExecutor(connection)
        executor.migrate(list(self.before))
        old = executor.loader.project_state(list(self.before)).apps.get_model("petkit", "ActionDraft")
        soon = datetime.now(UTC) + timedelta(minutes=5)
        rows = {}
        for state in ("draft", "checking", "sending", "sent", "uncertain", "cancelled"):
            rows[state] = old.objects.create(kind="feed", device_id="123", model="d4", binding="b", mode="admin",
                                             payload={"portions": 1}, summary="Feed 1 portion",
                                             expires_at=soon, state=state, message="before").pk
        executor = MigrationExecutor(connection)
        executor.migrate(list(self.after))
        draft = django_apps.get_model("petkit", "ActionDraft")
        got = {state: draft.objects.get(pk=pk) for state, pk in rows.items()}
        self.assertEqual(got["draft"].state, "cancelled")
        self.assertIn("Nothing was sent", got["draft"].message)
        self.assertEqual((got["checking"].state, got["sending"].state), ("uncertain", "uncertain"))
        for kept in ("sent", "uncertain", "cancelled"):
            self.assertEqual((got[kept].state, got[kept].message), (kept, "before"))
