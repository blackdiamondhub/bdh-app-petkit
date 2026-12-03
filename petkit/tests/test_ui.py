import os
from unittest import skipUnless
from unittest.mock import patch

from bdh_sdk.testing import FakeBroker
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.test import tag
from django.urls import reverse

from petkit import cloud
from petkit.plugin import spec
from petkit.tests.test_app import cache, configure, entry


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
        from playwright.sync_api import sync_playwright
        self.playwright = sync_playwright().start()
        self.addCleanup(self.playwright.stop)
        self.browser = self.playwright.chromium.launch(args=["--no-sandbox"])
        self.addCleanup(self.browser.close)
        self.page = self.browser.new_page()
        self.errors = []
        self.page.on("pageerror", lambda error: self.errors.append(str(error)))

    def open(self, theme="light"):
        self.page.goto(f'{self.live_server_url}{reverse("petkit_index")}?clawpilotTheme={theme}')
        self.page.wait_for_function("document.getElementById('device-name').textContent === 'Kitchen feeder'")

    def test_mobile_dark_tabs_guards_and_real_in_page_confirmation(self):
        self.page.set_viewport_size({"width": 390, "height": 844})
        self.open("dark")
        self.assertEqual(self.page.locator("html").get_attribute("data-theme"), "dark")
        self.assertLessEqual(self.page.evaluate("document.documentElement.scrollWidth"), 390)
        self.page.get_by_role("button", name="Feed now", exact=True).click()
        self.page.get_by_label("Portions", exact=True).first.select_option("2")
        self.page.get_by_role("button", name="Review feeding").click()
        self.page.locator("#review-dialog").wait_for(state="visible")
        self.assertIn("2 portions", self.page.locator("#review-summary").inner_text())
        with patch("petkit.service.confirm", return_value={
            "state": "accepted", "message": "PETKIT accepted the request. Dispensing is not yet confirmed.",
        }) as confirm:
            self.page.get_by_role("button", name="Confirm", exact=True).click()
            self.page.wait_for_function(
                "document.getElementById('result').textContent.includes('not yet confirmed')",
            )
            self.assertEqual(confirm.call_count, 1)
        self.page.get_by_role("tab", name="Schedule", exact=True).click()
        self.assertTrue(self.page.get_by_role("button", name="Add meal", exact=True).is_disabled())
        self.page.get_by_role("tab", name="History", exact=True).click()
        self.assertIn("Unconfirmed", self.page.locator("#record-list").inner_text())
        self.broker.settings[("petkit", "guest_control")] = False
        self.page.get_by_role("button", name="Refresh", exact=True).click()
        self.page.wait_for_function("document.getElementById('feed-now').disabled")
        self.assertEqual(self.errors, [])

    def test_admin_schedule_edit_is_reviewed_without_sending_and_offline_disables_controls(self):
        with patch("petkit.views.is_admin", return_value=True):
            self.page.set_viewport_size({"width": 1280, "height": 900})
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
            self.page.get_by_role("tab", name="Today", exact=True).click()
            self.assertTrue(self.page.get_by_role("button", name="Feed now", exact=True).is_disabled())
            self.assertEqual(self.errors, [])
