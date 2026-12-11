"""PetKit's pages, tile, voice tools and settings: readings only, and nothing private leaves the app."""

import json
import re
from datetime import UTC, datetime, timedelta
from unittest import mock, skipUnless

from bdh_sdk.testing import FakeAppliances, VendorDouble, install_fake_appliances
from bdh_sdk.tools import ToolError
from django.apps import apps as django_apps
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import Client, SimpleTestCase, TestCase, TransactionTestCase
from django.urls import reverse

from petkit.connector import cloud, reads, snapshot
from petkit.tests.test_connector import CREDENTIALS, FakeCloud
from petkit.ui import assistant, homepage, settings, views

KEY = "kitchen_feeder"


class PageCase(TestCase):
    # A TestCase, not SimpleTestCase: under the hub the page's {% csrf_token %} is kept in the
    # hub's database-backed session, so rendering it writes to the database.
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
        self.assertIsNone(device["next_feed_at"])  # 0.4: no countdown; the in-flight lock is the guard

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

    def test_no_account_tells_an_admin_where_to_sign_in_and_a_guest_only_that_it_isnt_available(self):
        with mock.patch.object(cloud, "credentials", lambda: ("", "", "US")):
            body = self.state()
            self.assertEqual(body["account"], "not_configured")
            self.assertEqual(body["feeders"], [])
            self.assertEqual(body["error"], "Sign in to PetKit in Settings → Apps → PetKit.")
            self.admin = False
            self.assertEqual(self.state()["error"], views.GUEST_ERROR)

    def test_a_failed_sign_in_names_the_settings_page_for_admins_only(self):
        self.prime()
        snapshot.failure(self.account, cloud.SIGN_IN_FAILED, False)
        body = self.state()
        self.assertEqual(body["account"], "signed_out")
        self.assertEqual(body["error"], "PetKit sign-in failed. Check the account and region in Settings → Apps → PetKit.")
        self.admin = False
        self.assertEqual(self.state()["error"], views.GUEST_ERROR)

    def test_a_guest_never_reads_an_admin_step_in_any_account_notice(self):
        """Every notice the connector can raise, as a guest: the guest line or words with no admin step."""
        messages = [cloud.SIGNED_OUT, cloud.SIGN_IN_FAILED,
                    f"Use a two-letter PetKit account country code in {cloud.SETTINGS}.",
                    "PetKit is not answering.", "Ask the connector admin."]
        for message in messages:
            for signed_in in (True, False):
                with self.subTest(message=message, signed_in=signed_in):
                    self.admin = True
                    self.prime()
                    snapshot.failure(self.account, message, signed_in)
                    self.admin = False
                    error = self.state()["error"]
                    for word in ("settings", "admin", "connector", "sign in", "account"):
                        self.assertNotIn(word, error.lower())
                    self.assertTrue(error)
        # A plain outage reads the same for everyone.
        snapshot.failure(self.account, "PetKit is not answering.", True)
        self.assertEqual(self.state()["error"], "PetKit is not answering.")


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
        self.assertEqual(views.result(_res("observed"), "feed", 2)["text"]["words"], "Fed")
        self.assertIn("2 portions", json.dumps(views.result(_res("observed"), "feed", 2)["text"]))
        self.assertNotEqual(views.result(_res("timed_out"), "feed", 2)["text"]["words"], "Fed")
        self.assertNotEqual(views.result(_res("dispatched"), "feed", 2)["text"]["words"], "Fed")

    def test_the_page_names_the_command_and_the_view_checks_what_it_says(self):
        self.prime()
        res = self.hub.confirm(KEY, "feed", 1)
        url = reverse("petkit_command_status", args=[res["command_id"]])

        def words(**query):
            return Client().get(url, query).json()["text"]["words"]
        self.assertEqual(words(kind="pause", day="Sunday"), "Pausing Sunday…")
        self.assertEqual(words(kind="resume", day="Sunday"), "Resuming Sunday…")
        # A day that isn't one is dropped, not echoed; an unknown kind gets the plain words.
        self.assertEqual(words(kind="pause", day="Funday"), "Pausing…")
        self.assertEqual(words(kind="bogus"), "Sending…")
        self.assertEqual(words(), "Sending…")
        self.assertEqual(views.context({"name": "x" * 99, "when": "a\nb", "amount": "\x00"}),
                         {"name": "x" * 32, "when": "a b"})

    def test_a_state_the_app_cant_read_tells_a_guest_only_that_feeding_isnt_available(self):
        reason = "The hub cannot verify PetKit settings."
        with mock.patch.object(reads, "refresh", side_effect=reads.AppError(reason)):
            for admin, expected in ((True, reason), (False, "Feeding isn't available here right now.")):
                self.admin = admin
                with self.subTest(admin=admin):
                    response = Client().get(reverse("petkit_state"))
                    self.assertEqual(response.status_code, 503)
                    self.assertEqual(response.json(), {"error": expected})

    def test_the_page_carries_the_hubs_not_confirmed_lines_for_every_command(self):
        page = Client().get(reverse("petkit_index")).content.decode()
        table = json.loads(re.search(r'<script id="pk-unconfirmed" type="application/json">(.*?)</script>',
                                     page, re.DOTALL).group(1))
        self.assertEqual(table, {kind or "": text for kind, text in views.UNCONFIRMED.items()})
        self.assertEqual(table["feed"], "The feeder didn't report back. Check the bowl before feeding again.")

    def test_the_page_carries_the_paused_line_meant_for_its_viewer(self):
        for admin, expected in ((False, "Control is paused for now. Try again later."),
                                (True, "Control is paused for maintenance.")):
            with self.subTest(admin=admin):
                self.admin = admin
                page = Client().get(reverse("petkit_index")).content.decode()
                line = json.loads(re.search(r'<script id="pk-paused" type="application/json">(.*?)</script>',
                                            page, re.DOTALL).group(1))
                self.assertEqual(line, expected)

    def test_unknown_and_unavailable(self):
        self.prime()
        self.assertEqual(Client().get(reverse("petkit_command_status", args=["nope"])).status_code, 404)
        self.hub.unreachable = True
        self.assertEqual(Client().get(reverse("petkit_command_status", args=["nope"])).status_code, 503)


def _res(state, reason=None):
    from bdh_sdk import appliances as ap

    return ap.CommandResult.from_dict({"command_id": "c1", "state": state, "reason": reason, "at": 0,
                                       "value_observed": None})


FEEDING = re.compile(r"\b(fed|bowl|portions?|feeding|feed)\b", re.IGNORECASE)
CTX = {"name": "Breakfast", "when": "Sun 8:00 AM", "amount": "0.1 cup", "day": "Sunday"}


class ResultWordsTests(SimpleTestCase):
    """Every command the page sends, in every state and for every reason, says its own thing (UX copy)."""

    def combos(self):
        from bdh_sdk import appliances as ap

        reasons = (None, *ap.POLICY_REASONS, *ap.LINK_REASONS, *ap.FAILED_REASONS)
        for kind in (*views.KINDS, None, "bogus"):
            for state in ap.STATES:
                for reason in reasons:
                    try:
                        res = _res(state, reason)
                    except ValueError:
                        continue
                    yield kind, state, reason, res

    def test_every_command_state_and_reason(self):
        tones = {"accepted": {"pending"}, "dispatched": {"pending"}, "observed": {"good"}, "timed_out": {"warn"},
                 "refused": {"bad"}, "failed": {"bad", "neutral"}, "confirmed": {"conf", "sent"}}
        count = 0
        for kind, state, reason, res in self.combos():
            for portions, ctx in ((None, {}), (2, CTX)):
                with self.subTest(kind=kind, state=state, reason=reason, ctx=bool(ctx)):
                    text = views.result(res, kind, portions, ctx)["text"]
                    full = f'{text["words"]} {text["detail"]}'
                    count += 1
                    self.assertTrue(text["words"])
                    if state == "refused" and reason == "control_not_approved" and kind == "feed":
                        # A guest on a feeder with no Allow control: grey, one line (UX), never "Not sent".
                        self.assertEqual((text["tone"], text["words"], text["detail"]),
                                         ("neutral", views.NOT_APPROVED_GUEST, ""))
                        continue
                    self.assertIn(text["tone"], tones[state])
                    # No reason codes, nothing about the hub's parts or an admin's settings: guests read these.
                    self.assertNotIn("_", full)
                    for word in ("connector", "hub", "settings", "admin", "None", "{"):
                        self.assertNotIn(word, full.lower() if word.islower() else full)
                    # "…" only on a word that's still pending (0.4: a feed's pending words have none, per UX).
                    self.assertEqual("…" in text["words"], state == "accepted" and kind != "feed")
                    self.assertEqual("…" in text["detail"], state == "dispatched" and kind != "feed")
                    if state == "refused":
                        self.assertEqual(text["words"], "Not sent")
                    if kind != "feed":
                        self.assertIsNone(FEEDING.search(full), full)
        self.assertGreater(count, 400)

    def test_the_ux_copy(self):
        def say(kind, state, reason=None, portions=None, ctx=CTX):
            text = views.result(_res(state, reason), kind, portions, ctx)["text"]
            return text["words"], text["detail"]
        self.assertEqual(say("feed", "accepted"), ("Sending", ""))  # 0.4: UX, no "…" on a feed
        self.assertEqual(say("feed", "dispatched"), ("Sent", "Waiting for the feeder"))
        self.assertEqual(say("feed", "observed", portions=1), ("Fed", "1 portion · 0.1 cup"))
        self.assertEqual(say("feed", "timed_out"),
                         ("Not confirmed", "The feeder didn't report back. Check the bowl before feeding again."))
        self.assertEqual(say("feed", "refused", "offline"), ("Not sent", "The feeder is offline."))
        self.assertEqual(say("feed", "refused", "busy"), ("Not sent", "The feeder is busy. Try again in a moment."))
        self.assertEqual(say("feed", "refused", "connector_changed"), ("Not sent", "Try again."))
        self.assertEqual(say("meal_save", "accepted"), ("Saving…", ""))
        self.assertEqual(say("meal_save", "observed"), ("Saved", "Breakfast · Sun 8:00 AM"))
        self.assertEqual(say("meal_save", "timed_out"),
                         ("Not confirmed", "The schedule may not have changed. Refresh to check."))
        self.assertEqual(say("meal_remove", "accepted"), ("Removing…", ""))
        self.assertEqual(say("meal_remove", "observed"), ("Removed", "Breakfast"))
        self.assertEqual(say("meal_remove", "dispatched"), ("Sent", "Waiting for the feeder…"))
        self.assertEqual(say("meal_save", "refused", "offline"), ("Not sent", "The feeder is offline."))
        self.assertEqual(say("pause", "accepted"), ("Pausing Sunday…", ""))
        self.assertEqual(say("pause", "observed"), ("Paused", "No meals on Sunday."))
        self.assertEqual(say("pause", "timed_out"), ("Not confirmed", "Sunday may not be paused. Refresh to check."))
        self.assertEqual(say("resume", "accepted"), ("Resuming Sunday…", ""))
        self.assertEqual(say("resume", "observed"), ("Resumed", "Sunday's meals are back on."))
        self.assertEqual(say("resume", "timed_out"),
                         ("Not confirmed", "Sunday may still be paused. Refresh to check."))
        # The feeder couldn't do it: the command's own red word, one detail line for all.
        for kind, word in (("feed", "Not fed"), ("meal_save", "Not saved"), ("meal_remove", "Not removed"),
                           ("pause", "Not paused"), ("resume", "Not resumed")):
            with self.subTest(kind=kind):
                text = views.result(_res("failed", "not_applied"), kind, 1, CTX)["text"]
                self.assertEqual((text["tone"], text["words"], text["detail"]),
                                 ("bad", word, "The feeder couldn't do it. Try again."))
                text = views.result(_res("failed", "superseded"), kind, 1, CTX)["text"]
                self.assertEqual((text["tone"], text["words"], text["detail"]),
                                 ("neutral", "Replaced", "A newer request took its place."))
        # Too soon / over the limit with no time known: the fallback (the page puts the time in).
        self.assertEqual(say("feed", "refused", "rate_limited"),
                         ("Not sent", "Too soon after the last feed. Try again in a moment."))
        self.assertEqual(say("feed", "refused", "cap_reached"), ("Not sent", "Feeding limit reached. Try again later."))

    def test_a_policy_refusal_tells_only_an_admin_where_to_look(self):
        from bdh_sdk import appliances as ap

        guest = "Not allowed from here."
        admin = "Not allowed from here. Check PetKit's permissions in Settings → Apps → PetKit."
        reasons = [r for r in views.NOT_ALLOWED if r in ap.POLICY_REASONS + ap.LINK_REASONS]
        self.assertTrue(reasons)
        for reason in reasons:
            for kind in (*views.KINDS, None):
                with self.subTest(reason=reason, kind=kind):
                    for is_admin, detail in ((False, guest), (True, admin)):
                        text = views.result(_res("refused", reason), kind, 1, CTX, admin=is_admin)["text"]
                        self.assertEqual((text["tone"], text["words"], text["detail"]), ("bad", "Not sent", detail))
        # Through the view, by role.
        self.assertEqual(views.NOT_ALLOWED_ADMIN, admin)

    def test_only_a_policy_refusal_names_settings_and_only_to_an_admin(self):
        for kind, state, reason, res in self.combos():
            with self.subTest(kind=kind, state=state, reason=reason):
                full = " ".join(views.result(res, kind, 1, CTX, admin=True)["text"].values())
                self.assertEqual("Settings" in full,
                                 state == "refused" and reason in (*views.NOT_ALLOWED, "control_not_approved"))
                # The one place an admin is sent to Connectors: the feeder's Allow control lives there.
                if reason != "control_not_approved":
                    self.assertNotIn("connector", full.lower())

    def test_each_command_reads_differently_from_feeding(self):
        """The class of bug: a schedule change worded as a feed ("Fed", "Check the bowl")."""
        for state in ("accepted", "observed", "timed_out"):
            feed = views.result(_res(state), "feed", 1, CTX)["text"]
            for kind in ("meal_save", "meal_remove", "pause", "resume"):
                with self.subTest(state=state, kind=kind):
                    other = views.result(_res(state), kind, 1, CTX)["text"]
                    self.assertNotEqual((other["words"], other["detail"]), (feed["words"], feed["detail"]))

    # -- SDK 0.67 (plan-delta-h2 §13.7, P1) ------------------------------------------------------------

    def say(self, kind, state, reason=None, final=False, admin=False):
        text = views.words(kind, state, reason, 1, CTX, admin, final=final)
        return text["tone"], text["words"], text["detail"]

    def test_a_schedule_edit_petkit_confirmed_is_done_in_its_own_words(self):
        # UX B4: an outlined green check ("conf", never the observed "good"), its head and second line.
        self.assertEqual(self.say("pause", "confirmed"),
                         ("conf", "Day paused", "No meals on Sunday. Confirmed by PetKit"))
        self.assertEqual(self.say("resume", "confirmed"), ("conf", "Day resumed", "Confirmed by PetKit"))
        self.assertEqual(self.say("meal_save", "confirmed"), ("conf", "Saved", "Confirmed by PetKit"))
        self.assertEqual(self.say("meal_remove", "confirmed"), ("conf", "Removed", "Confirmed by PetKit"))
        text = views.words("pause", "confirmed", None, 1, {}, False)
        self.assertEqual(text["detail"], "No meals that day. Confirmed by PetKit")
        for kind in views.KINDS[1:]:
            with self.subTest(kind=kind):
                self.assertTrue(self.say(kind, "confirmed")[2].endswith(views.CONFIRMED_BY))  # no period (UX r2)
                self.assertNotEqual(self.say(kind, "confirmed")[0], self.say(kind, "observed")[0])

    def test_fed_is_never_said_without_the_feeders_own_record(self):
        """Only ``observed`` (the attempt-bound feed record) is "Fed": never confirmed or a final Sent."""
        self.assertEqual(self.say("feed", "observed")[1], "Fed")
        for state, final in (("confirmed", False), ("dispatched", True), ("dispatched", False), ("accepted", False)):
            with self.subTest(state=state, final=final):
                tone, words, _detail = self.say("feed", state, final=final)
                self.assertNotEqual(words, "Fed")
                self.assertNotEqual(tone, "good")
        self.assertEqual(self.say("feed", "confirmed"), ("sent", "Sent", "Check the bowl to be sure."))

    def test_a_final_sent_is_visibly_not_the_pending_sent(self):
        for kind in (*views.KINDS, None):
            with self.subTest(kind=kind):
                final = self.say(kind, "dispatched", final=True)
                pending = self.say(kind, "dispatched")
                # UX B3: grey ⓘ "Sent" with where to look on the second line; only a feed names the bowl.
                line = "Check the bowl to be sure." if kind == "feed" else (
                    "Refresh to check." if kind is None else "Refresh the schedule to be sure.")
                self.assertEqual(final, ("sent", "Sent", line))
                waiting = "Waiting for the feeder" if kind == "feed" else "Waiting for the feeder…"
                self.assertEqual(pending, ("pending", "Sent", waiting))
                self.assertNotEqual(final[0], pending[0])  # the spinner is the pending tone's
                self.assertNotIn("…", final[2])

    @skipUnless(hasattr(views.ap, "Confirmed"), "SDK 0.67")
    def test_result_passes_the_hubs_final_through(self):
        from bdh_sdk import appliances as ap

        res = ap.CommandResult.from_dict({"command_id": "c1", "state": "dispatched", "final": True})
        out = views.result(res, "meal_save", None, CTX)
        self.assertIs(out["final"], True)
        self.assertEqual(out["text"]["words"], "Sent")
        self.assertEqual(out["text"]["tone"], "sent")

    def test_paused_reads_the_guest_safe_line_and_only_an_admin_hears_why(self):
        guest, admin = "Control is paused for now. Try again later.", "Control is paused for maintenance."
        for kind in (*views.KINDS, None):
            with self.subTest(kind=kind):
                self.assertEqual(self.say(kind, "refused", "paused"), ("bad", "Not sent", guest))
                self.assertEqual(self.say(kind, "refused", "paused", admin=True), ("bad", "Not sent", admin))
        for word in ("hub", "maintenance", "rollback", "admin", "settings"):
            self.assertNotIn(word, guest.lower())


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
