import os
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from unittest import skip, skipUnless
from unittest.mock import patch
from zoneinfo import ZoneInfo

from bdh_sdk import GUEST
from bdh_sdk.testing import FakeBroker
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.test import tag
from django.urls import reverse
from django.utils import timezone

from petkit import cloud, service
from petkit.errors import writes_note
from petkit.models import DeviceGate
from petkit.plugin import spec
from petkit.tests.test_app import cache, configure, entry

ACCEPTED = {"state": "accepted", "message": "PETKIT accepted the feed request.", "sent": True}
UNCERTAIN = {"state": "uncertain", "message": "Outcome unknown.", "sent": None}
PHONE_WIDTHS = (320, 360, 375, 390, 414, 430)
# WCAG contrast of an element's text against what is actually painted behind it.
CONTRAST = """(el) => {
  const parse = (c) => { const p = c.match(/rgba?\\(([^)]+)\\)/)[1].split(/[\\s,\\/]+/).filter(Boolean).map(Number);
    return [p[0], p[1], p[2], p.length > 3 ? p[3] : 1]; };
  const chain = []; for (let n = el; n; n = n.parentElement) chain.unshift(n);
  let bg = [255, 255, 255], opacity = 1;
  for (const n of chain) {
    const s = getComputedStyle(n); const [r, g, b, a] = parse(s.backgroundColor);
    bg = [r * a + bg[0] * (1 - a), g * a + bg[1] * (1 - a), b * a + bg[2] * (1 - a)];
    opacity *= Number(s.opacity);
  }
  const [r, g, b, a] = parse(getComputedStyle(el).color); const alpha = a * opacity;
  const fg = [r * alpha + bg[0] * (1 - alpha), g * alpha + bg[1] * (1 - alpha), b * alpha + bg[2] * (1 - alpha)];
  const lum = (c) => c.map((v) => { v /= 255; return v <= 0.03928 ? v / 12.92 : Math.pow((v + 0.055) / 1.055, 2.4); })
    .reduce((sum, v, i) => sum + v * [0.2126, 0.7152, 0.0722][i], 0);
  const [hi, lo] = [lum(fg), lum(bg)].sort((x, y) => y - x);
  return (hi + 0.05) / (lo + 0.05);
}"""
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
        # An imperial hub, like Mercer Island (the clock is 12-hour on metric hubs too).
        units = patch("bdh_sdk.units.system", return_value="imperial")
        units.start()
        self.addCleanup(units.stop)
        from playwright.sync_api import sync_playwright
        self.playwright = sync_playwright().start()
        self.addCleanup(self.playwright.stop)
        self.browser = self.playwright.chromium.launch(args=["--no-sandbox"])
        self.addCleanup(self.browser.close)
        self.page = self.browser.new_page(viewport={"width": 1920, "height": 1080})
        self.errors = []
        self.page.on("pageerror", lambda error: self.errors.append(str(error)))
        self.hold = self.page.locator("#feed-hold")

    def open(self, sub="Kitchen feeder"):
        self.page.goto(f'{self.live_server_url}{reverse("petkit_index")}')
        self.page.wait_for_function("(sub) => document.getElementById('device-sub').textContent === sub &&"
                                    " document.getElementById('device-name').textContent !== 'Feeder'", arg=sub)

    def use_page(self, **options):
        """A fresh page with its own context options (time zone, touch)."""
        context = self.browser.new_context(**{"viewport": {"width": 1920, "height": 1080}, **options})
        self.addCleanup(context.close)
        self.page = context.new_page()
        self.page.on("pageerror", lambda error: self.errors.append(str(error)))
        self.hold = self.page.locator("#feed-hold")

    def voice(self, portions=2):
        draft = db(service.prepare_feed, portions, GUEST)
        self.page.goto(f'{self.live_server_url}{reverse("petkit_confirmation", args=[draft.pk])}')
        self.page.wait_for_function("document.getElementById('voice-hold').dataset.hold === 'idle'")
        return self.page.locator("#voice-hold")

    def settle(self, locator, state):
        locator.evaluate("(el, s) => new Promise((done) => { const t = setInterval(() => {"
                         " if (el.dataset.hold === s) { clearInterval(t); done(); } }, 50); })", state)

    def center(self, locator):
        box = locator.bounding_box()
        return box["x"] + box["width"] / 2, box["y"] + box["height"] / 2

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
        self.assertRegex(self.page.locator("#today-meals").inner_text(), r"^\d of 1 meal$")
        # The hold keeps the SDK's hub blue by day, not the petkit accent.
        self.assertEqual(self.hold.evaluate("el => getComputedStyle(el).backgroundColor"), "rgb(29, 111, 192)")
        self.assertGreaterEqual(self.page.locator("#online-text").evaluate(CONTRAST), 4.5)
        self.assertFalse(self.page.evaluate("document.body.classList.contains('theme-night')"))
        self.night.stop()
        with patch("petkit.views.is_night", return_value=True):
            self.open()
            self.assertTrue(self.page.evaluate("document.body.classList.contains('theme-night')"))
            self.assertGreaterEqual(self.page.locator("#online-text").evaluate(CONTRAST), 4.5)
        self.night.start()
        self.assertEqual(self.errors, [])

    def test_phone_tabs_chips_and_facts_fit_every_phone_width(self):
        for width in PHONE_WIDTHS:
            with self.subTest(width=width):
                self.page.set_viewport_size({"width": width, "height": 844})
                self.open()
                self.assertLessEqual(self.page.evaluate("document.documentElement.scrollWidth"), width)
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
                    box = chip.bounding_box()
                    self.assertGreaterEqual(box["width"], 48, chip.inner_text())
                    self.assertGreaterEqual(box["height"], 48, chip.inner_text())
                    small = chip.locator("small")
                    self.assertLessEqual(small.evaluate("el => el.scrollWidth - el.clientWidth"), 0)
                # Facts read as rows: label on the left, value on the right, one line each.
                for row in self.page.locator(".pk-facts > div:not([hidden])").all():
                    label, value = row.locator("span").first.bounding_box(), row.locator("b").bounding_box()
                    self.assertGreaterEqual(row.bounding_box()["height"], 28)
                    self.assertAlmostEqual(label["y"] + label["height"] / 2, value["y"] + value["height"] / 2, delta=4)
                    self.assertGreater(value["x"], label["x"] + label["width"])
                # Short labels never break mid-phrase ("Feed / now", "0.1 / cup"); 0.2.1 has no Feed now block.
                for selector in [sel for sel in ("#feed-heading", "#portion-cups")
                                 if self.page.locator(sel).count()]:
                    one_line = self.page.evaluate(
                        "s => { const e = document.querySelector(s); const lh = parseFloat(getComputedStyle(e).lineHeight)"
                        " || parseFloat(getComputedStyle(e).fontSize) * 1.3; return e.getClientRects().length === 1"
                        " && e.getBoundingClientRect().height < lh * 1.5; }", selector)
                    self.assertTrue(one_line, f"{selector} wraps at {width}px")
        self.assertEqual(self.errors, [])

    def test_model_name_is_shown_once_when_the_feeder_is_named_after_it(self):
        for name, sub in ((" fresh element SOLO ", ""), ("Kitchen feeder", "Kitchen feeder")):
            with self.subTest(name=name):
                device = entry()
                device["public"]["name"] = name
                cache([device])
                self.open(sub=sub)
                self.assertEqual(self.page.locator("#device-name").inner_text(), "Fresh Element Solo")
                self.assertEqual(self.page.locator("#device-sub").is_visible(), bool(sub))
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
            self.assertRegex(feed.call_args.kwargs["intent"], r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab]")
            self.assertEqual(feed.call_args.kwargs["scope"], db(service.feed_scope))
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
            self.page.locator("#meal-portions").select_option("3")
            with patch("petkit.service.prepare_plan", wraps=service.prepare_plan) as prepare:
                self.page.get_by_role("button", name="Review change", exact=True).click()
                self.page.locator("#review-dialog").wait_for(state="visible")
            change = prepare.call_args.args[0]
            self.assertEqual((change["time"], change["portions"]), ("18:00", 3))
            self.assertIs(type(change["portions"]), int)
            summary = self.page.locator("#review-summary").inner_text()
            self.assertIn("6:00 PM, 3 portions · 0.3 cup", summary)
            self.assertNotRegex(summary, r"\b\d{2}:\d{2}\b")
            self.page.locator("#review-dialog [data-close]").click()
            cache([entry(pim=0)])
            self.page.get_by_role("button", name="Refresh", exact=True).click()
            self.page.wait_for_function("document.getElementById('add-meal').disabled")
            self.assertEqual(self.errors, [])

    def test_schedule_amounts_show_cups_and_fit_every_phone_width(self):
        with patch("petkit.views.is_admin", return_value=True):
            for width in (1920, 390, 360, 320):
                with self.subTest(width=width):
                    self.page.set_viewport_size({"width": width, "height": 844 if width < 1000 else 1080})
                    self.open()
                    self.page.get_by_role("tab", name="Schedule", exact=True).click()
                    rows = self.page.locator("#meal-list .pk-meal-row .pk-muted").all_inner_texts()
                    self.assertTrue(rows)
                    for text in rows:
                        self.assertRegex(text, r"^\d portions? · 0\.\d cup")
                    self.page.get_by_role("button", name="Add meal", exact=True).click()
                    select = self.page.locator("#meal-portions")
                    options = select.locator("option").all_inner_texts()
                    self.assertEqual(options, ["1 portion · 0.1 cup", "2 portions · 0.2 cup", "3 portions · 0.3 cup",
                                               "4 portions · 0.4 cup", "5 portions · 0.5 cup"])
                    # The longest option fits the closed select, arrow included: never truncated.
                    room = select.evaluate(
                        "(el) => { const s = getComputedStyle(el); const c = document.createElement('canvas')"
                        ".getContext('2d'); c.font = `${s.fontSize} ${s.fontFamily}`; const text = Math.max("
                        "...Array.from(el.options, (o) => c.measureText(o.text).width)); return el.clientWidth"
                        " - parseFloat(s.paddingLeft) - parseFloat(s.paddingRight) - 24 - text; }")
                    self.assertGreaterEqual(room, 0)
                    self.page.locator("#meal-dialog [data-close]").click()
            self.assertEqual(self.errors, [])

    def test_history_dates_are_relative_and_follow_the_hub_time_format(self):
        pacific = ZoneInfo("America/Los_Angeles")
        today = datetime.now(pacific).strftime("%Y%m%d")
        device = entry()
        for row in device["public"]["history"]:
            row["date"] = today
        cache([device])
        with patch("petkit.views.hub_zone", return_value="America/Los_Angeles"):
            for units, first in (("imperial", "Today 8:20 AM"), ("metric", "Today 8:20 AM")):
                with self.subTest(units=units), patch("bdh_sdk.units.system", return_value=units):
                    self.open()
                    self.page.get_by_role("tab", name="History", exact=True).click()
                    rows = self.page.locator("#record-list .pk-record-row")
                    self.assertEqual(rows.first.locator("> span").first.inner_text(), first)
                    self.assertEqual(rows.first.locator("> span").last.inner_text(), "Dispensed")
                    self.assertNotIn("cloud report", self.page.locator("#record-list").inner_text())
            for width in (1920, 390, 360, 320):
                with self.subTest(width=width):
                    self.page.set_viewport_size({"width": width, "height": 900})
                    self.open()
                    self.page.get_by_role("tab", name="History", exact=True).click()
                    # A meal name or outcome that wraps mid-word means the date column squeezed it.
                    split = self.page.locator("#record-list").evaluate("""(list) => [...list.querySelectorAll(
                        '.pk-record-row strong, .pk-record-row > span')].filter((el) => {
                          const words = el.textContent.split(' ').length;
                          const range = document.createRange();
                          range.selectNodeContents(el);
                          const tops = new Set([...range.getClientRects()].map((r) => Math.round(r.top)));
                          return tops.size > words;
                        }).map((el) => el.textContent)""")
                    self.assertEqual(split, [])
                    # No wrapped line may start with "·", and an amount ("1 portion · 0.1 cup")
                    # never splits over two lines.
                    orphans = self.page.locator("#record-list").evaluate("""(list) => {
                        const found = [];
                        const amount = /\\d+ portions? · [\\d.]+ cups?/g;
                        const walk = document.createTreeWalker(list, NodeFilter.SHOW_TEXT);
                        const top = (text, at) => {
                          const range = document.createRange();
                          range.setStart(text, at);
                          range.setEnd(text, at + 1);
                          return Math.round(range.getBoundingClientRect().top);
                        };
                        for (let text = walk.nextNode(); text; text = walk.nextNode()) {
                          const value = text.data;
                          for (let at = value.indexOf('·'); at > 0; at = value.indexOf('·', at + 1)) {
                            let before = at - 1;
                            while (before >= 0 && value[before] === ' ') before -= 1;
                            if (before >= 0 && top(text, at) > top(text, before)) found.push(value);
                          }
                          for (const match of value.matchAll(amount)) {
                            const end = match.index + match[0].length - 1;
                            if (top(text, end) > top(text, match.index)) found.push(match[0]);
                          }
                        }
                        return found;
                      }""")
                    self.assertEqual(orphans, [])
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

    def spy_toasts(self):
        self.page.evaluate("window.__toasts = []; const t = window.bdh.toast;"
                           " window.bdh.toast = (m, l) => { window.__toasts.push([m, l]); if (t) t(m, l); };")

    def outcome(self, locator):
        sub = locator.locator(".sub")
        text = sub.inner_text().strip() if sub.count() else ""
        return (locator.get_attribute("data-hold"), locator.locator(".lbl").inner_text().strip(),
                text or None, self.page.evaluate("window.__toasts.pop() || null"))

    @staticmethod
    def fake(status, kind, body):
        # Playwright passes (route, request) to two-argument handlers, so bind with a closure.
        def handler(route):
            route.fulfill(status=status, content_type=kind, body=body)
        return handler

    def test_results_follow_the_no_send_contract_on_both_surfaces(self):
        refused = {"side_effect": service.Unavailable("Feeder is offline.", reason="Feeder offline")}
        cases = (
            (refused, None, ("err", "Not sent", "Feeder offline", ["Not sent: Feeder offline", "error"])),
            ({"return_value": UNCERTAIN}, None,
             ("maybe", "No reply", "Check the bowl", ["PETKIT didn't confirm. Check the bowl.", "warning"])),
            ({"return_value": ACCEPTED}, None, ("ok", "Sent", None, None)),
            # Not this app's reply, whatever it says: it may have sent.
            ({"return_value": ACCEPTED}, (502, "text/html", "<h1>Bad gateway</h1>"),
             ("maybe", "No reply", "Check the bowl", ["PETKIT didn't confirm. Check the bowl.", "warning"])),
            ({"return_value": ACCEPTED}, (503, "application/json", '{"error": "Unavailable", "sent": false}'),
             ("maybe", "No reply", "Check the bowl", ["PETKIT didn't confirm. Check the bowl.", "warning"])),
        )
        for surface, target in (("today", "petkit.service.feed_now"), ("voice", "petkit.service.confirm")):
            for index, (mock, proxy, expected) in enumerate(cases):
                with self.subTest(surface=surface, case=index):
                    if surface == "today":
                        self.open()
                        locator = self.hold
                    else:
                        locator = self.voice()
                    self.spy_toasts()
                    if proxy:
                        self.page.route("**/send/" if surface == "voice" else "**/feed/", self.fake(*proxy))
                    with patch(target, **mock):
                        self.press(locator, 3300)
                        self.settle(locator, expected[0])
                        got = self.outcome(locator)
                    self.page.unroute_all()
                    if surface == "voice" and expected[3] is None:
                        got = got[:3] + (None,)
                    self.assertEqual(got[:3], expected[:3])
                    if expected[3] is not None:
                        self.assertEqual(got[3], expected[3])
        self.assertEqual(self.errors, [])

    def test_old_webview_without_newer_apis_still_feeds(self):
        self.page.add_init_script("delete Element.prototype.replaceChildren; delete window.AbortController;")
        self.open()
        self.assertFalse(self.page.evaluate("'replaceChildren' in Element.prototype || 'AbortController' in window"))
        self.page.get_by_role("tab", name="Schedule", exact=True).click()
        self.assertGreater(self.page.locator("#meal-list > *").count(), 0)
        self.page.get_by_role("tab", name="Today", exact=True).click()
        with patch("petkit.service.feed_now", return_value=ACCEPTED) as feed:
            self.press(self.hold, 3300)
            self.settle(self.hold, "ok")
        self.assertEqual(feed.call_count, 1)
        self.assertEqual(self.errors, [])

    def test_touch_and_pen_holds_feed_and_short_or_slid_ones_do_not(self):
        self.use_page(has_touch=True)
        self.open()
        cdp = self.page.context.new_cdp_session(self.page)
        x, y = self.center(self.hold)

        def touch(ms, slide=0):
            cdp.send("Input.dispatchTouchEvent", {"type": "touchStart", "touchPoints": [{"x": x, "y": y}]})
            if slide:
                self.page.wait_for_timeout(200)
                cdp.send("Input.dispatchTouchEvent", {"type": "touchMove", "touchPoints": [{"x": x, "y": y - slide}]})
            self.page.wait_for_timeout(ms)
            cdp.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})

        def pen(ms):
            point = {"x": x, "y": y, "button": "left", "clickCount": 1, "pointerType": "pen"}
            cdp.send("Input.dispatchMouseEvent", {"type": "mouseMoved", **point, "button": "none"})
            cdp.send("Input.dispatchMouseEvent", {"type": "mousePressed", **point})
            self.page.wait_for_timeout(ms)
            cdp.send("Input.dispatchMouseEvent", {"type": "mouseReleased", **point})

        with patch("petkit.service.feed_now", return_value=ACCEPTED) as feed:
            touch(300)
            touch(3300, slide=120)
            self.page.wait_for_timeout(300)
            feed.assert_not_called()
            self.assertEqual(self.hold.get_attribute("data-hold"), "idle")
            touch(3300)
            self.settle(self.hold, "ok")
            self.assertEqual(feed.call_count, 1)
            self.page.evaluate("window.bdh.hold.state(document.getElementById('feed-hold'), 'idle')")
            pen(600)
            self.page.wait_for_timeout(300)
            self.assertEqual(feed.call_count, 1)
            pen(3300)
            self.settle(self.hold, "ok")
            self.assertEqual(feed.call_count, 2)
        self.assertEqual(self.errors, [])

    def test_a_hold_in_progress_stops_when_feeding_becomes_unavailable(self):
        self.open()
        x, y = self.center(self.hold)
        with patch("petkit.service.feed_now", return_value=ACCEPTED) as feed:
            self.page.mouse.move(x, y)
            self.page.mouse.down()
            self.page.wait_for_timeout(500)
            cache([entry(pim=0)])
            self.page.evaluate("document.getElementById('refresh').click()")
            self.page.wait_for_function("document.querySelector('#feed-hold .lbl').textContent === 'Feeder offline'")
            self.page.wait_for_timeout(3000)
            self.page.mouse.up()
            self.page.wait_for_timeout(300)
            feed.assert_not_called()
        self.assertEqual(self.errors, [])

    def test_voice_hold_rechecks_and_stops_for_another_screens_feed_or_an_offline_feeder(self):
        for change, label in ((lambda: db(DeviceGate.objects.create, device_id="123", last_attempt=timezone.now()),
                               "Next feed"), (lambda: cache([entry(pim=0)]), "Feeder offline")):
            with self.subTest(label=label):
                db(DeviceGate.objects.all().delete)
                cache()
                voice = self.voice()
                change()
                with patch("petkit.service.confirm", return_value=ACCEPTED) as confirm:
                    self.press(voice, 3500)
                    self.page.wait_for_timeout(300)
                    confirm.assert_not_called()
                self.assertTrue(voice.locator(".lbl").inner_text().startswith(label))
                self.assertTrue(voice.is_disabled())
        self.assertEqual(self.errors, [])

    def test_an_older_status_reply_cannot_undo_a_cooldown(self):
        stale = {"on": False}

        def fed(*args, **kwargs):
            DeviceGate.objects.update_or_create(device_id="123", defaults={"last_attempt": timezone.now()})
            return ACCEPTED

        def state(route):
            response = route.fetch()
            body = response.json()
            if stale["on"] and body.get("feed"):
                # A reply computed before the feed, arriving after it.
                body["feed"].update(as_of=1, cooldown_seconds=0, cooldown_until=None)
            route.fulfill(response=response, json=body)

        self.page.route("**/state/", state)
        self.open()
        with patch("petkit.service.feed_now", side_effect=fed):
            stale["on"] = True
            self.press(self.hold, 3300)
            self.settle(self.hold, "ok")
        self.page.wait_for_function(
            "document.querySelector('#feed-hold .lbl').textContent.startsWith('Next feed')", timeout=8000)
        self.page.get_by_role("button", name="Refresh", exact=True).click()
        self.page.wait_for_timeout(800)
        self.assertTrue(self.label().startswith("Next feed"), self.label())
        self.assertEqual(self.errors, [])

    def test_times_follow_the_feeder_and_hub_zones_not_the_browser(self):
        self.use_page(timezone_id="Pacific/Kiritimati")
        with patch("petkit.views.hub_zone", return_value="America/Los_Angeles"):
            self.open()
            state = self.page.evaluate(
                "fetch(document.getElementById('petkit-app').dataset.stateUrl).then((r) => r.json())")
            self.page.get_by_role("button", name="Refresh", exact=True).click()
            self.page.wait_for_timeout(500)
            sync = self.page.locator("#sync-label").inner_text()
        updated = datetime.fromtimestamp(state["updated_at"], ZoneInfo("America/Los_Angeles"))
        self.assertIn(f"{updated.hour % 12 or 12}:{updated.minute:02d}", sync)
        upcoming = state["device"]["next_meal"]
        detail = self.page.locator("#next-detail").inner_text()
        self.assertEqual(detail.startswith(upcoming["day_name"]), not upcoming["is_today"], detail)
        self.page.get_by_role("tab", name="Schedule", exact=True).click()
        self.assertIn(state["device"]["zone_label"], ("PST (UTC-8)", "PDT (UTC-7)"))
        self.assertEqual(self.page.locator("#schedule-note").inner_text(), f'Times are {state["device"]["zone_label"]}')
        self.assertEqual(self.errors, [])

    def test_unknown_food_is_amber_when_reported_live_and_plain_when_stale(self):
        cache([entry(food=None)])
        self.open()
        food = self.page.locator("#food-status")
        self.assertEqual(food.inner_text(), "Unknown")
        self.assertEqual(food.locator("svg").count(), 1)
        self.assertTrue(self.hold.is_enabled())
        for night in (False, True):
            self.page.evaluate("(n) => document.body.classList.toggle('theme-night', n)", night)
            self.assertGreaterEqual(food.evaluate(CONTRAST), 4.5)
        cache([entry(food=None)], updated_at=timezone.now().timestamp() - 3600)
        self.page.get_by_role("button", name="Refresh", exact=True).click()
        self.page.wait_for_function("document.querySelector('#food-status svg') === null")
        self.assertEqual(food.inner_text(), "Unknown")
        self.assertEqual(self.errors, [])

    def test_voice_food_warning_is_amber_and_spaced_from_the_hold(self):
        for food, text in ((0, "Food low"), (None, "Food level unknown")):
            with self.subTest(food=food):
                cache([entry(food=food)])
                hold = self.voice()
                warn = self.page.locator("#voice-food")
                self.assertEqual(warn.inner_text().strip(), text)
                self.assertEqual(warn.locator("svg").count(), 1)
                self.assertGreaterEqual(warn.evaluate(CONTRAST), 4.5)
                gap = hold.bounding_box()["y"] - (warn.bounding_box()["y"] + warn.bounding_box()["height"])
                self.assertGreaterEqual(gap, 12)
        self.assertEqual(self.errors, [])

    def test_0_2_1_has_no_write_controls_and_tells_each_role_why(self):
        """0.2.1 is the rollback floor: no write control is rendered, and each role gets its own note."""
        posts = []
        self.page.on("request", lambda r: posts.append(r.url) if r.method == "POST" else None)
        gone = ("#feed-hold", ".pk-feed", "#feed-heading", "#portion-cups", ".pk-chip", "#pause-day",
                "#add-meal", "#meal-dialog", "#review-dialog", "#send-confirm", "[data-bdh-hold]")
        for admin in (True, False):
            role = "admin" if admin else "guest"
            with self.subTest(role=role), patch("petkit.views.is_admin", return_value=admin):
                self.open()
                for selector in gone:
                    self.assertEqual(self.page.locator(selector).count(), 0, selector)
                # Status rows and the next meal stay.
                for selector in ("#online", "#food-status", "#desiccant", "#next-time"):
                    self.assertTrue(self.page.locator(selector).is_visible(), selector)
                notice = self.page.locator("#notice")
                self.assertTrue(notice.is_visible())
                self.assertEqual(notice.inner_text().strip(), writes_note(admin))
                self.assertEqual(notice.locator("i.fa-triangle-exclamation[aria-hidden=true]").count(), 1)
                # The FA glyph actually drew (a missing glyph in the CDN's FA build is 0 px wide).
                self.assertGreater(notice.locator("i").bounding_box()["width"], 8)
                # No orphan divider where the Feed now block used to be.
                self.assertEqual(self.page.locator(".pk-facts").evaluate(
                    "el => getComputedStyle(el).borderBottomWidth"), "0px")
                small = [entry for entry in self.page.evaluate(TEXT_SIZES) if entry[1] < 16]
                self.assertEqual(small, [])
                self.shots(f"update-petkit-{role}")
                self.page.get_by_role("tab", name="Schedule", exact=True).click()
                self.assertTrue(self.page.locator("#meal-list .pk-meal-row").first.is_visible())
                self.assertTrue(self.page.locator("#schedule-note").inner_text().startswith("Times are "))
                self.assertEqual(self.page.locator("#meal-list button").count(), 0)
                self.shots(f"update-petkit-{role}-schedule")
                if not admin:
                    # Words, not substrings: the freshness stamp "Updated 10:11 AM" is fine.
                    seen = self.page.locator("#petkit-app").inner_text()
                    self.assertNotRegex(seen, r"(?i)\bhub\b|\bupdate\b", seen)
                # A voice request from before the update can only say so.
                response = self.page.goto(
                    f'{self.live_server_url}{reverse("petkit_confirmation", args=[uuid.uuid4()])}')
                self.assertEqual(response.status, 503)
                page = self.page.locator("#petkit-confirm")
                self.assertEqual(page.locator("h2").inner_text().strip(), "Not available")
                self.assertEqual(page.locator("[role=alert]").inner_text().strip(), writes_note(admin))
                self.assertEqual(page.locator("i.fa-triangle-exclamation").count(), 1)
                self.assertEqual(page.locator("[data-bdh-hold]").count(), 0)
                back = self.page.locator("#voice-cancel")
                self.assertEqual(back.inner_text().strip(), "Back")
                for width, height in ((1920, 1080), (390, 844)):
                    self.page.set_viewport_size({"width": width, "height": height})
                    box = back.bounding_box()
                    self.assertGreaterEqual(box["height"], 48, width)
                    self.assertGreaterEqual(box["width"], 48, width)
                self.page.set_viewport_size({"width": 1920, "height": 1080})
                if not admin:
                    self.assertNotRegex(page.inner_text(), r"(?i)\bhub\b|\bupdate\b")
                self.shots(f"update-petkit-{role}-voice")
        self.assertEqual(posts, [])
        self.assertEqual(self.errors, [])
    def shots(self, name):
        """Screenshots for UX review when PETKIT_SHOTS names a directory (desktop widths and a phone)."""
        out = os.environ.get("PETKIT_SHOTS")
        if not out:
            return
        size = self.page.viewport_size
        for width, height in ((1920, 1080), (1680, 1050), (1440, 900), (1280, 800), (390, 844)):
            self.page.set_viewport_size({"width": width, "height": height})
            self.page.wait_for_timeout(200)
            self.page.screenshot(path=os.path.join(out, f"{name}-{width}.png"), full_page=True)
        self.page.set_viewport_size(size)


# 0.2.1 renders no write controls, so these 0.2.0 tests of holds, chips,
# cooldown labels, the voice hold and the schedule editor can't pass here;
# test_0_2_1_has_no_write_controls_and_tells_each_role_why covers 0.2.1. 0.3.0 replaces them.
WRITES_OFF = "0.2.1 renders no write controls; see test_0_2_1_has_no_write_controls_and_tells_each_role_why"
for _name in (
    "test_kiosk_pill_text_sizes_cups_and_night_theme",
    "test_mouse_hold_feeds_once_and_short_or_slid_presses_do_not",
    "test_cooldown_counts_down_instead_of_the_button",
    "test_low_food_warns_but_feeding_stays_available",
    "test_guests_and_offline_feeders_get_a_short_reason",
    "test_admin_schedule_edit_is_reviewed_without_sending",
    "test_schedule_amounts_show_cups_and_fit_every_phone_width",
    "test_voice_confirmation_is_a_hold_that_sends_once",
    "test_results_follow_the_no_send_contract_on_both_surfaces",
    "test_old_webview_without_newer_apis_still_feeds",
    "test_touch_and_pen_holds_feed_and_short_or_slid_ones_do_not",
    "test_a_hold_in_progress_stops_when_feeding_becomes_unavailable",
    "test_voice_hold_rechecks_and_stops_for_another_screens_feed_or_an_offline_feeder",
    "test_an_older_status_reply_cannot_undo_a_cooldown",
    "test_unknown_food_is_amber_when_reported_live_and_plain_when_stale",
    "test_voice_food_warning_is_amber_and_spaced_from_the_hold",
):
    setattr(BrowserTests, _name, skip(WRITES_OFF)(getattr(BrowserTests, _name)))
