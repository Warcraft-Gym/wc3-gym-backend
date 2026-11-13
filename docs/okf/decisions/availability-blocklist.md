---
type: Decision
title: Ask when a player can play
description: A player states the hours they can usually play, stored as the blocks outside them; blank means fully open, and the hours are a guide that informs pairings without ever constraining them.
tags: [scheduling]
generated: { by: claude-code/claude-opus-5-5, at: 2026-11-07T10:25:00Z }
sources:
  - id: source
    resource: Maintainers' design, 2026-08-22
    title: The scheduling design
  - id: play-times
    resource: Maintainers' decision, 2026-11-07
    title: Play times in place of blocked times
---

# Decision

Since 2026-11-07 a player states when they can usually play: weekly play times, and runs of days away. The page stores the hours outside the play times as weekly blocks, so every reader works on blocks, and a player who entered nothing is fully open. There is no preferred time, no category of block, no inference from ladder activity. Blocks and days away are time ranges in local time with a zone. A block never writes a round answer, never reorders a pairing and never refuses a time.

# Why

The hours are a guide for two players to find a time, and two players whose hours do not meet agree on a time outside them.

# Consequences

- Never add a preferred state or a block category.
- A screen that shows a pair's shared hours calls them a guide, and says so when the pair shares none.
- Everything on a scheduling screen is a counted figure, never a judgement.
- The unit of the availability question is the round.
See [scheduling and availability](../concepts/scheduling-and-availability.md).
