# Bundle history

## 2027-01-02

* **Update**: `GET /users/{id}/ladder` answers `UserLadder`, which adds `achievement_rules`: the player rules the season pays with `season_id`, empty without one, at no statement more. [W3C ladder and achievements](concepts/ladder-and-achievements.md).

## 2027-01-01

* **Add**: `user_season_signup.signed_up_at` stores when a signup was made, and `GET /events/{event_id}/signups` serves it; null on an imported signup and on one made before the column. [user_season_signup](data/tables/user_season_signup.md).
* **Update**: `DELETE /events/{event_id}/signups` answers 409 and removes nothing while a team of the season holds one of the players named. [user_season_signup](data/tables/user_season_signup.md), [GNL season](concepts/gnl-season.md).
* **Update**: `GET /users` and `POST /users/search` serve `discordTag` to a captain too, with `discordId` null. [users](data/tables/users.md).
* **Update**: `/announcematch` sends the players to Home in the app to book the time, do the map veto and report the result, and names the starting map in full. [Discord integration](concepts/discord-integration.md).
* **Update**: `POST /events/{id}/ladder-sync` syncs every signup of the event, on a team or not. [W3Champions](concepts/w3champions.md).

## 2026-12-28

* **Update**: the staging build registers the slash commands and uploads the emojis for the staging Discord application, as the production build does for its own; a preview of another branch skips the step. [Discord setup](runbooks/discord-setup.md), [deploy](runbooks/deploy-vercel.md), [Discord integration](concepts/discord-integration.md).

## 2026-12-27

* **Update**: `GET /config/discord-roles?season_id=` names who holds each rule's role already in `keep`, in place of a count, so the roles page lists everyone a rule concerns. [Discord integration](concepts/discord-integration.md).
* **Update**: [Discord role rules are per season](decisions/app-managed-roles.md). `discord_role_binding` holds a season's rules, a season role, one per team and a fantasy role, with `season_id` required; `scope`, `synced` and the captain, champion and admin kinds are gone, and the migration moves each binding into its season. A captain earns the team and season roles, a signup earns none. [discord_role_binding](data/tables/discord_role_binding.md).
* **Update**: `GET /config/discord-roles` takes `season_id` and previews each rule of that season, `POST /config/discord-roles/sync` takes `season_id` and `binding_ids`, and the `discord_role_sync_season` setting turns automatic sync on for one season. [Discord integration](concepts/discord-integration.md), [settings](concepts/settings-and-current-season.md).
* **Remove**: `GET /config/discord-role-groups`, the hidden-role routes and the `discord_role_hidden` table.
* **Add**: `/announcematch weeknum team1name team2name` posts a week's GNL match in the channel with the text the earlier bot used, its rules and schedule links on the GNL website; an admin or a captain of the current season runs it, and a second run edits the post (`discord_post` kind `announcematch`). [Discord integration](concepts/discord-integration.md).

## 2026-12-18

* **Add**: `GET /users/{user_id}/casts` answers the series a member cast, newest first and paged, each with that member's cast alone, edge cached as running. [Series reporting](concepts/series-reporting.md), [response shapes](api/response-shapes.md).
* **Add**: `GET /series/{series_id}/replays` answers the stored replay of each game of one series, open and edge cached as running. [Series reporting](concepts/series-reporting.md).
* **Update**: `GET /home/series` holds a fourth list, `recent`, the five newest played series; a played row says whether it holds a replay and the most games its format allows, never the count of stored replays. All four lists of that read hold GNL series only; `GET /home/series/upcoming` keeps every kind. [Events module](concepts/events-module.md).

## 2026-12-14

* **Update**: a repeat `POST /signup` while the season is `open` with `signups_open` on updates the race of the member's signup row and keeps its `played_as`. An admin's `POST /events/{event_id}/signups` never changes the race of a player already signed up. [GNL season](concepts/gnl-season.md) states it.

## 2026-12-13

* **Add**: `DELETE /events/{event_id}/signups/me` lets a player take back their own GNL signup while the season has not started and no team holds them; a started season or a drafted player answers 409. [user_season_signup](data/tables/user_season_signup.md), [GNL season](concepts/gnl-season.md).

## 2026-12-10

* **Update**: the daily digest leaves the plan fee out of Vercel usage by its service name, and on any plan but Hobby it shows the last 30 days against the Hobby limits below the credit, in place of the button that posted them. [Scheduled jobs](api/jobs.md) states it.

## 2026-12-05

* **Update**: an admin adds a KOTH result as a friendly, `POST /koth/nights/{id}/results` with `friendly` true: a game played outside the fight for the crown. It never moves the crown, the bracket's table and awards do not count it, and `KothPlayed` carries `friendly`. A friendly may pair rows of two brackets; it then has no bracket, and the board lists it under `friendlies`. [KOTH night](concepts/koth.md) and [series](data/tables/series.md) state it.

## 2026-11-29

* **Update**: `POST /events/{event_id}/teams/{team_id}/ladder-sync` takes a captain of that event as well as an admin, so a fixture's page syncs both sides; anyone else answers 403. [W3Champions](concepts/w3champions.md).

## 2026-11-13

* **Add**: [a profile comes from Battle.net](decisions/bnet-verified-accounts.md). `POST /signup` makes a profile only from a Battle.net link token, `bnet_token`, named after the tag without its number and with the tag verified; it reads no name or battle tag and asks W3Champions nothing. An open season takes a member only with a verified main tag (403), and a player's own cup entry, a captain's team signup and an accepted invite need one too (400). `PUT /user-info` takes no name or tag, and `PUT /users/me/tags/{tag_id}/active` refuses an unverified row (409). [Users](data/tables/users.md), [user_battle_tag](data/tables/user_battle_tag.md), [the events module](concepts/events-module.md).
* **Update**: `GET /users/me/bnet/start?back=` signs the frontend page to come back to, and the callback answers that page with `bnet` and `bnet_tag`; the link token lasts 30 minutes. [Authentication](api/auth.md).

## 2026-11-07

* **Update**: a player states the hours they can play, and the page stores the hours outside them as weekly blocks; `PUT /player-blocks/repeating` replaces a player's whole week in one write. The hours are a guide, and two players whose hours do not meet agree on a time outside them. [The decision](decisions/availability-blocklist.md), [scheduling and availability](concepts/scheduling-and-availability.md) and [user_block](data/tables/user_block.md) state it.

## 2026-11-01

* **Update**: a cup not drawn yet forgets an entrant that withdraws, with its place in the line and its team, and taking the last draw back forgets the ones who withdrew after it. Once drawn, a withdrawn row stays. [The events module](concepts/events-module.md) and [event_entrant](data/tables/event_entrant.md) state it.
* **Update**: an upload the store cannot take answers 502, and an import keeps its maps without the picture ([pictures](concepts/pictures-and-replays.md)). A [map source](concepts/map-sources.md) that copies its pictures shows none before they are ours, because the site refuses its files to a page on another site. A source's list answers at most 500 maps. An organizer reads the sources and imports the maps it picks, as an admin does ([roles and permissions](concepts/roles-and-permissions.md)).

## 2026-10-31

* **Add**: [map sources](concepts/map-sources.md), the sites the app takes maps from: warcraft3.info and Liquipedia, each one module behind one contract, so a site is one more module and one line in `SOURCES`. `GET /maps/sources`, `GET /maps/sources/{key}?q=` and `POST /maps/sources/{key}` let an admin list a source, pick maps and set each one's modes. Liquipedia's pictures are copied into the store during the import.
* **Update**: the ladder map import reads a source only for a map that is new or has no picture, asks warcraft3.info then Liquipedia, and goes on with the next when one cannot be read. `LadderMapRow` gains `source` and `unreached`, a known map's row shows the picture and the name the app holds, and warcraft3.info's tie-break between versions is the entry with the most files. [W3Champions](concepts/w3champions.md), [pictures](concepts/pictures-and-replays.md) and [maps](data/tables/maps.md) state it.

## 2026-10-27

* **Update**: members sign in with a Discord OAuth flow the backend runs, `GET /auth/discord/start` and `GET /auth/discord/callback`; the callback signs a 30-day session token of type `discord` that names the Discord account. `DISCORD_CLIENT_SECRET` is new; the `CLERK_*` variables are gone. [Authentication](api/auth.md) and [the decision](decisions/discord-login.md) state it, in place of the decision that Clerk owns the session. [clerk_account](data/tables/clerk_account.md) is no longer read and is dropped in a later release.
* **Update**: a cup lets its sign-ups in by a line ([cup_entrant_line](data/tables/cup_entrant_line.md)). The first places are in and the rest wait. On a cup with divisions `entrant_cap` counts one division, and the waitlist comes in a whole division at a time. A withdrawal lets the first in line in, and before the draw it sends the players past the places back; once a cup over rounds is drawn the line only moves forward. A runner's hand-add joins the line as a signup does, and an admit or swap holds its entrant in. A waiting player checks in for the cup or a round, the `GET /me/events` row carries `waitlisted`, and an admit works between the rounds of a cup over rounds. The Discord card answers a waiting player. The [events module](concepts/events-module.md), [event](data/tables/event.md), [event_entrant](data/tables/event_entrant.md), [cup_leg_checkin](data/tables/cup_leg_checkin.md) and [Discord integration](concepts/discord-integration.md) state it.

## 2026-10-26

* **Update**: a cup closes itself in the write that plays it out: the result that leaves every series scored on its last stage with no Swiss round left, or the finish of its last round. The close pays the awards and posts the podium, which now congratulates the podium by mention, credits each place with its series record and the champion's final, carries a card per division, and ends with the cup's figures and a thank-you. [Events module](concepts/events-module.md) and [Discord integration](concepts/discord-integration.md) state it.
* **Update**: a cup's draw and series messages go to the cup's own thread in the announcement channel, opened under its sign-up announcement, or under a line of its own that pings nobody (`cup_anchor`); the channel keeps the messages that ping the role. [discord_post](data/tables/discord_post.md) keeps the thread as `cup_thread`. [Discord integration](concepts/discord-integration.md), [the decision](decisions/cup-announcements.md) and [Discord setup](runbooks/discord-setup.md), which names the two thread permissions the bot needs, state it.
* **Update**: a cup series' game name is `GYM_` and the series id, without a space, on the series read and in Discord. Each line of a cup's draw and series messages ends with it, after the veto link, as "Game Name:" in code style. [Discord integration](concepts/discord-integration.md) states it.
* **Update**: a process's first [egress_ledger](data/tables/egress_ledger.md) write splits its start in two rows: `(import) <hour>`, the CPU to import and build the app under the UTC hour of the start, and `(startup) <route>`, the rest, named by the process's first route. `just monitor routes` prints the split and the starts by hour per day.
* **Add**: `GET /users/{user_id}/profile?event_id=` answers `PlayerProfilePublic`, the summary, seasons, career row and series of a player page in one call, edge cached as running. The GNL website reads it in place of the four player reads. [Response shapes](api/response-shapes.md#a-players-own-reads), the [edge cache](concepts/edge-cache.md) and the [consumers](api/consumers.md) state it.

## 2026-10-25

* **Update**: `PUT /events/{id}` on a cup takes `stages`, `map_ids`, `custom_game` and `points_by_place` in the same write, as Edit cup saves. The game mode answers 409 once anyone has signed up, the stages and pool once the cup is drawn, and the points table once a round is drawn. Before its first draw a cup over rounds may change how many stages a round plays. A cup reads `drawn`, and a cup over rounds `points_by_place`. The [events module](concepts/events-module.md#editing-a-cup), [cup_settings](data/tables/cup_settings.md) and [cup_leg_stage](data/tables/cup_leg_stage.md) state it.
* **Update**: a cup's draw and every series set after it ping the players of those series instead of the announcement role, a team's captain for a team, with each series' game name, host and veto link; a later series is called once in a `cup_series` message, and a corrected pairing marks the old message changed and is called again. The series read answers `game_name` and `host_side`. [Discord integration](concepts/discord-integration.md), [discord_post](data/tables/discord_post.md) and [the decision](decisions/cup-announcements.md) state it.
* **Update**: [announcement_subscriber](data/tables/announcement_subscriber.md) keeps `status`, subscribed or declined, through migration `e2b7c4f9a816`; `GET /me/announcements` answers `ask` while a member has not chosen, and leaving the role keeps a declined row instead of deleting it.
* **Add**: a double elimination's grand final may give the upper-bracket winner a head start: `grand_final_modifier` `lead` with `grand_final_lead` games, through migration `c8f3a6d1e925`. The score counts the head start, a report and a runner's score refuse side 1 below it, the reported games are the ones played, and the series read answers `head_start`. [event_stage](data/tables/event_stage.md) and the [events module](concepts/events-module.md) state it.
* **Add**: `GET /users/{id}/ladder/w3c-season` answers one player's ladder over the current W3Champions season on one race: the record, the MMR span, the last ten games and the record against each race, from the stored matches, edge-cached as running. [W3C ladder and achievements](concepts/ladder-and-achievements.md) and the [edge cache](concepts/edge-cache.md) state it.
* **Update**: every cup signup, a hand-add, a swap and each player of a team included, reads the player's rating again from W3Champions, at most once an hour per player, whether or not the cup checks eligibility; once the answer is out it reads the player's ladder games of the current W3Champions season. The daily job also walks the players of every cup not finished or cancelled. [W3Champions](concepts/w3champions.md), [W3C ladder and achievements](concepts/ladder-and-achievements.md) and [jobs](api/jobs.md) state it.

## 2026-10-22

* **Update**: `DELETE /events/{id}` of a cup also deletes the cup's [discord_post](data/tables/discord_post.md) rows, whose messages stay in the channel, and the [cup_recurrence](data/tables/cup_recurrence.md) it was the last cup of. A runner deletes an event, an admin or one of its organizers. The [events module](concepts/events-module.md) and [event](data/tables/event.md) state it.
* **Remove**: the settings rows `captain_coach_role`, `admin_role`, `signup_channel_id`, `dashboard_channel_id`, `fantasy_dashboard_channel_id` and `scheduling_channel_id`, which nothing reads, through migration `b4e7a2c9d5f1`. Admins come from `admin_grant` and `ADMIN_DISCORD_IDS`, and the roles the app owns are `discord_role_binding` rows. [Settings and the current season](concepts/settings-and-current-season.md) and [roles and permissions](concepts/roles-and-permissions.md) state it.
* **Update**: each production build registers the slash commands on the guild and uploads the app emojis the application lacks, after the migrations, through `api/discord_setup.py`. A missing Discord value skips the step and a Discord failure only warns, so a release never waits on Discord. The [Discord setup](runbooks/discord-setup.md) and [deploy](runbooks/deploy-vercel.md) runbooks and the [Discord integration](concepts/discord-integration.md) state it.

## 2026-10-19

* **Update**: [egress_ledger](data/tables/egress_ledger.md) gains `cpu_ms`, the process CPU each route's calls spent, and a `(startup)` row per day with the processes started and the CPU each spent before its first ledger write; `just monitor routes` prints both.

## 2026-10-18

* **Update**: `event.bnet_required` is a rule of its own, beside the rating check: on, a signup or a hand-add needs an active battle tag verified through Battle.net, a player already in stays and their row warns `not_verified`, and the refusal points at "Verify with Battle.net". A cup that takes members only refuses a hand-added player with no Discord login, by user id or by battle tag, and its sign-up rules answer 409 once it is drawn. The [events module](concepts/events-module.md#entrants-seeds-divisions) and [event](data/tables/event.md) state it.
* **Update**: the [egress monitor](api/jobs.md#the-egress-monitor) compares the Vercel usage of the last 30 days with the Hobby limits: in the digest when the team's plan reads `hobby`, and otherwise through the digest's `vercel-hobby` button, whose first press takes the button off and posts the comparison as a reply to the digest.
* **Update**: a drawn cup reads `running` from its start, before its first result. The [events module](concepts/events-module.md) states it.
* **Update**: `GET /me/organized-events` carries `entrant_count`, `checked_in_count` and `waitlist_count` on each event. [Roles and permissions](concepts/roles-and-permissions.md) states it.

## 2026-10-17

* **Update**: `GET /events`, `POST /events/search` and `GET /events/{id}` carry `ffa` and `custom_game` on a cup, read for a page in one grouped statement, so a list names how a cup plays. The [events module](concepts/events-module.md) states it.
* **Update**: a draft takes no signups: an unpublished event answers `signups_open` false on every read and refuses a signup, and publishing it opens them. The [events module](concepts/events-module.md) and [event](data/tables/event.md) state it.
* **Update**: `GET /events/{id}/organizer-candidates?q=` for a runner and `GET /organizers/candidates?q=` for an admin search the players with a Discord login by name or Discord tag, ten at most, past the accounts already running the event or holding a grant. [Roles and permissions](concepts/roles-and-permissions.md) and the [API overview](api/overview.md) state it.

## 2026-10-16

* **Update**: `GET /me/events` names a dated round as the next round until midnight after its last day in the event's zone, as every other check-in read does. The [events module](concepts/events-module.md#the-member-read) states it.
* **Update**: `PUT /cup-series/{id}/sides` refuses with 400 an entrant who withdrew, as the move does. The [events module](concepts/events-module.md#cup-series) and [cup_series_side](data/tables/cup_series_side.md) state it.
* **Update**: `POST /events/{id}/checkin/close` refuses with 400 an event whose check-in is off, and `POST /events/{id}/checkin/reopen` clears `checkin_closed_at` on any event, because every dated round of the event reads it. [event](data/tables/event.md) and the [events module](concepts/events-module.md#check-in) state it.
* **Update**: the entrant of a free for all seat that reads `left` takes no return signup: `POST /events/{id}/entrants`, the hand-add and the replace write answer 400 while the seat stands, and its `GET /me/events` action reads `view`. The [events module](concepts/events-module.md#managing-an-event) states it.
* **Update**: a runner closes the check-in by hand and reopens it: `POST /events/{id}/checkin/close` and `/checkin/reopen` for an event that checks in to itself, `POST /events/{id}/legs/{leg_id}/checkin/close` and `/checkin/reopen` for one round of a cup, which stamp `checkin_closed_at` on [event](data/tables/event.md) or [cup_leg](data/tables/cup_leg.md). The check-in closes at the earliest of the early close, the close by hand and the event's close or cancel, so a finished or cancelled event takes no player's check-in; the draw stamps nothing. The [events module](concepts/events-module.md#check-in) states it.
* **Update**: the check-in is measured in minutes from the start. `event.checkin_opens_minutes` opens it, written from `checkin_days`, which reads the minutes back in whole days; `event.checkin_closes_minutes` closes it early, and with no early close a dated round closes at its end and a cup or a round of a cup at its draw. A player's own check-in on every path is refused outside the window with `checkin_closed`, a runner's never, and the player's write for every round leaves out the rounds closed to them; the event, member, round and cup round reads carry `checkin_opens_at` and `checkin_closes_at`, and the cup call to check in follows the window. [Scheduling and availability](concepts/scheduling-and-availability.md#check-in) and the [events module](concepts/events-module.md#check-in) state it.
* **Update**: a free for all seat whose entrant withdrew after the draw stays and reads `left`: it takes no place, `PUT /cup-series/{id}/places` takes 1 to the count of the other seats, and the next place goes through. `POST /cup-series/{id}/move` moves one entrant between lobbies of a round in one write, `PUT /cup-series/{id}/sides` refuses an entrant seated in another lobby of the round, and the replace write gives the new entrant every lobby seat of the old one. The [events module](concepts/events-module.md#cup-series) and [cup_series_side](data/tables/cup_series_side.md) state it.

## 2026-10-15

* **Update**: cup series writes refuse an empty side, a side's report over a walkover or a forfeit, a side that withdrew and any write once the cup is closed; a repeat rule's create, change and next cup take an organizer grant; a double elimination ranks its champion first. The [events module](concepts/events-module.md#cup-series) states it.
* **Remove**: code nothing called: a season's points before the participation bonus, the finished events of a set, the map picture fetch and the feeders payload of a series.
* **Update**: a cup that takes check-in draws the players who checked in; a no-show stays signed up and is left out, and `POST /events/{id}/entrants/checkin-everyone` lets a runner check everyone in at once. The [events module](concepts/events-module.md#managing-an-event) states it.
* **Fix**: a cup made from a recurring rule keeps the latest cup's custom game choice. [cup_occurrence](data/tables/cup_occurrence.md) states it.
* **Add**: cup announcements. A cup posts in the `announcement_channel_id` channel when it takes signups, an hour before it or a round of it starts, when it or a round is drawn, and its top three when it closes, each pinging the `announcement_role_id` role once. Members take or leave the role with `GET` and `PUT /me/announcements` ([announcement_subscriber](data/tables/announcement_subscriber.md)). [Discord integration](concepts/discord-integration.md#cup-announcements) and [the decision](decisions/cup-announcements.md) state it.
* **Update**: a cup team checks in only once every invited player has accepted: `POST /events/{id}/entrants/{entrant_id}/checkin` and a round's check-in refuse a short team, a runner's check-in of everyone for a round leaves it out, and its `/me/events` row reads `view` with `cup_team.players`. The [events module](concepts/events-module.md#team-cups) states it.
* **Add**: the member home's events side. `GET /me/cup-series` lists the series and lobbies the caller still plays in every published cup that is not closed. On `GET /me/events` a player of a cup team reads the cup as joined with `cup_team`, and a cup's row names `team_size`, `ffa` and `custom_game`. A team cup refuses a player's own signup. The [events module](concepts/events-module.md#the-member-read) and its [cup series](concepts/events-module.md#cup-series) state it.
* **Add**: custom game cups. `POST /events` for a cup takes `custom_game` with exactly one map: no veto, every game of a series on that map (`fixed` rules, the veto board's fixed map), lobbies on it too, and the pool stays one map ([cup_settings](data/tables/cup_settings.md) `custom_game`). `POST /maps/custom` lets an organizer name a custom map, found or added with the new `custom` mode ([maps](data/tables/maps.md)). The [events module](concepts/events-module.md#cup-series) states it.

## 2026-10-14

* **Add**: team free for all. A team cup's FFA lobby seats cup teams; the lobby read names each seat's team and players, and any player of a seated team enters the places. The [events module](concepts/events-module.md#cup-series) states it.
* **Add**: free for all cups play on. A player seated in a lobby enters its places, which must name every seat once from 1; a correction seats the round after again while it is unplayed, and a runner clears a lobby. Every lobby plays a map of the pool (`cup_series.lobby_map_id`, `PUT /cup-series/{id}/lobby-map`), and heats rank on the deepest round reached, so the final decides the top places. The [events module](concepts/events-module.md#cup-series) and [cup_series](data/tables/cup_series.md) state it.
* **Add**: a cup's rounds change after creation: rename or move one (`PUT /events/{id}/legs/{leg_id}`), add one after the last (`POST /events/{id}/legs`), remove one not drawn (`DELETE /events/{id}/legs/{leg_id}`). `POST /events` for a cup takes its recurring rule as `recurrence`. [cup_leg](data/tables/cup_leg.md), [cup_recurrence](data/tables/cup_recurrence.md) and the [events module](concepts/events-module.md#cup-rounds) state it.
* **Update**: a seed change after the draw that names a division takes back and draws that division alone; the other divisions keep their series and results. The [events module](concepts/events-module.md#entrants-seeds-divisions) states it.
* **Add**: a cup's seeds change after the draw, and the draw follows them: `PUT /events/{id}/stages/{stage_id}/seeds/redraw` writes the seeds and draws the first stage again in one transaction, asking to confirm while its series hold results. The [events module](concepts/events-module.md#entrants-seeds-divisions) states it.

## 2026-10-13

* **Add**: recurring cups. A runner sets a rule up from a cup, every week or the nth weekday of the month at a local time ([cup_recurrence](data/tables/cup_recurrence.md)), and makes each next cup on one of the rule's days as a copy of the latest one ([cup_occurrence](data/tables/cup_occurrence.md)) with `POST /cup-recurrences/{id}/occurrences`. `GET /cup-recurrences` and `GET /cup-recurrences/{id}` read the rules, and a cup's full read names its rule as `cup_recurrence`. The [events module](concepts/events-module.md#recurring-cups) states it.
* **Add**: a cup can be played over several rounds, each a competition of its own on its own date with its own copy of the cup's stages ([cup_leg](data/tables/cup_leg.md), [cup_leg_stage](data/tables/cup_leg_stage.md)). Players check in per round ([cup_leg_checkin](data/tables/cup_leg_checkin.md)) with `POST` and `DELETE /events/{id}/legs/{leg_id}/checkins`, and a round draws them alone. A runner finishes a round with `POST /events/{id}/legs/{leg_id}/finish`; its places pay points from `cup_settings.points_by_place`, and `GET /events/{id}/overall` adds them up. Closing the cup pays from that table. The [events module](concepts/events-module.md#cup-rounds) states it.
* **Add**: a cup chooses at creation whether it splits its players into divisions ([cup_settings](data/tables/cup_settings.md)). A cup without them refuses every division write; a cup with them refuses its draw while a player stands in no division, and its divisions once drawn. A cup's two pins, division and seed, live apart in [cup_entrant_pin](data/tables/cup_entrant_pin.md), set with `PUT /events/{id}/entrants/{entrant_id}/pins`. A seed write may name one division. Hidden seeds hide their source and MMR too. The [events module](concepts/events-module.md#entrants-seeds-divisions) states it.

## 2026-10-12

* **Add**: a cup plays on its own tables. [cup_series](data/tables/cup_series.md), [cup_series_game](data/tables/cup_series_game.md), [cup_veto_step](data/tables/cup_veto_step.md) and [cup_series_side](data/tables/cup_series_side.md) hold its series, and [cup_team](data/tables/cup_team.md), [cup_team_member](data/tables/cup_team_member.md) and [cup_team_invite](data/tables/cup_team_invite.md) its teams; `event_entrant.cup_team_id` names an entrant's cup team, `team_invite` became `cup_team_invite`, and `teams` names its league again. The cup engine and the `/cup-series` routes serve them with one permission rule, a side's player or a runner; the `/series` routes answer `series` rows alone, and `PUT /series/{id}/places` and `/sides` are gone. A cup refuses a league team, its round robin writes no fixture, and its series show in no history, Home list or Discord card. [The decision](decisions/cups-own-tables.md), the [events module](concepts/events-module.md#cup-series) and [roles and permissions](concepts/roles-and-permissions.md#organizers) state it.
* **Update**: an event's organizer edits a result with `PUT /series/{id}` and clears one with `DELETE /series/{id}/result` for the series of that event, as an admin does; a GNL series keeps its captains' rule. [Roles and permissions](concepts/roles-and-permissions.md#organizers) states it.
* **Add**: a stage played straight away plays on by itself: a Swiss round's last result draws the next round, up to `swiss_rounds` cut to what the field holds, an earlier round's result stays once the next is drawn, and a stage with `auto_advance` that ends seeds and draws the next stage, a cup's playoff. Closing places every entrant, the last stage first and the rest in the stage before's order. The [events module](concepts/events-module.md) and [event_stage](data/tables/event_stage.md) state it.
* **Add**: a cup's waitlist. A signup to a cup that is drawn or full waits (`event_entrant.waitlisted_at`) instead of being refused; a runner admits it before the draw with `POST /events/{id}/entrants/{entrant_id}/admit`, or swaps it in after the draw. [event_entrant](data/tables/event_entrant.md), [event](data/tables/event.md) and the [events module](concepts/events-module.md#entrants-seeds-divisions) state it.
* **Add**: a withdrawal from a drawn cup forfeits every series the entrant still owes, at once or as soon as a later series fills, and a runner withdraws an entrant with `POST /events/{id}/entrants/{entrant_id}/withdraw`. The [events module](concepts/events-module.md#entrants-seeds-divisions) states it.
* **Add**: `event_stage.seed_source` (`mmr`, `random` or `manual`) names how the draw seeds the unseeded entrants of the first stage, and `event.hide_seeds` answers seed numbers only to the event's runners. `DELETE /events/{id}/stages/{stage_id}/seeds/lock` unlocks a stage that holds no series. A stage series row carries `entrant1_seed` and `entrant2_seed`. [Events module](concepts/events-module.md#managing-an-event) steps 7 to 9, [event_stage](data/tables/event_stage.md) and [event](data/tables/event.md) state it.
* **Update**: a locked stage answers a seed write with 409, and a division move while any stage of the event is locked answers 409. The draw seeds the unseeded entrants of the first stage in the same transaction as its series, so a refused draw writes no seed, and locks the seeds. A reseed keeps the seed of an entrant placed by hand, except from the previous stage. The entrants read and the stage series read are edge cached for an anonymous caller only. [Events module](concepts/events-module.md#managing-an-event), [event_entrant](data/tables/event_entrant.md) and [edge cache](concepts/edge-cache.md) state it.
* **Update**: a double elimination bracket drops each upper round's losers into the lower bracket reversed, and every second drop round also shifts its halves, so a dropped player does not meet a recent opponent at once. `GET /events/{id}/stages/{stage_id}/series` names where each fed side comes from in `slot1_source` and `slot2_source`, such as `Loser of UB R1 M3`. [Events module](concepts/events-module.md#managing-an-event) steps 8 and 9 state it.
* **Update**: `DELETE /events/{id}/stages/{stage_id}/series` answers 409 on a stage whose series hold results until the call sends `confirm=true`. [Events module](concepts/events-module.md#managing-an-event) step 8 states it.
* **Add**: `GET /me/organized-events` lists the events an organizer runs, drafts included, in the rows and the order of `GET /events`: each row carries `archived`, newest start first. [Roles and permissions](concepts/roles-and-permissions.md#organizers) states it.

## 2026-10-11

* **Add**: the `placement` stage format, a bracket that plays out every place, and `event_stage.placement_lives`, the losses that end a run. The planner pads to a power of two and passes a side facing an empty slot on unplayed, so the places close up; the final for places 1 and 2 is a round of its own with the `final` best-of, and the rest of the last round plays `last_round`. The stage series read names each group in `place_from` and `place_to`. [event_stage](data/tables/event_stage.md), the [events module](concepts/events-module.md) and [the decision](decisions/placement-bracket.md) state it.
* **Update**: each side of the veto board answer carries `member_ids`, the players a team side fields in the event, read in one statement a team side; a player side's list is empty. [Series reporting](concepts/series-reporting.md) states it.
* **Update**: a runner who removes a cup team with `DELETE /events/{id}/entrants/{entrant_id}` deletes its open invites too, as the captain's withdrawal does, so an invited player can join another team of the cup. The [events module](concepts/events-module.md#team-cups) states it.

## 2026-10-09

* **Update**: Vercel deploys nothing by itself. The deploy workflow builds staging on a push to `main` and production on a published release tagged `vYYYY.MM.DD.N` on `main`, both through the Vercel CLI with `VERCEL_RELEASE_TOKEN`, a repository secret scoped to the Vercel project. [Deploy to Vercel](runbooks/deploy-vercel.md).
* **Update**: a merge to `main` builds staging, the preview of `main`, whose build migrates the shared staging database; a GitHub Release of a commit on `main` deploys that commit to production through the release workflow, and no push builds production; tags are `vYYYY.MM.DD.N`. The `staging` branch and the staging migrate workflow are gone. [Deploy to Vercel](runbooks/deploy-vercel.md), [overview](overview.md), [migrations](data/migrations.md), [git and pull requests](conventions/git-and-pull-requests.md), [column drop](pitfalls/column-drop-two-deploys.md).
* **Update**: `POST /events` for a GNL season checks `pick_ban` against the `map_ids` the body names, so an order with bans is taken with a pool that carries it. [GNL season](concepts/gnl-season.md) states it.

## 2026-10-08

* **Add**: `maps.modes`, the modes a map is played as, 1v1 to 8v8 and FFA. The ladder import adds the mode of the ladder it reads, and the migration names the maps of every GNL pool 1v1. [maps](data/tables/maps.md) states it.
* **Update**: `POST /maps/ladder-import` takes a `mode` (1v1, 2v2, 4v4) and answers organizers, for whom it creates or renames the maps of that ladder alone; an admin still fills the pictures of maps off the ladder. [Roles and permissions](concepts/roles-and-permissions.md#organizers) states it.
* **Add**: team cups. `event.team_size` 2 to 4; a cup team is a team row with the cup as `teams.event_id` and may name no league; [team_invite](data/tables/cup_team_invite.md) holds the players invited who have not answered. The routes under `/events/{id}/cup-teams` sign a team up, invite, accept, decline, leave and withdraw, and let a runner enter a team or swap a player; `GET /me/team-invites` answers the caller's; the draw refuses a short team; the ladder pool reads 2v2 or 4v4. [teams](data/tables/teams.md), [event](data/tables/event.md), the [events module](concepts/events-module.md#team-cups) and [the decision](decisions/cup-teams-live-for-one-cup.md) state it.
* **Add**: `event.race_games_min`: an event that names it rates a player on the best current rating among the races with that many lifetime W3Champions games, refuses a player with no such race and counts the games floor over every race; every cup takes 20. `users.w3c_history_through` stamps how far a player's stored past seasons go, read once at a signup to such an event. [event](data/tables/event.md), [users](data/tables/users.md), [w3cstats](data/tables/w3cstats.md) and the [events module](concepts/events-module.md#entrants-seeds-divisions) state it.
* **Update**: an archived KOTH participant links to a player through a reviewed name to battle tag list, applied by the importer's `--links`, which also creates a reviewed player no account holds and fills a blank country from the file; `GET /koth/winners` reads a linked archived crown with the player's name, `user_id` and `country`, and every crown carries `country`. [KOTH night](concepts/koth.md#historical-imports) and [historical_participant](data/tables/historical_participant.md) state it.

## 2026-10-07

* **Add**: a draw can be taken back and a player swapped into a drawn bracket. `DELETE /events/{id}/stages/{stage_id}/series` deletes the stage's rounds with every series, result and veto under them until the event is finished, and opens the seeds again; `POST /events/{id}/entrants/{entrant_id}/replace` gives a player who has played no match a successor with their seed and series. The [events module](concepts/events-module.md#managing-an-event) and [roles and permissions](concepts/roles-and-permissions.md#organizers) state it.
* **Add**: `event_stage.best_of_by_round`, the best-of of each part of a bracket counted back from the end, which the draw writes onto `event_round.best_of`, and `event.veto_by_best_of`, which derives each series' veto from its own best-of and the pool and plays game 1 on the map the veto leaves. `POST /events` writes `map_ids` as the pool of every kind, `PUT /events/{id}/maps` replaces a pool for the event's runners, and `GET /maps/ladder-import` answers organizers and names the app's `map_id` of a known ladder map. [event](data/tables/event.md), [event_stage](data/tables/event_stage.md), [event_round](data/tables/event_round.md), [series reporting](concepts/series-reporting.md), the [events module](concepts/events-module.md#stages), [roles and permissions](concepts/roles-and-permissions.md#organizers) and [the decision](decisions/cup-veto-by-best-of.md) state it.

## 2026-10-06

* **Update**: the KOTH history import reads each archived series on its own: a doubt leaves only that series without an inferred winner, a break has no winner and reads as `winner_left`, as does a written winner who does not play the next series, and a source note is shown in the page's words; a corrections key may keep its own spelling. [KOTH night](concepts/koth.md#historical-imports) and [koth_history_series](data/tables/koth_history_series.md) state it.
* **Update**: at a break in an archived KOTH bracket, where neither side plays on, the winner withdrew: the winner of the series before wins it when he plays in it, else it has no winner; the board row carries `winner_left`, and the throne is empty after it. [KOTH night](concepts/koth.md#historical-imports) and [koth_history_series](data/tables/koth_history_series.md) state it.
* **Update**: every `history` row of an archived KOTH bracket carries `throne` (`moved`, `held` or `none`), walked in play order from the written winner, else the inferred one, at no extra statement. [KOTH night](concepts/koth.md#historical-imports) states it.
* **Update**: the KOTH history import joins written names that fold to the same text in one bracket into one participant, and takes an optional corrections file of reviewed dates for undated nights and kept names for folded spellings; the stored source records stay as written. [KOTH night](concepts/koth.md#historical-imports) and [historical_participant](data/tables/historical_participant.md) state it.
* **Update**: every event of `GET /events`, `POST /events/search` and `GET /leagues/{league_id}` carries `archived`, true for an archived KOTH night and false for every other event, at no extra statement. [Events module](concepts/events-module.md#the-list-reads) states it.
* **Add**: `GET /koth/winners` lists every published, closed KOTH night, archived or run in the app, newest start first and paged by night, with the stored king of each bracket, in one statement and on the settled edge timer. [KOTH night](concepts/koth.md#the-winners-list) states it.
* **Update**: `GET /events` and `GET /leagues/{league_id}` list events newest start first (the start time, else the start date, undated last) and take `archived` to keep or drop the archived KOTH nights; `GET /me/events` and `GET /koth/events` leave archived nights out; the KOTH history import dates a night labelled with a month and a day but no year from its place on the source page. [Events module](concepts/events-module.md#the-list-reads) and [KOTH night](concepts/koth.md#historical-imports) state it.
* **Update**: every concept was read against the code. Among the corrections: every KOTH signup asks W3Champions, at most once an hour per tag, and the night has routes to add a played result and to clear every series; Git builds only `main` and `staging`; the API has 23 route modules and ten routes send `X-Total-Count`; ladder history starts at W3Champions season 11; the achievement catalogue holds 91 rules; a captain's seat counts in every season that is not closed. [KOTH](concepts/koth.md), [the API overview](api/overview.md), [response shapes](api/response-shapes.md), [W3Champions](concepts/w3champions.md), [ladder and achievements](concepts/ladder-and-achievements.md), [roles](concepts/roles-and-permissions.md), [deploy to Vercel](runbooks/deploy-vercel.md), [run locally](runbooks/run-locally.md) and the table concepts they name.
* **Update**: the WordPress site and the self-hosted backend are no longer consumers, and the Azure recipes are gone; a role binding defaults to the current season; with no `current_gnl_season` row the newest GNL season stands in; the W3C sync job and the bet ownership check read through a service. [Consumers](api/consumers.md), [overview](overview.md), [app-managed roles](decisions/app-managed-roles.md), [layering](conventions/layering.md), [GNL season](concepts/gnl-season.md).
* **Update**: Vercel builds only `main`. No push builds a preview, so the staging alias does not follow a merge; the `staging` branch and the staging database still do. [Overview](overview.md), [deploy to Vercel](runbooks/deploy-vercel.md), [git and pull requests](conventions/git-and-pull-requests.md).
* **Add**: `event.mmr_min` beside `mmr_max`, and `event.eligibility_required`: on, a signup or a hand-add is refused without a battle tag W3Champions rates on the signup race, inside the MMR bounds and the games floor, after one fresh W3Champions read; `event.bnet_required`, off by default, also asks for the tag to be verified through Battle.net. Off, the bounds warn as before. [event](data/tables/event.md) and the [events module](concepts/events-module.md#entrants-seeds-divisions) state it.

## 2026-10-05

* **Add**: event organizers. A guild member with an [organizer_grant](data/tables/organizer_grant.md) creates small events and runs each one it holds an [event_organizer](data/tables/event_organizer.md) row of: every event write `require_event_runner` guards, the event's results, its co-organizers and its draft. A member asks with `POST /organizers/requests`, see [organizer_request](data/tables/organizer_request.md), and an admin answers. `/me` answers `organizer` and `organizer_request` in one more statement. [Roles and permissions](concepts/roles-and-permissions.md#organizers), the [events module](concepts/events-module.md#managing-an-event) and [the decision](decisions/event-organizers.md) state it.
* **Add**: `event.entrant_min`, the fewest entrants an event is played with, which the draw of its first stage holds it to, and `event.cancelled_at`, stamped by `POST /events/{id}/cancel`, which closes the event without places. [event](data/tables/event.md) and the [events module](concepts/events-module.md#managing-an-event) state it.
* **Update**: every key that points at an event cascades, except the two that set null, and so do `draft_series.match_id` and `fantasy_team_player.fantasy_team_id`, so `DELETE /events/{id}` deletes the event with every row under it and leaves the users, teams and maps it named. [event](data/tables/event.md#keys-and-joins) and the key lines of [team_season_captain](data/tables/team_season_captain.md), [round_availability](data/tables/round_availability.md), [user_season_signup](data/tables/user_season_signup.md), [map_season](data/tables/map_season.md), [event_round](data/tables/event_round.md), [team_season](data/tables/team_season.md), [user_team_season](data/tables/user_team_season.md), [draft_series](data/tables/draft_series.md) and [fantasy_team_player](data/tables/fantasy_team_player.md) state it.

## 2026-10-04

* **Update**: a player or a captain who changes a reported result through `PUT /player-series/{id}` or `/report-result`, or takes it back through `DELETE /series/{id}/result`, gets a note in the results channel beside the result card. The note names who changed it and shows the score before and after, behind spoilers, as a `discord_post` row of kind `result_change`. An admin's write, a captain's edit through `PUT /series/{id}` and a first report post none. [Series reporting](concepts/series-reporting.md#who-reports), [Discord integration](concepts/discord-integration.md#cards-and-posts) and [discord_post](data/tables/discord_post.md) state it.
* **Update**: a captain of either team of a fixture adds a series to it (`POST /series`, up to the round's series), edits one (`PUT /series/{id}`: the time, the scores, the races played, the host and the fantasy mark) and deletes one (`DELETE /series/{id}`); the seat check is the draft routes' `own_match`. `DELETE /series/{id}/result` takes a result back for whoever may report it, with its games and its result card; a walkover or a forfeit is an admin's to clear. [Series reporting](concepts/series-reporting.md#who-reports), [GNL season](concepts/gnl-season.md), [roles and permissions](concepts/roles-and-permissions.md), [Discord integration](concepts/discord-integration.md#cards-and-posts) and [response shapes](api/response-shapes.md) state it.
* **Add**: `GET /events/{event_id}/teams/summary` answers `TeamRosterSummaryPublic`, a flat roster row for the GNL website, in five statements on a finished event. [Response shapes](api/response-shapes.md#an-events-teams-list-row), [teams](data/tables/teams.md), the [edge cache](concepts/edge-cache.md) and the [consumers](api/consumers.md) state it.
* **Add**: `GET /users/{user_id}/summary` answers `UserProfileSummaryPublic`, the player page's header with the ladder summary and the tag texts, in one statement. [Response shapes](api/response-shapes.md#a-players-own-reads), [w3cstats](data/tables/w3cstats.md), the [edge cache](concepts/edge-cache.md) and the [consumers](api/consumers.md) state it.
* **Update**: `GET /me/events` and `GET /me` load only the columns their answers use, and reading any other column raises; the captain fixtures cost six statements. [The events module](concepts/events-module.md#the-member-read), [response shapes](api/response-shapes.md#loads) and [testing](conventions/testing.md) state it.
* **Update**: a finished event's reads carry a fourth timer class, finished (`s-maxage=86400`), so the edge refills each of them once a day; settled keeps its hour for a closed KOTH night, career stats and the reference lists. [Edge cache](concepts/edge-cache.md) and the [API overview](api/overview.md) state it.

## 2026-10-03

* **Add**: [koth_crown_event](data/tables/koth_crown_event.md) holds each KOTH crown change no result shows, placed after the series it followed; a fix and the played rows' crown labels walk the results and these rows in play order. [KOTH](concepts/koth.md) and [event_division](data/tables/event_division.md) state it.
* **Update**: a KOTH queue write orders only the rows it names, among the places they hold; the same winner sent again keeps a series' `result_kind`; a king whose crowned row leaves the table while he holds another row in the bracket passes the crown to it, and the series on the table comes off with no result. [KOTH](concepts/koth.md) states it.
* **Add**: `GET /home/series/upcoming` answers every booked series of a published event, at most 100, each with every claim on it, edge cached as running. [The events module](concepts/events-module.md#the-home-hub-read), [edge cache](concepts/edge-cache.md) and the [API overview](api/overview.md) state it.
* **Update**: a `GET /me/events` row carries `captain_matches`, every fixture of the caller's own team in an event the caller captains in that is not closed, in round order, so the home page leads to the team's match of any round; a captain fixture also counts its played series. [The events module](concepts/events-module.md#the-member-read) states it.

## 2026-10-02

* **Update**: a fixture's draft takes any number of pairings; `POST /draft-series` no longer refuses a full round. `POST /draft-series/{id}/promote` refuses a pairing once the fixture holds `series_per_round` published series, and the pairing stays in the draft; a replacement is free of that count. A replacement may keep one of the two players or name two new ones, so a series is replaced whole as well, and several drafts may propose a replacement of one series: publishing one removes the others with the series. [GNL season](concepts/gnl-season.md) and [draft_series](data/tables/draft_series.md) state it.

## 2026-10-01

* **Update**: the [egress monitor](api/jobs.md#the-egress-monitor) reads Vercel usage from the billing period's charges against the usage credit, lists ISR Writes, and turns amber, never red, past the credit; the Supabase daily budget is the cap spread over the cycle's days, counted on both projects.

## 2026-09-30

* **Update**: either captain of a fixture publishes its drafts (`POST /draft-series/{id}/promote`), as an admin does; the captain's fantasy mark on a draft is carried onto the series. [GNL season](concepts/gnl-season.md), [draft_series](data/tables/draft_series.md) and [roles and permissions](concepts/roles-and-permissions.md) state it.
* **Update**: the pair free-time read answers the shared intervals and each player's blocked intervals, as the series read does, sent private; the draft board says whether each player entered any availability and when he last changed it, and carries the round window. [Scheduling and availability](concepts/scheduling-and-availability.md) and [GNL season](concepts/gnl-season.md) state it.
* **Add**: [A season ends on the admin's close](decisions/season-ends-on-close.md). An event whose teams are drafted is finished by the close alone; `POST /events/{id}/finish` stamps `closed_at` on every event and `POST /events/{id}/reopen` clears it and deletes the awards; the GNL phase reads `complete` once closed and `overdue` past the end date; [GNL season](concepts/gnl-season.md), [the events module](concepts/events-module.md), [event](data/tables/event.md) and [event_award](data/tables/event_award.md) state it.
* **Update**: [what a read costs](api/overview.md#what-a-read-costs) states that a read a consumer's page calls builds each statement once, with bound parameters.

## 2026-09-29

* **Update**: the GNL payload snapshot is gone; [the events module](concepts/events-module.md) and [consumers](api/consumers.md) name `tests/test_event_season_parity.py` as the test that pins the GNL fields.

## 2026-09-28

* **Update**: [egress_ledger](data/tables/egress_ledger.md) gains `db_bytes`, the bytes each route's database connections received, measured on the socket; the [egress monitor](api/jobs.md#the-egress-monitor) sums it per day and no longer estimates bytes from rows.

## 2026-09-27

* **Add**: `GET /users/{user_id}/seasons` and `GET /users/{user_id}/series?event_id=` answer a player's seasons and GNL series from his side, computed in SQL, cached settled; [response shapes](api/response-shapes.md), [edge cache](concepts/edge-cache.md) and [consumers](api/consumers.md) state them.
* **Update**: `GET /stats/career/{user_id}` answers the row the career list holds for that user id, and 404 only when the list holds none.
* **Update**: [Response shapes](api/response-shapes.md) and [model families](data/model-families.md): every relationship of the user, team, series, draft, fantasy team, bet and season tables and of the link rows refuses an on-the-spot load (`raise_on_sql`); the embedded player summary drops `gnl_stats` and serves `record` alone.
* **Update**: [Response shapes](api/response-shapes.md) gains the fantasy rows: a fantasy team's captain and drafted players are player summaries with the record of its season; the team and the bet each answer through one read, `FantasyTeamService.get` and `FantasyBetService.get`, and `POST /fantasy-team` and `POST`, `PUT /fantasy-bet` build their answer once.
* **Update**: [Response shapes](api/response-shapes.md) gains the team and season rows: a team inside another answer is `TeamSummaryPublic` and a season `SeasonSummaryPublic`; the event team reads and writes answer `TeamRosterPublic`, one event's roster, through `roster_loads`; the league team reads and writes answer `TeamPublic`.
* **Add**: [Response shapes](api/response-shapes.md). A player inside another answer is `UserSummaryPublic`, whose `record` is the one of the read's event and whose `gnl_stats` holds that one entry; the series, draft and bet writes answer through their single read.

## 2026-09-26

* **Add**: the local dev login, `GET /dev/players` and `POST /dev/login` behind `DEV_LOGIN=1`, signs in as any player with a Discord id as a member, guest or admin, and admits only the admin token's session; the authentication page and the local runbook state it.
* **Update**: an admin who captains carries the `seats` list, so `/me` names that admin's teams and each season's `captain` flag; a view-as request drops the admin's own seats.
* **Update**: the ladder summary `race_mmrs` and `main_race` is read in SQL, one row per player and race, one statement per answer; no read loads the raw `w3cstats` rows for it.
* **Update**: `w3c_ladder_matches` gains an index on (`user_id`, `race`, `start_time`), the seek of `mmr_at`.
* **Update**: `current_w3c_season` anchors the live MMR window in the W3Champions, settings and ladder concepts; the Vercel crons, the load-all-seasons reads and the `Field(exclude=True)` pattern state the current code.
* **Update**: no user answer carries the raw `w3c_stats` rows; the ladder summary `race_mmrs` and `main_race` replaces them, and the bet and draft series reads no longer load them.
* **Update**: `PUT /koth/nights/{id}/bounds` saves while a series is on the table; the two rows of that series keep their bracket until it ends, then the cut takes them by the bounds as they stand.
* **Update**: tonight is the newest published KOTH night with no `closed_at` that started less than 24 hours ago, whatever its signup flag; `POST /koth/nights` closes an expired night first and answers 409 while another night is open; the signup doors that name no night answer "Signups are closed" while tonight's signups are off.
* **Update**: a KOTH withdraw goes through while the night is tonight, and a row that leaves forfeits: its series on the table, or as a king a new series to the first free player in line; the board's played rows carry `forfeit`.
* **Update**: `GET /events` answers `X-Total-Count`, the count of every event its filters keep, so a client pages it with `limit` and `offset`.
* **Update**: the live MMR window is the current and the previous W3Champions season; user payloads carry the ladder summary (`race_mmrs`, `main_race`), list reads load only the window's `w3cstats` rows, a roster of an event that is over carries `mmr_entered`, and the Discord series card reads the summary.
* **Add**: [Edge cache](concepts/edge-cache.md). Every cached open read uses one of three timer classes, live, running or settled; an event read is settled once the event is finished; the entrants, stage series, stage standings, achievements and an anonymous event read are cached; a player read is running.
* **Update**: a series row of a finished event carries the MMR of the time from the ladder, bounded to the event's W3Champions seasons; the MMR on a date takes a season bound; only a running event reads the current W3Champions season.
* **Update**: `monitor_state` holds a `vercel` row. With `VERCEL_USAGE_TOKEN` and `VERCEL_TEAM_ID` set, the egress monitor reads the Vercel usage over a rolling 30 days, shows it in the digest, and alerts once when a meter reaches 80% or the token is rejected.
* **Update**: `monitor_state` holds a `db_size` row. The egress monitor reads the database size on the server after each run, shows it in the digest, and alerts once when it passes 90% of the cap.
* **Add**: `monitor_state`. The egress snapshot levels the billing cycle after each run and posts Discord embeds: an alert when the cycle is on track to pass the cap or the run fails, a silent recovery when it clears, and a silent daily digest, each linking to the usage dashboards.
* **Add**: `egress_snapshot` and `egress_statement`. A daily job copies pg_stat_statements into the database and answers the rows and estimated egress since the run before, per statement, role and nesting level; `GET /jobs/egress-snapshots` lists the windows.
* **Update**: an anonymous `GET /events` carries a public cache header; an admin's bearer never reaches the edge.
* **Update**: `discordTag` and `discordId` leave every user answer but a logged-in `GET /users/{key}` and an admin's `GET /users` and `POST /users/search`, and `discord_id` leaves the cast answer; an anonymous `GET /users/{key}` carries a public cache header.

## 2026-09-25

* **Update**: the career list derives and pages in SQL; the career player read carries a public cache header.
* **Update**: the career rating uses one integer weighted sum before truncation.

## 2026-09-24

* **Add**: `link_prompt`. Only a tag Battle.net verified joins an earlier player to a login unasked; a weaker hint is a suggestion the login answers once. A claim joins at once, unverified, and a verify takes a tag another login holds unverified.
* **Update**: `users` holds no battle tag. `User.battleTag` reads the active tag row, null with none, and the workbook import finds a person with no tag by name.
* **Update**: the member signup takes a row only when no other login holds it; a tag another login holds, and a row matched only by Discord name, answer 409.
* **Update**: the users table states how a row is made: each way in, the key it looks a player up by, that a login makes no row, and the stand-in values a row with no known tag or Discord id carries.

## 2026-09-23

* **Fix**: the guild role, member or guest, is kept per process for one minute; the authentication page said nothing about membership was cached.
* **Update**: the layering convention and the model families state the measured reasons for sync handlers and for validating response models.

* **Update**: the deprecated `/seasons`, unscoped `/teams`, season-named team, series and fantasy aliases are removed; `GET /teams/{team_id}/image` stays, deprecated.
* **Update**: a helper that builds on a guard is an `Annotated` dependency, and `is_admin` in `app/core/security.py` is the one admin test.

## 2026-09-20

* **Update**: a KOTH night is paired by hand and generate refuses a `koth` stage; one signup rule holds at every door, an unrated signup stands unplaced, and the entrant seed is the line of its bracket.
* **Update**: an admin runs a KOTH night live through seven writes that each answer one board read, and the crown of a bracket is stored on `event_division.king_entrant_id`.
* **Update**: a round row of the player series read names the stage it sits in, as `stage_id` and `stage_name`.
* **Update**: the series free-time read answers each player's own blocked ranges beside the shared ones, as `blocked1` and `blocked2`.
* **Update**: the event roster read carries `out_rounds`, the rounds of the event each player sits out, on their season stats.

## 2026-09-19

* **Update**: one read answers every figure of a fixture's draft board, and a second read answers the meetings of one pairing; both carry a private cache header.
* **Update**: a fixture's draft names who wrote and who last changed each pairing, keeps a Ready mark and a seen stamp per team, counts against `series_per_round`, and publishes a pairing that replaces an open series.
* **Update**: a player checks in early where the event allows it, a round ends at midnight in the zone the event names, one write answers every round that has not ended, and a round nobody answered reads blocked out where the player's blocks cover it.
* **Update**: one rule says who acts on a series: the player a side names, a captain of the team that fields it, the roster of a side that names no player, and an admin for either side, on the player routes too.
* **Update**: a captain reads the hours two players share across a round before a series names them.
* **Update**: a replay moves to another game of its series, swapping with the replay that game holds.
* **Update**: a stage series row carries the rating of each side on the race it plays, and the team logo rides the ladder, veto board, fantasy breakdown and player history payloads.
* **Update**: the event settings for early check-in, the round end zone and the seasons the games rule counts over, and the stage setting for the largest MMR difference a captain draft pairs inside.

## 2026-09-16

* **Update**: a finished event reads `signups_open` false and refuses a signup; the withdraw takes a race; entrant counts are of players; a sized division counts its hand placements; replacing the divisions clears them off the series and matches; the payloads carry `league_name`.
* **Update**: every old `/koth/*` route is deprecated in the OpenAPI document; the live KOTH routes are the night open and close and the Twitch signup.

## 2026-09-15

* **Update**: teams belong to one league; canonical team identity routes are league-scoped, event roster and series routes are event-scoped, and the season-named forms remain deprecated aliases during migration.
* **Update**: `/events` creates and fully reads GNL runs, exposes their management subresources, and searches events; `/seasons` remains as an OpenAPI-deprecated compatibility surface.
* **Update**: KOTH states the closed stamp, one seat per player per bracket and the withdraw rule; the events module phase reads the closed stamp and keeps a scored chain running.

## 2026-09-14

* **Update**: a tag vocabulary per area, enforced by the test; `resource` and `stale_after` where they apply; the table concepts are stamped `verified` by `process:test_okf`; `# Examples` on the session answer, the error envelope, the paged list and the result report; a Start here by question guide that doubles as the benchmark; `just okf-drift`, `just okf-verify`.
* **Update**: a pass with two third-party OKF validators: the descriptions YAML misread are quoted, every concept bound to a file or a vendor carries `resource`, the runbooks carry `stale_after`, the root index carries the overview's own description, and the bundle test now checks the index lines, the tags list and unquoted values.
* **Update**: one Data Model concept per table under `data/tables/`, each listing every column with its meaning, keys and joins; `data/tables.md` becomes `data/tables/index.md`; `tests/test_okf.py` pins the columns to the concepts; the events module gains the admin's path from a new league to a finished event; the model families, GNL season and fantasy pages are corrected where they named a column the schema does not hold.
* **Update**: the events module page gains the phase rungs, the third-place rule, the previous-stage seeding guard, the drafted-teams signup rule and the check-in button rule; series reporting names the veto board's sides; the check-in hint module is renamed in scheduling and availability; KOTH names the old routes' id check.
* **Creation**: Established the bundle: conventions, concepts, data, api, runbooks, decisions and pitfalls, written from the code on `main`, the repository documents, and the maintainers' recorded decisions. Every concept is `generated` by an agent and carries no `verified` entry yet.

- 2026-09-26: Historical KOTH imports preserve unresolved identities, unavailable outcomes, source divisions and event video links.
