---
type: Domain Concept
title: W3C ladder and achievements
description: Every ranked 1v1 match of a GNL player is stored once, scored per season on their signup race, and the badge rules run as one SQL union.
resource: ../../../app/services/ladder.py
tags: [w3champions]
generated: { by: claude-code/claude-opus-5-5, at: 2027-01-02T05:40:00Z }
sources:
  - id: ladder
    resource: ../../../app/services/ladder.py
    title: Store the ladder matches
  - id: ladder-rule
    resource: ../../../app/core/ladder.py
    title: The ladder scoring rule
  - id: achievements
    resource: ../../../app/core/achievements.py
    title: The rule catalogue
  - id: rules-sql
    resource: ../../../app/core/achievement_rules.py
    title: The rules as SQL
  - id: parity
    resource: ../../../tests/test_achievement_parity.py
    title: SQL and the Python oracle agree
---

# What is stored

`w3c_ladder_matches` holds one row per GNL player per ranked 1v1 match, unique on (match id, user). Both the selected race and the rolled race are stored per side, because W3Champions filters on the selected race and Random counts everything. History starts at W3Champions season 11, before GNL S10, so the seasons imported from the old league sheets sit inside it.

The sync reads every [user_battle_tag](../data/tables/user_battle_tag.md) row of a person, active first, and stamps each match with the row in `battle_tag_id`. A person with no tag row has nothing to read, and the stats sync refuses them. The stats sync reads the active tag alone. A person with n tags costs n match reads per W3Champions season where a person with one tag costs one.

`ladder_sync` is the ledger: one row per (player, W3Champions season) with `synced_at` and `complete`. A season is stamped once every tag of the player read it, and complete only when every tag read it to its end. Adding a tag to a person clears their ledger rows. A closed season marked complete is never fetched again; the open season is re-read from its stamp. The season and team "last synced" stamps derive as the earliest stamp across the roster and are never stored on the season.

Two sync pipelines exist and must not be confused: **matches** (this table, this ledger, the Sync Ladder button, `POST /events/{id}/ladder-sync` in chunks) and **MMR and stats** (`w3cstats`, `users.w3c_synced_at`, the older Sync W3C buttons, `POST /users/{id}/w3c-sync`). Different endpoints, different stamps.

# What is derived

- A match pays 3 points for a win and 1 for a loss. A match of `MIN_DURATION_S` or less pays nothing and is not a game. The rule has a Python and a SQL face in `app/core/ladder.py`.
- A player scores only on the race they signed the season up on; other races are stored and pay nothing; Random counts every race. The filter belongs in the read, never in the fetch.
- The season window is the GNL `start_date..end_date` on that race. MMR carries across a W3Champions season boundary unchanged, so the read needs no season logic.
- Games, wins, losses and points add up across every tag of the person. The MMR span and the MMR on a date read only the matches of the active tag, because each tag has its own rating.
- The MMR on a date (`mmr_on` in Python, `mmr_at` as a scalar subquery) is what the player took into his first rated match at or after it, else what his last rated match before it left him with; when a W3Champions season opened between the two, the match before counts. Only the matches of the W3Champions seasons the caller names count. An event's seasons are those of the stored matches inside its window (`w3c_seasons`).
- A series row of a finished event (closed or past its end) carries the MMR of the time per side: `mmr_at` at the series time, else its round's first day, on the race the row names, inside the event's W3Champions seasons, one statement per finished event and no ladder row sent. One statement tells the list's finished events from its running ones. No match in bound is null, never today's figure. A running event's rows read `w3cstats`. The draft board's meetings read `mmr_at` inside each meeting's own event, plus the current W3Champions season while that event runs (not closed, its end not passed); the fantasy tiers read `mmr_on` on the Apply date inside the season's W3Champions seasons, else the current one while the season runs and nothing once it is finished; a Discord series card reads the ladder summary of `w3cstats` on the race the row names.
- A roster of an event that is over (closed or past its end) carries `mmr_entered` per player: `mmr_at` at the event's first day, midnight UTC, on his signup race, inside the event's W3Champions seasons, read on the statement that names every player's signup race, so it costs no statement and no row more. No signup race or no match in bound is null.
- `GET /events/{id}/ladder` and `GET /users/{id}/ladder` answer the totals, per-day bars, MMR spans and badges. The event read is edge-cached; see [the pitfall](../pitfalls/edge-cache-cors.md).
- `GET /users/{id}/ladder` answers `UserLadder`: the fields of a player row of the event read, plus `achievement_rules`. With `season_id` that is the same player rule list the event read answers, so a player's locked badges need no event read; without one it is empty. The list costs no statement.
- `GET /users/{id}/ladder/w3c-season` answers one player's record, MMR span, last ten counted games (`form`, newest first) and record against each race over the current W3Champions season (`w3c_season`), on the race `race` names or else the profile race. A cup's run page reads it in the player stats panel. It reads the stored matches alone and asks W3Champions nothing: a cup signup reads the player's games of that season once the answer is out (`cup_ladder`, at most once an hour per player), and the daily job keeps them fresh until the cup is finished or cancelled, so a player who never signed up for one answers zeros. Six statements, seven while the W3Champions season setting is unset; edge-cached as running.
- A team card of the event ladder carries `icon_url`, and a row of `GET /events/{id}/ladder/players` carries `team`, `team_id` and `team_icon_url`. The roster read carries the logo, so neither costs a statement.

# Achievements

The catalogue holds 91 rules: the 24 that follow the community achievement definitions, the 58 of the S19 player set (nine are in both) and 18 team rules. A season made in the app starts with the S19 player set and the team set, 76 rules. `tests/test_achievement_parity.py` checks the SQL against the same rules in Python over generated matches. A rule is code in `app/core/achievements.py`; its condition runs as one select in `app/core/achievement_rules.py`, and one union answers every player at once. Three rules pay a variable amount. Two bucket by day. The rules are not what their names suggest; do not "fix" them against the name.

An achievement instance is a row of `ladder_achievements(season_id, rule_id, points)`: a price, nothing else. A season drops a rule by having no row. `SeasonService.add` seeds a new season with the default set. `season_id` null means lifetime, counted only from W3Champions season 26 onwards. Team badges are in `app/core/team_achievements.py`.

`tests/achievement_oracle.py` is the same rule set in Python. `tests/test_achievement_parity.py` runs both over random matches and over the same boundary case table. See [the pitfall](../pitfalls/test-drives-the-oracle.md).

# The W3Champions season pin

The `settings` row `current_w3c_season` pins the season the ratings read: the live MMR window is that season and the one before it. The derived default (the newest season stored, or from the API for the ladder sync) is wrong on the day a season opens, when every player reads as zero games. The pin is a deliberate hand edit a few times a year. Never auto-follow the latest season and never clear the row. See [settings](settings-and-current-season.md).

# Synchronisation

`GET /jobs/w3c-sync`, called by the daily Vercel cron with `CRON_SECRET`, drains the stalest members first for 50 seconds: every player signed up for a GNL season, and every player of a cup that is not finished or cancelled. The manual buttons stay and have no throttle. Every W3Champions call has a 10 second timeout and a throttled answer maps to a 502 with a fixed message.
