---
type: Decision
title: App-managed roles, rules per season
description: Access comes from the database, Discord roles mirror the rules of one season at a time, and the mirror follows changes on its own only for the season an admin switches it on for.
tags: [auth]
generated: { by: claude-code/claude-opus-5-5, at: 2026-12-27T15:00:00Z }
sources:
  - id: source
    resource: Maintainers' decisions, 2026-08-30 to 2026-09-03 and 2026-12-27
    title: App-managed roles
---

# Decision

An admin is a database grant or a bootstrap id. A captain is a seat. Discord grants nothing: the guild owner, the administrator bit and the old admin role setting all read as members.

Since 2026-12-27 each season defines its own Discord role rules: a season role for every player on a team, a role per team for its roster and its captains, and a fantasy role for every fantasy team owner. An admin syncs a season by hand after seeing what the sync would change. One season at most has automatic sync on, and its rules then follow every roster, captain seat and fantasy team as it changes. Admin, captain and champion roles are hand-managed in the guild and outside the sync.

# Why

Access must not depend on Discord roles. Rules per season with a preview let an admin set up the next season and check it before Discord changes, and the automatic sync stays off until the teams are settled.

# Consequences

- Never add a Discord read that grants a role. A new role is a rule kind plus a database fact.
- Automatic sync is off unless an admin switches it on for one season, the `discord_role_sync_season` setting.
- A sync touches only the roles the season's rules name; a role only an earlier season named stays with its holders.
- A signup alone earns no role.
