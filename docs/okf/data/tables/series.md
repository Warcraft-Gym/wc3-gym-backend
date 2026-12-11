---
type: Data Model
title: series
description: One series between two sides, a best-of with its scores, time, host, off races, result kind and the feeder graph a bracket runs on.
resource: ../../../../app/models/series.py
tags: [events, data]
generated: { by: claude-code/claude-opus-5-5, at: 2026-12-05T03:23:37Z }
verified: { by: process:test_okf, at: 2026-09-14T17:40:50Z }
sources:
  - id: model
    resource: ../../../../app/models/series.py
    title: Series
  - id: series
    resource: ../../../../app/services/series.py
    title: SeriesService writes a GNL series
  - id: player-series
    resource: ../../../../app/services/player_series.py
    title: A player's own series
  - id: engine
    resource: ../../../../app/services/stage_engine.py
    title: The engine writes a generated series and follows its feeders
---

# Schema

The first block is on `SeriesBase`, which the series payloads carry. The rest stays off it, so those payloads hold; `StageSeriesRow` carries them.

| Column | Type | Null | Meaning |
|---|---|---|---|
| `id` | INTEGER | no | Primary key. |
| `match_id` | INTEGER | yes | The fixture the series hangs under. Null on a generated bracket series, which stands on its own. |
| `date_time` | TIMESTAMP | yes | When the series is played, UTC. Null while unscheduled. |
| `player1_id` | INTEGER | yes | Side A's player. Null on a generated series until its feeders are scored, and on a team side. |
| `player2_id` | INTEGER | yes | Side B's player. Null the same way. |
| `player1_score` | INTEGER | yes | Maps side A won. Null means no result. |
| `player2_score` | INTEGER | yes | Maps side B won. Null means no result. |
| `host_player_id` | INTEGER | no | The player who hosts the games. 0 when no side is named yet. No foreign key. |
| `is_fantasy_match` | BOOLEAN | yes | On: the series counts for the fantasy game. The `/upcoming` command filters on it. Null means unmarked. |
| `player1_off_race` | VARCHAR | yes | The race side A played when it was not the signup race. Null means the signup race. |
| `player2_off_race` | VARCHAR | yes | The same for side B. |
| `entrant1_id` | INTEGER | yes | The entrant on side A. A solo entrant also fills `player1_id`; a team entrant leaves it null and its roster plays the side. The stage engine and the KOTH services write it. |
| `entrant2_id` | INTEGER | yes | The entrant on side B. |
| `round_id` | INTEGER | yes | The round the series is played in. Resolved on flush for a GNL series. |
| `sequence` | INTEGER | yes | The place of the series inside its round, its fixture or its chain. |
| `side_size` | INTEGER | no | Players per side: 1 for a 1v1, 2 for a 2v2. |
| `pick_rule` | VARCHAR | yes | How the sides of a fixture series are chosen: `drafted` by the captains, or `any`. Null on a series outside a template. |
| `result_unavailable` | BOOLEAN | no | A historical played series whose outcome is unknown. Both scores must be null. |
| `result_kind` | VARCHAR | no | `played`, `walkover`, `forfeit` or `friendly` (a KOTH game played outside the fight for the crown, which no crown, table or award counts). |
| `slot1_from_series_id` | INTEGER | yes | The series that feeds side A. Null when side A is seeded directly. |
| `slot1_takes_loser` | BOOLEAN | no | On: side A takes the loser of that series, as a lower bracket does. |
| `slot2_from_series_id` | INTEGER | yes | The series that feeds side B. |
| `slot2_takes_loser` | BOOLEAN | no | On: side B takes the loser. |
| `division_id` | INTEGER | yes | The division the series is played in. Null while the event has one table. |

# Keys and joins

Primary key `id`. Foreign keys: `match_id` to [matches](matches.md), cascade; `player1_id` and `player2_id` to [users](users.md), cascade; `entrant1_id` and `entrant2_id` to [event_entrant](event_entrant.md), set null; `round_id` to [event_round](event_round.md), cascade; `slot1_from_series_id` and `slot2_from_series_id` to [series](series.md), set null; `division_id` to [event_division](event_division.md), set null. Unique index on (`match_id`, `player1_id`, `player2_id`).

Pointed at by [series_side](series_side.md), [series_game](series_game.md), [series_replay](series_replay.md), [series_veto_step](series_veto_step.md), [series_cast](series_cast.md), [fantasy_bets](fantasy_bets.md), [draft_series](draft_series.md) (`replaces_series_id`) and [koth_history_series](koth_history_series.md).

# Rules

- Points, the resolved race per side and the rules the series plays under derive on every read. See [derived scores](../../concepts/derived-scores.md) and [series reporting](../../concepts/series-reporting.md).
- A series that names an entrant is a KOTH night's and prices on its stage; a GNL series names two players and a fixture. See [the off-race decision](../../decisions/off-race-per-series.md).
- A cup writes no row here: its series live in [cup_series](cup_series.md). See [cups keep their own tables](../../decisions/cups-own-tables.md).
- A series with no result has both scores null; a result sets both. The games behind the score are [series_game](series_game.md) rows.

Event series reads include standalone series through their round. Public rows include non-null entrant ids, division, sequence and source names. `result_unavailable` is included when true and defaults to false when absent. Unknown outcomes count toward event completion but not wins or losses.
