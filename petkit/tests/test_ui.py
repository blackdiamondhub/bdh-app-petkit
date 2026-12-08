"""The PetKit page in a real browser: what the feed button says, what guests see, and layout at every width.

Feeding goes through the hub's hold-to-confirm sheet (``bdh.confirm``), so the tests stand in for the
shell by giving ``window.bdh`` an ``embedded`` flag and a ``confirm`` that records what it was asked.
The page's state JSON comes from the real view over a primed snapshot and a FakeAppliances hub;
a few cases rewrite that JSON in flight (two feeders, a hub limit) rather than faking the server.
"""

import json
import os
import time
from unittest import mock, skipUnless

from bdh_sdk.testing import FakeAppliances, VendorDouble, install_fake_appliances
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.test import tag
from django.urls import reverse

from petkit.connector import cloud, reads, snapshot
from petkit.tests.test_connector import CREDENTIALS, FakeCloud
from petkit.ui import views

KEY = "kitchen_feeder"
WIDTHS = (390, 601, 768, 1024, 1280, 1440, 1680, 1920)
SHOTS = os.environ.get("PETKIT_SHOTS")
# Stand in for the hub shell: embedded, with a confirm sheet that records each request.
SHELL = """() => {
  window.__asked = [];
  Object.defineProperty(window.bdh, "embedded", { value: true, configurable: true });
  window.bdh.confirm = async (request) => { window.__asked.push(request); return { command_id: "cmd-1" }; };
  document.getElementById("refresh").click();
}"""
# Anything inside the app that sticks out of the viewport or its card.
OVERFLOW = """() => {
  const out = [];
  const width = document.documentElement.clientWidth;
  document.querySelectorAll('.pk *').forEach((el) => {
    if (el.closest('[hidden]') || el.closest('dialog')) return;
    const box = el.getBoundingClientRect();
    if (!box.width) return;
    if (box.right > width + 0.5 || box.left < -0.5) out.push(el.id || el.className || el.tagName);
  });
  if (document.documentElement.scrollWidth > width + 0.5) out.push('page');
  return out;
}"""


@tag("browser")
@skipUnless(os.environ.get("PETKIT_BROWSER_TESTS") == "1", "Run in the browser test image.")
class BrowserTests(StaticLiveServerTestCase):
    def setUp(self):
        self.admin = True
        for target, attr, value in ((cloud, "credentials", lambda: CREDENTIALS),
                                    (views, "is_admin", lambda request: self.admin),
                                    (views, "is_night", lambda: False)):
            patcher = mock.patch.object(target, attr, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.cloud = FakeCloud(VendorDouble())
        self.account = cloud.account_hash(CREDENTIALS)
        self.local_id = reads.local_id(self.account, {"id": "123", "sn": "private-serial"})
        snapshot.clear()
        self.addCleanup(snapshot.clear)
        fake = install_fake_appliances(FakeAppliances("petkit", auto_dispatch=False))
        self.hub = fake.__enter__()
        self.addCleanup(fake.__exit__, None, None, None)
        from playwright.sync_api import sync_playwright
        self.playwright = sync_playwright().start()
        self.addCleanup(self.playwright.stop)
        self.browser = self.playwright.chromium.launch(args=["--no-sandbox"])
        self.addCleanup(self.browser.close)
        self.errors = []
        self.page = self.new_page(1920, 1080)

    def new_page(self, width, height):
        context = self.browser.new_context(viewport={"width": width, "height": height})
        self.addCleanup(context.close)
        page = context.new_page()
        page.on("pageerror", lambda error: self.errors.append(str(error)))
        return page

    def tearDown(self):
        self.assertEqual(self.errors, [])

    def prime(self, status="connected"):
        snapshot.ok(self.account, self.cloud.entries())
        snapshot.registered(self.account, "123", status, KEY if status == "connected" else None)
        if status == "connected" and KEY not in self.hub.appliances:
            self.hub.add(KEY, "petkit.feeder/1", "Kitchen feeder", local_id=self.local_id, connector="petkit",
                         values={"online": True})

    def rewrite(self, change):
        """Pass every state response through ``change(body)`` before the page sees it."""
        state = reverse("petkit_state")

        def handle(route):
            response = route.fetch()
            body = response.json()
            change(body)
            route.fulfill(response=response, body=json.dumps(body))
        self.page.route(lambda url: state in url, handle)

    def ready(self):
        """A feeder whose own cooldown has passed (a new store starts with one), so only the hub limits it."""
        def change(body):
            for device in body["feeders"]:
                device["feed"]["cooldown_seconds"] = 0
        return change

    def open(self, shell=False, tab=None):
        self.page.goto(f'{self.live_server_url}{reverse("petkit_index")}')
        self.page.wait_for_function("document.getElementById('sync-label').textContent !== 'Loading'")
        if shell:
            self.page.evaluate(SHELL)
        if tab:
            self.page.click(f"#tab-{tab}")
        self.page.wait_for_timeout(300)

    def label(self):
        return self.page.locator("#feed-go .pk-go-label").inner_text()

    def shot(self, name):
        if SHOTS:
            os.makedirs(SHOTS, exist_ok=True)
            self.page.screenshot(path=os.path.join(SHOTS, f"{name}.png"), full_page=True)

    # -- the feed button ------------------------------------------------------------------------------

    def test_a_feeder_the_hub_hasnt_connected_waits_and_says_where_to_connect_it(self):
        self.prime("proposed")
        self.open(shell=True)
        self.assertEqual(self.label(), "Waiting to connect")
        self.assertTrue(self.page.locator("#feed-go").is_disabled())
        self.assertTrue(self.page.locator("#connect-note").is_visible())
        self.assertIn("Settings → Connectors", self.page.locator("#connect-text").inner_text())
        # The readings still show.
        self.assertEqual(self.page.locator("#online-text").inner_text(), "Online")
        self.shot("admin-proposed-1920")

    def test_outside_the_hub_shell_the_button_sends_people_to_the_hub(self):
        self.prime()
        self.open()
        self.assertEqual(self.label(), "Open on the hub to feed")
        self.assertTrue(self.page.locator("#feed-go").is_disabled())
        self.assertFalse(self.page.locator("#connect-note").is_visible())

    def test_in_the_shell_a_feed_goes_to_the_hubs_confirm_sheet_once(self):
        self.prime()
        self.rewrite(self.ready())
        self.open(shell=True)
        self.assertEqual(self.label(), "Feed 1 portion")
        self.page.click("#feed-go")
        self.page.wait_for_function("window.__asked.length === 1")
        asked = self.page.evaluate("window.__asked")
        self.assertEqual((asked[0]["key"], asked[0]["control"], asked[0]["value"]), (KEY, "feed", 1))
        self.assertTrue(asked[0]["request_id"])
        self.page.wait_for_function("!document.getElementById('result').hidden")
        self.shot("admin-sent-1920")

    def test_the_hubs_next_allowed_time_counts_down_then_becomes_a_limit(self):
        self.prime()
        soon = {"at": time.time() + 90}
        ready = self.ready()

        def change(body):
            ready(body)
            body["feeders"][0]["next_feed_at"] = soon["at"]
        self.rewrite(change)
        self.open(shell=True)
        self.assertRegex(self.label(), r"^Next feed \d+:\d\d$")
        soon["at"] = time.time() + 3000
        self.page.click("#refresh")
        self.page.wait_for_function("document.querySelector('#feed-go .pk-go-label').textContent.startsWith('Limit')")
        self.assertRegex(self.label(), r"^Limit reached · try at \d")
        self.assertTrue(self.page.locator("#feed-go").is_disabled())

    def test_two_feeders_get_a_switch_and_one_feeder_doesnt(self):
        self.prime()
        many = {"on": False}

        def twin(body):
            if many["on"]:
                second = json.loads(json.dumps(body["feeders"][0]))
                second.update(id="456", name="Garage feeder")
                body["feeders"].append(second)
        self.rewrite(twin)
        self.open(shell=True)
        self.assertFalse(self.page.locator("#feeder-switch").is_visible())
        many["on"] = True
        self.page.click("#refresh")
        self.page.wait_for_function("!document.getElementById('feeder-switch').hidden")
        self.assertEqual(self.page.locator("#feeder-pick option").all_inner_texts()[1], "Garage feeder")

    # -- roles ----------------------------------------------------------------------------------------

    def test_schedule_actions_are_hidden_not_greyed_for_guests_and_outside_the_shell(self):
        self.prime()
        self.admin = False
        self.open(shell=True, tab="schedule")
        self.assertFalse(self.page.locator("#schedule-actions").is_visible())
        self.assertTrue(self.page.locator("#schedule-note").is_visible())
        self.shot("guest-schedule-1920")
        self.admin = True
        self.open(tab="schedule")
        self.assertFalse(self.page.locator("#schedule-actions").is_visible())

    def test_guest_text_never_mentions_updating_and_the_connect_note_never_mentions_the_hub(self):
        self.admin = False
        self.prime("proposed")
        for tab in (None, "schedule", "history"):
            self.open(shell=True, tab=tab)
            # "Updated 9:41 PM" is the sync time; "Update" as an instruction never shows.
            self.assertNotRegex(self.page.locator("#petkit-app").inner_text(), r"\bUpdate\b")
        self.open(shell=True)
        note = self.page.locator("#connect-text").inner_text()
        self.assertEqual(note, "Feeding isn't available here right now.")
        self.assertNotIn("hub", note.lower())
        self.assertNotIn("Settings", note)
        self.shot("guest-proposed-1920")

    def test_history_lists_requests_under_requested_here_for_every_role(self):
        self.prime()
        for admin in (True, False):
            self.admin = admin
            self.open(shell=True, tab="history")
            self.assertEqual(self.page.locator(".pk-requests h3").inner_text(), "Requested here")

    # -- layout ---------------------------------------------------------------------------------------

    def test_nothing_overflows_from_phone_to_the_wall_screen(self):
        self.prime()
        for width in WIDTHS:
            self.page = self.new_page(width, 844 if width < 600 else 1080)
            self.rewrite(self.ready())
            for role, tab in [(r, t) for r in ("admin", "guest") for t in (None, "schedule", "history")]:
                self.admin = role == "admin"
                with self.subTest(width=width, role=role, tab=tab):
                    self.open(shell=True, tab=tab)
                    self.assertEqual(self.page.evaluate(OVERFLOW), [])
                    if tab is None:
                        self.assertGreaterEqual(self.page.locator("#feed-go").bounding_box()["height"], 48)
                    self.shot(f"{role}-{tab or 'today'}-{width}")
