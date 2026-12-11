"""The PetKit page in a real browser: what the feed button says, what guests see, and layout at every width.

Feeding is one hold on Feed (0.4): the shell mints a page ticket (``bdh.ticket``) and the page POSTs it to
the app's feed view. The tests stand in for the shell by giving ``window.bdh`` an ``embedded`` flag, a
``ticket`` and a ``confirm`` (the schedule's sheet) that record what they were asked, and answer the feed
POST with cmd-1, cmd-2... The hold is shortened to 300 ms (``self.go()``).
The page's state JSON comes from the real view over a primed snapshot and a FakeAppliances hub;
a few cases rewrite that JSON in flight (two feeders, a hub limit) rather than faking the server.
"""

import json
import os
import time
from datetime import datetime, timedelta
from unittest import mock, skipUnless
from urllib.parse import parse_qs, urlsplit

from bdh_sdk.testing import FakeAppliances, VendorDouble, install_fake_appliances
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.test import tag
from django.urls import reverse

from petkit.connector import cloud, reads, snapshot
from petkit.tests.test_connector import CREDENTIALS, ZONE, FakeCloud, record
from petkit.ui import views

KEY = "kitchen_feeder"
WIDTHS = (390, 601, 768, 1024, 1280, 1440, 1680, 1920)
SHOTS = os.environ.get("PETKIT_SHOTS")
# Stand in for the hub shell: embedded, with a confirm sheet that records each request and
# answers cmd-1, cmd-2... (or turns it away with window.__reject, as the hub's sheet does).
SHELL = """() => {
  window.__asked = [];
  Object.defineProperty(window.bdh, "embedded", { value: true, configurable: true });
  window.bdh.confirm = async (request) => {
    window.__asked.push(request);
    if (window.__reject) throw window.__reject;
    return { command_id: `cmd-${window.__asked.length}` };
  };
  window.bdh.ticket = async (request) => {
    window.__asked.push(request);
    if (window.__reject) throw window.__reject;
    return { ticket: `t-${window.__asked.length}`, request_id: request.request_id };
  };
  document.getElementById("feed-go").dataset.holdMs = "300";
  document.getElementById("refresh").click();
}"""
# A result line that's showing and says ``text``.
SHOWS = """([selector, text]) => {
  const box = document.querySelector(selector);
  return Boolean(box && !box.hidden && box.textContent.includes(text));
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
        self.addCleanup(self.page.unroute_all, behavior="ignoreErrors")

    def ready(self):
        """A feeder whose own cooldown has passed (a new store starts with one), so only the hub limits it."""
        def change(body):
            for device in body["feeders"]:
                device["feed"]["cooldown_seconds"] = 0
        return change

    def open(self, shell=False, tab=None):
        if shell:
            self.route_feed()
        self.page.goto(f'{self.live_server_url}{reverse("petkit_index")}')
        self.page.wait_for_function("document.getElementById('sync-label').textContent !== 'Loading'")
        if shell:
            self.page.evaluate(SHELL)
            # SHELL's refresh is what shows Feed now with the shell in place (until it lands, the
            # page still says "Open on the hub to feed" and #feed-go is hidden). Its ``finally``
            # re-enables Refresh only after that render, so wait for it, not for a fixed time.
            self.page.wait_for_function("!document.getElementById('refresh').disabled")
        if tab:
            self.page.click(f"#tab-{tab}")
        self.page.wait_for_timeout(300)

    def route_feed(self):
        """Answer the page's feed POST as the hub would accept it: cmd-N, N the shell's ticket count."""
        if getattr(self, "_feed_routed", None) is self.page:
            return
        self._feed_routed = self.page
        feed = reverse("petkit_feed")

        def handle(route):
            body = json.loads(route.request.post_data or "{}")
            number = str(body.get("bdh_ticket", "t-0")).split("-")[-1]
            words = views.words("feed", "accepted", None, portions=body.get("portions"))
            route.fulfill(status=200, content_type="application/json",
                          body=json.dumps({"command_id": f"cmd-{number}", "state": "accepted", "reason": None,
                                           "final": False, "text": words}))
        self.page.route(lambda url: url.split("?")[0].endswith(feed), handle)

    def go(self):
        """One (shortened) full hold on Feed."""
        box = self.page.locator("#feed-go").bounding_box()
        self.page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
        self.page.mouse.down()
        self.page.wait_for_timeout(500)
        self.page.mouse.up()

    def label(self):
        return self.page.locator("#feed-go .pk-go-label").inner_text()

    def why(self):
        """The amber line above the feed button, or None when it isn't showing."""
        line = self.page.locator("#feed-why")
        return line.inner_text().strip() if line.is_visible() else None

    def answer(self):
        """The hub's answer for each command: ``self.states[command_id] = (state, reason)``; accepted until set."""
        from bdh_sdk import appliances as ap

        self.states = {}

        def status(command_id):
            state, reason, *final = self.states.get(command_id, ("accepted", None))
            return ap.CommandResult.from_dict({"command_id": command_id, "state": state, "reason": reason,
                                               "at": time.time(), "value_observed": None,
                                               "final": bool(final and final[0])})
        patcher = mock.patch.object(views.ap.client, "status", status)
        patcher.start()
        self.addCleanup(patcher.stop)

    def shows(self, selector, text):
        self.page.wait_for_function(SHOWS, arg=[selector, text])

    def line(self, selector):
        return " ".join(self.page.locator(selector).text_content().split())

    def shot(self, name):
        if SHOTS:
            os.makedirs(SHOTS, exist_ok=True)
            self.page.screenshot(path=os.path.join(SHOTS, f"{name}.png"), full_page=True)

    # -- the feed button ------------------------------------------------------------------------------

    def test_a_feeder_the_hub_hasnt_connected_waits_and_says_where_to_connect_it(self):
        self.prime("proposed")
        self.open(shell=True)
        # The button keeps its words, dimmed; why goes on the line above it.
        self.assertRegex(self.label(), r"^Feed \d portions?$")
        self.assertTrue(self.page.locator("#feed-go").is_disabled())
        self.assertEqual(self.why(), "Connect this feeder in Settings → Connectors to feed from here.")
        # The readings still show.
        self.assertEqual(self.page.locator("#online-text").inner_text(), "Online")
        self.shot("admin-proposed-1920")

    def test_outside_the_hub_shell_the_button_sends_people_to_the_hub(self):
        self.prime()
        self.open()
        self.assertFalse(self.page.locator("#feed-go").is_visible())
        self.assertEqual(self.why(), "Open on the hub to feed")

    def test_in_the_shell_one_hold_asks_for_one_page_ticket_for_petkit_feed(self):
        self.prime()
        self.rewrite(self.ready())
        self.open(shell=True)
        self.assertEqual(self.label(), "Feed 1 portion")
        self.go()
        self.page.wait_for_function("window.__asked.length === 1")
        asked = self.page.evaluate("window.__asked")
        self.assertEqual((asked[0]["key"], asked[0]["control"], asked[0]["value"]), (KEY, "petkit_feed", 1))
        self.assertTrue(asked[0]["request_id"])
        self.page.wait_for_function("!document.getElementById('result').hidden")
        self.shot("admin-sent-1920")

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
        note = self.page.locator("#feed-why-text").inner_text()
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

    # -- results --------------------------------------------------------------------------------------

    def test_each_result_shows_under_the_control_that_sent_it_in_its_own_words(self):
        self.prime()
        self.answer()
        self.rewrite(self.ready())
        urls = []
        self.page.on("request", lambda req: urls.append(req.url) if "/cmd-" in req.url else None)
        self.open(shell=True)
        self.go()
        self.shows("#result", "Sending")
        self.assertFalse(self.page.locator("#schedule-result").is_visible())
        self.states["cmd-1"] = ("observed", None)
        self.shows("#result", "Fed")
        self.page.click("#tab-schedule")
        self.assertFalse(self.page.locator("#schedule-result").is_visible())
        self.page.select_option("#schedule-day", "1")  # it opens on today; this test pauses Sunday
        self.page.click("#pause-day")
        self.shows("#schedule-result", "Pausing Sunday…")
        self.states["cmd-2"] = ("observed", None)
        self.shows("#schedule-result", "Paused")
        self.assertEqual(self.line("#schedule-result"), "Paused No meals on Sunday.")
        # The feed's own line stays on Today, in feeding words; the pause's never are.
        self.assertIn("Fed", self.page.locator("#result").text_content())
        kinds = {cid: {parse_qs(urlsplit(url).query).get("kind", [""])[0] for url in urls if f"/{cid}/" in url}
                 for cid in ("cmd-1", "cmd-2")}
        self.assertEqual(kinds, {"cmd-1": {"feed"}, "cmd-2": {"pause"}})

    def test_the_control_that_sent_a_request_is_held_until_its_answer(self):
        self.prime()
        self.answer()
        self.rewrite(self.ready())
        self.open(shell=True)
        label = self.label()
        self.go()
        self.shows("#result", "Sending")
        go = self.page.locator("#feed-go")
        for state, words in ((None, "Sending"), ("dispatched", "Waiting for the feeder")):
            if state:
                self.states["cmd-1"] = (state, None)
                self.shows("#result", words)
            with self.subTest(state=state):
                self.assertTrue(go.is_disabled())
                self.assertEqual(go.get_attribute("aria-busy"), "true")
                self.assertEqual(self.label(), label)
                self.assertTrue(all(chip.is_disabled() for chip in self.page.locator(".pk-chip").all()))
                self.assertIsNone(self.why())
                self.assertEqual(self.page.locator("#result .pk-spinner").count(), 1)
        self.states["cmd-1"] = ("observed", None)
        self.page.wait_for_function("!document.getElementById('feed-go').disabled")
        self.assertEqual(go.get_attribute("aria-busy"), "false")
        # The schedule: every action is held while a change is open, and the row being changed spins.
        self.page.click("#tab-schedule")
        for number in range(1, 8):
            self.page.select_option("#schedule-day", str(number))
            if self.page.locator(".pk-meal-row").count():
                break
        rows = self.page.locator(".pk-meal-row").count()
        self.assertGreater(rows, 0)
        before = self.page.locator(".pk-meal-row").first.text_content()
        self.page.locator(".pk-meal-row").first.get_by_role("button", name="Remove").click()
        self.shows("#schedule-result", "Removing…")
        self.assertTrue(self.page.locator("#pause-day").is_disabled())
        self.assertTrue(self.page.locator("#add-meal").is_disabled())
        self.assertEqual(self.page.locator("#schedule-actions").get_attribute("aria-busy"), "true")
        self.assertTrue(all(b.is_disabled() for b in self.page.locator(".pk-meal-row button").all()))
        self.assertEqual(self.page.locator(".pk-meal-row").count(), rows)
        self.assertEqual(self.page.locator(".pk-meal-row").first.locator(".pk-spinner").count(), 1)
        self.assertEqual(self.page.locator(".pk-meal-row").first.text_content(), before)
        # Negative control: once it's answered, nothing is held.
        self.states["cmd-2"] = ("refused", "busy")
        self.shows("#schedule-result", "Not sent")
        self.page.wait_for_function("!document.getElementById('pause-day').disabled")
        self.assertEqual(self.page.locator(".pk-meal-row .pk-spinner").count(), 0)

    def test_amber_and_red_results_clear_after_ten_seconds_and_green_stays(self):
        self.prime()
        self.answer()
        self.rewrite(self.ready())
        self.page.clock.install()
        self.open(shell=True)
        for number, (state, reason, tone) in enumerate(
                (("timed_out", None, "warn"), ("refused", "busy", "bad"), ("observed", None, "good")), start=1):
            with self.subTest(tone=tone):
                self.page.wait_for_function("!document.getElementById('feed-go').disabled")
                self.states[f"cmd-{number}"] = (state, reason)
                self.go()
                self.page.wait_for_function(f"document.getElementById('result').dataset.tone === '{tone}'")
                self.page.clock.fast_forward(5000)
                self.assertTrue(self.page.locator("#result").is_visible())
                self.page.clock.fast_forward(6000)
                if tone == "good":
                    self.page.wait_for_timeout(300)
                    self.assertTrue(self.page.locator("#result").is_visible())
                else:
                    self.page.wait_for_function("document.getElementById('result').hidden")

    def test_a_feed_turned_away_offline_says_so_in_red_and_the_badge_agrees(self):
        self.prime()
        self.answer()
        self.rewrite(self.ready())
        self.open(shell=True)
        self.assertEqual(self.page.locator("#online-text").inner_text(), "Online")
        # Negative control: busy is red too, but says nothing about the feeder being offline.
        self.states["cmd-1"] = ("refused", "busy")
        self.go()
        self.shows("#result", "Not sent")
        self.assertEqual(self.line("#result"), "Not sent The feeder is busy. Try again in a moment.")
        self.assertEqual(self.page.locator("#online-text").inner_text(), "Online")
        self.page.wait_for_function("!document.getElementById('feed-go').disabled")
        self.states["cmd-2"] = ("refused", "offline")
        self.go()
        self.page.wait_for_function(SHOWS, arg=["#result", "offline"])
        self.assertEqual(self.line("#result"), "Not sent The feeder is offline.")
        self.assertEqual(self.page.locator("#result").get_attribute("data-tone"), "bad")
        self.assertEqual(self.page.locator("#result .fa-circle-xmark").count(), 1)
        self.page.wait_for_function("document.getElementById('online-text').textContent === 'Offline'")
        self.page.wait_for_timeout(2000)  # the refresh after the answer keeps it
        self.assertEqual(self.page.locator("#online-text").inner_text(), "Offline")
        # The result already says why; the amber line doesn't repeat it (it's back once the result clears).
        self.assertIsNone(self.why())
        self.assertTrue(self.page.locator("#feed-go").is_disabled())

    def test_refusals_before_a_command_read_as_not_sent_and_never_in_the_hubs_own_words(self):
        self.prime()
        self.rewrite(self.ready())
        self.open(shell=True)
        # A ticket the hub won't give for this control (e.g. an update not approved yet): the admin is told
        # where to look; never the hub's own message.
        self.page.evaluate("() => { window.__reject = { code: 'not_admitted', message: 'connector not admitted' }; }")
        self.go()
        self.page.wait_for_function(SHOWS, arg=["#result", "Not allowed from here."])
        self.assertEqual(self.line("#result"), f"Not sent {views.NOT_ALLOWED_ADMIN}")
        self.assertNotIn("admitted", self.line("#result"))
        # Anything else unknown: "Try again."
        self.page.evaluate("() => { window.__reject = { code: 'something_new', message: 'hub words' }; }")
        self.go()
        self.page.wait_for_function(SHOWS, arg=["#result", "Try again."])
        self.assertEqual(self.line("#result"), "Not sent Try again.")
        # The shell gave up waiting: the same words as a feed the hub couldn't confirm.
        self.page.evaluate("() => { window.__reject = { code: 'timeout' }; }")
        self.go()
        self.page.wait_for_function("document.getElementById('result').dataset.tone === 'warn'")
        self.assertEqual(self.line("#result"),
                         "Not confirmed The feeder didn't report back. Check the bowl before feeding again.")

    def test_the_amber_line_doesnt_repeat_the_reason_a_result_gives_and_comes_back_when_it_clears(self):
        line = {"offline": "The feeder is offline.", "busy": "The feeder is feeding now."}
        said = {"offline": "Not sent The feeder is offline.", "busy": "Not sent The feeder is busy. Try again in a moment."}
        answer = {"offline": ("refused", "offline"), "busy": ("refused", "busy")}
        self.prime()
        self.answer()
        for cause in ("offline", "busy"):
            with self.subTest(cause=cause):
                self.states.clear()
                self.page = self.new_page(1920, 1080)
                after = {"on": False}

                def change(body, cause=cause, after=after):
                    for device in body["feeders"]:
                        device["feed"]["cooldown_seconds"] = 0
                        if not after["on"]:
                            continue
                        if cause == "busy":
                            device["feeding"] = True
                self.rewrite(change)
                self.page.clock.install()
                self.open(shell=True)
                self.go()
                self.shows("#result", "Sending")
                after["on"] = True
                self.states["cmd-1"] = answer[cause]
                self.page.wait_for_function("document.getElementById('result').dataset.tone === 'bad'")
                self.page.wait_for_timeout(500)
                self.assertRegex(self.line("#result"), f"^{said[cause]}$")
                self.assertIsNone(self.why())
                self.assertTrue(self.page.locator("#feed-go").is_disabled())
                self.page.clock.fast_forward(11000)
                self.page.wait_for_function("document.getElementById('result').hidden")
                self.page.wait_for_function("!document.getElementById('feed-why').hidden")
                self.assertRegex(self.why(), f"^{line[cause]}$")

    # -- SDK 0.67: control paused on the hub (P1), terminal Sent, a schedule edit PetKit confirmed --------

    def paused_feed(self, admin, expected):
        self.admin = admin
        self.prime()
        self.rewrite(self.ready())
        self.page.clock.install()
        self.open(shell=True)
        # The hub's sheet turned it away: nothing was sent.
        self.page.evaluate("() => { window.__reject = { code: 'paused', message: 'hub words' }; }")
        self.go()
        self.page.wait_for_function("document.getElementById('result').dataset.tone === 'bad'")
        self.assertEqual(self.line("#result"), f"Not sent {expected}")
        self.assertNotIn("hub words", self.line("#result"))
        go = self.page.locator("#feed-go")
        self.assertTrue(go.is_disabled())
        self.assertIsNone(self.why())  # said once: the result gives the reason
        self.shot(f"{'admin' if admin else 'guest'}-paused-result-1920")
        # Once the red line clears, the amber line says why Feed is dimmed, with the pause icon.
        self.page.evaluate("() => { window.__reject = null; }")
        self.page.clock.fast_forward(11000)
        self.page.wait_for_function("document.getElementById('result').hidden")
        self.page.wait_for_function("!document.getElementById('feed-why').hidden")
        self.assertEqual(self.why(), expected)
        self.assertEqual(self.page.locator("#feed-why .fa-circle-pause").count(), 1)
        self.assertEqual(self.page.locator("#feed-why .fa-triangle-exclamation").count(), 0)
        self.assertTrue(go.is_disabled())
        self.shot(f"{'admin' if admin else 'guest'}-paused-dimmed-1920")
        # After a minute Feed can be tried again, and the line and icon go back to normal.
        self.page.clock.fast_forward(50000)
        self.page.wait_for_function("!document.getElementById('feed-go').disabled")
        self.assertIsNone(self.why())
        self.assertEqual(self.page.locator("#feed-why .fa-triangle-exclamation").count(), 1)

    def test_an_admin_turned_away_while_control_is_paused_reads_why(self):
        # (Guests don't see Feed now at all in 0.4.)
        self.paused_feed(True, "Control is paused for maintenance.")

    @skipUnless(hasattr(views.ap, "Confirmed"), "SDK 0.67")
    def test_a_command_the_hub_refused_as_paused_dims_feed_too(self):
        self.prime()
        self.answer()
        self.rewrite(self.ready())
        self.open(shell=True)
        self.states["cmd-1"] = ("refused", "paused")
        self.go()
        self.page.wait_for_function("document.getElementById('result').dataset.tone === 'bad'")
        self.assertEqual(self.line("#result"), "Not sent Control is paused for maintenance.")
        self.page.wait_for_timeout(500)
        self.assertTrue(self.page.locator("#feed-go").is_disabled())
        self.assertIsNone(self.why())

    @skipUnless(hasattr(views.ap, "Confirmed"), "SDK 0.67")
    def test_a_final_sent_is_not_pending_and_a_confirmed_schedule_edit_is_done(self):
        self.prime()
        self.answer()
        self.rewrite(self.ready())
        self.open(shell=True)
        # Negative control: a pending dispatched spins and waits for the feeder.
        self.go()
        self.states["cmd-1"] = ("dispatched", None)
        self.shows("#result", "Waiting for the feeder")
        self.assertEqual(self.page.locator("#result .pk-spinner").count(), 1)
        self.assertEqual(self.page.locator("#result").get_attribute("data-tone"), "pending")
        self.assertTrue(self.page.locator("#feed-go").is_disabled())
        # Final (UX B3): grey ⓘ "Sent", where to look on the second line, no spinner, never "Fed",
        # and the button is given back.
        self.states["cmd-1"] = ("dispatched", None, True)
        self.page.wait_for_function("document.getElementById('result').dataset.tone === 'sent'")
        self.assertEqual(self.line("#result"), "Sent Check the bowl to be sure.")
        self.assertEqual(self.page.locator("#result .fa-circle-info").count(), 1)
        self.assertEqual(self.page.locator("#result .fa-circle-check").count(), 0)
        self.assertEqual(self.page.locator("#result .pk-spinner").count(), 0)
        self.assert_second_line("#result")
        self.page.wait_for_function("!document.getElementById('feed-go').disabled")
        self.shot("admin-feed-sent-final-1920")

    def assert_second_line(self, slot):
        """The detail sits on its own line under the head (UX B3/B4), not after it."""
        head = self.page.locator(f"{slot} strong").bounding_box()
        detail = self.page.locator(f"{slot} .pk-detail").bounding_box()
        self.assertGreaterEqual(detail["y"], head["y"] + head["height"] - 1)

    # -- 0.4.0b2: Mercer Island's feeder, from its recorded responses ---------------------------------

    def mi(self, dinner_minutes=65):
        """MI's recorded state (live read 2026-12-10 4:40 pm PT): a Fresh Element Solo, one Dinner of 5 portions
        every day, a remote feed of 1 portion logged with no name (its POST answered None), and the Dinner
        still to come listed in PetKit's log with no result. The times move with the run's clock (MI: 16:16
        and 17:22 read at 16:40): the remote feed 20 minutes ago, Dinner ``dinner_minutes`` ahead (negative:
        past its time, still with no result). Yesterday and the day before are what the app's week store
        keeps (PetKit itself returns only today)."""
        self.cloud.name = "Fresh Element Solo"
        now = datetime.now(ZONE)
        midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)

        def sec(at):
            return at.hour * 3600 + at.minute * 60

        ago = sec(max(now - timedelta(minutes=20), midnight))
        dinner = sec(min(max(now + timedelta(minutes=dinner_minutes), midnight),
                         midnight + timedelta(hours=23, minutes=59)))
        self.cloud.days = [{"repeats": day, "suspended": 0, "totalAmount": 50, "count": 1,
                            "items": [{"id": dinner, "time": dinner, "name": "Dinner", "amount": 50,
                                       "petAmount": [], "deviceId": 123, "deviceType": 4}]} for day in range(1, 8)]
        today, yesterday, before = (f"{(now - timedelta(days=n)):%Y%m%d}" for n in range(3))
        remote = record("mi-remote", ago, 10, day=today)
        remote[1]["name"] = None
        planned = (today, {"id": "mi-dinner", "name": "Dinner", "time": dinner, "amount": 50, "src": 1})
        y_dinner = record("y-dinner", 17 * 3600 + 22 * 60, 50, src=1, day=yesterday)
        y_dinner[1]["name"] = "Dinner"
        y_remote = record("y-remote", 16 * 3600 + 16 * 60, 10, day=yesterday)
        y_remote[1]["name"] = None
        skipped = record("b-dinner", 17 * 3600 + 22 * 60, 50, src=1, dispensed=False, day=before)
        skipped[1].update(name="Dinner", state={"errCode": 10, "result": 8})
        self.cloud.records = [remote, planned, y_dinner, y_remote, skipped]

    def test_mi_history_shows_the_planned_dinner_as_later_today_and_the_past_days(self):
        self.mi()
        self.prime()
        for width in (390, 1280, 1440, 1680, 1920):
            with self.subTest(width=width):
                self.page = self.new_page(width, 844 if width < 600 else 1080)
                self.rewrite(self.ready())
                self.open(shell=True, tab="history")
                text = self.page.locator("#record-list").inner_text()
                self.assertIn("Later today", text)
                self.assertNotIn("Unconfirmed", text)
                self.assertIn("Yesterday", text)
                self.assertIn("Skipped", text)
                self.assertEqual(self.page.evaluate(OVERFLOW), [])
                self.shot(f"mi-recorded-history-{width}")
                for tab in ("today", "schedule"):
                    self.page.click(f"#tab-{tab}")
                    self.page.wait_for_timeout(200)
                    self.assertEqual(self.page.evaluate(OVERFLOW), [])
                    self.shot(f"mi-recorded-{tab}-{width}")

    def test_mi_a_feed_ends_fed_or_sent_never_on_a_spinner(self):
        self.mi()
        self.prime()
        self.answer()
        for end, words, tone in ((("observed", None), "Fed", "good"),
                                 (("timed_out", None, True), "Sent Check the bowl to be sure.", "sent")):
            for width in (1920, 390):
                with self.subTest(end=end[0], width=width):
                    self.states.clear()
                    self.page = self.new_page(width, 844 if width < 600 else 1080)
                    self.rewrite(self.ready())
                    self.open(shell=True)
                    self.go()
                    self.shows("#result", "Sending")
                    self.shot(f"mi-recorded-feed-1-sending-{width}")
                    self.states["cmd-1"] = ("dispatched", None)
                    self.shows("#result", "Waiting for the feeder")
                    self.shot(f"mi-recorded-feed-2-waiting-{width}")
                    self.states["cmd-1"] = end
                    self.page.wait_for_function(f"document.getElementById('result').dataset.tone === '{tone}'")
                    self.assertTrue(self.line("#result").startswith(words), self.line("#result"))
                    self.assertEqual(self.page.locator("#result .pk-spinner").count(), 0)
                    self.page.wait_for_function("!document.getElementById('feed-go').disabled")
                    self.shot(f"mi-recorded-feed-3-{end[0]}-{width}")

    def test_mi_a_feeder_without_allow_control_tells_the_admin_what_and_where(self):
        self.mi()
        self.prime()
        for width in (1920, 390):
            with self.subTest(width=width):
                self.page = self.new_page(width, 844 if width < 600 else 1080)
                self.rewrite(self.ready())
                self.page.clock.install()
                self.open(shell=True)
                self.page.evaluate("() => { window.__reject = { code: 'control_not_approved', message: 'x' }; }")
                self.go()
                self.shows("#result", "Not available")
                self.assertEqual(self.line("#result"), "Not available Feeding needs “Allow control” for "
                                                       "Fresh Element Solo in Settings → Connectors.")
                self.assertIn("Settings\u00a0→\u00a0Connectors", self.page.locator("#result").text_content())
                self.assertEqual(self.page.locator("#result").get_attribute("data-tone"), "warn")
                self.assertNotIn("Settings → Apps", self.line("#result"))
                # Feed off and the chips dimmed until the page reloads; the line stays (no 10 s clear).
                self.page.evaluate("() => { window.__reject = null; }")
                self.assertTrue(self.page.locator("#feed-go").is_disabled())
                self.assertEqual(self.page.locator(".pk-chip:not([disabled])").count(), 0)
                self.assertIsNone(self.why())  # said once, under the button
                self.page.clock.fast_forward(60000)
                self.page.wait_for_timeout(200)
                self.assertTrue(self.page.locator("#result").is_visible())
                self.assertTrue(self.line("#result").startswith("Not available"))
                self.assertTrue(self.page.locator("#feed-go").is_disabled())
                self.assertEqual(self.page.locator(".pk-chip:not([disabled])").count(), 0)
                self.assertEqual(self.page.evaluate(OVERFLOW), [])
                self.shot(f"mi-recorded-not-approved-admin-{width}")
                # A reload starts afresh: Feed can be tried again.
                self.page.reload()
                self.page.wait_for_function("document.getElementById('sync-label').textContent !== 'Loading'")
                self.page.evaluate(SHELL)
                self.page.wait_for_function("!document.getElementById('feed-go').disabled")

    def test_mi_a_dinner_past_its_time_with_no_record_is_not_recorded_and_not_counted(self):
        self.mi(dinner_minutes=-40)
        self.prime()
        for width in (1920, 390):
            with self.subTest(width=width):
                self.page = self.new_page(width, 844 if width < 600 else 1080)
                self.rewrite(self.ready())
                self.open(shell=True, tab="history")
                text = self.page.locator("#record-list").inner_text()
                self.assertIn("Not recorded", text)
                self.assertNotIn("Unconfirmed", text)
                self.assertEqual(self.page.evaluate(OVERFLOW), [])
                self.shot(f"mi-recorded-history-not-recorded-{width}")
                self.page.click("#tab-today")
                self.assertEqual(self.page.locator("#today-meals").inner_text(), "0 of 1 meal")

    def test_mi_the_schedule_opens_on_today(self):
        self.mi()
        self.prime()
        now = datetime.now(ZONE)
        today = (now.weekday() + 1) % 7 + 1
        for width in (1920, 390):
            with self.subTest(width=width):
                self.page = self.new_page(width, 844 if width < 600 else 1080)
                self.rewrite(self.ready())
                self.open(shell=True, tab="schedule")
                self.assertEqual(self.page.locator("#schedule-day").input_value(), str(today))
                self.assertEqual(self.page.evaluate(OVERFLOW), [])
                self.shot(f"mi-recorded-schedule-opens-today-{width}")
                # A day picked by hand stays picked across refreshes.
                other = str(today % 7 + 1)
                self.page.select_option("#schedule-day", other)
                self.page.click("#refresh")
                self.page.wait_for_timeout(500)
                self.assertEqual(self.page.locator("#schedule-day").input_value(), other)

    def test_mi_a_guest_sees_today_without_feed(self):
        self.mi()
        self.admin = False
        self.prime()
        for width in (1920, 390):
            with self.subTest(width=width):
                self.page = self.new_page(width, 844 if width < 600 else 1080)
                self.rewrite(self.ready())
                self.open(shell=True)
                self.assertFalse(self.page.locator("#feed-section").is_visible())
                self.assertEqual(self.page.evaluate(OVERFLOW), [])
                self.shot(f"mi-recorded-guest-today-{width}")

    def schedule_page(self, width, newer):
        self.prime()
        self.answer()

        def change(body):
            for device in body["feeders"]:
                device["feed"]["cooldown_seconds"] = 0
            if newer["at"]:
                body["updated_at"] = newer["at"]
        self.page = self.new_page(width, 844 if width < 600 else 1080)
        self.rewrite(change)
        self.open(shell=True, tab="schedule")
        self.page.select_option("#schedule-day", "1")

    def paused_shown(self):
        return self.page.evaluate("""() => ({
          button: document.getElementById('pause-day').textContent,
          chip: !document.getElementById('day-paused').hidden,
          rows: document.querySelectorAll('.pk-meal-row').length,
          dimmed: document.querySelectorAll('.pk-meal-row.pk-paused').length })""")

    @skipUnless(hasattr(views.ap, "Confirmed"), "SDK 0.67")
    def test_a_confirmed_pause_and_resume_read_as_petkits_word_and_show_at_once(self):
        """UX B4: an outlined green check, the head, "Confirmed by PetKit" on its own line (with the
        time on the wall, not on a phone), and the day shows paused (or resumed) at once."""
        for width in (1920, 390):
            with self.subTest(width=width):
                newer = {"at": None}
                self.schedule_page(width, newer)
                before = self.paused_shown()
                self.assertEqual((before["button"], before["chip"], before["dimmed"]), ("Pause day", False, 0))
                self.assertGreater(before["rows"], 0)
                self.page.click("#pause-day")
                self.shows("#schedule-result", "Pausing Sunday…")
                self.states["cmd-1"] = ("confirmed", None)
                self.page.wait_for_function("document.getElementById('schedule-result').dataset.tone === 'conf'")
                line = self.line("#schedule-result")
                if width > 600:
                    self.assertRegex(line, r"^Day paused No meals on Sunday\. Confirmed by PetKit · \d{1,2}:\d\d( [AP]M)?$")
                else:
                    self.assertEqual(line, "Day paused No meals on Sunday. Confirmed by PetKit")
                # The outlined check, never the observed solid one.
                self.assertEqual(self.page.locator("#schedule-result .fa-regular.fa-circle-check").count(), 1)
                self.assertEqual(self.page.locator("#schedule-result .fa-solid").count(), 0)
                self.assert_second_line("#schedule-result")
                self.page.wait_for_function("!document.getElementById('pause-day').disabled")
                shown = self.paused_shown()
                self.assertEqual((shown["button"], shown["chip"], shown["dimmed"]), ("Resume day", True, shown["rows"]))
                self.assertEqual(self.page.evaluate(OVERFLOW), [])
                self.shot(f"admin-schedule-pause-confirmed-{width}")
                # Resume, from the paused state the page now shows.
                self.page.click("#pause-day")
                self.shows("#schedule-result", "Resuming Sunday…")
                self.assertEqual(self.page.evaluate("window.__asked[1].value.change.paused"), False)
                self.states["cmd-2"] = ("confirmed", None)
                self.shows("#schedule-result", "Day resumed")
                line = self.line("#schedule-result")
                self.assertRegex(line, r"^Day resumed Confirmed by PetKit( · \d{1,2}:\d\d( [AP]M)?)?$")
                self.assertEqual("·" in line, width > 600)
                self.page.wait_for_function("document.getElementById('pause-day').textContent === 'Pause day'")
                self.assertEqual(self.paused_shown()["dimmed"], 0)
                self.shot(f"admin-schedule-resume-confirmed-{width}")

    @skipUnless(hasattr(views.ap, "Confirmed"), "SDK 0.67")
    def test_a_newer_read_from_petkit_replaces_a_confirmed_pause(self):
        newer = {"at": None}
        self.schedule_page(1920, newer)
        self.page.click("#pause-day")
        self.states["cmd-1"] = ("confirmed", None)
        self.page.wait_for_function("document.getElementById('pause-day').textContent === 'Resume day'")
        # PetKit's own plan, read after the confirmation, still has Sunday on: the page shows what it read.
        newer["at"] = time.time() + 60
        self.page.click("#refresh")
        self.page.wait_for_function("document.getElementById('pause-day').textContent === 'Pause day'")
        self.assertTrue(self.page.locator("#day-paused").is_hidden())

    @skipUnless(hasattr(views.ap, "Confirmed"), "SDK 0.67")
    def test_a_confirmed_meal_save_and_removal_read_as_petkits_word(self):
        newer = {"at": None}
        self.schedule_page(1920, newer)
        self.page.locator(".pk-meal-row").first.get_by_role("button", name="Remove").click()
        self.states["cmd-1"] = ("confirmed", None)
        self.page.wait_for_function("document.getElementById('schedule-result').dataset.tone === 'conf'")
        self.assertRegex(self.line("#schedule-result"), r"^Removed Confirmed by PetKit · \d{1,2}:\d\d( [AP]M)?$")
        self.page.wait_for_function("!document.getElementById('add-meal').disabled")
        self.page.click("#add-meal")
        self.page.click("#meal-form button[type=submit]")
        self.shows("#schedule-result", "Saving…")
        self.states["cmd-2"] = ("confirmed", None)
        self.shows("#schedule-result", "Saved")
        self.assertRegex(self.line("#schedule-result"), r"^Saved Confirmed by PetKit · \d{1,2}:\d\d( [AP]M)?$")
        self.shot("admin-schedule-save-confirmed-1920")

    def test_when_the_page_stops_asking_it_says_not_confirmed_gives_the_controls_back_and_sends_nothing(self):
        self.prime()
        self.answer()
        cases = (("feed", "#feed-go", "#result",
                  "Not confirmed The feeder didn't report back. Check the bowl before feeding again."),
                 ("pause", "#pause-day", "#schedule-result", "Not confirmed Sunday may not be paused. Refresh to check."))
        for kind, control, slot, expected in cases:
            with self.subTest(kind=kind):
                self.states.clear()
                self.page = self.new_page(1920, 1080)
                self.rewrite(self.ready())
                posts = []
                self.page.on("request", lambda req, posts=posts: posts.append(req.url) if req.method != "GET" else None)
                self.page.clock.install()
                self.open(shell=True, tab=None if kind == "feed" else "schedule")
                if kind == "pause":
                    self.page.select_option("#schedule-day", "1")
                if kind == "feed":
                    self.go()
                else:
                    self.page.click(control)
                self.page.wait_for_function(SHOWS, arg=[slot, "Sending" if kind == "feed" else "…"])
                # The hub never gives a final answer: step the clock through every poll.
                for _ in range(200):
                    if self.page.locator(slot).get_attribute("data-tone") == "warn":
                        break
                    self.page.clock.fast_forward(5000)
                    self.page.wait_for_timeout(40)
                self.page.wait_for_timeout(300)
                self.assertEqual(self.line(slot), expected)
                self.assertEqual(self.page.locator(f"{slot} .fa-triangle-exclamation").count(), 1)
                self.page.wait_for_function(f"!document.querySelector('{control}').disabled")
                self.assertNotEqual(self.page.locator(control).get_attribute("aria-busy"), "true")
                self.assertEqual(self.page.evaluate("window.__asked.length"), 1)
                # The feed's one POST carries its ticket; nothing is sent again.
                self.assertEqual(len(posts), 1 if kind == "feed" else 0)

    def test_a_removed_meal_leaves_the_list_only_once_its_removal_is_seen(self):
        self.prime()
        self.answer()
        gone = {"on": False}

        def change(body):
            for device in body["feeders"]:
                device["feed"]["cooldown_seconds"] = 0
                if gone["on"]:
                    device["schedule"] = device["schedule"][1:]
        self.rewrite(change)
        self.open(shell=True, tab="schedule")
        for number in range(1, 8):
            self.page.select_option("#schedule-day", str(number))
            if self.page.locator(".pk-meal-row").count():
                break
        rows = self.page.locator(".pk-meal-row").count()
        first = self.page.locator(".pk-meal-row").first.text_content()
        self.page.locator(".pk-meal-row").first.get_by_role("button", name="Remove").click()
        self.shows("#schedule-result", "Removing…")
        # The feeder's status already lacks it, but nothing has been seen for this request yet.
        gone["on"] = True
        self.page.click("#refresh")
        for state, words in (("accepted", "Removing…"), ("dispatched", "Waiting for the feeder…")):
            self.states["cmd-1"] = (state, None)
            self.shows("#schedule-result", words)
            self.page.wait_for_timeout(1700)
            with self.subTest(state=state):
                self.assertEqual(self.page.locator(".pk-meal-row").count(), rows)
                self.assertEqual(self.page.locator(".pk-meal-row").first.text_content(), first)
        self.states["cmd-1"] = ("observed", None)
        self.shows("#schedule-result", "Removed")
        self.page.wait_for_function(f"document.querySelectorAll('.pk-meal-row').length === {rows - 1}")

    def test_a_removal_that_isnt_seen_leaves_the_meal_where_the_feeder_has_it(self):
        """Negative control for the above: refused, the feeder still has it, so the row stays."""
        self.prime()
        self.answer()
        self.rewrite(self.ready())
        self.open(shell=True, tab="schedule")
        for number in range(1, 8):
            self.page.select_option("#schedule-day", str(number))
            if self.page.locator(".pk-meal-row").count():
                break
        rows = self.page.locator(".pk-meal-row").count()
        self.page.locator(".pk-meal-row").first.get_by_role("button", name="Remove").click()
        self.states["cmd-1"] = ("refused", "offline")
        self.shows("#schedule-result", "Not sent")
        self.page.wait_for_timeout(800)
        self.assertEqual(self.page.locator(".pk-meal-row").count(), rows)

    def test_guests_never_read_admin_steps_or_the_word_connector(self):
        self.admin = False
        self.prime()
        self.answer()
        self.rewrite(self.ready())
        self.open(shell=True)
        # 0.4: guests don't get Feed now at all.
        self.assertFalse(self.page.locator("section.pk-feed").is_visible())
        snapshot.failure(self.account, cloud.SIGN_IN_FAILED, False)
        cases = {"account-error": lambda: mock.patch.object(cloud, "credentials", lambda: CREDENTIALS),
                 "signed-out": lambda: mock.patch.object(cloud, "credentials", lambda: ("",) * len(CREDENTIALS))}
        for name, patch in cases.items():
            with self.subTest(name), patch():
                self.open(shell=True)
                self.page.wait_for_function("document.getElementById('notice').textContent.trim() !== ''")
                self.assertEqual(self.page.locator("#notice").inner_text().strip(), views.GUEST_ERROR)
                self.assertIsNone(self.why())
                text = self.page.locator("#petkit-app").inner_text()
                for word in ("connector", "Settings", "admin", "Sign in"):
                    self.assertNotIn(word, text)
                self.shot(f"guest-{name}-1920")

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
                    if tab is None and self.admin:  # 0.4: guests have no Feed now
                        self.assertGreaterEqual(self.page.locator("#feed-go").bounding_box()["height"], 48)
                    self.shot(f"{role}-{tab or 'today'}-{width}")

    def test_the_paused_and_final_sent_lines_fit_from_phone_to_the_wall_screen(self):
        """SDK 0.67's new lines (paused, in red then amber; a final Sent) at every width."""
        self.prime()
        for width in WIDTHS:
            for role in ("admin",):  # 0.4: guests have no Feed now
                self.admin = True
                with self.subTest(width=width, role=role):
                    self.page = self.new_page(width, 844 if width < 600 else 1080)
                    self.rewrite(self.ready())
                    self.page.clock.install()
                    self.open(shell=True)
                    self.page.evaluate("() => { window.__reject = { code: 'paused' }; }")
                    self.go()
                    self.page.wait_for_function("document.getElementById('result').dataset.tone === 'bad'")
                    self.assertEqual(self.page.evaluate(OVERFLOW), [])
                    self.shot(f"{role}-paused-result-{width}")
                    self.page.clock.fast_forward(11000)
                    self.page.wait_for_function("!document.getElementById('feed-why').hidden")
                    self.assertEqual(self.page.evaluate(OVERFLOW), [])
                    self.shot(f"{role}-paused-dimmed-{width}")
        # A final Sent and a confirmed change exist only on SDK 0.67: 0.66's CommandResult drops
        # ``final``, so there a dispatched keeps polling until "Not confirmed" (CHANGELOG).
        if not hasattr(views.ap, "Confirmed"):
            return
        self.answer()
        self.admin = True
        for width in WIDTHS:
            with self.subTest(width=width, state="sent"):
                self.page = self.new_page(width, 844 if width < 600 else 1080)
                self.rewrite(self.ready())
                self.open(shell=True)
                self.states = {f"cmd-{n}": ("dispatched", None, True) for n in range(1, 4)}
                self.go()
                self.page.wait_for_function("document.getElementById('result').dataset.tone === 'sent'")
                self.assertEqual(self.page.evaluate(OVERFLOW), [])
                self.shot(f"admin-feed-sent-final-{width}")
            with self.subTest(width=width, state="confirmed"):
                self.page.click("#tab-schedule")
                self.page.select_option("#schedule-day", "1")
                self.states["cmd-2"] = ("confirmed", None)
                self.page.click("#pause-day")
                self.page.wait_for_function("document.getElementById('schedule-result').dataset.tone === 'conf'")
                self.assertEqual(self.page.evaluate(OVERFLOW), [])
                self.shot(f"admin-schedule-confirmed-{width}")
