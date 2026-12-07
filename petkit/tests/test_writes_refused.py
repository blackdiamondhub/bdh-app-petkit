"""0.2.1 is the rollback floor for 0.3.0: no path may write to PETKIT, whatever the data says.

The vendor double records every call that could change the feeder (a manual feed, a
schedule save, or any raw API request). Each test drives a write path and asserts the
double saw nothing. It runs on a fresh database and on one holding 0.2.0 rows (open,
checking and sending drafts, a cooldown gate), as a rollback would leave them.
"""

import asyncio
import json
import re
import uuid
from datetime import timedelta
from unittest.mock import patch

from bdh_sdk import ADMIN, GUEST
from bdh_sdk.testing import FakeBroker
from django.test import TransactionTestCase
from django.urls import reverse
from django.utils import timezone
from django.utils.html import escape
from pypetkitapi.command import FeederCommand

from petkit import assistant, cloud, service, views, worker
from petkit.errors import NOT_AVAILABLE, WRITES_MOVED, WritesMoved, writes_note
from petkit.models import ActionDraft, DeviceGate
from petkit.plugin import spec

from .test_app import cache, configure, entry

CHANGE = {"operation": "add", "day": 1, "time": "18:00", "name": "Dinner", "portions": 1}


class _Recorder:
    def __init__(self, writes):
        self.writes = writes

    async def request(self, *args, **kwargs):
        self.writes.append(("request", args, kwargs))
        return True


class VendorDouble:
    """A PETKIT client that answers reads and records any write instead of sending it."""

    def __init__(self):
        self.writes = []
        self.req = _Recorder(self.writes)

    async def send_api_request(self, *args, **kwargs):
        self.writes.append(("send_api_request", args, kwargs))
        return True


class WritesRefusedTests(TransactionTestCase):
    def setUp(self):
        self.broker = FakeBroker.for_plugin(spec, install=True).start()
        self.addCleanup(self.broker.stop)
        configure(self.broker, guest=True)
        cache()
        self.double = VendorDouble()
        self.operations = []

        async def read(_client):
            return [entry()]

        def run(operation, current, *args):
            self.operations.append(getattr(operation, "__name__", repr(operation)))
            return asyncio.run(operation(self.double, *args))

        for target in (patch.object(cloud.bridge, "call", side_effect=run),
                       patch.object(cloud, "read", side_effect=read),
                       patch.object(worker, "poke")):
            target.start()
            self.addCleanup(target.stop)

    def assertNothingWritten(self):
        self.assertEqual(self.double.writes, [])
        self.assertTrue(set(self.operations) <= {"read"}, self.operations)

    def old_rows(self):
        """What 0.2.0 (or 0.3.0, rolled back) leaves behind."""
        now = timezone.now()
        drafts = []
        for kind, state, payload in (("feed", "draft", {"portions": 2}),
                                     ("feed", "checking", {"portions": 1}),
                                     ("feed", "sending", {"portions": 1}),
                                     ("plan", "draft", {"change": CHANGE, "revision": "x"})):
            drafts.append(ActionDraft.objects.create(
                kind=kind, device_id="123", model="d4", binding=service.binding(), mode=GUEST,
                actor="", payload=payload, summary="old", state=state,
                expires_at=now + timedelta(minutes=3), attempted_at=None if state == "draft" else now))
        DeviceGate.objects.create(device_id="123", last_attempt=now - timedelta(hours=1), last_portions=2)
        return drafts

    def drive_every_write_path(self):
        """Every view, tool and service entry point that 0.2.0 could write from."""
        drafts = ActionDraft.objects.filter(state="draft")
        for admin in (False, True):
            with self.subTest(admin=admin), patch.object(views, "is_admin", return_value=admin):
                body = {"intent": str(uuid.uuid4()), "portions": 1, "scope": service.feed_scope()}
                response = self.client.post(reverse("petkit_feed"), body, content_type="application/json")
                self.assertEqual(response.status_code, 503)
                self.assertEqual(response.json()["sent"], False)
                self.assertEqual(response.json()["error"], WRITES_MOVED)
                self.assertEqual(response.json()["reason"], NOT_AVAILABLE)
                self.assertEqual(self.client.post(reverse("petkit_prepare"), {"portions": 1},
                                                  content_type="application/json").status_code, 503)
                self.assertEqual(self.client.post(
                    reverse("petkit_prepare_plan"), {"change": CHANGE, "revision": entry()["public"]["plan_revision"]},
                    content_type="application/json").status_code, 503)
                for draft in drafts:
                    page = self.client.get(reverse("petkit_confirmation", args=[draft.pk]))
                    self.assertEqual(page.status_code, 503)
                    self.assertContains(page, escape(writes_note(admin)), status_code=503)
                    self.assertNotContains(page, "data-bdh-hold", status_code=503)
                    sent = self.client.post(reverse("petkit_confirm", args=[draft.pk]), {},
                                            content_type="application/json")
                    self.assertEqual(sent.status_code, 503)
                    self.assertEqual(sent.json()["sent"], False)
                status = self.client.get(reverse("petkit_feed_status")).json()
                self.assertEqual((status["ready"], status["reason"]), (False, NOT_AVAILABLE))
                state = self.client.get(reverse("petkit_state")).json()
                self.assertEqual(state["writes_moved"], writes_note(admin))
        for mode in (ADMIN, GUEST):
            with self.subTest(mode=mode):
                # Voice feeding only says it isn't available: nothing prepared, shown or sent.
                self.assertIn("prepare_feed", [tool.id for tool in assistant.tools(mode)])
                said = assistant.run_tool("prepare_feed", {"portions": 1}, mode=mode)
                self.assertEqual(said.answer, WRITES_MOVED)
                self.assertFalse(said.show)
                self.assertEqual(ActionDraft.objects.filter(state="draft").count(), drafts.count())
                calls = (
                    lambda mode=mode: service.feed_now(1, mode, "a", intent=str(uuid.uuid4()), scope=service.feed_scope()),
                    lambda mode=mode: service.prepare_feed(1, mode),
                    lambda mode=mode: service.prepare_plan(CHANGE, entry()["public"]["plan_revision"], mode),
                    *[(lambda d=d: service.confirm(d.pk, d.mode, d.actor)) for d in drafts],
                )
                for call in calls:
                    with self.assertRaises(WritesMoved):
                        call()
        # The worker's sweep and sync only read.
        with patch.object(service, "poll"):
            worker.tick()
        for draft in drafts:
            with self.assertRaises(WritesMoved):
                asyncio.run(service._execute(self.double, draft, lambda: None))

    def test_a_fresh_database_never_writes(self):
        self.drive_every_write_path()
        self.assertNothingWritten()

    def test_a_database_from_0_2_0_or_a_rollback_never_writes(self):
        self.old_rows()
        self.drive_every_write_path()
        self.assertNothingWritten()
        # The cooldown and old drafts are left alone; nothing was claimed or sent.
        self.assertEqual(ActionDraft.objects.filter(state="sending").count(), 1)
        self.assertEqual(DeviceGate.objects.get().last_portions, 2)

    def test_the_vendor_layer_refuses_before_any_byte(self):
        """Even code that skipped every check above can't reach PETKIT."""
        for call in (lambda: cloud.feed(self.double, "123", 10),
                     lambda: cloud.save_plan(self.double, "123", [])):
            with self.assertRaises(WritesMoved):
                asyncio.run(call())
        client = object.__new__(cloud.StrictClient)
        client.req = _Recorder(self.double.writes)
        for command in (FeederCommand.MANUAL_FEED, FeederCommand.SAVE_FEED):
            with self.assertRaises(WritesMoved):
                asyncio.run(client.send_api_request(123, command, {"amount": 10}))
        self.assertNothingWritten()

    def test_a_guest_never_hears_of_the_hub_or_an_update(self):
        """Everything a guest can get from 0.2.1 (page, state, API errors, voice) is guest-safe."""
        drafts = self.old_rows()
        texts = []
        with patch.object(views, "is_admin", return_value=False):
            texts.append(self.client.get(reverse("petkit_index")).content.decode())
            texts.append(self.client.get(reverse("petkit_state")).content.decode())
            texts.append(self.client.get(reverse("petkit_feed_status")).content.decode())
            texts.append(self.client.post(reverse("petkit_feed"), {"intent": str(uuid.uuid4()), "portions": 1,
                                          "scope": service.feed_scope()}, content_type="application/json")
                         .content.decode())
            texts.append(self.client.post(reverse("petkit_prepare"), {"portions": 1},
                                          content_type="application/json").content.decode())
            for draft in drafts:
                texts.append(self.client.get(reverse("petkit_confirmation", args=[draft.pk])).content.decode())
        texts.append(assistant.run_tool("prepare_feed", {}, mode=GUEST).answer)
        def strings(value):
            if isinstance(value, dict):
                return [s for v in value.values() for s in strings(v)]
            if isinstance(value, list):
                return [s for v in value for s in strings(v)]
            return [value] if isinstance(value, str) else []

        for text in texts:
            if text.lstrip().startswith("{"):
                # JSON: keys such as "updated_at" are never shown; every string value might be.
                text = "\n".join(strings(json.loads(text)))
            # Page markup has "hub" in class names and SDK script URLs; check the words people read.
            words = re.sub(r"<[^>]+>", " ", re.sub(r"(?s)<(script|style)\b.*?</\1>", " ", text))
            self.assertNotRegex(words, r"(?i)\bhub\b|\bupdate\b", words[:300])
        self.assertNothingWritten()

    def test_the_history_source_label_is_the_same_for_every_role(self):
        for admin in (True, False):
            with self.subTest(admin=admin), patch.object(views, "is_admin", return_value=admin):
                page = self.client.get(reverse("petkit_index"))
                self.assertContains(page, "<h3>Requested here</h3>", html=False)
                self.assertNotContains(page, "Hub requests")

    def test_an_admin_is_told_where_feeding_went(self):
        with patch.object(views, "is_admin", return_value=True):
            state = self.client.get(reverse("petkit_state")).json()
        self.assertEqual(state["writes_moved"], "Feeding moved to the hub. Update PetKit in Settings \u2192 Apps.")

    def test_the_double_does_record_a_write(self):
        """Negative control: the double sees a write when one is attempted."""
        asyncio.run(self.double.send_api_request(123, FeederCommand.MANUAL_FEED, {"amount": 10}))
        self.assertRaises(AssertionError, self.assertNothingWritten)
