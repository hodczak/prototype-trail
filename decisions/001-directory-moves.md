---
title: "001 - Record a directory move as one event"
---

## Status

Proposed.


## Context

When a directory was renamed, Trail recorded one `WatchdogEvent` for each tracked asset inside
it. A user who renamed one folder of 10,000 files got 10,000 events. The log no longer showed
that somebody moved a folder.

Each event also repeated the full old and new path of its asset, so the log grew with the
number of assets and the length of their paths.


## Proposal

Record one `DirMovedEvent` for the whole move. It holds:

- `src_path` and `dest_path`, the old and new path of the directory
- `assets`, which maps the path of each asset inside the directory to that asset. The log
  stores the asset's ID

Replaying the event gives each asset its new path. Each asset keeps its ID.

A directory asset, such as a Zarr store, is a single asset. Its move is still recorded as a
`WatchdogEvent`.

This compares one run of each version. Both renamed a folder of 10,000 empty CSV files in a
project whose path has 149 characters. A shorter project path gives a smaller log.

| | Events | Log growth | Time to record |
| --- | --- | --- | --- |
| One event per asset | 10,000 | 6.38 MB | 8.6 s |
| `DirMovedEvent` | 1 | 0.49 MB | 1.4 s |


### Alternatives

- Keep one event per asset and move the log to SQLite. This would likely remove the storage
  concern. The user would still see 10,000 events for one action.


## Consequences

- A folder move reads as one action in the log.
- Code that looks for the moves of an asset must check `DirMovedEvent.assets` as well as
  `WatchdogEvent.src_path`. `Events.moved_from` is one example. It is used to
  [match a Jupyter message to an asset](/explanation/jupyter-messages.md).
