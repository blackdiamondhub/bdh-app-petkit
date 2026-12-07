"""One serialized asyncio client; never replay a physical command."""

import asyncio
import copy
import logging
import re
import threading
import time
from datetime import datetime
from http import HTTPMethod

import aiohttp
from django.conf import settings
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
from .errors import WritesMoved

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


class SingleAttemptRequest(PrepReq):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.raw_plans = {}

    async def _request_with_retry(self, *args, **kwargs):
        once = PrepReq._request_with_retry.retry_with(stop=stop_after_attempt(1), reraise=True)
        return await once(self, *args, **kwargs)

    async def request(self, *args, **kwargs):
        result = await super().request(*args, **kwargs)
        if str(kwargs.get("url", "")).endswith("/feed"):
            device_id = str((kwargs.get("params") or {}).get("deviceId", ""))
            self.raw_plans[device_id] = copy.deepcopy(result)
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
            raise IncompleteRefresh("PETKIT feeder details are missing.")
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
            raise IncompleteRefresh("PETKIT returned invalid feeding history.")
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
            log.warning("PETKIT refresh incomplete (%s, %s)", label, type(failures[0]).__name__)
            if isinstance(failures[0], (
                PetkitAuthenticationError, PetkitAuthenticationUnregisteredEmailError,
                PetkitSessionExpiredError,
            )):
                raise AuthenticationError("PETKIT sign-in failed. Check the account and region in admin settings.")
            raise IncompleteRefresh("PETKIT returned an incomplete update. Controls are unavailable.")
        return True

    async def send_api_request(self, *args, **kwargs):
        # 0.2.1 never writes to PETKIT (see errors.WritesMoved): refuse before any byte is sent.
        raise WritesMoved()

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
            raise AuthenticationError("Set the PETKIT account in hub admin settings.")
        if not re.fullmatch(r"[A-Z]{2}", region):
            raise AuthenticationError("Use a two-letter PETKIT account country code in admin settings.")
        if current != self._credentials:
            if self._session is not None:
                await self._session.close()
            self._credentials = current
            self._client = None
            self._session = None
            self._login_after = 0
        if self._client is None:
            if time.monotonic() < self._login_after:
                raise AuthenticationError("PETKIT sign-in is cooling down. Check account settings and wait a minute.")
            self._login_after = time.monotonic() + 60
            if self._session is not None:
                await self._session.close()
            self._session = aiohttp.ClientSession(trust_env=True)
            client = StrictClient(email, password, region=region, timezone=settings.TIME_ZONE,
                                  session=self._session)
            original = client.req
            client.req = SingleAttemptRequest(
                base_url=original.base_url, timezone=original.timezone, session=self._session,
                on_session_expired=original.on_session_expired,
            )
            client.req.raw_plans = {}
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
            log.warning("PETKIT authentication failed (%s)", type(exc).__name__)
            raise AuthenticationError("PETKIT sign-in failed. Check the account and region in admin settings.") from None
        except (PypetkitError, aiohttp.ClientError, TimeoutError, ValidationError) as exc:
            log.warning("PETKIT request failed (%s)", type(exc).__name__)
            raise CloudError("PETKIT could not confirm the request. It will not be retried automatically.") from None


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
            raise IncompleteRefresh("PETKIT returned an incomplete feeder update. Controls are unavailable.")
        plan = copy.deepcopy(client.req.raw_plans.get(str(feeder.id)))
        result.append({"public": domain.describe(feeder, plan), "plan": plan})
    return result


async def feed(client, device_id, amount):
    raise WritesMoved()
    accepted = await client.send_api_request(int(device_id), FeederCommand.MANUAL_FEED, {"amount": amount})
    if accepted is not True:
        raise CloudError("PETKIT did not acknowledge the feed command. Do not retry without checking the feeder.")


async def save_plan(client, device_id, days):
    raise WritesMoved()
    accepted = await client.send_api_request(int(device_id), FeederCommand.SAVE_FEED, days)
    if accepted is not True:
        raise CloudError("PETKIT did not acknowledge the schedule change. Reload before trying again.")
