# PETKIT for BlackDiamondHub

PETKIT cloud feeders, using [`pypetkitapi`](https://github.com/Jezza34000/py-petkit-api)
**1.31.1**, as a hub **connector** (`pet_feeder/1`, extended as `petkit.feeder/1`). Beta
first; no home/away participation. Pets still need their meals while people are away.

## Setup

Install the beta through the hub's **Settings**, reviewing its outbound network
access. In the app's admin settings:

1. Save a PETKIT email, password and two-letter account country code (US, CA, etc.).
   Prefer a separate account with family-shared access; simultaneous cloud logins
   with your primary account can invalidate sessions.
2. Wait for discovery (about two minutes). Each feeder the account can see shows up
   under **Settings → Connectors → Found by apps**. An admin **Connects** it there;
   until then its readings show but nothing can be sent to it. Every feeder needs
   this once, including on an upgrade from 0.2.x.
3. Who may feed is the hub's: admins always (on the hub's hold-to-confirm sheet),
   guests only if the feeder is shared with them under guest sharing. Schedule edits
   are admin only.

The everyday app has **Today, Schedule and History**. Account, region, feeder
selection and permissions belong only in hub admin settings.

## Supported controls

The initial beta enables manual feeding and per-weekday schedule editing for
**Fresh Element Solo (D4)**. Other library-recognized feeder models are discovered
but read-only: their hopper semantics and command units must be validated before
enabling writes. YumShare Solo (D4H) is not the same model as D4.

D4 controls use **1 to 5 portions**, encoded as PETKIT amounts 10 to 50. PETKIT
rates one D4 portion at 1/10 cup, so the page shows 0.1 to 0.5 cup under each
amount. Manual feeding is five amount chips (the last amount used is selected) and
one Feed button, which opens the hub's hold-to-confirm sheet; outside the hub shell
the button says "Open on the hub to feed". The hub allows one feed every two minutes
and at most six an hour, and the connector keeps its own two-minute per-feeder
cooldown that survives restarts. Schedule saves aren't subject to either. Low food
warns but still feeds. No camera, microphone, pet profiles, media downloads or
bowl-consumption tracking is enabled.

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

Voice tools read status, the next meal and history. In 0.3.0b1 voice can't feed;
the assistant is told to point people to the Feed button on the PetKit page.

Every write goes through the hub: the page asks the hub's confirm sheet, the hub
checks the role, guest sharing and its limits, then sends the command to this
connector (`connector.execute`). `petkit/connector/write.py` is the only code that
talks to PETKIT's write API; a source guard test enforces that. Before sending, the
connector rechecks that the account, signed-in session and feeder serial still
match what the admin connected, claims its own cooldown, and asks the hub for the
send permit. Each mutation is **one transport attempt**; an interrupted or timed-out
request is never replayed and keeps the cooldown.

The hub reports "Fed" only when PETKIT's history shows a record for this exact
request. A same-sized feed from the PETKIT app never counts. Otherwise it says
"Not confirmed": check the feeder and PETKIT history before feeding again.
Dispensing never proves eating.

Cloud updates are cached with a timestamp and normally refresh every two minutes.
Partial, failed, old, missing or offline state disables controls. The app does not
silently convert unknown food/connection state into OK.

## Develop and test

Run on the shared Linux builder or CI:

```sh
python -m pip install "bdh-sdk[runtime] @ https://github.com/blackdiamondhub/bdh-sdk/releases/download/v0.66.0b3/bdh_sdk-0.66.0b3-py3-none-any.whl"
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

Tests use synthetic fixtures, the SDK's `FakeAppliances` hub and `ExecuteHarness`;
they never contact PETKIT or dispense food. Hardware/account-family-sharing validation is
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
