---
type: Domain Concept
title: Scheduling and availability
description: A player answers whether they can play a round, states the hours they can usually play, stored as soft blocks that inform but never constrain, and a pair's shared free time and each player's blocked time are read as intervals, for a series and before one exists.
resource: ../../../app/services/availability.py
tags: [events, scheduling]
generated: { by: claude-code/claude-opus-5-5, at: 2026-11-07T10:25:00Z }
sources:
  - id: availability
    resource: ../../../app/services/availability.py
    title: Which rounds a player cannot play
  - id: blocks
    resource: ../../../app/services/soft_blocks.py
    title: A player's own soft blocks
  - id: free-time
    resource: ../../../app/core/free_time.py
    title: Blocked and free time as UTC intervals
  - id: checkin
    resource: ../../../app/core/checkin_hint.py
    title: What the check-in shows one player for one round
---

# The unit is the round

The question "can you play?" belongs to a round, never to "every week". A round has a date window. Once a player has a series in a round the question is moot, and the series replaces the question on the dashboard. An answer is one row per player per round (`round_availability`); no row is no answer, and clearing an answer deletes the row. The player and their captain write the same row, and the last write wins. `PUT /player-availability` and `PUT /events/{event_id}/teams/{team_id}/availability` are the two writers, and the Discord `/availability` card is a third door to the same service.

`GET /player-series` answers the player's own answers beside the rounds of the event. Each round carries its number, its date window, the fixed map of game 1 and the stage it sits in, as `stage_id` and `stage_name`, so the page groups the rounds under their stage. A round in no stage, and a stage with no name, answer null. One statement reads the rounds and their stage names together. The round rows of an event payload carry `stage_id` too; that read does not join the stage, so `stage_name` reads null on it.

One write answers every round of the event that has not ended, for one player: `PUT /player-availability/all` for the player themselves, `PUT /events/{event_id}/teams/{team_id}/availability/all` for their captain or an admin. It takes the same permissions as the single-round writers, writes the rounds in one transaction, and a null answer clears those same rounds again. A player's own write leaves out the rounds whose check-in has closed to them, so an early close never refuses the whole write. Both answer the player's rows for the event, as the single-round writers do.

# Ask when a player can play

A player states once, not per round, the hours they can usually play: weekly play times, and runs of days away. The page stores the hours outside the play times as weekly blocks (`user_block`) and the days away as `user_busy`, and every reader below works on those. A player with no block is fully open, so a player who entered no play times reads as open. `PUT /player-blocks/repeating` replaces a player's whole week of blocks in one transaction, and an empty list clears it; a refused row leaves the old week standing. See [the decision](../decisions/availability-blocklist.md).

The rules:

- No "preferred" state anywhere.
- No inference from ladder activity; absence of a game says nothing.
- One primitive: a time range. A standing weekly block (`user_block`) and a one-off busy date (`user_busy`) are both ranges. No categories such as work or sleep.
- A block stores local wall-clock time and an IANA zone, never a UTC mask, so daylight saving does not shift it. `app/core/free_time.py` resolves a local time the way RFC 5545 does.
- Half-hour resolution for the mask; the picker steps by the hour.
- Blocks inform, never constrain. A block never writes a round answer, never reorders a pairing and never refuses a proposed time. When a player's blocks cover a whole round window, the page shows one hint with one button to confirm.
- The hours are a guide. Two players whose hours do not meet agree on a time outside them, and the schedule write takes any time.

# Free time of a series

`GET /player-series/{id}/free-time` answers the intervals both players of a series have open inside its round, from their blocks, and beside them `blocked1` and `blocked2`: the blocked intervals of the series' player 1 and player 2 over the same window, merged and clipped to it. A player of the series, a captain of either team that season and an admin read it, and each of them sees both players' blocked hours, so the schedule dialog can name whose hours it draws; a block's label and id stay with their owner. Series times are stored in UTC, aware. See [the pitfall](../pitfalls/datetimes-are-utc.md).

# Free time of a pair, before a series exists

A captain pairing a round needs to know whether two players can meet at all, and when, before any series names them. `GET /events/{event_id}/rounds/{playday}/free-time?player1_id=&player2_id=` answers the shape the series read answers, over the round window: the intervals both have open, their length as `hours`, and each player's own blocked intervals as `blocked1` and `blocked2`, in the order the query names the two. A block's label and id stay with their owner, as on the series read. Both players of the pair take part in that event, on the roster of one of its teams; a captain reads such a pair when one of the two plays for the team they captain there, an admin reads any such pair, and every other pair is refused under one code that names neither side. The answer is the caller's own, so it is sent `Cache-Control: private` and no shared cache stores it.

Both reads share one helper, which takes two player ids and a window and answers each player's blocked intervals; the shared open time is what neither of the two covers. A caller that answers many pairs at once loads the blocks once per player and passes them in, so a player found there costs no statement.

# When a round ends

A round ends at midnight after its last day, in the zone the event names (`round_end_zone`). One helper answers the instants a round runs between, and every reader of a round window takes it: the check-in window, the check-in hint, the free-time reads and the draft board. An event that names no zone leaves each reader its own fallback: the check-in window and the free-time reads stand at UTC midnights, and the check-in hint and the derived out-on-blocked-times flag read the round in the player's own zone. A player's blocks stand in the player's own zone, the round window in the event's, so a player in another zone still reads against the same round.

# Check-in

The check-in of a dated round opens `checkin_opens_minutes` before the round starts, at midnight on its first day in the event's zone (UTC when the event names none), and closes when the round ends, or when the event is closed or cancelled before that. A blank `checkin_opens_minutes` opens it from sign-up. `checkin_closes_minutes` closes it that many minutes before the round starts instead, so 0 closes it at the start. `checkin_days` is the same opening in whole days, rounded down; a write that names only `checkin_days` sets the minutes from it.

A player's own write is refused before the opening and after the close, with `403 {"error": "checkin_closed"}` and a message that names the time in UTC or says the round is over; a captain's and an admin's never are. With `early_checkin` on, the player may answer every round of the event that has not closed. Each dated round on `GET /player-series` and the event reads (`GET /events`, `GET /events/{id}`) carries `checkin_opens_at` and `checkin_closes_at`, aware UTC; a round with no dates, or an event that takes no check-in, carries null. One function, `checkin_window` in `app/core/checkin_hint.py`, answers the window of a dated round, a round of a cup and an event, and every check-in reader takes it; the same file computes what the check-in shows for one player and one round from their answer and their blocks, and writes nothing.

# Out on blocked times

A player with no stored answer whose blocks cover a whole round window reads as blocked out. The round payloads carry it as `blocked_out`, derived on every read and never stored: such a row names no writer, and a stored answer always wins over it. The blocks of every player in the payload load in three statements, never one per row.

# The rounds a roster sits out

`GET /events/{event_id}/teams/{team_id}` carries `out_rounds` on each player's `record`: the playdays of that event the player sits out, a stored "no" and a derived blocked-out round alike. The list says which rounds, never why and never who wrote the answer, so the public read holds no blocked time. An event without scheduling answers an empty list, and the whole roster costs a fixed number of statements, never one per player. Every other payload that carries these season stats answers an empty list as well, so the rounds a player sits out are read from the roster read alone. The full grid with its writers stays on the captains' read, `GET /events/{event_id}/teams/{team_id}/availability`.
