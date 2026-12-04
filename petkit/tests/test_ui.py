import os
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from unittest import skipUnless
from unittest.mock import patch

from bdh_sdk import GUEST
from bdh_sdk.testing import FakeBroker
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.test import tag
from django.urls import reverse
from django.utils import timezone

from petkit import cloud, service
from petkit.models import DeviceGate
from petkit.plugin import spec
from petkit.tests.test_app import cache, configure, entry

ACCEPTED = {"state": "accepted", "message": "PETKIT accepted the feed request."}
# Every element that draws its own text inside the app, with its size and box.
TEXT_SIZES = """() => Array.from(document.querySelectorAll('.pk *')).filter((el) => {
  const box = el.getBoundingClientRect();
  return box.width && box.height && el.closest('[hidden]') === null && el.closest('dialog') === null &&
    Array.from(el.childNodes).some((n) => n.nodeType === 3 && n.textContent.trim());
}).map((el) => [el.id || el.className || el.tagName, parseFloat(getComputedStyle(el).fontSize)])"""


def db(fn, *args, **kwargs):
    """Run ORM work off Playwright's event-loop thread."""
    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(fn, *args, **kwargs).result()


@tag("browser")
@skipUnless(os.environ.get("PETKIT_BROWSER_TESTS") == "1", "Run in the browser test image.")
class BrowserTests(StaticLiveServerTestCase):
    def setUp(self):
        self.broker = FakeBroker.for_plugin(spec, install=True).start()
        self.addCleanup(self.broker.stop)
        configure(self.broker, guest=True)
        cache()
        no_cloud = patch.object(cloud.bridge, "call", side_effect=AssertionError("Browser tests must never contact PETKIT"))
        no_cloud.start()
        self.addCleanup(no_cloud.stop)
        self.night = patch("petkit.views.is_night", return_value=False)
        self.night.start()
        self.addCleanup(self.night.stop)
        from playwright.sync_api import sync_playwright
        self.playwright = sync_playwright().start()
        self.addCleanup(self.playwright.stop)
        self.browser = self.playwright.chromium.launch(args=["--no-sandbox"])
        self.addCleanup(self.browser.close)
        self.page = self.browser.new_page(viewport={"width": 1920, "height": 1080})
        self.errors = []
        self.page.on("pageerror", lambda error: self.errors.append(str(error)))
        self.hold = self.page.locator("#feed-hold")

    def open(self):
        self.page.goto(f'{self.live_server_url}{reverse("petkit_index")}')
        self.page.wait_for_function("document.getElementById('device-sub').textContent === 'Kitchen feeder'")

    def label(self):
        return self.hold.locator(".lbl").inner_text()

    def press(self, locator, ms, leave=False):
        box = locator.bounding_box()
        self.page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
        self.page.mouse.down()
        if leave:
            self.page.mouse.move(box["x"] + box["width"] / 2, box["y"] - 200, steps=4)
        self.page.wait_for_timeout(ms)
        self.page.mouse.up()

    def test_kiosk_pill_text_sizes_cups_and_night_theme(self):
        self.open()
        pill = self.page.locator("#online").bounding_box()
        self.assertGreater(pill["width"], 60)
        self.assertLess(pill["width"], 400)
        self.assertEqual(self.page.locator("#online").evaluate("el => getComputedStyle(el).opacity"), "1")
        self.assertEqual(self.page.locator("#online i").evaluate("el => getComputedStyle(el).backgroundColor"),
                         "rgb(34, 164, 71)")
        self.assertEqual(self.page.locator("#online-text").inner_text(), "Online")
        self.assertEqual(self.page.locator("#device-name").inner_text(), "Fresh Element Solo")
        small = [entry for entry in self.page.evaluate(TEXT_SIZES) if entry[1] < 16]
        self.assertEqual(small, [])
        # The page's own text; the SDK's screen-reader hint lives outside it.
        body = self.page.locator("#petkit-app").inner_text()
        for phrase in ("Not measured", "grams", "Hold to", "Press and hold"):
            self.assertNotIn(phrase, body)
        self.assertEqual(self.page.locator(".pk-chip[aria-checked=true]").inner_text().split(), ["1", "0.1", "cup"])
        self.assertEqual(self.label(), "Feed 1 portion")
        self.assertEqual(self.hold.locator(".sub").inner_text(), "0.1 cup")
        self.assertFalse(self.page.evaluate("document.body.classList.contains('theme-night')"))
        self.night.stop()
        with patch("petkit.views.is_night", return_value=True):
            self.open()
            self.assertTrue(self.page.evaluate("document.body.classList.contains('theme-night')"))
        self.night.start()
        self.assertEqual(self.errors, [])

    def test_phone_tabs_are_touch_sized_and_nothing_overflows(self):
        self.page.set_viewport_size({"width": 390, "height": 844})
        self.open()
        self.assertLessEqual(self.page.evaluate("document.documentElement.scrollWidth"), 390)
        # scrollWidth misses boxes that spill into the page padding; check every box
        # against #petkit-app's content box.
        wide = self.page.evaluate(
            "(() => { const app = document.getElementById('petkit-app');"
            " const edge = app.getBoundingClientRect().right - parseFloat(getComputedStyle(app).paddingRight);"
            " return Array.from(app.querySelectorAll('*'))"
            ".filter(e => e.getClientRects().length && e.getBoundingClientRect().right > edge + 0.5)"
            ".map(e => e.className || e.tagName); })()"
        )
        self.assertEqual(wide, [])
        for tab in self.page.get_by_role("tab").all():
            box = tab.bounding_box()
            self.assertGreaterEqual(box["width"], 48, tab.inner_text())
            self.assertGreaterEqual(box["height"], 48, tab.inner_text())
        for chip in self.page.locator(".pk-chip").all():
            self.assertGreaterEqual(chip.bounding_box()["height"], 48)
        self.assertEqual(self.errors, [])

    def test_mouse_hold_feeds_once_and_short_or_slid_presses_do_not(self):
        self.open()
        self.page.locator(".pk-chip[data-portions='2']").click()
        self.assertEqual(self.label(), "Feed 2 portions")
        with patch("petkit.service.feed_now", return_value=ACCEPTED) as feed:
            self.press(self.hold, 800)
            self.page.wait_for_function("document.getElementById('feed-hold').dataset.hold === 'idle'")
            self.press(self.hold, 3500, leave=True)
            self.page.wait_for_timeout(300)
            feed.assert_not_called()
            self.press(self.hold, 3300)
            self.page.wait_for_function("document.getElementById('feed-hold').dataset.hold === 'ok'")
            self.assertEqual(feed.call_count, 1)
            self.assertEqual(feed.call_args.args[:2], (2, GUEST))
        self.assertEqual(self.label(), "Sent")
        self.assertEqual(self.errors, [])

    def test_cooldown_counts_down_instead_of_the_button(self):
        db(DeviceGate.objects.create, device_id="123", last_attempt=timezone.now() - timedelta(seconds=30),
           last_portions=4)
        self.open()
        self.page.wait_for_function("document.querySelector('#feed-hold .lbl').textContent.startsWith('Next feed 1:')")
        self.assertTrue(self.hold.is_disabled())
        self.assertEqual(self.page.locator(".pk-chip[aria-checked=true]").get_attribute("data-portions"), "4")
        first = self.label()
        self.page.wait_for_function(
            "(first) => document.querySelector('#feed-hold .lbl').textContent !== first", arg=first, timeout=2500)
        self.assertEqual(self.errors, [])

    def test_low_food_warns_but_feeding_stays_available(self):
        cache([entry(food=0)])
        self.open()
        self.assertEqual(self.page.locator("#food-status").inner_text(), "Low")
        self.assertEqual(self.page.locator("#food-status svg").count(), 1)
        self.assertTrue(self.hold.is_enabled())
        self.assertEqual(self.errors, [])

    def test_guests_and_offline_feeders_get_a_short_reason(self):
        self.broker.settings[("petkit", "guest_control")] = False
        self.open()
        self.assertEqual(self.label(), "Admins only")
        self.assertTrue(self.hold.is_disabled())
        self.assertTrue(self.page.locator(".pk-chip").first.is_disabled())
        self.broker.settings[("petkit", "guest_control")] = True
        cache([entry(pim=0)])
        self.page.get_by_role("button", name="Refresh", exact=True).click()
        self.page.wait_for_function("document.querySelector('#feed-hold .lbl').textContent === 'Feeder offline'")
        self.assertEqual(self.page.locator("#online-text").inner_text(), "Offline")
        self.assertEqual(self.errors, [])

    def test_admin_schedule_edit_is_reviewed_without_sending(self):
        with patch("petkit.views.is_admin", return_value=True):
            self.open()
            self.page.get_by_role("tab", name="Schedule", exact=True).click()
            self.page.get_by_role("button", name="Add meal", exact=True).click()
            self.page.get_by_label("Name", exact=True).fill("Dinner")
            self.page.get_by_label("Time", exact=True).fill("18:00")
            self.page.get_by_role("button", name="Review change", exact=True).click()
            self.page.locator("#review-dialog").wait_for(state="visible")
            self.assertIn("18:00", self.page.locator("#review-summary").inner_text())
            self.page.locator("#review-dialog [data-close]").click()
            cache([entry(pim=0)])
            self.page.get_by_role("button", name="Refresh", exact=True).click()
            self.page.wait_for_function("document.getElementById('add-meal').disabled")
            self.assertEqual(self.errors, [])

    def test_voice_confirmation_is_a_hold_that_sends_once(self):
        draft = db(service.prepare_feed, 2, GUEST)
        self.page.goto(f'{self.live_server_url}{reverse("petkit_confirmation", args=[draft.pk])}')
        voice = self.page.locator("#voice-hold")
        self.assertEqual(voice.locator(".lbl").inner_text(), "Feed 2 portions")
        self.assertEqual(voice.locator(".sub").inner_text(), "0.2 cup")
        self.assertNotIn("Hold to", self.page.locator("#petkit-confirm").inner_text())
        with patch("petkit.service.confirm", return_value=ACCEPTED) as confirm:
            self.press(voice, 3300)
            self.page.wait_for_function("document.getElementById('voice-hold').dataset.hold === 'ok'")
            self.assertEqual(confirm.call_count, 1)
        self.assertEqual(self.page.locator("#voice-cancel").inner_text(), "Back")
        self.assertEqual(self.errors, [])
