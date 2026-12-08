"""One serialized asyncio client; never replay a physical command."""

import asyncio
import copy
import hashlib
import logging
import re
import threading
import time
from datetime import datetime
from http import HTTPMethod

import aiohttp
from pydantic import ValidationError
from pypetkitapi.client import PetKitClient, PrepReq
from pypetkitapi.command import FeederCommand
from pypetkitapi.const import DEVICES_FEEDER
from pypetkitapi.exceptions import (
    PetkitAuthenticationError,
    PetkitAuthenticationUnregisteredEmailError,
    PetkitSessionExpiredError,
    PypetkitError,
)
from pypetkitapi.feeder_container import Feeder, FeederRecord, FeedPlan
from tenacity import stop_after_attempt

from . import config, domain

log = logging.getLogger(__name__)
# Upstream errors/debug output can contain credentials, tokens and media URLs.
# Surface our own redacted errors instead.
for _module in ("client", "command", "containers", "feeder_container"):
    logging.getLogger(f"pypetkitapi.{_module}").setLevel(logging.CRITICAL)


class CloudError(Exception):
    pass


class AuthenticationError(CloudError):
    pass


class IncompleteRefresh(CloudError):
    pass


def credentials():
    # The email used to be a SECRET setting; older installs may only have that.
    email = str(config.setting("email", "") or "").strip() or config.secret("email")
    return (
        email,
        config.secret("password"),
        str(config.setting("region", "US")).strip().upper(),
    )


MANUAL_FEED_ENDPOINTS = frozenset({"saveDailyFeed", "save_dailyfeed"})


def shape(value, depth=0):
    """What a vendor answer looks like (types and key names only), safe to log."""
    if isinstance(value, dict):
        if depth >= 2:
            return "dict"
        return {str(k)[:40]: shape(v, depth + 1) for k, v in list(value.items())[:20]}
    if isinstance(value, list):
        return [shape(value[0], depth + 1)] if value else []
    return type(value).__name__


def record_id(response):
    """The feed record id PetKit returned for one manual feed, or None.

    Only an explicit id ties a later feed-log record to this request. With
    none, the connector never reports the feed against the hub command, so
    the hub shows "Not confirmed" rather than guessing from times or amounts.
    """
    if isinstance(response, dict):
        for name in ("id", "recordId", "feedId"):
            value = response.get(name)
            if isinstance(value, (str, int)) and not isinstance(value, bool) and str(value).strip():
                return str(value).strip()[:64]
    elif isinstance(response, str) and 0 < len(response.strip()) <= 64 and response.strip() not in (
            "success", "ok", "true", "True"):
        return response.strip()
    return None


def account_hash(current=None):
    """A short opaque id for the signed-in account (email and country), never the email itself.

    It is part of every feeder's ``local_id``, so a feeder seen through another
    account is a different, unconnected appliance, and ``execute`` refuses a
    command when the account changed under a connected one.
    """
    email, _password, region = credentials() if current is None else current
    text = f"{str(email or '').strip().lower()}|{str(region or '').strip().upper()}"
    return hashlib.sha256(text.encode()).hexdigest()[:16]


class SingleAttemptRequest(PrepReq):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.raw_plans = {}
        # The manual-feed endpoint's own answer, which pypetkitapi throws away (it returns True).
        self.feed_responses = {}

    async def _request_with_retry(self, *args, **kwargs):
        once = PrepReq._request_with_retry.retry_with(stop=stop_after_attempt(1), reraise=True)
        return await once(self, *args, **kwargs)

    async def request(self, *args, **kwargs):
        result = await super().request(*args, **kwargs)
        url = str(kwargs.get("url", ""))
        device_id = str((kwargs.get("params") or {}).get("deviceId", ""))
        if url.endswith("/feed"):
            self.raw_plans[device_id] = copy.deepcopy(result)
        elif url.rsplit("/", 1)[-1] in MANUAL_FEED_ENDPOINTS:
            self.feed_responses[device_id] = copy.deepcopy(result)
        return result


class LocalFeederRecord(FeederRecord):
    @classmethod
    def query_param(cls, device, device_data=None, request_date=None, **kwargs):
        # request_date is ignored: the record day is always the feeder's local day.
        zone = domain.feeder_zone(device_data)[0]
        return super().query_param(device, request_date=datetime.now(zone).strftime("%Y%m%d"))


class StrictClient(PetKitClient):
    async def _fetch_device_data(self, device, data_class):
        if data_class is not LocalFeederRecord:
            return await super()._fetch_device_data(device, data_class)
        feeder = self.petkit_entities.get(device.device_id)
        if not isinstance(feeder, Feeder):
            raise IncompleteRefresh("PetKit feeder details are missing.")
        response = await self.req.request(
            method=HTTPMethod.POST,
            url=f"{device.device_type}/{FeederRecord.get_endpoint(device.device_type)}",
            params=LocalFeederRecord.query_param(device, feeder),
            headers=await self.get_session_id(),
        )
        if isinstance(response, list):
            record = FeederRecord(feed=response)
        elif isinstance(response, dict):
            record = FeederRecord(**response)
        else:
            raise IncompleteRefresh("PetKit returned invalid feeding history.")
        await self._handle_device_records(device, record, device.device_type)

    def _prepare_tasks(self, device_list, device_id=None):
        feeders = [device for device in device_list if device.device_type in DEVICES_FEEDER
                   and (device_id is None or device.device_id == device_id)]
        return (
            [self._fetch_device_data(device, Feeder) for device in feeders],
            [self._fetch_device_data(device, cls)
             for device in feeders for cls in (LocalFeederRecord, FeedPlan)],
            [],
        )

    async def _safe_gather(self, tasks, label):
        results = await asyncio.gather(*tasks, return_exceptions=True)
        failures = [result for result in results if isinstance(result, BaseException)]
        if failures:
            log.warning("PetKit refresh incomplete (%s, %s)", label, type(failures[0]).__name__)
            if isinstance(failures[0], (
                PetkitAuthenticationError, PetkitAuthenticationUnregisteredEmailError,
                PetkitSessionExpiredError,
            )):
                raise AuthenticationError("PetKit sign-in failed. Check the account and region in admin settings.")
            raise IncompleteRefresh("PetKit returned an incomplete update. Controls are unavailable.")
        return True

    async def _execute_stats_tasks(self):
        # No pet profiles, consumption statistics, cameras or media are required.
        return None


class Bridge:
    def __init__(self):
        self._start_lock = threading.Lock()
        self._loop = None
        self._mutex = None
        self._session = None
        self._client = None
        self._credentials = None
        self._login_after = 0

    def call(self, operation, *args):
        with self._start_lock:
            if self._loop is None:
                self._loop = asyncio.new_event_loop()
                threading.Thread(target=self._loop.run_forever, name="petkit-cloud", daemon=True).start()
        future = asyncio.run_coroutine_threadsafe(self._run(operation, *args), self._loop)
        # _run has a bounded timeout. Do not cancel/replay a request if the caller disconnects.
        return future.result(timeout=100)

    def signed_in(self, current):
        """Whether the last login with these credentials succeeded and is still in use."""
        return self._client is not None and self._credentials == current

    async def _connect(self, current):
        email, password, region = current
        if not email or not password:
            raise AuthenticationError("Set the PetKit account in hub admin settings.")
        if not re.fullmatch(r"[A-Z]{2}", region):
            raise AuthenticationError("Use a two-letter PetKit account country code in admin settings.")
        if current != self._credentials:
            if self._session is not None:
                await self._session.close()
            self._credentials = current
            self._client = None
            self._session = None
            self._login_after = 0
        if self._client is None:
            if time.monotonic() < self._login_after:
                raise AuthenticationError("PetKit sign-in is cooling down. Check account settings and wait a minute.")
            self._login_after = time.monotonic() + 60
            if self._session is not None:
                await self._session.close()
            self._session = aiohttp.ClientSession(trust_env=True)
            client = StrictClient(email, password, region=region, timezone=config.hub_zone_name(),
                                  session=self._session)
            original = client.req
            client.req = SingleAttemptRequest(
                base_url=original.base_url, timezone=original.timezone, session=self._session,
                on_session_expired=original.on_session_expired,
            )
            client.req.raw_plans = {}
            client.req.feed_responses = {}
            await client.login()
            self._client = client
        return self._client

    async def _run(self, operation, current, *args):
        if self._mutex is None:
            self._mutex = asyncio.Lock()
        try:
            async with asyncio.timeout(80):
                async with self._mutex:
                    client = await self._connect(current)
                    return await operation(client, *args)
        except (PetkitAuthenticationError, PetkitAuthenticationUnregisteredEmailError,
                PetkitSessionExpiredError) as exc:
            self._client = None
            self._login_after = time.monotonic() + 60
            log.warning("PetKit authentication failed (%s)", type(exc).__name__)
            raise AuthenticationError("PetKit sign-in failed. Check the account and region in admin settings.") from None
        except (PypetkitError, aiohttp.ClientError, TimeoutError, ValidationError) as exc:
            log.warning("PetKit request failed (%s)", type(exc).__name__)
            raise CloudError("PetKit could not confirm the request. It will not be retried automatically.") from None


bridge = Bridge()


async def read(client):
    client.account_data = []
    client.petkit_entities = {}
    client.req.raw_plans = {}
    await client.get_devices_data()
    result = []
    for feeder in client.petkit_entities.values():
        if not isinstance(feeder, Feeder):
            continue
        if feeder.state is None or feeder.feed_plan is None or feeder.device_records is None:
            raise IncompleteRefresh("PetKit returned an incomplete feeder update. Controls are unavailable.")
        plan = copy.deepcopy(client.req.raw_plans.get(str(feeder.id)))
        result.append({"public": domain.describe(feeder, plan), "plan": plan})
    return result


async def feed(client, device_id, amount):
    """One manual feed; the record id PetKit returned for it, or None. Never retried."""
    client.req.feed_responses.pop(str(device_id), None)
    accepted = await client.send_api_request(int(device_id), FeederCommand.MANUAL_FEED, {"amount": amount})
    response = client.req.feed_responses.pop(str(device_id), None)
    log.info("PetKit manual feed answered %s", shape(response))
    if accepted is not True:
        raise CloudError("PetKit did not acknowledge the feed command. Do not retry without checking the feeder.")
    return record_id(response)


async def save_plan(client, device_id, days):
    accepted = await client.send_api_request(int(device_id), FeederCommand.SAVE_FEED, days)
    if accepted is not True:
        raise CloudError("PetKit did not acknowledge the schedule change. Reload before trying again.")
