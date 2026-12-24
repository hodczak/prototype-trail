---
title: "002 - Leave offtrailed paths out of moves"
---

## Status

Proposed.


## Context

`.offtrail` names the paths a user wants to keep out of Trail. A file can move between an
offtrailed path and one that Trail tracks. Neither direction was recorded well:

| Move | Recorded before | Problem |
| --- | --- | --- |
| `a.csv` to `.venv/a.csv` | `WatchdogEvent` with `src_path='a.csv'` and `dest_path='.venv/a.csv'` | The log named the offtrailed path |
| `.venv/b.csv` to `b.csv` | `OnTrailAssetEvent` for `b.csv` | The log did not say that the file was moved |


## Proposal

Record a `moved` event in both directions, with `None` for the offtrailed path:

| Move | Recorded |
| --- | --- |
| `a.csv` to `.venv/a.csv` | `WatchdogEvent` with `src_path='a.csv'` and `dest_path=None` |
| `.venv/b.csv` to `b.csv` | `OnTrailAssetEvent`, then `WatchdogEvent` with `src_path=None` and `dest_path='b.csv'` |

A moved directory follows the same rule. It is recorded as up to three `DirMovedEvent`s: one for
the assets that went offtrail, one for those that came from offtrail, and one for those that
Trail tracks at both paths.


### Alternatives

- Record `deleted` for a move out of tracking and `created` for a move into it. This is
  incorrect, since the file was neither deleted nor created. The log could not tell these moves
  from real deletions and creations.
- Record both paths. The log would name a path the user chose to keep private.
- Add an event class for these moves. They are still moves, and a second class makes them harder
  to query together with the others.


## Consequences

- The log never names an offtrailed path because of a move.
- A `moved` event with `None` for a path is always a move to or from an offtrailed path, so
  these moves are easy to query.
- Code that reads `src_path` or `dest_path` of a move must handle `None`.
- An asset that moves to an offtrailed path keeps its last tracked path and its ID. It is the
  same asset if the file comes back.
