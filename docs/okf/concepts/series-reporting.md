---
type: Domain Concept
title: Series reporting
description: A result is reported game by game with a map and a replay per game, a veto board that is derived from the season rules, an off race per side, and casts that any member may claim.
resource: ../../../app/services/series_games.py
tags: [series, storage]
generated: { by: claude-code/claude-fable-5-2, at: 2026-12-18T16:00:00Z }
sources:
  - id: games
    resource: ../../../app/services/series_games.py
    title: The games of a series
  - id: veto
    resource: ../../../app/services/series_veto.py
    title: The map veto, step by step
  - id: map-order
    resource: ../../../app/core/map_order.py
    title: Which map each game is played on
  - id: replays
    resource: ../../../app/services/replays.py
    title: One replay file per game
  - id: casts
    resource: ../../../app/services/casts.py
    title: Who streams a series
  - id: player-series
    resource: ../../../app/services/player_series.py
    title: A player's own series
  - id: series-edit
    resource: ../../../app/services/series_edit.py
    title: Who edits a published series, and who takes a result back
---

# Who reports

The player a side names, a captain of the team that fields that side, or an admin, who acts for either side, writes the result through `PUT /player-series/{id}`; the Discord `/report-result` command goes through the same write. A side that names no player is the team itself, so any member of the roster that team fields for the event acts for it. One rule answers every write on a series, the time, the veto, the result and the side rosters alike. The two series scores stay the total; `series_game` rows say how the total was reached, one per game with the side that won and the map. A third of GNL series go to a deciding game, so the per-game winner cannot be derived from the score and is stored.

A series that was not played takes `result_kind` `walkover` or `forfeit` with a winner, through `PUT /series/{id}/result-kind`, admin only.

`PUT /series/{id}` edits a published series. A captain of either team of its fixture sends the time, the two scores, the race each side played, the host, who is one of the two players, and the fantasy mark; who plays, the fixture and `force` are an admin's, and a captain changes a player through a replacement draft. An admin sends any field. The same captain adds a series to the fixture with `POST /series` and deletes one with `DELETE /series/{id}`; a series of a stage or a KOTH night, which plays no fixture, is an admin's.

`DELETE /series/{id}/result` takes a result back, for whoever may report it. The scores, the races played and the `series_game` rows go, `result_kind` reads `played` again, the result card comes down in Discord, and the replays stay for the next report. A walkover or a forfeit is cleared by an admin alone. The same holds when an admin empties the scores through `PUT /series/{id}`: a cleared result takes its games and its kind with it, so the series reads as never reported.

A past result never changes unseen. When a player or a captain changes a reported result through `PUT /player-series/{id}` or `/report-result`, or takes it back through `DELETE /series/{id}/result`, the bot posts a note beside the result card that names them and shows the score before and after. A change to the score, the games or the races played counts. An admin's write and a captain's edit through `PUT /series/{id}` post no note. See [Discord integration](discord-integration.md#cards-and-posts).

# Maps

The season's `map_rules` names one rule per game: `fixed` takes the round's map (`event_round.map_id`), `loser` takes the map the loser of the game before picked, `host` and `veto` leave the game to the report. The GNL default when `map_rules` is null is `fixed,loser,loser`. A series of an event with `veto_by_best_of` plays `decider` and then one `loser` a game: `decider` takes the one map the veto leaves, and a `loser` game takes the next pick of the side that lost the game before, so a side that loses twice in a Bo5 plays its second pick. What a game was played on is what the report stored; the rule only says what to offer when nothing is stored yet. The board answer still carries a field named `week_map_id`; renaming it needs both repositories to deploy in step, so it stays.

# The veto board

The board is derived: the season's `pick_ban` names the order and the side of every step, or, on an event with `veto_by_best_of`, the series' own best-of and the pool size do (bans in turn until as many maps are left as the series has games, then one pick a game after the first, see [the decision](../decisions/cup-veto-by-best-of.md)), the season's pool names the maps, and a `fixed` rule takes its map off the board because it is already game 1. Only the steps taken are stored (`series_veto_step`, with `entered_by`; a cup's in `cup_veto_step`, on the `/cup-series/{id}/veto` routes, see [cup series](events-module.md#cup-series)). A veto done elsewhere is entered after the fact on the same board. The board is the one place a veto exists; there is no launcher, no ad-hoc lobby, and the Discord `/veto` command only points at the board.

The veto is not a required input. The report warns, strongly, when a result comes without one; it never blocks. See [the decision](../decisions/veto-warns-never-blocks.md).

Each side of the board answer is a player or a team: `id` is the user's and null for a team side, whose `name` is the team's, beside `team_id`, `team_name`, `team_icon_url` and `member_ids`, the players the team fields in the event, so a step one of them entered reads as the side's own; a player side's `member_ids` is empty. `viewer_side` names the side the caller acts for, null for an admin, who edits either side.

# Off race

A player who played another race than their signup race in one series records it on that series: `player1_off_race` / `player2_off_race`, nullable, null meaning the signup race. The resolved race, `player1_race` / `player2_race` on the response, is filled at read time and is on no write model. The two names are deliberate: an admin edit and the Discord command re-send the whole object, and one shared name would pin the resolved race into the column. Store null when the submitted race equals the signup race. See [the decision](../decisions/off-race-per-series.md).

# Replays

Replays live in a Cloudflare R2 bucket, one file per game. The browser uploads straight to the bucket on a presigned URL from `POST /player-series/{id}/replays/{game}/upload-url`, so no file passes through a Vercel function. The same rule answers the replay routes as the result: whoever acts for a side of the series uploads a file, replaces one and moves one. A slot row is written only once the file is there, starts like a replay and is under the size cap. A replay per game played is expected but never blocks the result: the report saves the score, leaves a game whose file is missing, bad or unreachable without a slot, and lists those games in `replays_missing` for the caller to warn. See [the decision](../decisions/replays-warn-never-block.md). Keys start with the deployment environment, so two builds never share a file. A deleted series drops its files after the commit. A replay put on the wrong game moves to another game of the same series with `PUT /player-series/{id}/replays/{game}/move/{to_game}`; when that game already holds a replay the two swap, the uploader and the time follow the file, and the answer is every replay of the series in game order. `GET /series/{id}/replays` answers the stored replay of each game of one series, each with a fresh download link; it needs no login, as the replays of a match need none, and the edge caches it for two minutes. A reader who has not asked for the result is shown one download per game the format allows, never the list of stored files, so the list does not tell how many games were played. The S18 replays from before the app are not recovered, by decision.

# Casts

Any member claims a series once (`POST /series/{id}/casts`); the owner or an admin changes the channel or removes it, and sets the VOD. The two platforms work in opposite ways and a cast follows each. A Twitch cast links the caster's channel, which is known ahead, and its VOD is a video link pasted after the stream. A YouTube cast links the stream itself, pasted for each series because a channel page does not lead to it, and that link reads as its VOD once the series is over, with no second step. So `GET /casts/last`, which pre-fills the next claim, answers a Twitch channel only: the profile's, else the newest Twitch channel the member claimed with. A member's first Twitch claim also fills their profile's Twitch channel when that is empty; a claim never changes a channel the profile holds. A cast link takes one of a fixed set of shapes: a Twitch channel or video, a YouTube channel page, its live page, a watch link with its video, a live link or a short link; a VOD takes the video shapes alone. A YouTube channel page stays a valid cast link, because a caster may claim before the stream exists, and is swapped for the stream link with a channel change. An admin whose session names no player row changes and removes any cast, and claims none. A series with a result is over: it takes a claim only with a VOD link, and that claim posts no card of its own. A claim on a series still to be played posts a card in Discord, and a reminder card goes out shortly before the start through `GET /jobs/cast-reminders`. A later cast write edits the cards that list it: a changed channel or a removed claim edits the claim card, and a VOD that is set, changed or cleared, a VOD claim and a removed claim edit the result card. While a cast that an account holds has no VOD, the result card carries one line that sends casters to the series page to add it; it tags nobody and goes when the last VOD is in. `GET /users/{user_id}/casts` answers the series a member cast, newest first and a page at a time, each with that member's cast alone; a VOD added with no claim is a cast too, so it is in the list. See [Discord integration](discord-integration.md).

# Examples

A player on side B reports a 2-1 played on an off race, game by game. The scores must match the winners; `map_id` may be left out when the rules name the map.

```http
PUT /player-series/123

{
  "action": "score_updated",
  "player1_score": 2,
  "player2_score": 1,
  "player2_off_race": "UD",
  "games": [
    { "game_no": 1, "winner_side": "A", "map_id": 4 },
    { "game_no": 2, "winner_side": "B", "map_id": 9 },
    { "game_no": 3, "winner_side": "A", "map_id": 4 }
  ]
}
```

The same route with `"action": "scheduled"` and a `date_time` in UTC sets the time and nothing else.
