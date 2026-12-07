# Changelog

## 0.2.1

Rollback floor for 0.3.0, which moves feeding and schedule edits to the hub (bdh-sdk 0.66 appliance model). 0.2.1 sends nothing to PETKIT: feeding, schedule edits and voice feeding are off for everyone, the page says "Feeding moved to the hub. Update PetKit." and readings keep showing. No migration.

- Every write entry point (page, voice tool, confirmation, cloud client) refuses before any vendor call; a new test drives them all against a vendor double, on a fresh database and one left by 0.2.0.
- The voice assistant no longer offers a feed tool.

## 0.2.0 (2026-12-04)

Promotes 0.2.0b2 to stable, built on bdh-sdk 0.63.0 final. No app code changes since 0.2.0b2.

- Inline feed amounts and a 3-second hold to feed, using the SDK's shared hold button (#6).
- Tile text, PETKIT naming, history dates and schedule amounts in cups (#9).
