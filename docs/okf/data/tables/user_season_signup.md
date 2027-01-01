---
type: Data Model
title: user_season_signup
description: "One GNL signup: a player registered for one season on one race, with the draft order and fantasy tier an admin sets."
resource: ../../../../app/models/relationships.py
tags: [teams, data]
generated: { by: claude-code/claude-opus-5-6, at: 2027-01-01T20:00:00Z }
verified: { by: process:test_okf, at: 2026-09-24T09:51:01Z }
sources:
  - id: model
    resource: ../../../../app/models/relationships.py
    title: DBUserSeasonSignup
  - id: seasons
    resource: ../../../../app/services/seasons.py
    title: add_user_signup, update_signup, get_signed_up_users
  - id: users
    resource: ../../../../app/services/users.py
    title: set_fantasy_tiers writes the tier
---

# Schema

| Column | Type | Null | Meaning |
|---|---|---|---|
| `user_id` | INTEGER | no | The player. Part of the key. |
| `season_id` | INTEGER | no | The season. Part of the key. |
| `race` | VARCHAR | no | The signup race: `RANDOM`, `HU`, `OC`, `NE`, `UD`. The race the league scores the player on. |
| `played_as` | VARCHAR | yes | The battle tag the player played this season under, never edited. The member signup writes the typed tag and the workbook import the sheet's tag; an admin signup writes null. Null means the pages show the person's active tag. The signups list, the team roster rows, a user's `signup_seasons` and the history events carry it as `played_as`. |
| `fantasy_tier` | INTEGER | yes | The tier an admin's allocation cut the player into. Null means not allocated; the read then derives the tier from the MMR on the apply date. |
| `draft_position` | INTEGER | yes | The slot an admin moved the player to in the draft order. Null sorts by MMR. |
| `draft_excluded` | BOOLEAN | no | On: an admin took the player out of the pick list, so they hold no draft slot. |
| `signed_up_at` | TIMESTAMP | yes | When the signup was made, by the member or by an admin. A repeat signup and a race change keep it. Null on a signup the workbook import wrote and on one made before the column existed. |

# Keys and joins

Primary key (`user_id`, `season_id`). Foreign keys: `user_id` to [users](users.md); `season_id` to [event](event.md), cascade.

# Rules

- `fantasy_tier_pinned` on the payload is derived: true when `fantasy_tier` is set and the season has `fantasy_tiers_applied_at`. Nothing stores it.
- A hand correction to the draft order is a position, never an adjusted MMR. See [the decision](../../decisions/draft-order-rerank.md) and [GNL season](../../concepts/gnl-season.md).
- A signup earns no Discord role; a roster row does.
- A player takes back their own row with `DELETE /events/{event_id}/signups/me` while the season reads `open` and no [user_team_season](user_team_season.md) row holds them in it; the profile stays. A started season or a drafted player answers 409, no row 404. An admin removes rows with `DELETE /events/{event_id}/signups` in any phase, all or none: a player on a team of the season answers 409 and leaves the team first.
