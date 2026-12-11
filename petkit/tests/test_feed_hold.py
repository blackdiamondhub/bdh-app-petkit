"""One-hold feed, Fallback B r3 (plan-feed-one-hold): ``petkit_feed`` has no screen confirm and no rate of its
own. The guard is one feed in flight per feeder: the lock is taken at the send claim and held until the feed
settles (its own dispensed record: Fed; a refusal or a POST that never started: not sent). An uncertain send
keeps it until the command's observe window ends. Base ``feed`` keeps its sheet, its contract rate and the
connector's two-minute floor, and shares the lock.

Failing first: ``petkit_feed``, ``Gate.claim(hold_until=, gap=)``, ``Gate.settle`` and ``Gate.in_flight`` don't
exist yet.
"""

import json
import os
import uuid
from types import SimpleNamespace
from unittest import mock, skipUnless

from bdh_sdk import appliance_contracts as ac
from django.test import tag
from django.urls import reverse

from petkit.connector import cloud, contract, domain, worker, write
from petkit.tests import contract_03
from petkit.tests.test_connector import ConnectorCase, record
from petkit.tests.test_views import KEY, PageCase
from petkit.ui import views

HOLD = "petkit_feed"


# -- the contract -------------------------------------------------------------------------------------------

class ContractTests(PageCase):
    def ctl(self):
        return contract.PETKIT_FEEDER.controls[HOLD]

    def test_petkit_feed_is_base_feed_without_the_sheet_and_without_guests(self):
        base = ac.BASE["pet_feeder/1"].controls["feed"]
        ctl = self.ctl()
        self.assertEqual((ctl.type, ctl.kind, ctl.unit, ctl.min), ("int", "action", "portions", 1))
        self.assertIsNone(ctl.confirm)
        self.assertFalse(ctl.guest)
        self.assertEqual(ctl.observe, base.observe)

    def test_petkit_feed_has_no_rate_of_its_own(self):
        # Stefan: no artificial limits; the in-flight lock is the guard. No gap, no hourly cap.
        self.assertEqual(self.ctl().rate, {})
        self.assertNotIn("rate", self.ctl().to_dict())

    def test_its_portions_match_what_base_feed_allows_this_feeder(self):
        # Parity, so the two can't drift: the page's choices, and the max the worker describes for feed
        # (worker.py: ap.describe(key, {"feed": {"max": N}})).
        import ast
        import inspect

        self.assertEqual(self.ctl().max, max(domain.FEED_CHOICES))
        described = [ast.literal_eval(n.args[1]) for n in ast.walk(ast.parse(inspect.getsource(worker)))
                     if isinstance(n, ast.Call) and getattr(n.func, "attr", None) == "describe"]
        self.assertEqual(described, [{"feed": {"max": self.ctl().max}}])

    def test_base_feed_and_the_schedule_edit_are_untouched(self):
        old = ac.effective(contract_03.PETKIT_FEEDER, ac.BASE["pet_feeder/1"])
        new = ac.effective(contract.PETKIT_FEEDER, ac.BASE["pet_feeder/1"])
        for name in ("feed", "petkit_schedule_edit"):
            with self.subTest(control=name):
                self.assertEqual(new.controls[name].to_dict(), old.controls[name].to_dict())
        self.assertEqual(new.controls["feed"].confirm, "screen")
        self.assertEqual(contract.PETKIT_FEEDER.rate, contract_03.PETKIT_FEEDER.rate)

    def test_against_0_3_0b2_it_is_one_new_control_for_the_admin_to_approve(self):
        self.assertEqual(ac.authority_changes(contract_03.PETKIT_FEEDER, contract.PETKIT_FEEDER),
                         [f"new control {HOLD}"])


# -- the in-flight lock (gate unit) -------------------------------------------------------------------------

class LockTests(ConnectorCase):
    """``Gate.claim(device, hold_until=, gap=)``: one claim in flight per feeder, held until ``settle`` or
    ``hold_until``; ``gap`` (base feed only) is the old cooldown."""

    def setUp(self):
        super().setUp()
        self.clock[0] = 50_000.0

    def claim(self, gap=0, hold=180):
        return self.gate.claim("123", hold_until=self.clock[0] + hold, gap=gap)

    def test_a_held_lock_refuses_a_second_claim(self):
        self.assertIsNotNone(self.claim())
        self.assertTrue(self.gate.in_flight("123"))
        self.assertIsNone(self.claim())

    def test_settle_frees_it_at_once(self):
        first = self.claim()
        self.gate.settle("123", first)
        self.assertFalse(self.gate.in_flight("123"))
        self.assertIsNotNone(self.claim())  # no gap for petkit_feed

    def test_a_lock_past_its_hold_until_is_free(self):
        self.claim(hold=180)
        self.clock[0] += 179
        self.assertIsNone(self.claim())
        self.clock[0] += 2
        self.assertIsNotNone(self.claim())

    def test_a_stale_settle_or_release_never_frees_a_newer_claim(self):
        old = self.claim(hold=10)
        self.clock[0] += 11
        new = self.claim()
        self.assertIsNotNone(new)
        self.gate.settle("123", old)
        self.gate.release("123", old)
        self.assertTrue(self.gate.in_flight("123"))
        self.assertIsNone(self.claim())

    def test_the_lock_survives_a_restart(self):
        from petkit.connector import gate as gate_mod

        self.claim()
        again = gate_mod.Gate(self.gate.path, clock=lambda: self.clock[0])
        self.assertTrue(again.in_flight("123"))
        self.assertIsNone(again.claim("123", hold_until=self.clock[0] + 180, gap=0))

    def test_the_gap_applies_only_when_asked(self):
        self.gate.settle("123", self.claim())
        self.clock[0] += 30
        self.assertIsNone(self.claim(gap=120))  # base feed: still within its two minutes
        self.assertIsNotNone(self.claim(gap=0))  # petkit_feed: free once settled


class CutoverTests(ConnectorCase):
    """Reviewer HIGH 1: a 0.3.0b2 store's last attempt becomes a held lock for the observe window, counted
    from that attempt, once, on first start of the new gate. The store is written by the real 0.3.0b2 gate."""

    def legacy(self, at):
        import tempfile

        from petkit.tests import gate_03

        path = os.path.join(tempfile.mkdtemp(prefix="petkit-legacy-"), "gate.sqlite3")
        now = [at - 1000]  # the 0.3 store starts its own two-minute floor at creation
        old = gate_03.Gate(path, clock=lambda: now[0])
        old.left("init")
        now[0] = at
        self.assertIsNotNone(old.claim("123"))
        return path

    def new(self, path, at):
        from petkit.connector import gate as gate_mod

        return gate_mod.Gate(path, clock=lambda: at)

    def test_a_recent_legacy_attempt_is_held_for_the_window_from_that_attempt(self):
        from petkit.connector import gate as gate_mod

        path = self.legacy(1000.0)
        g = self.new(path, 1010.0)
        self.assertTrue(g.in_flight("123"))
        self.assertIsNone(g.claim("123", hold_until=1200.0, gap=0))
        later = self.new(path, 1000.0 + gate_mod.LEGACY_HOLD + 1)
        self.assertFalse(later.in_flight("123"))
        self.assertIsNotNone(later.claim("123", hold_until=2000.0, gap=0))

    def test_an_old_legacy_attempt_is_not_locked(self):
        from petkit.connector import gate as gate_mod

        path = self.legacy(1000.0)
        self.assertFalse(self.new(path, 1000.0 + gate_mod.LEGACY_HOLD + 5).in_flight("123"))

    def test_the_migration_runs_once(self):
        path = self.legacy(1000.0)
        self.assertTrue(self.new(path, 1010.0).in_flight("123"))
        # A settled hold feed after the cutover isn't re-locked from its last_attempt by a second open.
        g2 = self.new(path, 1300.0)
        claim = g2.claim("123", hold_until=1500.0, gap=0)
        g2.settle("123", claim)
        self.assertFalse(self.new(path, 1301.0).in_flight("123"))


# -- the executor, through the fake hub's page ticket --------------------------------------------------------

class HoldFeedTests(ConnectorCase):
    """``petkit_feed`` takes ``feed``'s whole executor path (account, device, preflight, one POST, record
    correlation), with the lock instead of the cooldown."""

    def setUp(self):
        super().setUp()
        self.gate.clock = self.hub.now  # observe_by and the lock on one clock
        self.connect()

    def hold(self, portions=1, principal="admin"):
        rid = uuid.uuid4().hex
        t = self.hub.ticket(self.key, HOLD, portions, principal=principal, request_id=rid)
        payload = {"key": self.key, "control": HOLD, "value": portions, "ticket": t, "request_id": rid}
        if getattr(t, "vid", None) is not None:
            payload["vid"] = t.vid
        return self.hub._op_command(payload)

    def test_one_hold_is_one_write_and_fed_only_on_its_own_record(self):
        res = self.hold(3)
        self.assertEqual(self.state(res), ("dispatched", None))
        self.assertEqual(self.cloud.feeds, [("123", 30)])
        self.assertEqual(self.hub.writes_permitted(res["command_id"]), 1)
        self.assertTrue(self.gate.in_flight("123"))
        worker.sync_once()
        self.assertEqual(self.state(res), ("observed", None))
        self.assertFalse(self.gate.in_flight("123"))  # Fed: ready again at once

    def test_after_fed_the_next_hold_goes_straight_through(self):
        self.hold(1)
        worker.sync_once()
        again = self.hold(1)
        self.assertEqual(self.state(again), ("dispatched", None))
        self.assertEqual(len(self.vendor.writes), 2)

    def test_the_mi_feeder_with_no_record_id_is_fed_and_free_again_at_once(self):
        # Recorded MI response (Fresh Element Solo, 2026-12-10): the manual feed answers None.
        self.cloud.feed_answer = None
        first = self.hold(1)
        self.assertEqual(self.state(first), ("dispatched", None))
        worker.sync_once()
        self.assertEqual(self.state(first), ("observed", None))
        self.assertFalse(self.gate.in_flight("123"))
        again = self.hold(1)
        self.assertEqual(self.state(again), ("dispatched", None))
        worker.sync_once()
        self.assertEqual(self.state(again), ("observed", None))  # its own, newer record
        self.assertEqual(len(self.vendor.writes), 2)

    def test_with_no_record_id_and_no_record_the_lock_holds_until_the_window_ends(self):
        self.cloud.feed_answer, self.cloud.dispense = None, False
        first = self.hold(1)
        worker.sync_once()
        self.assertEqual(self.state(self.hold(1)), ("refused", "busy"))
        self.hub.advance(240)  # past observe_by: the hub ends it; the page says Sent · Check the bowl
        self.assertEqual(self.state(first), ("timed_out", None))
        self.assertEqual(self.state(self.hold(1)), ("dispatched", None))

    def test_a_second_hold_while_one_is_in_flight_is_refused_with_no_write(self):
        self.cloud.dispense = False  # the feeder hasn't logged it yet
        first = self.hold(1)
        self.assertEqual(self.state(first), ("dispatched", None))
        worker.sync_once()
        second = self.hold(1)
        self.assertEqual(self.state(second), ("refused", "busy"))
        self.assertEqual(len(self.vendor.writes), 1)

    def test_an_uncertain_send_holds_the_lock_until_the_observe_window_ends(self):
        self.cloud.fail_feed = TimeoutError()
        self.harness.strict = False
        first = self.hold(1)
        self.assertNotIn(self.state(first)[0], ("refused", "observed"))
        self.cloud.fail_feed = None
        self.hub.advance(170)  # inside the observe window (send_by + base feed's 180 s)
        self.assertEqual(self.state(self.hold(1)), ("refused", "busy"))
        self.assertEqual(len(self.vendor.writes), 1)
        self.hub.advance(60)  # past observe_by: the page shows Not confirmed; a new hold may go
        self.assertEqual(self.state(self.hold(1)), ("dispatched", None))
        self.assertEqual(len(self.vendor.writes), 2)

    def test_an_error_answer_after_the_post_started_holds_the_lock_too(self):
        # Conservative until the reviewer rules: a vendor error JSON after the POST may still have fed.
        self.cloud.fail_feed = cloud.CloudError("PetKit said no")
        self.harness.strict = False
        self.hold(1)
        self.cloud.fail_feed = None
        self.assertTrue(self.gate.in_flight("123"))
        self.assertEqual(self.state(self.hold(1)), ("refused", "busy"))
        self.assertEqual(len(self.vendor.writes), 1)

    def test_a_feeder_that_cant_feed_refuses_without_writing_or_holding(self):
        for state, model, reason in (({"pim": 0}, "d4", "offline"), ({"feeding": 1}, "d4", "busy"),
                                     ({"errorCode": "E7", "errorMsg": "jam"}, "d4", "device_refused"),
                                     ({}, "d3", "device_refused")):
            with self.subTest(reason=reason, model=model):
                self.cloud.state, self.cloud.model = state, model
                self.assertEqual(self.state(self.hold(1)), ("refused", reason))
                self.assertEqual(self.vendor.writes, [])
                self.assertFalse(self.gate.in_flight("123"))

    def test_a_refused_permit_sends_nothing_and_frees_the_lock(self):
        self.hub.on_preflight = lambda payload: self.hub.bump_epoch(self.key)
        self.assertEqual(self.state(self.hold(1)), ("refused", "authority_changed"))
        self.assertEqual(self.vendor.writes, [])
        self.assertFalse(self.gate.in_flight("123"))

    def test_the_lock_is_shared_with_base_feed_both_ways(self):
        self.cloud.dispense = False
        self.hold(1)
        self.hub.advance(130)  # past base feed's own hub interval, still inside the observe window
        self.assertEqual(self.state(self.feed(1)), ("refused", "busy"))
        self.hub.advance(60)  # the hold's window is over
        self.assertEqual(self.state(self.feed(1)), ("dispatched", None))
        self.assertEqual(self.state(self.hold(1)), ("refused", "busy"))  # base feed in flight now
        self.assertEqual(len(self.vendor.writes), 2)

    def test_base_feed_keeps_its_two_minute_floor_after_a_hold(self):
        self.hold(1)
        worker.sync_once()  # Fed: the lock is free
        self.hub.advance(30)
        self.assertEqual(self.state(self.feed(1)), ("refused", "busy"))
        self.assertEqual(self.state(self.hold(1)), ("dispatched", None))  # the hold has no floor

    def test_values_outside_1_to_5_are_refused_before_any_read(self):
        reads_before = self.vendor.reads
        for bad in (0, 6, "1", True, 1.0):
            with self.subTest(value=bad):
                answer = write.execute(SimpleNamespace(local_id=self.local_id, key=self.key),
                                       SimpleNamespace(control=HOLD, value=bad))
                self.assertEqual(answer.reason, "invalid_value")
        self.assertEqual(self.vendor.reads, reads_before)

    def test_a_guest_never_feeds_by_hold_even_on_a_shared_feeder(self):
        self.share_feed()
        res = self.hold(1, principal="guest")
        self.assertEqual(res["state"], "refused")
        self.assertEqual(self.vendor.writes, [])
        self.assertFalse(self.gate.in_flight("123"))

    def test_a_feed_from_elsewhere_never_settles_the_hold(self):
        self.cloud.dispense = False
        res = self.hold(1)
        self.cloud.records.append(record("elsewhere", 30100, 10))
        worker.sync_once()
        self.assertEqual(self.state(res), ("dispatched", None))
        self.assertTrue(self.gate.in_flight("123"))


# -- the page's state and words --------------------------------------------------------------------------------

class FeedViewTests(PageCase):
    """``views.feed``: the page's hold sends ``petkit_feed`` with the shell's page ticket; nothing else does."""

    def post(self, portions, ticket=None, request_id="r1"):
        from django.test import Client

        body = {"key": KEY, "portions": portions, "request_id": request_id}
        if ticket is not None:
            body["bdh_ticket"] = str(ticket)
        return Client().post(reverse("petkit_feed"), body, content_type="application/json")

    def test_the_admins_ticket_feeds_once_by_page(self):
        self.prime()
        r = self.post(2, self.hub.ticket(KEY, HOLD, 2, request_id="r1"))
        self.assertEqual(r.status_code, 200, r.content)
        (rec,) = self.hub.commands.values()
        self.assertEqual((rec["control"], rec["value"], rec["via"]), (HOLD, 2, "page"))

    def test_no_ticket_sends_nothing(self):
        self.prime()
        self.assertEqual(self.post(1).json()["reason"], "needs_ticket")
        self.assertEqual(self.hub.commands, {})

    def test_portions_outside_1_to_5_never_reach_the_hub(self):
        self.prime()
        for bad in (0, 6, "2", None, True):
            with self.subTest(portions=bad):
                self.assertEqual(self.post(bad, self.hub.ticket(KEY, HOLD, 1)).status_code, 400)
        self.assertEqual(self.hub.commands, {})


class HoldStateTests(PageCase):
    def test_state_names_the_hold_and_says_when_a_feed_is_in_flight(self):
        self.prime()
        device = self.state()["feeders"][0]
        self.assertEqual(device["feed"]["control"], HOLD)
        self.assertIn("in_flight", device)
        self.assertEqual([c["portions"] for c in device["feed"]["choices"]], [1, 2, 3, 4, 5])

    def test_no_next_feed_countdown_for_the_hold(self):
        self.prime()
        with mock.patch.object(views.ap.client, "next_allowed", side_effect=AssertionError("asked")):
            device = self.state()["feeders"][0]
        self.assertIsNone(device.get("next_feed_at"))

    def test_the_in_flight_words_are_ux_s(self):
        self.assertEqual(views.words("feed", "accepted", None)["words"], "Sending")
        sent = views.words("feed", "dispatched", None)
        self.assertEqual((sent["words"], sent["detail"]), ("Sent", "Waiting for the feeder"))
        fed = views.words("feed", "observed", None, portions=3)
        self.assertEqual((fed["tone"], fed["words"], fed["detail"]), ("good", "Fed", "3 portions"))
        unknown = views.words("feed", "timed_out", None)
        # The approved 0.3 words (they match the hub's own not-confirmed line for a feed).
        self.assertEqual((unknown["tone"], unknown["words"]), ("warn", "Not confirmed"))
        self.assertIn("Check the bowl", unknown["detail"])


# -- the page (browser) ----------------------------------------------------------------------------------------

SHELL = """() => {
  window.__tickets = []; window.__asked = [];
  Object.defineProperty(window.bdh, "embedded", { value: true, configurable: true });
  window.bdh.ticket = async (request) => { window.__tickets.push(request); return { ticket: `t-${window.__tickets.length}`, request_id: request.request_id }; };
  window.bdh.confirm = async (request) => { window.__asked.push(request); return { command_id: "sheet" }; };
  document.getElementById("refresh").click();
}"""

try:
    from petkit.tests import test_ui as _ui
except ImportError:  # pragma: no cover
    _ui = None

if _ui is not None:
    @tag("browser")
    @skipUnless(os.environ.get("PETKIT_BROWSER_TESTS") == "1", "Run in the browser test image.")
    class HoldBrowserTests(_ui.BrowserTests):
        """UX turn 53 and the in-flight words: one hold, no sheet, locked while in flight, ready at once."""

        def open(self, shell=False):
            self.page.goto(f'{self.live_server_url}{reverse("petkit_index")}')
            self.page.wait_for_function("document.getElementById('sync-label').textContent !== 'Loading'")
            if shell:
                self.page.evaluate(SHELL)
            self.page.wait_for_timeout(300)

        def posts(self, then=("dispatched", "observed")):
            sent, feed, status = [], reverse("petkit_feed"), "/command/"
            states = list(then)

            def on_feed(route):
                sent.append(json.loads(route.request.post_data or "{}"))
                route.fulfill(status=200, content_type="application/json",
                              body=json.dumps({"command_id": "c1", "state": "accepted", "final": False,
                                               "text": {"tone": "pending", "words": "Sending", "detail": ""}}))

            def on_status(route):
                state = states.pop(0) if states else then[-1]
                route.fulfill(status=200, content_type="application/json",
                              body=json.dumps({"command_id": "c1", "state": state, "final": state != "dispatched",
                                               "text": views.words("feed", state, None, portions=1)}))
            self.page.route(lambda url: feed in url, on_feed)
            self.page.route(lambda url: status in url, on_status)
            return sent

        def hold(self, ms):
            self.page.locator("#feed-go").wait_for(state="visible", timeout=5_000)
            box = self.page.locator("#feed-go").bounding_box()
            self.page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
            self.page.mouse.down()
            self.page.wait_for_timeout(ms)
            self.page.mouse.up()

        def test_the_feed_button_is_the_sdk_hold_bar(self):
            self.prime()
            self.rewrite(self.ready())
            self.open(shell=True)
            go = self.page.locator("#feed-go")
            self.assertIsNotNone(go.get_attribute("data-bdh-hold"))
            self.assertEqual((go.get_attribute("data-hold-variant"), go.get_attribute("data-hold-ms")),
                             ("bar", "3000"))
            self.assertEqual(self.label(), "Feed 1 portion")

        def test_one_full_hold_sends_one_feed_and_no_sheet_then_is_ready_at_once(self):
            self.prime()
            self.rewrite(self.ready())
            sent = self.posts()
            self.open(shell=True)
            self.hold(3300)
            self.page.wait_for_function("window.__tickets.length === 1")
            self.assertEqual(len(sent), 1)
            self.assertEqual((sent[0]["key"], sent[0]["portions"], sent[0]["bdh_ticket"]), (KEY, 1, "t-1"))
            self.assertEqual(self.page.evaluate("window.__asked"), [])
            self.assertTrue(self.page.locator("#feed-go").is_disabled())  # locked while in flight
            self.page.wait_for_function("document.body.innerText.includes('Fed')", timeout=10_000)
            self.assertFalse(self.page.locator("#feed-go").is_disabled())  # no countdown after Fed

        def test_letting_go_early_sends_nothing(self):
            self.prime()
            self.rewrite(self.ready())
            sent = self.posts()
            self.open(shell=True)
            self.hold(1500)
            self.page.wait_for_timeout(2500)
            self.assertEqual((sent, self.page.evaluate("window.__tickets")), ([], []))

        def test_an_unknown_result_is_amber_not_confirmed(self):
            self.prime()
            self.rewrite(self.ready())
            self.posts(then=("dispatched", "timed_out"))
            self.open(shell=True)
            self.hold(3300)
            self.page.wait_for_function("document.body.innerText.includes('Not confirmed')", timeout=10_000)
            self.assertIn("Check the bowl", self.page.inner_text("body"))
            self.assertFalse(self.page.locator("#feed-go").is_disabled())

        def test_a_feed_in_flight_at_page_load_locks_the_button(self):
            self.prime()

            def change(body):
                self.ready()(body)
                for device in body["feeders"]:
                    device["in_flight"] = True
            self.rewrite(change)
            sent = self.posts()
            self.open(shell=True)
            self.assertTrue(self.page.locator("#feed-go").is_disabled())
            # UX: exactly the live sent-and-waiting state, never the amber line.
            self.assertTrue(self.page.locator("#feed-why").is_hidden())
            self.assertEqual(self.page.inner_text("#result").split(), ["Sent", "Waiting", "for", "the", "feeder"])
            self.assertEqual(self.page.get_attribute("#feed-go", "class").count("pk-busy"), 1)
            self.assertTrue(all(c.is_disabled() for c in self.page.locator(".pk-chip").all()))
            self.hold(3300)
            self.assertEqual(sent, [])

        def test_a_guest_doesnt_see_feed_now(self):
            self.prime()
            self.open(shell=True)
            self.assertTrue(self.page.locator("section.pk-feed").is_visible())  # negative control
            self.admin = False
            self.open(shell=True)
            self.assertFalse(self.page.locator("section.pk-feed").is_visible())
            # UX: the card ends after the facts, with no divider or space where Feed now was.
            for width in (1920, 390):
                self.page.set_viewport_size({"width": width, "height": 844 if width < 600 else 1080})
                facts = self.page.evaluate(
                    "(() => { const f = document.querySelector('.pk-facts'), s = getComputedStyle(f);"
                    " return [s.borderBottomWidth, s.paddingBottom, s.marginBottom,"
                    " Math.round(f.closest('.pk-card').getBoundingClientRect().bottom - f.getBoundingClientRect().bottom)]; })()")
                self.assertEqual(facts[:3], ["0px", "0px", "0px"], width)
                self.assertLessEqual(facts[3], 29, width)  # just the card's own padding and border

        def test_a_refresh_that_changes_the_amount_mid_hold_cancels_it(self):
            # Reviewer HIGH 2: the hold is bound to the feeder and amount it started on.
            self.prime()
            self.rewrite(self.ready())
            sent = self.posts()
            self.open(shell=True)
            box = self.page.locator("#feed-go").bounding_box()
            self.page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
            self.page.mouse.down()
            self.page.wait_for_timeout(800)

            def two(body):
                self.ready()(body)
                for device in body["feeders"]:
                    device["feed"]["last_portions"] = 2
            self.rewrite(two)
            self.page.evaluate("document.getElementById('refresh').click()")
            self.page.wait_for_function("document.querySelector('.pk-go-label').textContent === 'Feed 2 portions'")
            self.page.wait_for_timeout(3000)
            self.page.mouse.up()
            self.page.wait_for_timeout(500)
            self.assertEqual((sent, self.page.evaluate("window.__tickets")), ([], []))

        def test_outside_the_shell_it_says_open_on_the_hub(self):
            self.prime()
            self.open()
            self.assertEqual(self.why(), "Open on the hub to feed")
            self.assertFalse(self.page.locator("#feed-go").is_visible())

        @skipUnless(_ui.SHOTS, "Shots only (PETKIT_SHOTS).")
        def test_shots_for_ux(self):
            """Every state of the one-hold feed, at the wall screen, the desktop widths and a phone."""
            for width in (1920, 390):
                tag_ = f"hold-{width}"
                self.page = self.new_page(width, 844 if width < 600 else 1080)
                self.prime()
                self.rewrite(self.ready())
                self.posts(then=("dispatched", "dispatched", "observed"))
                self.open(shell=True)
                self.shot(f"{tag_}-1-idle")
                box = self.page.locator("#feed-go").bounding_box()
                self.page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
                self.page.mouse.down()
                self.page.wait_for_timeout(1500)
                self.shot(f"{tag_}-2-holding")
                self.page.wait_for_timeout(1700)
                self.page.mouse.up()
                self.page.wait_for_function("document.body.innerText.includes('Waiting for the feeder')", timeout=10_000)
                self.shot(f"{tag_}-3-sent-waiting")
                self.page.wait_for_function("document.body.innerText.includes('Fed')", timeout=15_000)
                self.shot(f"{tag_}-4-fed")
                # Not confirmed
                self.page = self.new_page(width, 844 if width < 600 else 1080)
                self.rewrite(self.ready())
                self.posts(then=("dispatched", "timed_out"))
                self.open(shell=True)
                self.hold(3300)
                self.page.wait_for_function("document.body.innerText.includes('Not confirmed')", timeout=10_000)
                self.shot(f"{tag_}-5-not-confirmed")
                # In flight at page load

                def change(body):
                    self.ready()(body)
                    for device in body["feeders"]:
                        device["in_flight"] = True
                self.page = self.new_page(width, 844 if width < 600 else 1080)
                self.rewrite(change)
                self.open(shell=True)
                self.shot(f"{tag_}-6-in-flight")
                # Off the hub shell
                self.page = self.new_page(width, 844 if width < 600 else 1080)
                self.open()
                self.shot(f"{tag_}-7-off-shell")
                # Guest
                self.admin = False
                self.page = self.new_page(width, 844 if width < 600 else 1080)
                self.open(shell=True)
                self.shot(f"{tag_}-8-guest")
                self.admin = True

    for _name in [n for n in dir(_ui.BrowserTests) if n.startswith("test_") and n not in HoldBrowserTests.__dict__]:
        setattr(HoldBrowserTests, _name, None)
