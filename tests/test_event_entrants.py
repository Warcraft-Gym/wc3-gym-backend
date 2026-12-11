"""Signing up to an event, withdrawing, checking in and the eligibility warnings.

A warning never refuses a signup: the entrant row carries it and an admin
decides. An event that drafts its teams keeps its own signup route, so it
refuses here and names it.
"""

from collections.abc import Callable
from typing import Any

import pytest
from httpx2 import Client, Response

from app.core.db import Session
from app.models.enums import EntrantKind, EventKind, Race, SignupPolicy
from app.models.relationships import DBTeamSeasonCaptain
from app.models.types import utcnow
from app.models.w3c_stats import W3CStats
from tests.seed import verify_all
from tests.test_events import add_event, set_fields

type Member = Callable[..., dict[str, str]]


def entrants(client: Client, event_id: int) -> list[dict[str, Any]]:
    response = client.get(f"/events/{event_id}/entrants")
    assert response.status_code == 200, response.text
    return response.json()


def sign_up(
    client: Client,
    event_id: int,
    headers: dict[str, str] | None = None,
    verify: bool = True,
    **body: str | int,
) -> Response:
    """A self signup; the players hold verified tags, as a cup entry needs,
    unless the test is about verification."""
    if verify:
        verify_all()
    return client.post(
        f"/events/{event_id}/entrants", json={"race": "HU"} | body, headers=headers
    )


def test_a_member_signs_up_checks_in_and_withdraws(
    client: Client, seeded: dict[str, Any], member: Member
) -> None:
    """The row carries the player through UserPublic and keeps its stamps."""
    event = add_event(kind=EventKind.cup)
    headers = member("1")

    created = sign_up(client, event, headers)
    assert created.status_code == 201, created.text
    assert created.json()["user"]["battleTag"] == "P1#1111"
    assert created.json()["race"] == "HU"
    assert created.json()["channel"] == "web"
    assert created.json()["warnings"] == []
    entrant_id = created.json()["id"]

    checked = client.post(
        f"/events/{event}/entrants/{entrant_id}/checkin", headers=headers
    )
    assert checked.status_code == 200, checked.text
    assert checked.json()["checked_in_at"] is not None

    assert (
        client.delete(f"/events/{event}/entrants/me", headers=headers).status_code
        == 204
    )
    # a cup not drawn yet forgets the row
    assert entrants(client, event) == []
    assert client.get(f"/events/{event}").json()["entrant_count"] == 0


def test_a_withdrawn_player_signs_up_again_on_the_same_row(
    client: Client, seeded: dict[str, Any], member: Member
) -> None:
    """One entrant is one row, so a return signup reopens the one left behind."""
    event = add_event(kind=EventKind.signup, league_id=seeded["league_id"])
    headers = member("1")
    assert sign_up(client, event, headers).status_code == 201
    client.delete(f"/events/{event}/entrants/me", headers=headers)
    assert entrants(client, event)[0]["withdrawn_at"] is not None

    again = sign_up(client, event, headers, race="OC")

    assert again.status_code == 201, again.text
    assert again.json()["withdrawn_at"] is None
    assert again.json()["race"] == "OC"
    assert len(entrants(client, event)) == 1


def test_an_anyone_event_takes_a_battle_tag_with_no_session(client: Client) -> None:
    """A KOTH-style signup: the battle tag finds or makes the player row."""
    event = add_event(kind=EventKind.koth, signup_policy=SignupPolicy.anyone)

    created = sign_up(client, event, battle_tag="Newcomer#9999", race="NE")

    assert created.status_code == 201, created.text
    assert created.json()["user"]["battleTag"] == "Newcomer#9999"
    assert created.json()["user"]["name"] == "Newcomer"
    assert client.get("/users/Newcomer%239999").status_code == 200
    # The same tag finds the row it made rather than a second one
    assert sign_up(client, event, battle_tag="newcomer#9999").status_code == 400


def test_a_members_event_refuses_a_caller_with_no_session(client: Client) -> None:
    event = add_event(kind=EventKind.cup)

    assert sign_up(client, event).status_code == 401


def test_a_captain_enters_the_team_and_another_member_may_not(
    client: Client, seeded: dict[str, Any], member: Member
) -> None:
    event = add_event(kind=EventKind.signup, league_id=seeded["league_id"])
    cup = add_event(kind=EventKind.cup, league_id=seeded["league_id"], name="Team Cup")
    with Session.begin() as session:
        session.add(
            DBTeamSeasonCaptain(
                user_id=seeded["player_ids"][0],
                team_id=seeded["team_a_id"],
                season_id=seeded["season_id"],
            )
        )

    created = sign_up(client, event, member("1"), team_id=seeded["team_a_id"])

    assert created.status_code == 201, created.text
    assert created.json()["team"]["name"] == "Alpha"
    assert created.json()["user"] is None
    refused = sign_up(client, event, member("2"), team_id=seeded["team_b_id"])
    assert refused.status_code == 403
    assert refused.json() == {"error": "Only a captain of the team enters it"}
    # a cup enters the teams made for it, and refuses a league team
    league_team = sign_up(client, cup, member("1"), team_id=seeded["team_a_id"])
    assert league_team.status_code == 400
    assert league_team.json() == {
        "error": "A cup enters the teams made for it, not a league team"
    }


def test_the_signup_refuses_when_it_is_closed_full_or_already_taken(
    client: Client, seeded: dict[str, Any], member: Member
) -> None:
    """A sign-up list keeps no waiting list: a full one refuses and says so.
    A full cup takes the signup onto its waitlist instead."""
    event = add_event(kind=EventKind.signup, entrant_cap=1)
    assert sign_up(client, event, member("1")).status_code == 201

    full = sign_up(client, event, member("2"))
    assert full.status_code == 400
    assert full.json() == {"error": "The event is full at 1 entrants"}
    twice = sign_up(client, event, member("1"))
    assert twice.json() == {"error": "This entrant is already signed up"}

    cup = add_event(kind=EventKind.cup, entrant_cap=1, name="Full Cup")
    assert sign_up(client, cup, member("1")).status_code == 201
    waits = sign_up(client, cup, member("2"))
    assert waits.status_code == 201, waits.text
    assert waits.json()["waitlisted_at"] is not None
    again = sign_up(client, cup, member("2"))
    assert again.json() == {"error": "This entrant is on the waitlist already"}

    set_fields(event, signups_open=False)
    closed = sign_up(client, event, member("3"))
    assert closed.status_code == 400
    assert closed.json() == {"error": "Signups are closed for this event"}


def test_the_entrant_row_warns_on_games_rating_and_a_ban(
    client: Client,
    seeded: dict[str, Any],
    member: Member,
    auth_headers: dict[str, str],
) -> None:
    """Three warnings, and none of them refuses the signup."""
    event = add_event(kind=EventKind.cup, min_games=50, mmr_max=1800)
    player = seeded["player_ids"][0]
    with Session.begin() as session:
        session.add(
            W3CStats(user_id=player, race=Race.HU, wc3_season=22, games=10, mmr=2000)
        )
    assert client.put(f"/users/{player}/ban", headers=auth_headers).status_code == 204

    created = sign_up(client, event, member("1"))

    assert created.status_code == 201, created.text
    assert created.json()["mmr"] == 2000
    assert created.json()["warnings"] == [
        "under_min_games",
        "over_mmr_max",
        "banned",
    ]
    assert (
        client.delete(f"/users/{player}/ban", headers=auth_headers).status_code == 204
    )
    assert entrants(client, event)[0]["warnings"] == [
        "under_min_games",
        "over_mmr_max",
    ]
    assert client.put("/users/404/ban", headers=auth_headers).status_code == 404
    assert client.put(f"/users/{player}/ban").status_code == 401


def test_the_rating_walks_back_to_the_newest_season_the_race_played(
    client: Client, seeded: dict[str, Any], member: Member
) -> None:
    """A season the player sat out carries no rating, so the read walks back.

    One season back and no further: a rating older than the current W3C season
    and the one before it is not the player's current one.
    """
    event = add_event(kind=EventKind.cup)
    player = seeded["player_ids"][0]
    with Session.begin() as session:
        session.add_all(
            [
                W3CStats(
                    user_id=player, race=Race.HU, wc3_season=21, games=80, mmr=1700
                ),
                W3CStats(
                    user_id=player, race=Race.NE, wc3_season=22, games=40, mmr=1500
                ),
            ]
        )

    created = sign_up(client, event, member("1"))

    assert created.status_code == 201, created.text
    assert created.json()["mmr"] == 1700

    with Session.begin() as session:
        session.add(
            W3CStats(user_id=player, race=Race.NE, wc3_season=23, games=40, mmr=1500)
        )
    # Season 21 now sits two seasons behind the season the app is on
    assert entrants(client, event)[0]["mmr"] is None


def test_a_rating_older_than_the_window_is_not_read_at_all(
    client: Client, seeded: dict[str, Any], member: Member
) -> None:
    """The window hangs on the season the app is on, not on the player's own rows.

    A player who last played eight seasons ago carries no current rating, so
    the entrant row reads none of it.
    """
    event = add_event(kind=EventKind.cup)
    lapsed, current = seeded["player_ids"][0], seeded["player_ids"][1]
    with Session.begin() as session:
        session.add_all(
            [
                W3CStats(
                    user_id=lapsed, race=Race.HU, wc3_season=15, games=80, mmr=1900
                ),
                W3CStats(
                    user_id=current, race=Race.HU, wc3_season=23, games=80, mmr=1500
                ),
            ]
        )

    assert sign_up(client, event, member("1")).status_code == 201
    assert sign_up(client, event, member("2")).status_code == 201

    rows = {row["user"]["battleTag"]: row["mmr"] for row in entrants(client, event)}
    assert rows == {"P1#1111": None, "P2#2222": 1500}


def test_an_event_that_drafts_its_teams_takes_no_direct_signup(
    client: Client, seeded: dict[str, Any], member: Member
) -> None:
    """The entrant kind refuses it, not the kind of the event: a GNL season
    drafts its teams, so its players sign up on its season page."""
    event = add_event(kind=EventKind.gnl, entrant_kind=EntrantKind.drafted_teams)

    refused = sign_up(client, event, member("1"))

    assert refused.status_code == 400
    assert refused.json() == {
        "error": "This event drafts its teams, so it takes no direct signup"
    }
    # A cup of the same kind takes its entrants, because it drafts none
    assert sign_up(client, add_event(name="Cup"), member("1")).status_code == 201


def test_an_admin_enters_and_removes_any_player(
    client: Client, seeded: dict[str, Any], auth_headers: dict[str, str]
) -> None:
    """An admin enters after signups close, and the removal deletes the row."""
    event = add_event(kind=EventKind.cup, signups_open=False)
    player = seeded["player_ids"][1]

    created = client.post(
        f"/events/{event}/entrants/admin",
        json={"user_id": player, "race": "OC", "channel": "bot"},
        headers=auth_headers,
    )

    assert created.status_code == 201, created.text
    assert created.json()["user"]["battleTag"] == "P2#2222"
    assert created.json()["channel"] == "bot"
    entrant_id = created.json()["id"]
    checked = client.post(
        f"/events/{event}/entrants/{entrant_id}/checkin", headers=auth_headers
    )
    assert checked.status_code == 200, checked.text
    assert checked.json()["checked_in_at"] is not None

    nameless = client.post(
        f"/events/{event}/entrants/admin", json={"race": "HU"}, headers=auth_headers
    )
    assert nameless.status_code == 400
    assert nameless.json() == {"error": "Name a user_id, a battle_tag or a team_id"}
    assert client.delete(f"/events/{event}/entrants/{entrant_id}").status_code == 401
    removed = client.delete(
        f"/events/{event}/entrants/{entrant_id}", headers=auth_headers
    )
    assert removed.status_code == 204
    assert entrants(client, event) == []


def test_a_member_checks_in_nobody_else_and_withdraws_nothing_twice(
    client: Client, seeded: dict[str, Any], member: Member, auth_headers: dict[str, str]
) -> None:
    event = add_event(kind=EventKind.cup)
    created = client.post(
        f"/events/{event}/entrants/admin",
        json={"user_id": seeded["player_ids"][0], "race": "HU"},
        headers=auth_headers,
    )
    entrant_id = created.json()["id"]

    refused = client.post(
        f"/events/{event}/entrants/{entrant_id}/checkin", headers=member("2")
    )

    assert refused.status_code == 403
    assert refused.json() == {"error": "Check in your own signup"}
    gone = client.delete(f"/events/{event}/entrants/me", headers=member("2"))
    assert gone.status_code == 404
    assert gone.json() == {"error": "No signup to withdraw"}
    unknown = client.post(f"/events/{event}/entrants/404/checkin", headers=auth_headers)
    assert unknown.json() == {"error": "Entrant not found by id: 404"}


def test_a_team_enters_on_no_race_and_carries_its_note(
    client: Client, seeded: dict[str, Any], member: Member
) -> None:
    """A team fields the races of its roster, so its row names none of them."""
    event = add_event(kind=EventKind.signup, league_id=seeded["league_id"])
    with Session.begin() as session:
        session.add(
            DBTeamSeasonCaptain(
                user_id=seeded["player_ids"][0],
                team_id=seeded["team_a_id"],
                season_id=seeded["season_id"],
            )
        )

    created = client.post(
        f"/events/{event}/entrants",
        json={"team_id": seeded["team_a_id"], "note": "Late game macro"},
        headers=member("1"),
    )

    assert created.status_code == 201, created.text
    assert created.json()["race"] is None
    assert created.json()["note"] == "Late game macro"
    assert entrants(client, event)[0]["note"] == "Late game macro"


def test_a_player_names_the_race_they_sign_up_on(
    client: Client, seeded: dict[str, Any], member: Member
) -> None:
    """One player plays one race, so a player row without one is refused."""
    event = add_event(kind=EventKind.cup)
    verify_all()

    refused = client.post(
        f"/events/{event}/entrants",
        json={"note": "Creep routes"},
        headers=member("1"),
    )

    assert refused.status_code == 400, refused.text
    assert refused.json() == {"error": "Name the race you sign up on"}
    entered = sign_up(client, event, member("1"), note="Creep routes")
    assert entered.status_code == 201, entered.text
    assert (entered.json()["race"], entered.json()["note"]) == ("HU", "Creep routes")


def test_a_finished_event_shuts_its_signups(
    client: Client, seeded: dict[str, Any], member: Member
) -> None:
    """The stored flag stays true; the read answers false and the write refuses."""
    event = add_event(kind=EventKind.cup, signups_open=True, closed_at=utcnow())

    assert client.get(f"/events/{event}").json()["signups_open"] is False
    refused = sign_up(client, event, member("1"))
    assert refused.status_code == 400
    assert refused.json() == {"error": "Signups are closed for this event"}


def test_a_draft_takes_no_signups_until_it_is_published(
    client: Client,
    seeded: dict[str, Any],
    member: Member,
    auth_headers: dict[str, str],
) -> None:
    """The stored flag stays true; a draft reads closed and refuses, and
    publishing it opens the sign-ups."""
    event = add_event(kind=EventKind.cup, signups_open=True, published=False)

    read = client.get(f"/events/{event}", headers=auth_headers)
    assert read.status_code == 200, read.text
    assert read.json()["signups_open"] is False
    refused = sign_up(client, event, member("1"))
    assert refused.status_code == 400
    assert refused.json() == {"error": "Signups are closed for this event"}

    published = client.put(
        f"/events/{event}", json={"published": True}, headers=auth_headers
    )
    assert published.status_code == 200, published.text
    assert published.json()["signups_open"] is True
    entered = sign_up(client, event, member("1"))
    assert entered.status_code == 201, entered.text


def test_a_withdraw_names_one_race_and_the_count_is_of_players(
    client: Client, seeded: dict[str, Any], member: Member
) -> None:
    """Two races of one player are one entrant; a race withdraws its own row."""
    event = add_event(kind=EventKind.cup, multi_entry=True)
    headers = member("1")
    assert sign_up(client, event, headers, race="HU").status_code == 201
    assert sign_up(client, event, headers, race="OC").status_code == 201
    assert client.get(f"/events/{event}").json()["entrant_count"] == 1

    gone = client.delete(f"/events/{event}/entrants/me?race=HU", headers=headers)

    assert gone.status_code == 204, gone.text
    rows = {row["race"]: row["withdrawn_at"] for row in entrants(client, event)}
    assert "HU" not in rows
    assert rows["OC"] is None
    assert client.get(f"/events/{event}").json()["entrant_count"] == 1


def test_the_games_warning_counts_only_the_seasons_the_window_names(
    client: Client, seeded: dict[str, Any], member: Member
) -> None:
    """min_games alone counts the live window, the current W3C season and the
    one before it; min_games_seasons=1 narrows it to the current season, so the
    same player falls under the rule. A longer span still reads the window."""
    player = seeded["player_ids"][0]
    with Session.begin() as session:
        session.add_all(
            W3CStats(user_id=player, race=Race.HU, wc3_season=wc3, games=10, mmr=1500)
            for wc3 in (20, 21, 22)
        )
    event = add_event(kind=EventKind.cup, min_games=15)
    assert sign_up(client, event, member("1")).status_code == 201
    assert entrants(client, event)[0]["warnings"] == []

    set_fields(event, min_games_seasons=1)
    assert entrants(client, event)[0]["warnings"] == ["under_min_games"]

    set_fields(event, min_games_seasons=3)
    assert entrants(client, event)[0]["warnings"] == []


def eligible_cup(**fields: Any) -> int:  # noqa: ANN401
    """A cup that refuses a signup outside its bounds."""
    return add_event(kind=EventKind.cup, eligibility_required=True, **fields)


def rate(user_id: int, mmr: int, games: int = 40, race: Race = Race.HU) -> None:
    with Session.begin() as session:
        session.add(
            W3CStats(user_id=user_id, race=race, wc3_season=22, games=games, mmr=mmr)
        )


def no_refresh(monkeypatch: pytest.MonkeyPatch) -> list[tuple[int, str]]:
    """Record the W3Champions asks a signup makes, and make none."""
    from app.services import events

    asked: list[tuple[int, str]] = []
    monkeypatch.setattr(
        events,
        "refresh_rating",
        lambda user_id, tag, *rest: asked.append((user_id, tag)),
    )
    return asked


def test_an_eligible_cup_takes_a_player_rated_inside_its_bounds(
    client: Client,
    seeded: dict[str, Any],
    member: Member,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked = no_refresh(monkeypatch)
    event = eligible_cup(mmr_min=1400, mmr_max=1800, min_games=20)
    player = seeded["player_ids"][0]
    rate(player, 1600)

    created = sign_up(client, event, member("1"))

    assert created.status_code == 201, created.text
    assert created.json()["warnings"] == []
    # the rating of the day was asked for once, for that player
    assert [user_id for user_id, _ in asked] == [player]


def test_an_eligible_cup_refuses_each_rule_it_names(
    client: Client,
    seeded: dict[str, Any],
    member: Member,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    no_refresh(monkeypatch)
    player = seeded["player_ids"][0]
    headers = member("1")

    unrated = sign_up(client, eligible_cup(name="Unrated"), headers)
    assert unrated.status_code == 400
    assert "no rating" in unrated.json()["error"]

    rate(player, 1300, games=10)
    low = sign_up(client, eligible_cup(name="Low", mmr_min=1400), headers)
    assert low.status_code == 400
    assert "rated 1300 on Human" in low.json()["error"]
    high = sign_up(client, eligible_cup(name="High", mmr_max=1200), headers)
    assert high.status_code == 400
    games = sign_up(client, eligible_cup(name="Games", min_games=20), headers)
    assert games.status_code == 400
    assert "10 games on Human" in games.json()["error"]


def link_battle_net(user_id: int) -> None:
    """The player's active battle tag, verified through Battle.net."""
    from app.services.battle_tags import active_row

    with Session.begin() as session:
        row = active_row(session, user_id)
        assert row is not None
        row.bnet_account_id = f"acc-{user_id}"


def test_a_cup_that_takes_verified_players_refuses_an_unverified_tag(
    client: Client,
    seeded: dict[str, Any],
    member: Member,
    auth_headers: dict[str, str],
) -> None:
    """Verification is its own rule: it holds with the rating check off, by
    self signup and by hand, and a verified tag enters."""
    first, second = seeded["player_ids"][:2]
    event = add_event(kind=EventKind.cup, bnet_required=True)

    refused = sign_up(client, event, member("1"), verify=False)
    by_hand = client.post(
        f"/events/{event}/entrants/admin",
        json={"user_id": second, "race": "HU"},
        headers=auth_headers,
    )

    assert refused.status_code == 400
    assert "Verify your battle tag with Battle.net" in refused.json()["error"]
    assert by_hand.status_code == 400
    assert "verified with Battle.net" in by_hand.json()["error"]
    link_battle_net(first)
    assert sign_up(client, event, member("1"), verify=False).status_code == 201


def test_a_players_own_cup_entry_needs_a_verified_tag(
    client: Client,
    seeded: dict[str, Any],
    member: Member,
    auth_headers: dict[str, str],
) -> None:
    """Any cup, whatever its rules: the player's own signup needs a tag
    Battle.net verified, a hand-add does not, and verifying lets them in."""
    first, second = seeded["player_ids"][:2]
    event = add_event(kind=EventKind.cup)

    refused = sign_up(client, event, member("1"), verify=False)
    by_hand = client.post(
        f"/events/{event}/entrants/admin",
        json={"user_id": second, "race": "HU"},
        headers=auth_headers,
    )

    assert refused.status_code == 400
    assert "Verify your battle tag with Battle.net" in refused.json()["error"]
    assert by_hand.status_code == 201, by_hand.text
    link_battle_net(first)
    assert sign_up(client, event, member("1"), verify=False).status_code == 201


def test_a_koth_night_takes_an_unverified_player(
    client: Client, seeded: dict[str, Any], member: Member
) -> None:
    event = add_event(kind=EventKind.koth)

    taken = sign_up(client, event, member("1"), verify=False)

    assert taken.status_code == 201, taken.text


def test_turning_verification_on_marks_the_players_already_in(
    client: Client,
    seeded: dict[str, Any],
    member: Member,
    auth_headers: dict[str, str],
) -> None:
    """A tightened rule removes nobody: the row carries not_verified until the
    player verifies."""
    player = seeded["player_ids"][0]
    event = add_event(kind=EventKind.cup)
    added = client.post(
        f"/events/{event}/entrants/admin",
        json={"user_id": player, "race": "HU"},
        headers=auth_headers,
    )
    assert added.status_code == 201, added.text

    switched = client.put(
        f"/events/{event}", json={"bnet_required": True}, headers=auth_headers
    )

    assert switched.status_code == 200, switched.text
    rows = client.get(f"/events/{event}/entrants", headers=auth_headers).json()
    assert [row["warnings"] for row in rows] == [["not_verified"]]
    link_battle_net(player)
    rows = client.get(f"/events/{event}/entrants", headers=auth_headers).json()
    assert [row["warnings"] for row in rows] == [[]]


def test_a_members_cup_takes_no_hand_added_player_without_a_discord_login(
    client: Client, seeded: dict[str, Any], auth_headers: dict[str, str]
) -> None:
    """A new battle tag would make a person who cannot check in or report, so
    the cup refuses it and writes no player."""
    from sqlmodel import select

    from app.models.user import User

    event = add_event(kind=EventKind.cup)

    refused = client.post(
        f"/events/{event}/entrants/admin",
        json={"battle_tag": "Nobody#1234", "race": "HU"},
        headers=auth_headers,
    )
    taken = client.post(
        f"/events/{event}/entrants/admin",
        json={"user_id": seeded["player_ids"][0], "race": "HU"},
        headers=auth_headers,
    )

    assert refused.status_code == 400
    assert "no Discord login" in refused.json()["error"]
    assert taken.status_code == 201, taken.text
    with Session() as session:
        assert (
            session.scalars(select(User).where(User.name == "Nobody")).first() is None
        )


def test_a_hand_added_player_is_held_to_the_same_rules(
    client: Client,
    seeded: dict[str, Any],
    auth_headers: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    no_refresh(monkeypatch)
    event = eligible_cup(mmr_min=1400)
    player = seeded["player_ids"][0]
    rate(player, 1300)

    refused = client.post(
        f"/events/{event}/entrants/admin",
        json={"user_id": player, "race": "HU"},
        headers=auth_headers,
    )
    assert refused.status_code == 400
    assert "rated 1300" in refused.json()["error"]


def test_a_cup_without_the_switch_only_warns_and_still_asks_for_the_rating(
    client: Client,
    seeded: dict[str, Any],
    member: Member,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked = no_refresh(monkeypatch)
    event = add_event(kind=EventKind.cup, mmr_min=1400)
    rate(seeded["player_ids"][0], 1300)

    created = sign_up(client, event, member("1"))

    assert created.status_code == 201, created.text
    assert created.json()["warnings"] == ["under_mmr_min"]
    # every cup asks, so its runners read a fresh rating beside the run page
    assert [user_id for user_id, _ in asked] == [seeded["player_ids"][0]]


def test_the_bounds_must_hold_together(
    client: Client, auth_headers: dict[str, str]
) -> None:
    body = {"name": "Bounds Cup", "kind": "cup", "stages": []}
    anyone = client.post(
        "/events",
        json=body | {"bnet_required": True, "signup_policy": "anyone"},
        headers=auth_headers,
    )
    assert anyone.status_code == 400
    assert "Gym members only" in anyone.json()["error"]
    # verification is its own rule, so it needs no rating check
    alone = client.post(
        "/events",
        json=body | {"name": "Verified Cup", "bnet_required": True},
        headers=auth_headers,
    )
    assert alone.status_code == 201, alone.text
    # a battle tag is enough for the rating, so anyone may sign up
    rated = client.post(
        "/events",
        json=body
        | {
            "name": "Rated Cup",
            "eligibility_required": True,
            "signup_policy": "anyone",
        },
        headers=auth_headers,
    )
    assert rated.status_code == 201, rated.text
    upside = client.post(
        "/events", json=body | {"mmr_min": 1800, "mmr_max": 1400}, headers=auth_headers
    )
    assert upside.status_code == 400


def test_a_cup_rates_a_player_on_the_races_they_have_really_played(
    client: Client,
    seeded: dict[str, Any],
    member: Member,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A rating from a handful of games on another race never stands for the
    player: the best rating among the races with enough lifetime games does."""
    no_refresh(monkeypatch)
    player = seeded["player_ids"][0]
    headers = member("1")
    # three games of Undead at 1300, a career of Night Elf at 800
    rate(player, 1300, games=3, race=Race.UD)
    rate(player, 800, games=15, race=Race.NE)
    with Session.begin() as session:
        session.add(
            W3CStats(user_id=player, race=Race.NE, wc3_season=15, games=30, mmr=900)
        )

    capped = eligible_cup(name="Capped", mmr_max=1000, race_games_min=20)
    taken = sign_up(client, capped, headers)
    assert taken.status_code == 201, taken.text
    floor = eligible_cup(name="Floor", mmr_min=1000, race_games_min=20)
    refused = sign_up(client, floor, headers)
    assert refused.status_code == 400
    # the player signs up as Human, so the refusal names the rule that picks Night Elf
    assert (
        "rated 800 on Night Elf, the best of their races with 20 games or more;"
        " this event takes players rated from 1000."
    ) in refused.json()["error"]


def test_a_cup_refuses_a_player_with_no_race_over_its_games(
    client: Client,
    seeded: dict[str, Any],
    member: Member,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    no_refresh(monkeypatch)
    rate(seeded["player_ids"][0], 1500, games=5)
    refused = sign_up(client, eligible_cup(race_games_min=20), member("1"))
    assert refused.status_code == 400
    assert "No race of P1#1111 has 20 games" in refused.json()["error"]


def test_a_players_past_seasons_are_read_once_and_kept(
    seeded: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The seasons before the window are read once; the stamp spares the next ask."""
    from app.models.user import User, UserReduced
    from app.models.w3c_stats import W3CStatsCreate
    from app.services.settings import SettingsService
    from app.services.users import UserService
    from app.services.w3c import W3CService

    asked: list[int | None] = []

    def stats(
        self: W3CService, tag: str, season_override: int | None = None
    ) -> list[W3CStatsCreate]:
        asked.append(season_override)
        return [
            W3CStatsCreate(
                wc3_season=season_override or 0, race=Race.NE, games=10, mmr=900
            )
        ]

    monkeypatch.setattr(W3CService, "current_season", lambda self: 22)
    monkeypatch.setattr(
        W3CService, "participated_seasons", lambda self, tag: [15, 18, 21, 22]
    )
    monkeypatch.setattr(W3CService, "get_player_stats", stats)
    player = seeded["player_ids"][0]
    service = UserService(settings_app_service=SettingsService())

    service.backfill_w3c_history(UserReduced(id=player, battleTag="P1#1111"))
    # the window is 22 and 21, so the history reaches 20
    assert asked == [15, 18]
    with Session.begin() as session:
        user = session.get(User, player)
        assert user is not None
        assert user.w3c_history_through == 20

    asked.clear()
    service.backfill_w3c_history(UserReduced(id=player, battleTag="P1#1111"))
    assert asked == []
