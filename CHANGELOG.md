# Changelog

## 0.3.0b2 (unreleased)

Built for bdh-sdk 0.67.0b1 and still runs on 0.66 (same floor, bdh-sdk>=0.66.0b3; 0.67 features are detected).

- Every report carries `sampled_at`: when that poll asked PetKit. A feed is Fed only from its own dispensed record, read by a poll that began after the feed was sent; an earlier read leaves it waiting for the next poll. Without this a feed on SDK 0.67 would never read Fed.
- A schedule save PetKit accepted is Confirmed and reads "Saved" / "Removed" / "Paused" / "Resumed" at once. A feed is never confirmed on PetKit's word: it stays "Sent · Waiting for the feeder…" until its record, and a final dispatched reads a grey "Sent" with no spinner, never "Fed".
- While the hub has appliance control paused, the sheet's answer reads red "Not sent" with "Control is paused for now. Try again later." for guests and "Control is paused for maintenance." for admins. Feed then stays dimmed for a minute with the same words and a pause icon on the amber line.
- Feeding still goes through the hub's sheet (S14), which binds the command to the visitor; nothing changes in the app for the 0.67 visitor-bound ticket.
- CI runs against SDK v0.67.0b1 (sdk_ref and the wheel).
- Rollout: install this beta at Mercer Island before the runtime base moves to SDK 0.67 (the 0.3.0b1 image rebuilt on 0.67 would never read Fed).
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
