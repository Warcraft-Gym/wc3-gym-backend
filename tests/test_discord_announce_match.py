"""/announcematch: a week's GNL match announced in the channel, for a captain
or an admin, and edited on a second run."""

from typing import Any

import pytest
from httpx2 import Client
from sqlalchemy import select
from sqlmodel import col

from app.core.db import Session
from app.models.discord_post import DiscordPost
from app.models.discord_role_binding import DiscordRoleBinding
from app.models.enums import RoleKind
from app.models.relationships import DBEventRound
from app.services.commands import announce_match
from tests.discord import CHANNEL, WEBHOOK, command, signed
from tests.test_seats import _captain


def send(client: Client, payload: dict[str, Any]) -> Any:  # noqa: ANN401  # a JSON body
    body, headers = signed(payload)
    return client.post("/discord/interactions", content=body, headers=headers).json()


def announce(
    user: str, week: int = 1, team1: str = "beta", team2: str = "ALPHA"
) -> dict[str, Any]:
    return command(
        announce_match.NAME, user=user, weeknum=week, team1name=team1, team2name=team2
    )


@pytest.fixture
def captain(seeded: dict[str, Any]) -> str:
    """P1 captains Alpha this season: the Discord id the command is sent as."""
    _captain(seeded["team_a_id"], seeded["season_id"], seeded["player_ids"][0])
    return "1"


def test_a_captain_announces_the_match_and_points_the_players_to_the_app(
    client: Client,
    public_key: None,
    discord_calls: list,
    seeded: dict[str, Any],
    captain: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The team names match without case and in either order; a bound team role
    is tagged and a team without one is named; the host carries a star."""
    monkeypatch.setenv("FRONTEND_URL", "https://gnl.test/")
    with Session.begin() as session:
        session.add(
            DiscordRoleBinding(
                kind=RoleKind.team,
                season_id=seeded["season_id"],
                team_id=seeded["team_a_id"],
                discord_role="role-a",
            )
        )
        week = session.scalars(
            select(DBEventRound).where(
                col(DBEventRound.season_id) == seeded["season_id"],
                col(DBEventRound.number) == 1,
            )
        ).one()
        week.map_id = seeded["map_id"]

    assert send(client, announce(captain)) == {"ok": True}

    (post, delete) = discord_calls
    assert post[:2] == ("POST", CHANNEL)
    assert post[2] == {
        "content": "\n".join(
            [
                f"**Match ID: {seeded['match_id']}** - **Alpha vs Beta**",
                "",
                (
                    "We have our Season 1 Week 1 match-ups scheduled"
                    " (Mon 05 Jan - Sun 11 Jan) between <@&role-a> and **Beta**"
                ),
                "* indicates host",
                "",
                "STARTING MAP FOR WEEK 1 IS Concealed Hill",
                "",
                "<@1> * vs <@3>",
                "<@2> vs <@4> *",
                "",
                (
                    "Players selected for a Bo3 must contact opponents and schedule a"
                    " match (Mon 05 Jan - Sun 11 Jan). Declare your race choice. Book"
                    " your time, do the map veto and report the result with replays in"
                    " the app: [Home](<https://gnl.test/>)"
                ),
                "",
                (
                    "Matches can be scheduled anytime during the week. If a caster is"
                    " available, they will stream your match. Announce games ASAP."
                ),
                "",
                "Rules & Map Pool: [GNL Rules](<https://warcraft-gym.com/gnl/rules>)",
                "Schedule: [Week 1](<https://warcraft-gym.com/gnl/schedule/1>)",
            ]
        ),
        "allowed_mentions": {"parse": ["users", "roles"]},
    }
    assert delete[:2] == ("DELETE", f"{WEBHOOK}/messages/@original")


def test_the_announcement_carries_no_link_to_the_app_without_its_address(
    client: Client,
    public_key: None,
    discord_calls: list,
    seeded: dict[str, Any],
    captain: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FRONTEND_URL", raising=False)

    send(client, announce(captain))

    content = discord_calls[0][2]["content"]
    assert "report the result with replays in the app.\n" in content
    assert "[Home]" not in content


def test_a_second_run_edits_the_post_instead_of_posting_again(
    client: Client,
    public_key: None,
    discord_calls: list,
    seeded: dict[str, Any],
    captain: str,
) -> None:
    send(client, announce(captain))
    discord_calls.clear()

    send(client, announce(captain))

    methods = [(method, url) for method, url, _ in discord_calls]
    assert ("POST", CHANNEL) not in methods
    edit = next(
        call for call in discord_calls if call[0] == "PATCH" and "/channels/" in call[1]
    )
    assert edit[2]["content"].startswith(f"**Match ID: {seeded['match_id']}**")
    reply = next(
        call for call in discord_calls if call[1] == f"{WEBHOOK}/messages/@original"
    )
    assert reply[2]["content"].startswith(
        "Previous Message updated! https://discord.com/channels/"
    )
    with Session() as session:
        posts = session.scalars(
            select(DiscordPost).where(col(DiscordPost.kind) == announce_match.NAME)
        ).all()
    assert [(post.subject_id, post.channel_id) for post in posts] == [
        (seeded["match_id"], "chan-1")
    ]


def test_an_admin_announces_without_a_captain_seat(
    client: Client,
    public_key: None,
    discord_calls: list,
    seeded: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ADMIN_DISCORD_IDS", "2")

    send(client, announce("2"))

    assert discord_calls[0][:2] == ("POST", CHANNEL)


def test_a_player_who_is_no_captain_is_refused(
    client: Client,
    public_key: None,
    discord_calls: list,
    seeded: dict[str, Any],
) -> None:
    send(client, announce("3"))

    assert [call[:2] for call in discord_calls] == [
        ("PATCH", f"{WEBHOOK}/messages/@original")
    ]
    assert discord_calls[0][2] == {"content": announce_match.ONLY_CAPTAINS}


def test_a_match_the_week_does_not_hold_is_named(
    client: Client,
    public_key: None,
    discord_calls: list,
    seeded: dict[str, Any],
    captain: str,
) -> None:
    send(client, announce(captain, week=2))

    assert discord_calls[0][2] == {
        "content": "Match not found for week 2 between beta and ALPHA."
    }
