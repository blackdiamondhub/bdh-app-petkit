# Changelog

## 0.4.0

Stable, on bdh-sdk 0.67.1 (needs 0.67.1 or later; 0.67.0 was published early, before review). Everything from 0.4.0b1 to 0.4.0b3; no code
changes since 0.4.0b3. The release workflow is back on `app-release.yml@v0`.

## 0.4.0b3

History fix found live at Mercer Island. No hub or SDK changes; still bdh-sdk 0.67.0b2.

- PetKit's record ids are only unique within a day (a scheduled meal is `s<seconds of day>` every day, a remote feed `r<seconds of day>-N`). Kept history rows are now keyed by day and id, so today's planned Dinner no longer replaces yesterday's. Rows kept by 0.4.0b2 are re-keyed in place on first open; a past row that 0.4.0b2 already overwrote can't be brought back.
- A feed is never matched to another day's record with the same id: with a PetKit answer id, only a record from the send's day on is the feed's; without one, a record a feed matched yesterday no longer blocks today's record with the same id.

## 0.4.0b2

Fixes from the first real feeds at Mercer Island (Fresh Element Solo). No hub or SDK changes; still bdh-sdk 0.67.0b2.

- A feed PetKit answers with no record id (the Solo always does) is matched in the feed log instead: the oldest remote, dispensed record of the same portions, logged at or after the send (90 s slack for the log's whole minutes), that wasn't in the log at the send and isn't another feed's. It then reads "Fed". The poll runs every 8 s while a feed waits. The one-feed lock is unchanged.
- The reported `last_fed_at` is never before the send, so a second feed in the same log minute still reads Fed (the hub observes `last_fed_at` changing).
- A feed PetKit took (dispatched) that the hub can't confirm by the end of its window now ends grey "Sent" / "Check the bowl to be sure.", not amber "Not confirmed".
- History keeps a rolling 7 days in the app's own store (`/data/.petkit/history.sqlite3`), deduped by record id; PetKit itself returns only today. Past days read "Yesterday …", "Wed, Dec 9 …".
- A meal later today that PetKit lists with no result reads grey "Later today", not "Unconfirmed". It turns "Unconfirmed" once its time passes with no result.
- A feeder with no "Allow control" (hub reason `control_not_approved`): admins get amber "Not available" / "Feeding needs “Allow control” for <feeder> in Settings → Connectors."; guests get grey "Feeding isn't available right now.". Shown when a feed is refused; showing it at page load needs the approval state from the hub (follow-up).
- "Hub feed state unavailable (<code>)" is logged once per code, not on every page poll.

## 0.3.0b2 (unreleased)

Built for bdh-sdk 0.67.0b1 and still runs on 0.66 (same floor, bdh-sdk>=0.66.0b3; 0.67 features are detected).

- Every report carries `sampled_at`: when that poll asked PetKit. A feed is Fed only from its own dispensed record, read by a poll that began after the feed was sent; an earlier read leaves it waiting for the next poll. Without this a feed on SDK 0.67 would never read Fed.
- A schedule save is Confirmed only on PetKit's own acknowledgment: a JSON reply whose `result` is `"success"`, captured at our transport (pypetkitapi 1.31.1 returns True for any 200, even a non-JSON body or a `null` result; the vendor library is not patched). Any other reply leaves it a final Sent ("Sent" / "Refresh the schedule to be sure."). Either way the save is posted once and never retried.
- A confirmed schedule change shows an outlined green check, its head ("Day paused", "Day resumed", "Saved", "Removed") and a second line ending "Confirmed by PetKit" (with " · <time>" on the wall, not on phones). A confirmed pause or resume shows the day paused (or back on) at once: the button, the "Paused" chip and the dimmed meals. A newer read from PetKit replaces it.
- A feed is never confirmed on PetKit's word: it stays "Sent · Waiting for the feeder…" until its record. A final dispatched reads a grey ⓘ "Sent" with "Check the bowl to be sure." on a second line, no spinner, never "Fed".
- While the hub has appliance control paused, the sheet's answer reads red "Not sent" with "Control is paused for now. Try again later." for guests and "Control is paused for maintenance." for admins. Feed then stays dimmed for a minute with the same words and a pause icon on the amber line.
- Feeding still goes through the hub's sheet (S14), which binds the command to the visitor; nothing changes in the app for the 0.67 visitor-bound ticket.
- CI runs against SDK v0.67.0b2 (sdk_ref and the wheel).
- Rollout: install this beta at Mercer Island before the runtime base moves to SDK 0.67 (the 0.3.0b1 image rebuilt on 0.67 would never read Fed).
- On SDK 0.66 (the fallback) there is no confirmed state and the hub's CommandResult has no `final`, so a final dispatched is not known to be final: the page keeps asking until it says "Not confirmed". Schedule saves read as Sent then "Not confirmed" there; this goes away on 0.67.
- The hub vid gate merges only after SDK 0.67.0 final AND stable Gemstone and PetKit images built on it are installed at both sites.

## 0.3.0b1

PetKit becomes a hub connector on bdh-sdk 0.66.0b3 (the appliance model, M5).

- Feeders are proposed to the hub and an admin connects each one under Settings → Connectors; readings show before that, feeding doesn't (fail closed, upgrades included).
- Feeding and schedule saves go through the hub's hold-to-confirm sheet and its limits, then `connector.execute`; the app's own confirm page and drafts are gone (migration 0003 cancels open drafts).
- One vendor-write module, a restart-safe per-feeder cooldown, identity pinned to account, device and serial, and "Fed" only on a matching PETKIT record.
- Guest feeding moves to hub guest sharing. Voice is read-only in this beta.
- Every feed and schedule save passes one send gate in the transport, at the moment the POST goes out (after any sign-in refresh): the account and the command's send-by time are checked there, redirects aren't followed, and the cooldown is given back only if the POST never started.

## 0.2.0 (2026-12-04)

Promotes 0.2.0b2 to stable, built on bdh-sdk 0.63.0 final. No app code changes since 0.2.0b2.

- Inline feed amounts and a 3-second hold to feed, using the SDK's shared hold button (#6).
- Tile text, PETKIT naming, history dates and schedule amounts in cups (#9).
