"""One-hold feed (plan-feed-one-hold §5, §7 P1-P3): ``petkit_feed`` has no screen confirm, so the page's
Feed button is the SDK hold (``data-bdh-hold``, bar, 3 s) and one hold sends the feed with the admin's page
ticket through ``views.feed``. Base ``feed`` keeps its screen confirm for everything else."""

import json
import os
import time
from unittest import mock, skipUnless

from bdh_sdk import appliance_contracts as ac
from bdh_sdk import appliances as ap
from django.test import Client, tag
from django.urls import reverse

from petkit.connector import contract
from petkit.tests.test_views import KEY, PageCase


class ContractTests(PageCase):
    """P1: the replacement control, and base feed untouched."""

    def test_petkit_feed_has_no_screen_confirm_and_no_guests(self):
        ctl = contract.PETKIT_FEEDER.controls["petkit_feed"]
        self.assertEqual((ctl.type, ctl.kind, ctl.unit, ctl.min, ctl.max), ("int", "action", "portions", 1, 5))
        self.assertIsNone(ctl.confirm)
        self.assertFalse(ctl.guest)
        self.assertEqual(ctl.observe, ac.BASE["pet_feeder/1"].controls["feed"].observe)

    def test_its_budget_is_portions_pooled_with_feed(self):
        rate = contract.PETKIT_FEEDER.controls["petkit_feed"].rate
        self.assertEqual(rate, {"min_interval_s": 120, "cap": "6/h", "amount_cap": ["6/h", "12/d"], "pool": "feed"})

    def test_base_feed_still_needs_the_hubs_sheet(self):
        merged = ac.effective(contract.PETKIT_FEEDER, ac.BASE["pet_feeder/1"])
        self.assertEqual(merged.controls["feed"].confirm, "screen")
        self.assertEqual(set(merged.controls), {"feed", "petkit_feed", "petkit_schedule_edit"})

    def test_it_is_one_new_control_for_the_admin_to_approve(self):
        old = ac.Contract.from_dict({**contract.PETKIT_FEEDER.to_dict(),
                                     "controls": {k: v.to_dict() for k, v in contract.PETKIT_FEEDER.controls.items()
                                                  if k != "petkit_feed"}})
        self.assertEqual(ac.authority_changes(old, contract.PETKIT_FEEDER), ["new control petkit_feed"])


class FeedViewTests(PageCase):
    """P2: ``views.feed`` sends ``petkit_feed`` with the page's ticket and its visitor id."""

    def post(self, portions, ticket=None, request_id="r1"):
        body = {"key": KEY, "portions": portions, "request_id": request_id}
        if ticket is not None:
            body["bdh_ticket"] = str(ticket)
        return Client().post(reverse("petkit_feed"), body, content_type="application/json")

    def test_the_admins_ticket_feeds_once(self):
        self.prime()
        t = self.hub.ticket(KEY, "petkit_feed", 2, request_id="r1")
        r = self.post(2, t)
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["state"], "accepted")
        (rec,) = self.hub.commands.values()
        self.assertEqual((rec["control"], rec["value"], rec["via"], rec["confirmation"]), ("petkit_feed", 2, "page", None))

    def test_no_ticket_sends_nothing(self):
        self.prime()
        r = self.post(1)
        self.assertEqual(r.json()["reason"], "needs_ticket")
        self.assertEqual(self.hub.commands, {})

    def test_a_guests_ticket_is_not_sent(self):
        self.prime()
        self.admin = False
        t = self.hub.ticket(KEY, "petkit_feed", 1, principal="guest", request_id="r1")
        r = self.post(1, t)
        self.assertEqual((r.json()["state"], r.json()["reason"]), ("refused", "guest_not_allowed"))
        self.assertEqual(r.json()["text"]["words"], "Not sent")

    def test_portions_outside_the_choices_are_refused_before_the_hub(self):
        self.prime()
        for bad in (0, 6, "2", None):
            with self.subTest(portions=bad):
                self.assertEqual(self.post(bad, self.hub.ticket(KEY, "petkit_feed", 1)).status_code, 400)
        self.assertEqual(self.hub.commands, {})

    def test_state_says_the_hold_is_the_way_to_feed(self):
        self.prime()
        device = self.state()["feeders"][0]
        self.assertEqual(device["feed"]["control"], "petkit_feed")

    def test_a_feeder_whose_contract_lacks_the_hold_keeps_the_sheet(self):
        self.prime()
        with mock.patch.object(ap.client, "contract", lambda key: ac.BASE["pet_feeder/1"], create=True):
            device = self.state()["feeders"][0]
        self.assertEqual(device["feed"]["control"], "feed")


# Stand in for the hub shell: embedded, with a ticket source that records each request.
SHELL = """() => {
  window.__tickets = []; window.__asked = [];
  Object.defineProperty(window.bdh, "embedded", { value: true, configurable: true });
  window.bdh.ticket = async (request) => { window.__tickets.push(request); return { ticket: `t-${window.__tickets.length}`, request_id: request.request_id }; };
  window.bdh.confirm = async (request) => { window.__asked.push(request); return { command_id: "sheet" }; };
  document.getElementById("refresh").click();
}"""


# The browser harness (Playwright) is only in the browser image. Import the module so its
# BrowserTests isn't collected here a second time.
try:
    from petkit.tests import test_ui as _ui
except ImportError:  # pragma: no cover
    _ui = None

if _ui is not None:
    @tag("browser")
    @skipUnless(os.environ.get("PETKIT_BROWSER_TESTS") == "1", "Run in the browser test image.")
    class HoldBrowserTests(_ui.BrowserTests):
        """P3: the hold on the page (UX turn 53)."""

        def open(self, shell=False, tab=None):
            self.page.goto(f'{self.live_server_url}{reverse("petkit_index")}')
            self.page.wait_for_function("document.getElementById('sync-label').textContent !== 'Loading'")
            if shell:
                self.page.evaluate(SHELL)
            self.page.wait_for_timeout(300)

        def posts(self):
            sent = []
            feed = reverse("petkit_feed")

            def handle(route):
                sent.append(json.loads(route.request.post_data or "{}"))
                route.fulfill(status=200, content_type="application/json",
                              body=json.dumps({"command_id": "c1", "state": "accepted", "reason": None,
                                               "final": False, "text": {"words": "Sending…"}}))
            self.page.route(lambda url: feed in url, handle)
            return sent

        def hold(self, ms):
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
            self.assertEqual(go.get_attribute("data-hold-variant"), "bar")
            self.assertEqual(go.get_attribute("data-hold-ms"), "3000")
            self.assertIsNotNone(go.get_attribute("data-bdh-hold"))
            self.assertEqual(self.label(), "Feed 1 portion")

        def test_one_full_hold_sends_one_feed_and_no_sheet(self):
            self.prime()
            self.rewrite(self.ready())
            sent = self.posts()
            self.open(shell=True)
            self.hold(3300)
            self.page.wait_for_function("window.__tickets.length === 1")
            self.page.wait_for_timeout(300)
            self.assertEqual(len(sent), 1)
            self.assertEqual((sent[0]["key"], sent[0]["portions"], sent[0]["bdh_ticket"]), (KEY, 1, "t-1"))
            self.assertEqual(self.page.evaluate("window.__asked"), [])
            self.assertEqual(self.page.locator("#feed-go").get_attribute("data-hold"), "pending")

        def test_letting_go_early_sends_nothing(self):
            self.prime()
            self.rewrite(self.ready())
            sent = self.posts()
            self.open(shell=True)
            self.hold(1500)
            self.page.wait_for_timeout(2500)
            self.assertEqual((sent, self.page.evaluate("window.__tickets")), ([], []))

        def test_a_guest_doesnt_see_feed_now(self):
            self.prime()
            self.open(shell=True)
            self.assertTrue(self.page.locator("section.pk-feed").is_visible())  # negative control: the admin does
            self.admin = False
            self.open(shell=True)
            self.assertFalse(self.page.locator("section.pk-feed").is_visible())

        def test_outside_the_shell_it_says_open_on_the_hub(self):
            self.prime()
            self.open()
            self.assertEqual(self.why(), "Open on the hub to feed")
            self.assertFalse(self.page.locator("#feed-go").is_visible())

        def test_a_cooldown_disables_the_hold_with_a_countdown(self):
            self.prime()
            soon = time.time() + 90

            def change(body):
                self.ready()(body)
                for device in body["feeders"]:
                    device["next_feed_at"] = soon
            self.rewrite(change)
            sent = self.posts()
            self.open(shell=True)
            self.assertTrue(self.page.locator("#feed-go").is_disabled())
            self.assertRegex(self.why(), r"^Next feed in 1:[23]\d\.$")
            self.hold(3300)
            self.assertEqual(sent, [])

    # Only this class's own cases: BrowserTests' are run once, in test_ui.
    for _name in [n for n in dir(_ui.BrowserTests) if n.startswith("test_") and n not in HoldBrowserTests.__dict__]:
        setattr(HoldBrowserTests, _name, None)
