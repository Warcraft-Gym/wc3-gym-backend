---
type: Data Model
title: discord_role_binding
description: One rule of one season that names a guild role, so the sync can grant and take back that role from what the database says.
resource: ../../../../app/models/discord_role_binding.py
tags: [discord, data]
generated: { by: claude-code/claude-opus-5-5, at: 2026-12-27T15:00:00Z }
verified: { by: process:test_okf, at: 2026-09-14T17:40:50Z }
sources:
  - id: model
    resource: ../../../../app/models/discord_role_binding.py
    title: DiscordRoleBinding
  - id: roles
    resource: ../../../../app/services/discord_roles.py
    title: The season view, the sync and the automatic sync
  - id: config
    resource: ../../../../app/api/routes/config.py
    title: The binding routes
---

# Schema

| Column | Type | Null | Meaning |
|---|---|---|---|
| `id` | INTEGER | no | Primary key. |
| `kind` | VARCHAR | no | Which rule of the season earns the role: `gnl_participant` (the season role), `team` or `fantasy`. |
| `season_id` | INTEGER | no | The season the rule belongs to. |
| `team_id` | INTEGER | yes | The team a `team` rule is for. Null on the other kinds. |
| `discord_role` | VARCHAR | no | The guild role id. Unique within the season: one role belongs to one rule. |

# Keys and joins

Primary key `id`. Foreign keys: `season_id` to [event](event.md), cascade; `team_id` to [teams](teams.md), cascade. Unique index on (`season_id`, `discord_role`).

# Rules

- A season holds one season role, one role per team and one fantasy role at most; a second rule of the same kind and team answers 400.
- The season role is earned by a [user_team_season](user_team_season.md) row or a [team_season_captain](team_season_captain.md) seat in the season, a team's role by either of those for that team, and the fantasy role by a [fantasy_teams](fantasy_teams.md) row. A signup alone earns nothing.
- A sync of a season touches only the roles its rules name. A role only another season names stays with its holders.
- See [roles and permissions](../../concepts/roles-and-permissions.md) and [the decision](../../decisions/app-managed-roles.md).
