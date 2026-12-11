---
type: Decision
title: A profile comes from Battle.net
description: A member's profile is made from a Battle.net link that names the player and verifies the tag; the name and the main tag change only through Battle.net, and a player's own cup or GNL entry needs a verified main tag.
tags: [auth]
generated: { by: claude-code/claude-opus-5-5, at: 2026-11-13T12:00:00Z }
sources:
  - id: source
    resource: Maintainers' decision, 2026-11-13
    title: Battle.net-verified profiles
  - id: signup
    resource: ../../../app/api/routes/public.py
    title: POST /signup and PUT /user-info
  - id: battlenet
    resource: ../../../app/api/routes/battlenet.py
    title: The Battle.net link routes
---

# Decision

- A new profile is made only by `POST /signup` with a Battle.net link token. The name is the tag without its number, and the tag is verified and main.
- A profile that exists keeps its name. A member edits neither the name nor the battle tag: `PUT /user-info` takes neither, and an admin still edits both.
- Only a tag Battle.net verified becomes the main tag. A claimed tag stays for the ladder history.
- A player's own entry needs a verified main tag: a GNL season signup, a cup signup, a team captain's signup and an accepted team invite. A hand-add by an organizer or an admin, a KOTH night and a sign-up list take any player.

# Why

A profile made from the player's own Battle.net account names the player and proves the tag in one step, so a new player types neither.

# Consequences

- A deployment that takes new members sets `BNET_CLIENT_ID` and `BNET_CLIENT_SECRET` and registers its `/auth/battlenet/callback` on the Blizzard client.
- `POST /signup` reads no name or battle tag and asks W3Champions nothing about the tag.
- A player from before this rule verifies once with "Verify with Battle.net", on the profile or where they sign up.
- The career import matches players by name, so a link never rewrites the name of a profile that exists.
- See [users](../data/tables/users.md), [user_battle_tag](../data/tables/user_battle_tag.md) and [authentication](../api/auth.md).
