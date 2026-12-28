"""The rules of a season, who earns each Discord role they name, and the sync.

The guild is stood in for: `discord._session.request` answers the member list
and the member reads and records the role writes. Without DISCORD_BOT_TOKEN
nothing is called at all, and the suite fails any call a test did not stand
in for.
"""

from pathlib import Path
from typing import Any

import pytest
from httpx2 import Client

from app.core.db import Session
from app.models.base import ident
from app.models.discord_role_binding import DiscordRoleBinding
from app.models.enums import Race, RoleKind
from app.models.relationships import DBTeamSeasonCaptain, DBUserSeasonSignup
from app.models.season import Season
from app.models.settings import Settings
from app.models.user import User
from app.models.user_team_season import DBUserTeamSeason
from app.services import discord, discord_roles
from tests.seed import active
from tests.test_discord_auth import GUILD_ID, FakeResponse

MEMBERS = f"{discord.API_URL}/guilds/{GUILD_ID}/members"
LIST = f"{MEMBERS}?limit=1000&after=0"

# The guild list the bot reads: it holds bot-role, so only what sits under it is its to grant.
ROLES = [
    {"id": GUILD_ID, "name": "@everyone", "position": 0, "color": 0},
    {"id": "team-a", "name": "Team A", "position": 2, "color": 5793266},
    {"id": "bot-role", "name": "The Bot", "position": 5, "color": 0, "managed": True},
    {"id": "above-the-bot", "name": "Above", "position": 9, "color": 0},
]


def _bind(kind: RoleKind, role: str, season_id: int, team_id: int | None = None) -> int:
    with Session() as session:
        binding = DiscordRoleBinding(
            kind=kind, discord_role=role, season_id=season_id, team_id=team_id
        )
        session.add(binding)
        session.commit()
        return ident(binding)


def _user(name: str, discord_id: str) -> int:
    with Session() as session:
        user = User(
            name=name,
            battle_tags=active(f"{name}#1"),
            discordTag=name.lower() if discord_id else "",
            discordId=discord_id,
            race="HU",
        )
        session.add(user)
        session.commit()
        return ident(user)


def _roster(user_id: int, team_id: int, season_id: int) -> None:
    with Session() as session:
        session.add(
            DBUserTeamSeason(user_id=user_id, team_id=team_id, season_id=season_id)
        )
        session.commit()


def _captain(team_id: int, season_id: int, user_id: int) -> None:
    with Session() as session:
        session.add(
            DBTeamSeasonCaptain(team_id=team_id, season_id=season_id, user_id=user_id)
        )
        session.commit()


def _auto(season_id: int) -> None:
    """Turn automatic sync on for that season."""
    with Session() as session:
        session.add(Settings(key=discord_roles.AUTO_SEASON, value=str(season_id)))
        session.commit()


def _guild(
    monkeypatch: pytest.MonkeyPatch,
    roles: dict[str, list[str]],
    names: dict[str, str] | None = None,
    refuse: set[str] | None = None,
) -> list[tuple[str, str]]:
    """Answer the member list and reads with those roles, refuse the role
    writes named, and record every call."""
    calls: list[tuple[str, str]] = []
    known = names or {}

    def request(method: str, url: str, **kwargs: object) -> FakeResponse:
        calls.append((method, url))
        if url.startswith(f"{MEMBERS}?"):
            return FakeResponse(
                200,
                [
                    {
                        "user": {"id": id, "username": known.get(id, f"u{id}")},
                        "roles": held,
                    }
                    for id, held in roles.items()
                ],
            )
        if url == f"{discord.API_URL}/users/@me":
            return FakeResponse(200, {"id": "bot"})
        if url == f"{MEMBERS}/bot":
            return FakeResponse(200, {"roles": ["bot-role"]})
        if url.endswith("/roles"):
            return FakeResponse(200, ROLES)
        if method in ("PUT", "DELETE"):
            return FakeResponse(403 if url in (refuse or set()) else 204, {})
        member = url.rsplit("/", 1)[-1]
        if member not in roles:
            return FakeResponse(404, {})
        return FakeResponse(200, {"roles": roles[member]})

    monkeypatch.setenv("DISCORD_BOT_TOKEN", "a-bot-token")
    monkeypatch.setenv("DISCORD_GUILD_ID", GUILD_ID)
    monkeypatch.setattr(discord._session, "request", request)
    return calls


def _view(client: Client, headers: dict[str, str], season_id: int) -> dict[str, Any]:
    resp = client.get(f"/config/discord-roles?season_id={season_id}", headers=headers)
    assert resp.status_code == 200, resp.text
    return dict(resp.json())


def _rule(view: dict[str, Any], label: str) -> dict[str, Any]:
    return next(rule for rule in view["rules"] if rule["label"] == label)


def _names(accounts: list[dict[str, Any]]) -> list[str]:
    return [account["name"] for account in accounts]


EVERYONE = {"1": [], "2": [], "3": [], "4": []}


def test_the_view_lists_every_rule_of_the_season_bound_or_not(
    client: Client,
    monkeypatch: pytest.MonkeyPatch,
    auth_headers: dict[str, str],
    seeded: dict[str, Any],
) -> None:
    """The season role, each team of the season by name, and the fantasy role;
    a rule with no role lists who would get it."""
    _guild(monkeypatch, EVERYONE)

    view = _view(client, auth_headers, seeded["season_id"])

    assert view["season_id"] == seeded["season_id"]
    assert view["auto_season_id"] is None
    assert view["connected"] is True
    assert [
        (rule["kind"], rule["team_id"], rule["label"], rule["binding_id"])
        for rule in view["rules"]
    ] == [
        ("gnl_participant", None, "Season role", None),
        ("team", seeded["team_a_id"], "Alpha", None),
        ("team", seeded["team_b_id"], "Beta", None),
        ("fantasy", None, "Fantasy league", None),
    ]
    assert _names(_rule(view, "Season role")["add"]) == ["P1", "P2", "P3", "P4"]
    assert _names(_rule(view, "Alpha")["add"]) == ["P1", "P2"]
    # The seeded fantasy team belongs to P1
    assert _names(_rule(view, "Fantasy league")["add"]) == ["P1"]


def test_a_captain_earns_the_team_and_season_roles_and_a_signup_earns_none(
    client: Client,
    monkeypatch: pytest.MonkeyPatch,
    auth_headers: dict[str, str],
    seeded: dict[str, Any],
) -> None:
    """A captain seat counts like a roster row; a signup with no team counts for nothing."""
    captain = _user("Cap", "5")
    _captain(seeded["team_a_id"], seeded["season_id"], captain)
    hopeful = _user("Hopeful", "6")
    with Session() as session:
        session.add(
            DBUserSeasonSignup(
                user_id=hopeful, season_id=seeded["season_id"], race=Race.HU
            )
        )
        session.commit()
    _guild(monkeypatch, {**EVERYONE, "5": [], "6": []})

    view = _view(client, auth_headers, seeded["season_id"])

    assert _names(_rule(view, "Season role")["add"]) == ["Cap", "P1", "P2", "P3", "P4"]
    assert _names(_rule(view, "Alpha")["add"]) == ["Cap", "P1", "P2"]
    assert _names(_rule(view, "Beta")["add"]) == ["P3", "P4"]


def test_the_view_names_who_loses_the_role_and_who_cannot_be_reached(
    client: Client,
    monkeypatch: pytest.MonkeyPatch,
    auth_headers: dict[str, str],
    seeded: dict[str, Any],
) -> None:
    """Every holder who does not earn it loses it, a guild member with no app
    account too; an earner outside the guild or with no Discord is skipped."""
    binding = _bind(RoleKind.team, "team-a", seeded["season_id"], seeded["team_a_id"])
    unlinked = _user("Unlinked", "")
    _roster(unlinked, seeded["team_a_id"], seeded["season_id"])
    # P2 is not in the guild; P3 plays for Beta; 77 has no app account
    _guild(
        monkeypatch,
        {"1": ["team-a"], "3": ["team-a"], "4": [], "77": ["team-a"]},
        names={"77": "lurker"},
    )

    rule = _rule(_view(client, auth_headers, seeded["season_id"]), "Alpha")

    assert rule["binding_id"] == binding
    assert rule["discord_role"] == "team-a"
    assert rule["add"] == []
    assert _names(rule["keep"]) == ["P1"]
    assert rule["remove"] == [
        {
            "user_id": seeded["player_ids"][2],
            "discord_id": "3",
            "name": "P3",
            "reason": None,
        },
        {"user_id": None, "discord_id": "77", "name": "lurker", "reason": None},
    ]
    assert [(one["name"], one["reason"]) for one in rule["skipped"]] == [
        ("P2", "not_in_server"),
        ("Unlinked", "no_discord"),
    ]


def test_a_sync_applies_the_view_and_names_what_discord_refused(
    client: Client,
    monkeypatch: pytest.MonkeyPatch,
    auth_headers: dict[str, str],
    seeded: dict[str, Any],
) -> None:
    """One member list serves the sync and the view after it, which the role
    writes kept true."""
    _bind(RoleKind.team, "team-a", seeded["season_id"], seeded["team_a_id"])
    calls = _guild(
        monkeypatch,
        {"1": [], "2": [], "3": ["team-a"]},
        refuse={f"{MEMBERS}/2/roles/team-a"},
    )

    resp = client.post(
        "/config/discord-roles/sync",
        json={"season_id": seeded["season_id"]},
        headers=auth_headers,
    )

    assert resp.status_code == 200, resp.text
    assert resp.json() == {
        "applied": 2,
        "refused": [
            {
                "user_id": seeded["player_ids"][1],
                "discord_id": "2",
                "name": "P2",
                "discord_role": "team-a",
                "grant": True,
            }
        ],
    }
    assert calls == [
        ("GET", LIST),
        ("PUT", f"{MEMBERS}/1/roles/team-a"),
        ("PUT", f"{MEMBERS}/2/roles/team-a"),
        ("DELETE", f"{MEMBERS}/3/roles/team-a"),
    ]
    rule = _rule(_view(client, auth_headers, seeded["season_id"]), "Alpha")
    assert (_names(rule["add"]), rule["remove"], _names(rule["keep"])) == (
        ["P2"],
        [],
        ["P1"],
    )
    assert [call for call in calls if call[1] == LIST] == [("GET", LIST)]


def test_a_sync_of_named_rules_leaves_the_others_alone(
    client: Client,
    monkeypatch: pytest.MonkeyPatch,
    auth_headers: dict[str, str],
    seeded: dict[str, Any],
) -> None:
    team = _bind(RoleKind.team, "team-a", seeded["season_id"], seeded["team_a_id"])
    _bind(RoleKind.gnl_participant, "gnl", seeded["season_id"])
    calls = _guild(monkeypatch, {"1": [], "2": []})

    resp = client.post(
        "/config/discord-roles/sync",
        json={"season_id": seeded["season_id"], "binding_ids": [team]},
        headers=auth_headers,
    )

    assert resp.json() == {"applied": 2, "refused": []}
    assert [url for method, url in calls if method == "PUT"] == [
        f"{MEMBERS}/1/roles/team-a",
        f"{MEMBERS}/2/roles/team-a",
    ]


def test_a_role_only_another_season_names_is_left_alone(
    client: Client,
    monkeypatch: pytest.MonkeyPatch,
    auth_headers: dict[str, str],
    seeded: dict[str, Any],
) -> None:
    """Last season's role stays with its holders; this season's sync never reads it."""
    with Session() as session:
        later = Season(name="Season 2", series_per_round=2)
        session.add(later)
        session.commit()
        later_id = ident(later)
    _bind(RoleKind.team, "alpha-old", seeded["season_id"], seeded["team_a_id"])
    calls = _guild(monkeypatch, {"1": ["alpha-old"], "2": ["alpha-old"]})

    resp = client.post(
        "/config/discord-roles/sync", json={"season_id": later_id}, headers=auth_headers
    )

    assert resp.json() == {"applied": 0, "refused": []}
    assert calls == [("GET", LIST)]


def test_the_page_reads_the_member_list_once(
    client: Client,
    monkeypatch: pytest.MonkeyPatch,
    auth_headers: dict[str, str],
    seeded: dict[str, Any],
) -> None:
    """The role picker and the season view share one listing."""
    calls = _guild(monkeypatch, EVERYONE)

    client.get("/config/discord-guild-roles", headers=auth_headers)
    _view(client, auth_headers, seeded["season_id"])

    assert calls.count(("GET", LIST)) == 1


def test_a_rate_limit_is_waited_out_once(
    client: Client,
    monkeypatch: pytest.MonkeyPatch,
    auth_headers: dict[str, str],
    seeded: dict[str, Any],
) -> None:
    calls = _guild(monkeypatch, EVERYONE)
    answer = discord._session.request
    limited = [FakeResponse(429, {"retry_after": 0.25})]
    monkeypatch.setattr(
        discord._session,
        "request",
        lambda method, url, **kw: (
            limited.pop() if limited else answer(method, url, **kw)
        ),
    )
    waits: list[float] = []
    monkeypatch.setattr(discord, "sleep", waits.append)

    view = _view(client, auth_headers, seeded["season_id"])

    assert waits == [0.25]
    assert view["connected"] is True
    assert calls == [("GET", LIST)]


def test_a_guild_that_does_not_answer_is_a_502_not_an_empty_list(
    client: Client,
    monkeypatch: pytest.MonkeyPatch,
    auth_headers: dict[str, str],
    seeded: dict[str, Any],
) -> None:
    """Neither the view nor the picker reads a refusal as nobody holding a role."""
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "a-bot-token")
    monkeypatch.setenv("DISCORD_GUILD_ID", GUILD_ID)
    monkeypatch.setattr(discord, "sleep", lambda _: None)

    def request(method: str, url: str, **kwargs: object) -> FakeResponse:
        if url.endswith("/roles"):
            return FakeResponse(200, ROLES)
        if url == f"{discord.API_URL}/users/@me":
            return FakeResponse(200, {"id": "bot"})
        return FakeResponse(429, {"retry_after": 1})

    monkeypatch.setattr(discord._session, "request", request)

    view = client.get(
        f"/config/discord-roles?season_id={seeded['season_id']}", headers=auth_headers
    )
    roles = client.get("/config/discord-guild-roles", headers=auth_headers)

    assert (view.status_code, view.json()) == (502, {"error": discord.GUILD_SILENT})
    assert (roles.status_code, roles.json()) == (502, {"error": discord.GUILD_SILENT})


def test_without_a_bot_token_the_view_shows_who_earns_and_nothing_is_written(
    client: Client,
    monkeypatch: pytest.MonkeyPatch,
    auth_headers: dict[str, str],
    seeded: dict[str, Any],
) -> None:
    """The suite fails any call a test did not stand in for, so this proves none goes out."""
    monkeypatch.delenv("DISCORD_BOT_TOKEN", raising=False)
    _bind(RoleKind.team, "team-a", seeded["season_id"], seeded["team_a_id"])
    _auto(seeded["season_id"])

    view = _view(client, auth_headers, seeded["season_id"])
    resp = client.post(
        "/config/discord-roles/sync",
        json={"season_id": seeded["season_id"]},
        headers=auth_headers,
    )

    assert view["connected"] is False
    assert _names(_rule(view, "Alpha")["add"]) == ["P1", "P2"]
    assert resp.status_code == 503, resp.text
    assert discord_roles.sync_accounts([seeded["player_ids"][0]]).applied == 0


def test_a_roster_change_calls_discord_for_nothing_while_automatic_sync_is_off(
    client: Client,
    monkeypatch: pytest.MonkeyPatch,
    auth_headers: dict[str, str],
    seeded: dict[str, Any],
) -> None:
    _bind(RoleKind.team, "team-a", seeded["season_id"], seeded["team_a_id"])
    calls = _guild(monkeypatch, EVERYONE)

    resp = client.post(
        f"/events/{seeded['season_id']}/teams/{seeded['team_a_id']}/players",
        json={"player_ids": [seeded["player_ids"][2]]},
        headers=auth_headers,
    )

    assert resp.status_code == 200, resp.text
    assert calls == []


def test_automatic_sync_follows_the_rules_of_its_season(
    client: Client,
    monkeypatch: pytest.MonkeyPatch,
    auth_headers: dict[str, str],
    seeded: dict[str, Any],
) -> None:
    """A player joining a team gets its role and the season role, and one
    leaving it loses the team role."""
    _bind(RoleKind.team, "team-a", seeded["season_id"], seeded["team_a_id"])
    _bind(RoleKind.gnl_participant, "gnl", seeded["season_id"])
    _auto(seeded["season_id"])
    calls = _guild(monkeypatch, {"1": ["team-a", "gnl"], "3": ["gnl"]})

    path = f"/events/{seeded['season_id']}/teams/{seeded['team_a_id']}/players"
    client.post(
        path, json={"player_ids": [seeded["player_ids"][2]]}, headers=auth_headers
    )
    client.request(
        "DELETE",
        path,
        json={"player_ids": [seeded["player_ids"][0]]},
        headers=auth_headers,
    )

    assert calls == [
        ("GET", f"{MEMBERS}/3"),
        ("PUT", f"{MEMBERS}/3/roles/team-a"),
        ("GET", f"{MEMBERS}/1"),
        ("DELETE", f"{MEMBERS}/1/roles/team-a"),
        ("DELETE", f"{MEMBERS}/1/roles/gnl"),
    ]


def test_team_roles_reads_one_season(seeded: dict[str, Any]) -> None:
    """The match announcement and the export tag the role of their own season."""
    with Session() as session:
        later = Season(name="Season 2", series_per_round=2)
        session.add(later)
        session.commit()
        later_id = ident(later)
    _bind(RoleKind.team, "alpha-1", seeded["season_id"], seeded["team_a_id"])
    _bind(RoleKind.team, "alpha-2", later_id, seeded["team_a_id"])
    _bind(RoleKind.gnl_participant, "gnl-1", seeded["season_id"])

    assert discord_roles.team_roles(seeded["season_id"]) == {
        seeded["team_a_id"]: "alpha-1"
    }
    assert discord_roles.team_roles(later_id) == {seeded["team_a_id"]: "alpha-2"}


def test_a_rule_is_created_changed_and_deleted(
    client: Client, auth_headers: dict[str, str], seeded: dict[str, Any]
) -> None:
    season = seeded["season_id"]
    created = client.post(
        "/config/discord-role-bindings",
        json={
            "kind": "team",
            "season_id": season,
            "team_id": seeded["team_a_id"],
            "discord_role": "team-a",
        },
        headers=auth_headers,
    )
    assert created.status_code == 201, created.text
    assert created.json() == {
        "id": created.json()["id"],
        "kind": "team",
        "season_id": season,
        "team_id": seeded["team_a_id"],
        "discord_role": "team-a",
    }

    path = f"/config/discord-role-bindings/{created.json()['id']}"
    updated = client.put(path, json={"discord_role": 12345}, headers=auth_headers)
    assert updated.status_code == 200, updated.text
    assert updated.json()["discord_role"] == "12345"
    listed = client.get(
        f"/config/discord-role-bindings?season_id={season}", headers=auth_headers
    )
    assert listed.json() == [updated.json()]

    assert client.delete(path, headers=auth_headers).status_code == 204
    assert client.delete(path, headers=auth_headers).json() == {
        "error": f"Discord role binding not found by id: {created.json()['id']}"
    }


@pytest.mark.parametrize(
    ("second", "error"),
    [
        (
            {"kind": "team", "team": "a", "discord_role": "another"},
            "That rule has a role already; change its role instead",
        ),
        (
            {"kind": "team", "team": "b", "discord_role": "team-a"},
            "Another rule of this season uses that role already",
        ),
        ({"kind": "team", "discord_role": "x"}, "A team rule needs the team"),
    ],
)
def test_a_rule_the_season_cannot_hold_answers_400(
    client: Client,
    auth_headers: dict[str, str],
    seeded: dict[str, Any],
    second: dict[str, Any],
    error: str,
) -> None:
    _bind(RoleKind.team, "team-a", seeded["season_id"], seeded["team_a_id"])
    team = second.pop("team", None)
    body = {**second, "season_id": seeded["season_id"]}
    if team:
        body["team_id"] = seeded[f"team_{team}_id"]

    resp = client.post("/config/discord-role-bindings", json=body, headers=auth_headers)

    assert resp.status_code == 400, resp.text
    assert error in resp.json()["error"]


def test_a_rule_kind_that_is_gone_answers_422(
    client: Client, auth_headers: dict[str, str], seeded: dict[str, Any]
) -> None:
    """Captains get their team's role; there is no captain or champion rule."""
    for kind in ("captain", "champion", "admin"):
        resp = client.post(
            "/config/discord-role-bindings",
            json={"kind": kind, "season_id": seeded["season_id"], "discord_role": "x"},
            headers=auth_headers,
        )
        assert resp.status_code == 422, resp.text


def test_a_binding_to_a_role_above_the_bot_answers_400(
    client: Client,
    monkeypatch: pytest.MonkeyPatch,
    auth_headers: dict[str, str],
    seeded: dict[str, Any],
) -> None:
    """The bot could never grant it, so the binding is refused at the write."""
    _guild(monkeypatch, {})

    resp = client.post(
        "/config/discord-role-bindings",
        json={
            "kind": "gnl_participant",
            "season_id": seeded["season_id"],
            "discord_role": "above-the-bot",
        },
        headers=auth_headers,
    )

    assert resp.status_code == 400, resp.text


def test_the_guild_roles_route_lists_the_guild_top_first(
    client: Client,
    monkeypatch: pytest.MonkeyPatch,
    auth_headers: dict[str, str],
) -> None:
    """A role above the bot cannot be managed, and @everyone is not a role to bind."""
    _guild(monkeypatch, {"1": ["team-a"], "2": ["team-a", "above-the-bot"]})

    resp = client.get("/config/discord-guild-roles", headers=auth_headers)

    assert resp.status_code == 200, resp.text
    assert resp.json() == [
        {
            "id": "above-the-bot",
            "name": "Above",
            "color": None,
            "position": 9,
            "members": 1,
            "manageable": False,
        },
        {
            "id": "bot-role",
            "name": "The Bot",
            "color": None,
            "position": 5,
            "members": 0,
            "manageable": False,
        },
        {
            "id": "team-a",
            "name": "Team A",
            "color": "#5865f2",
            "position": 2,
            "members": 2,
            "manageable": True,
        },
    ]


def test_an_unknown_season_answers_404(
    client: Client, monkeypatch: pytest.MonkeyPatch, auth_headers: dict[str, str]
) -> None:
    _guild(monkeypatch, {})
    resp = client.get("/config/discord-roles?season_id=404", headers=auth_headers)
    assert resp.status_code == 404
    assert resp.json() == {"error": "Season not found by id: 404"}


def test_app_emojis_read_once_and_upload_skips_what_exists(
    monkeypatch: pytest.MonkeyPatch, bot_token: None, tmp_path: Path
) -> None:
    monkeypatch.setenv("DISCORD_APPLICATION_ID", "app")
    calls: list[tuple[str, str, Any]] = []

    class Answer:
        ok = True
        status_code = 200

        def json(self) -> dict[str, Any]:
            return {"items": [{"name": "HU", "id": "11"}]}

    def request(method: str, url: str, **kwargs: object) -> Answer:
        calls.append((method, url, kwargs.get("json")))
        return Answer()

    monkeypatch.setattr(discord._session, "request", request)
    (tmp_path / "HU.png").write_bytes(b"hu")
    (tmp_path / "OC.png").write_bytes(b"oc")
    assert discord.upload_app_emojis(tmp_path) == ["OC"]
    assert discord.app_emojis("app") == {"HU": "11"}
    # One read for the listing, one upload for OC; HU is there already
    assert [call[:2] for call in calls] == [
        ("GET", "https://discord.com/api/v10/applications/app/emojis"),
        ("POST", "https://discord.com/api/v10/applications/app/emojis"),
    ]
    assert calls[1][2] == {"name": "OC", "image": "data:image/png;base64,b2M="}


def test_app_emojis_keep_no_failed_read(
    monkeypatch: pytest.MonkeyPatch, bot_token: None
) -> None:
    answers = [
        FakeResponse(503, {}),
        FakeResponse(200, {"items": [{"name": "HU", "id": "11"}]}),
    ]
    monkeypatch.setattr(discord._session, "request", lambda *a, **k: answers.pop(0))

    assert discord.app_emojis("app") == {}
    assert discord.app_emojis("app") == {"HU": "11"}
    assert discord.app_emojis("app") == {"HU": "11"}  # kept; no third read
    assert answers == []


def test_role_for_asks_discord_once_per_ttl(
    monkeypatch: pytest.MonkeyPatch, bot_token: None
) -> None:
    calls: list[str] = []

    def request(method: str, url: str, **kwargs: object) -> FakeResponse:
        calls.append(url)
        return FakeResponse(200, {"roles": []})

    monkeypatch.setattr(discord._session, "request", request)
    now = [100.0]
    monkeypatch.setattr(discord, "monotonic", lambda: now[0])

    assert discord.role_for("7") == "member"
    now[0] += discord.ROLE_TTL - 1
    assert discord.role_for("7") == "member"
    assert len(calls) == 1
    now[0] += 2
    assert discord.role_for("7") == "member"
    assert len(calls) == 2
