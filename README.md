# PETKIT for BlackDiamondHub

PETKIT cloud feeders, using [`pypetkitapi`](https://github.com/Jezza34000/py-petkit-api)
**1.31.1**. Beta first; no home/away participation. Pets still need their meals
while people are away.

## Setup

Install the beta through the hub's **Settings**, reviewing its outbound network
access. In the app's admin settings:

1. Save a PETKIT email, password and two-letter account country code (US, CA, etc.).
   Prefer a separate account with family-shared access; simultaneous cloud logins
   with your primary account can invalidate sessions.
2. Wait for discovery (about two minutes), then select the feeder. Its model is
   detected automatically. Credentials stay in the hub's encrypted secret store.
3. Optionally enable guest feeding. It is off by default; schedule edits always
   require admin access.

The everyday app has **Today, Schedule and History**. Account, region, feeder
selection and permissions belong only in hub admin settings.

## Supported controls

The initial beta enables manual feeding and per-weekday schedule editing for
**Fresh Element Solo (D4)**. Other library-recognized feeder models are discovered
but read-only: their hopper semantics and command units must be validated before
enabling writes. YumShare Solo (D4H) is not the same model as D4.

D4 controls use **1 to 5 portions**, encoded as PETKIT amounts 10 to 50. PETKIT
rates one D4 portion at 1/10 cup, so the page shows 0.1 to 0.5 cup under each
amount. Manual feeding is five amount chips (the last amount used is selected)
and one three-second hold button; the hub then waits two minutes, with a countdown,
before taking another feed. Schedule saves don't start or wait for this cooldown. Low food warns but still feeds. No camera, microphone, pet profiles, media
downloads or bowl-consumption tracking is enabled. History initially reflects
the current feeder-local day returned by PETKIT.

Schedule amounts read like the feed chips ("2 portions · 0.2 cup"). Times are 12-hour
("5:22 PM"), matching the hub clock at every site, on the page, on the hub tile
("Fresh Element Solo · Next meal 5:22 PM") and in voice answers. They don't follow the
units setting (Canada is metric but uses a 12-hour clock).

Schedules run on PETKIT/the feeder, not hub timers. The editor preserves other
days and supported meal metadata, rereads the cloud plan before sending and
rejects stale drafts. Unknown plan shapes/item fields are read-only rather than
discarded. The cloud has no ETag/atomic compare-and-set: do not edit simultaneously
here and in the PETKIT app. A successful save still needs a subsequent sync to
verify the resulting schedule.

## Voice and feeding safety

Voice tools read status, the next meal and history. "Feed two portions" only
prepares a short-lived confirmation on the conversation's screen (with no amount
said, the last amount used). **A three-second hold on its Feed button is required
to send it**; verbal confirmation alone does not dispense food.
Without an eligible screen, nothing is sent.

HTTP and voice share the same service and permissions. Every action is bound to
its selected device, account configuration and admin/guest mode. HTTP drafts
also bind to the requesting screen session. Guest permissions and account/device
selection are read uncached and checked again immediately before sending.

Confirmations expire after three minutes and are durably single-use. A
transactional, per-device two-minute cooldown on **feeds** protects against repeat
holds, parallel drafts and process restarts; schedule saves are not subject to it. Device mutations have **one transport
attempt**, overriding retries inside the pinned library. Interrupted or timed-out
requests are never automatically replayed.

"Accepted" means the cloud acknowledged the command, **not** that food was
dispensed. An uncertain outcome stays in the request log: check the feeder and
PETKIT history before requesting more. Only explicit successful cloud event
states are labelled as reported dispensing; incomplete records remain unconfirmed.
Dispensing never proves eating.

Cloud updates are cached with a timestamp and normally refresh every two minutes.
Partial, failed, old, missing or offline state disables controls. The app does not
silently convert unknown food/connection state into OK.

## Develop and test

Run on the shared Linux builder or CI:

```sh
python -m pip install "bdh-sdk[runtime] @ https://github.com/blackdiamondhub/bdh-sdk/releases/download/v0.63.0b1/bdh_sdk-0.63.0b1-py3-none-any.whl"
python -m pip install -e ".[test]"
python -m django test petkit --settings=tests_settings --exclude-tag=browser -v 2
python -m bdh_sdk.lint petkit
python -m ruff check petkit tests_settings.py
python -m build
```

For browser regressions, install Playwright's Chromium (or use its matching
`mcr.microsoft.com/playwright/python:v1.49.0-noble` image) and run:

```sh
python -m playwright install --with-deps chromium
PETKIT_BROWSER_TESTS=1 python -m django test petkit.tests.test_ui --settings=tests_settings -v 2
```

Tests use synthetic fixtures and a permission-enforcing SDK broker; they never
contact PETKIT or dispense food. Hardware/account-family-sharing validation is
required before promoting the beta.

## Release

Standard reusable SDK CI builds and tests the installed wheel in the real hub,
then builds/smoke-tests the container. A main-branch release publishes the beta
wheel, sdist, dependency lock and image manifest. The central builder publishes
the GHCR image and catalog entry:

```sh
gh workflow run build.yml -R blackdiamondhub/bdh-app-catalog -f apps=petkit
```

Verify the release, image build and **beta catalog** entry. Fresh installs require
admin review in hub Settings. Promote the same catalog entry only after MI beta
validation; no direct host image/container deployments.
