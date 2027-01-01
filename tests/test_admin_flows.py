"""The write flows the admin frontend drives, through the API.

The league is built the way an administrator builds it: create the players and the
teams, put the teams in a season, fill the rosters, create the match and the series,
then enter a result.

Entering a result writes the map scores and the per-player season stats. The series
points, the match score and the three standings numbers are sums the response takes
from the map scores at read time, so they follow a result with no write of their own.
The assertions walk that chain one step at a time.
"""

import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import requests
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx2 import Client
from sqlalchemy import update
from sqlalchemy.exc import SQLAlchemyError
from sqlmodel import col, select

from app.core.db import Session
from app.core.exceptions import W3CThrottledError
from app.models.enums import Race
from app.models.relationships import DBUserSeasonSignup
from app.models.user import User, UserListPublic
from app.models.w3c_stats import W3CStatsCreate
from app.services.users import UserService
from app.services.w3c import THROTTLED_MESSAGE, W3CService
from tests.seed import gnl_league_id

# The w3champions season the sync tests answer for.
W3C_SEASON = 21

# The admin routes a season passes through, for the auth guard test.
GUARDED_WRITES = [
    ("POST", "/users"),
    ("PUT", "/users/1"),
    ("DELETE", "/users/1"),
    ("POST", "/leagues/1/teams"),
    ("PUT", "/leagues/1/teams/1"),
    ("DELETE", "/leagues/1/teams/1"),
    ("POST", "/events"),
    ("PUT", "/events/1"),
    ("DELETE", "/events/1"),
    ("POST", "/events/1/teams"),
    ("DELETE", "/events/1/teams"),
    ("POST", "/events/1/teams/1/players"),
    ("DELETE", "/events/1/teams/1/players"),
    ("POST", "/matches"),
    ("PUT", "/matches/1"),
    ("DELETE", "/matches/1"),
    ("POST", "/series"),
    ("PUT", "/series/1"),
    ("DELETE", "/series/1"),
]


def post(
    client: Client,
    headers: dict[str, str],
    path: str,
    body: dict[str, Any] | None = None,
    method: str = "POST",
) -> dict[str, Any]:
    resp = client.request(method, path, json=body or {}, headers=headers)
    assert resp.status_code in (200, 201), (path, resp.status_code, resp.text)
    return resp.json()


def put(
    client: Client, headers: dict[str, str], path: str, body: dict[str, Any]
) -> dict[str, Any]:
    resp = client.put(path, json=body, headers=headers)
    assert resp.status_code == 200, (path, resp.status_code, resp.text)
    return resp.json()


def get(client: Client, path: str) -> Any:  # noqa: ANN401  # a JSON body
    resp = client.get(path)
    assert resp.status_code == 200, (path, resp.status_code, resp.text)
    return resp.json()


def season_info(team: dict[str, Any], season_id: int) -> dict[str, Any]:
    """The team's row for one season, out of the seasons_info list."""
    for info in team["seasons_info"]:
        if info["season_id"] == season_id:
            return info
    raise AssertionError(f"team {team['id']} carries no info for season {season_id}")


def standings(
    client: Client, team_id: int, season_id: int
) -> tuple[int | None, int | None, int | None]:
    """final_score, points_against and points_available for one team."""
    info = season_info(get(client, f"/events/{season_id}/teams/{team_id}"), season_id)
    return info["final_score"], info["points_against"], info["points_available"]


def roster(client: Client, team_id: int, season_id: int) -> list[dict[str, Any]]:
    """The players of a team in a season.

    Read through /events/{id}/teams/{id}, because the league team read answers an
    empty player_by_season - see test_a_team_on_its_own_carries_no_roster.
    """
    team = get(client, f"/events/{season_id}/teams/{team_id}")
    return team["player_by_season"].get(str(season_id), [])


@pytest.fixture
def league(client: Client, auth_headers: dict[str, str]) -> dict[str, Any]:
    """A season built entirely through the admin write endpoints.

    Two teams of one player each, one match on playday 1, one series with
    no result yet. Small on purpose: one series per team means the map
    score of that series is the whole standings table, so an assertion on
    a standings number names exactly one cause.
    """
    headers = auth_headers
    league_id = gnl_league_id()

    season = post(
        client,
        headers,
        "/events",
        {
            "league_id": league_id,
            "name": "Admin Season",
            "round_count": 1,
            "series_per_round": 1,
            "start_date": "2026-03-02",
            "end_date": "2026-03-09",
        },
    )
    teams = f"/leagues/{league_id}/teams"
    team_a = post(client, headers, teams, {"name": "AAA", "long_name": "Team AAA"})
    team_b = post(client, headers, teams, {"name": "BBB", "long_name": "Team BBB"})

    # HU and OC are the ids the admin frontend sends, from helpers/races.js.
    player_a = post(
        client,
        headers,
        "/users",
        {
            "name": "Ann",
            "battleTag": "Ann#1001",
            "discordTag": "ann",
            "discordId": "1001",
            "race": "HU",
            "mmr": 1500,
            "country": "DE",
        },
    )
    player_b = post(
        client,
        headers,
        "/users",
        {
            "name": "Bob",
            "battleTag": "Bob#1002",
            "discordTag": "bob",
            "discordId": "1002",
            "race": "OC",
            "mmr": 1450,
            "country": "US",
        },
    )

    post(
        client,
        headers,
        f"/events/{season['id']}/teams",
        {"team_ids": [team_a["id"], team_b["id"]]},
    )
    post(
        client,
        headers,
        f"/events/{season['id']}/teams/{team_a['id']}/players",
        {"player_ids": [player_a["id"]]},
    )
    post(
        client,
        headers,
        f"/events/{season['id']}/teams/{team_b['id']}/players",
        {"player_ids": [player_b["id"]]},
    )

    match = post(
        client,
        headers,
        "/matches",
        {
            "team1_id": team_a["id"],
            "team2_id": team_b["id"],
            "season_id": season["id"],
            "playday": 1,
        },
    )
    series = post(
        client,
        headers,
        "/series",
        {
            "match_id": match["id"],
            "player1_id": player_a["id"],
            "player2_id": player_b["id"],
            "host_player_id": player_a["id"],
        },
    )

    return {
        "league_id": league_id,
        "season_id": season["id"],
        "team_a_id": team_a["id"],
        "team_b_id": team_b["id"],
        "player_a_id": player_a["id"],
        "player_b_id": player_b["id"],
        "match_id": match["id"],
        "series_id": series["id"],
    }


# Building the league. The fixture asserts a 200 or 201 on every create,
# so these read the rows back through the endpoints the frontend reads.


def test_a_deleted_player_leaves_the_list(
    client: Client, auth_headers: dict[str, str], league: dict[str, Any]
) -> None:
    resp = client.delete(f"/users/{league['player_a_id']}", headers=auth_headers)
    assert resp.status_code == 204

    assert [u["battleTag"] for u in get(client, "/users")] == ["Bob#1002"]


def test_a_team_added_to_a_season_carries_that_season(
    client: Client, league: dict[str, Any]
) -> None:
    team = get(client, f"/leagues/{league['league_id']}/teams/{league['team_a_id']}")
    assert [i["season_id"] for i in team["seasons_info"]] == [league["season_id"]]


def test_a_team_removed_from_a_season_drops_it(
    client: Client, auth_headers: dict[str, str], league: dict[str, Any]
) -> None:
    post(
        client,
        auth_headers,
        f"/events/{league['season_id']}/teams",
        {"team_ids": [league["team_a_id"]]},
        method="DELETE",
    )

    assert (
        get(client, f"/leagues/{league['league_id']}/teams/{league['team_a_id']}")[
            "seasons_info"
        ]
        == []
    )


def test_a_player_added_to_a_team_is_on_its_roster(
    client: Client, league: dict[str, Any]
) -> None:
    players = roster(client, league["team_a_id"], league["season_id"])
    assert [u["battleTag"] for u in players] == ["Ann#1001"]


def test_a_player_removed_from_a_team_leaves_its_roster(
    client: Client, auth_headers: dict[str, str], league: dict[str, Any]
) -> None:
    post(
        client,
        auth_headers,
        f"/events/{league['season_id']}/teams/{league['team_a_id']}/players",
        {"player_ids": [league["player_a_id"]]},
        method="DELETE",
    )

    assert roster(client, league["team_a_id"], league["season_id"]) == []


def test_a_team_on_its_own_carries_no_roster(
    client: Client, league: dict[str, Any]
) -> None:
    """GET /leagues/{id}/teams/{id} answers the team and its seasons, no roster.

    The frontend reads the roster from /events/{id}/teams/{id} instead.
    """
    team = get(client, f"/leagues/{league['league_id']}/teams/{league['team_a_id']}")
    assert "player_by_season" not in team
    assert "captains_by_season" not in team


def test_a_season_with_no_result_stands_at_zero(
    client: Client, league: dict[str, Any]
) -> None:
    """Standings are sums, so a team with no played series reads zero, not null."""
    series = get(client, f"/series/{league['series_id']}")
    assert series["player1_score"] is None
    assert series["player1_points"] is None

    # The only series of the season is unplayed, so all three points stay available
    assert standings(client, league["team_a_id"], league["season_id"]) == (0, 0, 3)


# Recording a result. On the standard scale a 2-0 win is worth 3 points, a
# 2-1 win 2 points, and the loser keeps its map score. points_available is
# series_per_round * round_count * 3, less the points both sides took, so
# in this one-series season it reaches 0 as soon as the series is played.


def test_a_recorded_result_sets_the_series_points(
    client: Client, auth_headers: dict[str, str], league: dict[str, Any]
) -> None:
    put(
        client,
        auth_headers,
        f"/series/{league['series_id']}",
        {"player1_score": 2, "player2_score": 1},
    )

    series = get(client, f"/series/{league['series_id']}")
    assert series["player1_score"] == 2
    assert series["player2_score"] == 1
    assert series["player1_points"] == 2
    assert series["player2_points"] == 1


def test_a_result_that_carries_points_is_still_accepted(
    client: Client, auth_headers: dict[str, str], league: dict[str, Any]
) -> None:
    """A client that still sends the points gets a 200, and the map scores
    price the series."""
    put(
        client,
        auth_headers,
        f"/series/{league['series_id']}",
        {"player1_score": 2, "player2_score": 1, "player1_points": 9},
    )

    series = get(client, f"/series/{league['series_id']}")
    assert series["player1_points"] == 2


def test_a_recorded_result_moves_the_match_score(
    client: Client, auth_headers: dict[str, str], league: dict[str, Any]
) -> None:
    put(
        client,
        auth_headers,
        f"/series/{league['series_id']}",
        {"player1_score": 2, "player2_score": 1},
    )

    match = get(client, f"/matches/{league['match_id']}")
    assert match["team1_score"] == 2
    assert match["team2_score"] == 1


def test_a_recorded_result_moves_the_team_standings(
    client: Client, auth_headers: dict[str, str], league: dict[str, Any]
) -> None:
    put(
        client,
        auth_headers,
        f"/series/{league['series_id']}",
        {"player1_score": 2, "player2_score": 0},
    )

    season_id = league["season_id"]
    # The winner takes all three points of the only series in the season,
    # so neither side has anything left available.
    assert standings(client, league["team_a_id"], season_id) == (3, 0, 0)
    assert standings(client, league["team_b_id"], season_id) == (0, 3, 0)


def test_a_recorded_result_moves_the_player_season_stats(
    client: Client, auth_headers: dict[str, str], league: dict[str, Any]
) -> None:
    put(
        client,
        auth_headers,
        f"/series/{league['series_id']}",
        {"player1_score": 2, "player2_score": 0},
    )

    winner = roster(client, league["team_a_id"], league["season_id"])[0]
    stats = winner["record"]
    assert (stats["games"], stats["wins"], stats["losses"]) == (1, 1, 0)

    loser = roster(client, league["team_b_id"], league["season_id"])[0]
    stats = loser["record"]
    assert (stats["games"], stats["wins"], stats["losses"]) == (1, 0, 1)


def test_a_corrected_result_replaces_the_points_it_replaces(
    client: Client, auth_headers: dict[str, str], league: dict[str, Any]
) -> None:
    """A result entered wrongly and corrected must not be counted twice."""
    series_path = f"/series/{league['series_id']}"
    put(client, auth_headers, series_path, {"player1_score": 2, "player2_score": 0})
    put(client, auth_headers, series_path, {"player1_score": 1, "player2_score": 2})

    series = get(client, series_path)
    assert series["player1_points"] == 1
    assert series["player2_points"] == 2

    season_id = league["season_id"]
    assert standings(client, league["team_a_id"], season_id) == (1, 2, 0)
    assert standings(client, league["team_b_id"], season_id) == (2, 1, 0)


def test_a_corrected_result_replaces_the_player_record(
    client: Client, auth_headers: dict[str, str], league: dict[str, Any]
) -> None:
    series_path = f"/series/{league['series_id']}"
    put(client, auth_headers, series_path, {"player1_score": 2, "player2_score": 0})
    put(client, auth_headers, series_path, {"player1_score": 0, "player2_score": 2})

    stats = roster(client, league["team_a_id"], league["season_id"])[0]["record"]
    assert (stats["games"], stats["wins"], stats["losses"]) == (1, 0, 1)


def test_a_deleted_series_takes_its_points_back(
    client: Client, auth_headers: dict[str, str], league: dict[str, Any]
) -> None:
    put(
        client,
        auth_headers,
        f"/series/{league['series_id']}",
        {"player1_score": 2, "player2_score": 0},
    )
    resp = client.delete(f"/series/{league['series_id']}", headers=auth_headers)
    assert resp.status_code == 204

    match = get(client, f"/matches/{league['match_id']}")
    assert match["team1_score"] == 0
    assert match["team2_score"] == 0
    # The sum drops the deleted series, so the points go back with no write
    assert standings(client, league["team_a_id"], league["season_id"]) == (0, 0, 3)


# Rows an import writes. They carry map scores and nothing else, and the
# standings a response carries are summed from those map scores.


def test_imported_rows_read_their_standings(
    client: Client, seeded: dict[str, Any]
) -> None:
    """The seeded league writes its rows through the Session, the shape an
    import leaves. The standings read correct, because the response sums the
    series it finds."""
    season_id = seeded["season_id"]
    # 4 weeks * 2 series * 3 points is 24 available, less the 2-1 series played
    assert standings(client, seeded["team_a_id"], season_id) == (2, 1, 21)
    assert standings(client, seeded["team_b_id"], season_id) == (1, 2, 21)


@pytest.mark.parametrize("method,path", GUARDED_WRITES)
def test_a_write_without_a_token_is_refused(
    client: Client, league: dict[str, Any], method: str, path: str
) -> None:
    resp = client.request(method, path)
    assert resp.status_code == 401


# The W3C sync. It reads an external service twice for each player of the
# team, so the players run in parallel and every one of them is reported.


def stamped_at(user_id: int) -> datetime | None:
    """When the last sync of this player reached w3champions."""
    with Session() as session:
        return session.get_one(User, user_id).w3c_synced_at


def stamp(user_id: int, minutes_ago: float) -> None:
    with Session() as session:
        session.execute(
            update(User)
            .where(col(User.id) == user_id)
            .values(
                w3c_synced_at=datetime.now(UTC).replace(tzinfo=None)
                - timedelta(minutes=minutes_ago),
                ladder_synced_at=datetime.now(UTC).replace(tzinfo=None)
                - timedelta(minutes=minutes_ago),
            )
        )
        session.commit()


def answer_no_stats(monkeypatch: pytest.MonkeyPatch) -> None:
    """W3Champions answers for the season and holds no rows for the player."""
    monkeypatch.setattr(W3CService, "current_season", lambda self: W3C_SEASON)
    monkeypatch.setattr(
        W3CService,
        "get_player_stats",
        lambda self, bnet_name, season_override=None: [],
    )
    # One sync reads the ladder matches too; these tests are about the stats
    monkeypatch.setattr(W3CService, "_page_season", lambda *args: (False, True))


def test_a_w3c_sync_names_the_player_it_could_not_update(
    client: Client,
    auth_headers: dict[str, str],
    seeded: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A BattleTag w3champions does not know is one entry in failed, and the
    rest of the team still syncs."""
    monkeypatch.setattr(W3CService, "current_season", lambda self: W3C_SEASON)

    def player_stats(
        self: W3CService, bnet_name: str, season_override: int | None = None
    ) -> list[W3CStatsCreate]:
        if bnet_name == "P2#2222":
            raise Exception("Request failed with status code 404: player not found")
        return [
            W3CStatsCreate(
                wc3_season=season_override or 0, race=Race.HU, mmr=1500, games=20
            )
        ]

    monkeypatch.setattr(W3CService, "get_player_stats", player_stats)
    monkeypatch.setattr(W3CService, "_page_season", lambda *args: (False, True))

    resp = client.post(
        f"/events/{seeded['season_id']}/teams/{seeded['team_a_id']}/ladder-sync",
        headers=auth_headers,
    )

    assert resp.status_code == 200
    body = resp.json()
    assert body["synced"] == [seeded["player_ids"][0]]
    assert body["skipped"] == []
    assert [(f["name"], f["battleTag"]) for f in body["failed"]] == [("P2", "P2#2222")]
    assert "404" in body["failed"][0]["reason"]


def test_a_player_w3champions_has_no_rows_for_is_synced(
    client: Client,
    auth_headers: dict[str, str],
    seeded: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unranked player is a sync that wrote nothing, not a failure."""
    monkeypatch.setattr(W3CService, "current_season", lambda self: W3C_SEASON)
    monkeypatch.setattr(
        W3CService,
        "get_player_stats",
        lambda self, bnet_name, season_override=None: [],
    )
    monkeypatch.setattr(W3CService, "_page_season", lambda *args: (False, True))

    resp = client.post(
        f"/events/{seeded['season_id']}/teams/{seeded['team_a_id']}/ladder-sync",
        headers=auth_headers,
    )

    assert resp.status_code == 200
    assert resp.json() == {
        "synced": seeded["player_ids"][:2],
        "skipped": [],
        "failed": [],
    }


def test_a_captain_syncs_both_teams_of_their_event(
    client: Client,
    seeded: dict[str, Any],
    member: Callable[..., dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A fixture's page syncs both sides, so a captain of the event syncs the
    other team too; a member with no seat, and a captain of another season, do not."""
    from tests.test_seats import _add_season, _captain

    monkeypatch.setattr(W3CService, "current_season", lambda self: W3C_SEASON)
    monkeypatch.setattr(
        W3CService, "get_player_stats", lambda self, bnet_name, season_override=None: []
    )
    monkeypatch.setattr(W3CService, "_page_season", lambda *args: (False, True))
    season, team_a, team_b = (
        seeded["season_id"],
        seeded["team_a_id"],
        seeded["team_b_id"],
    )
    url = f"/events/{season}/teams/{team_b}/ladder-sync"

    assert client.post(url, headers=member("1")).status_code == 403
    other = _add_season("Season next", complete=False, seeded=seeded)
    _captain(team_a, other, seeded["player_ids"][0])
    refused = client.post(url, headers=member("1"))
    assert refused.status_code == 403, refused.text
    assert refused.json() == {"error": "Not a captain of this event"}

    _captain(team_a, season, seeded["player_ids"][0])
    synced = client.post(url, headers=member("1"))
    assert synced.status_code == 200, synced.text
    assert synced.json()["synced"] == seeded["player_ids"][2:4]


def test_a_throttled_w3c_answers_502_on_the_single_player_route(
    client: Client,
    auth_headers: dict[str, str],
    seeded: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One player carries no report, so the throttle is the answer itself."""

    class Refused:
        status_code = 429
        headers: dict[str, str] = {}
        text = "Too Many Requests"

    def refuse(
        self: requests.Session, method: str, url: str, **kwargs: object
    ) -> Refused:
        return Refused()

    monkeypatch.setattr(requests.Session, "request", refuse)

    resp = client.post(
        f"/users/{seeded['player_ids'][0]}/w3c-sync", headers=auth_headers
    )

    assert resp.status_code == 502
    assert resp.json() == {"error": THROTTLED_MESSAGE}


def test_a_throttle_reaches_the_caller_of_the_player_sync(
    seeded: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The per-player sync logs a failed season and carries on, so the throttle
    needs its own way out."""
    monkeypatch.setattr(W3CService, "current_season", lambda self: W3C_SEASON)

    def throttled(
        self: W3CService, bnet_name: str, season_override: int | None = None
    ) -> list[W3CStatsCreate]:
        raise W3CThrottledError(THROTTLED_MESSAGE)

    monkeypatch.setattr(W3CService, "get_player_stats", throttled)
    service = UserService()
    user = service.get(seeded["player_ids"][0])

    with pytest.raises(W3CThrottledError):
        service.update_w3c_stats(user)


def test_the_players_of_a_team_sync_at_the_same_time(
    client: Client,
    auth_headers: dict[str, str],
    seeded: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The barrier meets only when both players are inside w3champions at
    once. A serial sync holds the first one there until the barrier breaks."""
    monkeypatch.setattr(W3CService, "current_season", lambda self: W3C_SEASON)
    meet = threading.Barrier(2, timeout=5)

    def player_stats(
        self: W3CService, bnet_name: str, season_override: int | None = None
    ) -> list[W3CStatsCreate]:
        if season_override == W3C_SEASON:
            meet.wait()
        return []

    monkeypatch.setattr(W3CService, "get_player_stats", player_stats)
    monkeypatch.setattr(W3CService, "_page_season", lambda *args: (False, True))

    resp = client.post(
        f"/events/{seeded['season_id']}/teams/{seeded['team_a_id']}/ladder-sync",
        headers=auth_headers,
    )

    assert resp.status_code == 200
    assert resp.json()["synced"] == seeded["player_ids"][:2]
    assert meet.broken is False


def test_a_player_synced_minutes_ago_is_skipped_and_a_stale_one_is_synced(
    client: Client,
    auth_headers: dict[str, str],
    seeded: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The button skips what another admin just refreshed, and the skipped
    row keeps the stamp it had."""
    answer_no_stats(monkeypatch)
    fresh, stale = seeded["player_ids"][:2]
    stamp(fresh, minutes_ago=5)
    stamp(stale, minutes_ago=11)
    before = stamped_at(fresh)

    resp = client.post(
        f"/events/{seeded['season_id']}/teams/{seeded['team_a_id']}/ladder-sync",
        headers=auth_headers,
    )

    assert resp.status_code == 200
    assert resp.json() == {"synced": [stale], "skipped": [fresh], "failed": []}
    assert stamped_at(fresh) == before
    assert stamped_at(stale) > before


def test_a_sync_that_finds_no_stats_still_stamps_the_player(
    client: Client,
    auth_headers: dict[str, str],
    seeded: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The stamp separates an unranked player from one nobody ever synced."""
    answer_no_stats(monkeypatch)
    assert [stamped_at(p) for p in seeded["player_ids"][:2]] == [None, None]

    resp = client.post(
        f"/events/{seeded['season_id']}/teams/{seeded['team_a_id']}/ladder-sync",
        headers=auth_headers,
    )

    assert resp.status_code == 200
    assert all(stamped_at(p) is not None for p in seeded["player_ids"][:2])


def test_one_players_database_failure_leaves_the_others_synced(
    client: Client,
    auth_headers: dict[str, str],
    seeded: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The reason reaches the admin without the statement the database named."""
    answer_no_stats(monkeypatch)
    real = UserService.update_w3c_stats

    def one_bad(self: UserService, user: UserListPublic) -> None:
        if user.battleTag == "P2#2222":
            raise SQLAlchemyError("INSERT INTO w3cstats (user_id) VALUES (2)")
        real(self, user)

    monkeypatch.setattr(UserService, "update_w3c_stats", one_bad)
    synced, failed = seeded["player_ids"][:2]

    resp = client.post(
        f"/events/{seeded['season_id']}/teams/{seeded['team_a_id']}/ladder-sync",
        headers=auth_headers,
    )

    assert resp.status_code == 200
    body = resp.json()
    assert body["synced"] == [synced]
    assert body["failed"] == [
        {
            "id": failed,
            "name": "P2",
            "battleTag": "P2#2222",
            "reason": "Database error (SQLAlchemyError)",
        }
    ]
    assert stamped_at(synced) is not None
    assert stamped_at(failed) is None


def test_a_second_w3c_sync_during_the_first_answers_200(
    app: FastAPI,
    seeded: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Nothing turns a request away any more, so two admins both get a report."""
    monkeypatch.setattr(W3CService, "current_season", lambda self: W3C_SEASON)
    started = threading.Event()
    release = threading.Event()

    def player_stats(
        self: W3CService, bnet_name: str, season_override: int | None = None
    ) -> list[W3CStatsCreate]:
        started.set()
        release.wait(timeout=5)
        return []

    monkeypatch.setattr(W3CService, "get_player_stats", player_stats)
    monkeypatch.setattr(W3CService, "_page_season", lambda *args: (False, True))
    url = f"/events/{seeded['season_id']}/teams/{seeded['team_a_id']}/ladder-sync"

    # One client in one context, so both requests share the server thread pool
    with TestClient(app) as c, ThreadPoolExecutor(2) as pool:
        token = c.post("/login", json={"token": "test-admin-token"}).json()
        headers = {"Authorization": f"Bearer {token['access_token']}"}
        first = pool.submit(c.post, url, headers=headers)
        assert started.wait(timeout=5)
        second = pool.submit(c.post, url, headers=headers)
        release.set()
        answers = [first.result().status_code, second.result().status_code]

    assert answers == [200, 200]


def sign_up(
    client: Client, headers: dict[str, str], season_id: int, user_ids: list[int]
) -> None:
    post(
        client,
        headers,
        f"/events/{season_id}/signups",
        {"user_ids": user_ids, "race": "HU"},
    )


def test_a_signup_records_the_race_it_names(
    client: Client, auth_headers: dict[str, str], seeded: dict[str, Any]
) -> None:
    """The signup keeps its own race, so a later re-registration leaves it alone."""
    first, second = seeded["player_ids"][:2]
    season_id = seeded["season_id"]
    post(
        client,
        auth_headers,
        f"/events/{season_id}/signups",
        {"user_ids": [first], "race": "Undead"},
    )
    sign_up(client, auth_headers, season_id, [second])

    body = get(client, f"/events/{season_id}/signups")

    assert {row["id"]: row["signup_race"] for row in body} == {
        first: "UD",
        second: "HU",
    }


def test_a_signup_keeps_the_time_it_was_first_made(
    client: Client, auth_headers: dict[str, str], seeded: dict[str, Any]
) -> None:
    """A repeat changes no time, and a signup stored without one reads null."""
    first, second = seeded["player_ids"][:2]
    season_id = seeded["season_id"]
    with Session.begin() as session:
        session.add(
            DBUserSeasonSignup(user_id=second, season_id=season_id, race=Race.HU)
        )
    before = datetime.now(UTC)
    sign_up(client, auth_headers, season_id, [first])

    def times() -> dict[int, str | None]:
        rows = get(client, f"/events/{season_id}/signups")
        return {row["id"]: row["signed_up_at"] for row in rows}

    made = times()
    signed_up_at = made[first]
    assert signed_up_at is not None
    assert before <= datetime.fromisoformat(signed_up_at) <= datetime.now(UTC)
    assert made[second] is None

    sign_up(client, auth_headers, season_id, [first, second])

    assert times() == made


def test_an_admin_add_keeps_the_race_of_a_player_already_signed_up(
    client: Client, auth_headers: dict[str, str], seeded: dict[str, Any]
) -> None:
    """One race names a list of players, so a player already in the season
    keeps their own race, even while the season is open."""
    from app.models.series import Series

    first, second = seeded["player_ids"][:2]
    season_id = seeded["season_id"]
    with Session.begin() as session:
        for series in session.scalars(select(Series)):
            series.player1_score = series.player2_score = series.date_time = None
    post(
        client,
        auth_headers,
        f"/events/{season_id}/signups",
        {"user_ids": [first], "race": "Undead"},
    )
    sign_up(client, auth_headers, season_id, [first, second])

    body = get(client, f"/events/{season_id}/signups")

    assert {row["id"]: row["signup_race"] for row in body} == {
        first: "UD",
        second: "HU",
    }


def test_a_signup_needs_a_race(
    client: Client, auth_headers: dict[str, str], seeded: dict[str, Any]
) -> None:
    """A signup without a race is refused, and a stored race cannot be cleared."""
    player = seeded["player_ids"][0]
    season_id = seeded["season_id"]
    resp = client.post(
        f"/events/{season_id}/signups",
        json={"user_ids": [player]},
        headers=auth_headers,
    )
    assert resp.status_code == 422

    sign_up(client, auth_headers, season_id, [player])
    resp = client.put(
        f"/events/{season_id}/signups/{player}",
        json={"race": None},
        headers=auth_headers,
    )
    assert resp.status_code == 400
    body = get(client, f"/events/{season_id}/signups")
    assert next(row["signup_race"] for row in body if row["id"] == player) == "HU"


def test_a_season_that_has_started_keeps_its_signup_races(
    client: Client, auth_headers: dict[str, str], seeded: dict[str, Any]
) -> None:
    """A race change rewrites the ladder points, the fantasy tier and the icon
    of every series already played, so only an open season takes one. The race
    a player played once belongs to that series."""
    from app.models.series import Series

    player = seeded["player_ids"][0]
    season_id = seeded["season_id"]
    sign_up(client, auth_headers, season_id, [player])

    # The seeded season holds a played series, so it has commenced
    resp = client.put(
        f"/events/{season_id}/signups/{player}",
        json={"race": "UD"},
        headers=auth_headers,
    )
    assert resp.status_code == 400
    assert "keeps its signup races" in resp.json()["error"]

    # The same write on an open season stands
    with Session.begin() as session:
        for series in session.scalars(select(Series)):
            series.player1_score = series.player2_score = series.date_time = None
    resp = client.put(
        f"/events/{season_id}/signups/{player}",
        json={"race": "UD"},
        headers=auth_headers,
    )
    assert resp.status_code == 200, resp.text
    body = get(client, f"/events/{season_id}/signups")
    assert next(row["signup_race"] for row in body if row["id"] == player) == "UD"


def test_a_signup_that_names_its_own_race_again_is_no_change(
    client: Client, auth_headers: dict[str, str], seeded: dict[str, Any]
) -> None:
    """A write that repeats the stored race changes nothing, so it stands even
    after the season has started: the draft position rides the same call."""
    player = seeded["player_ids"][0]
    season_id = seeded["season_id"]
    sign_up(client, auth_headers, season_id, [player])
    resp = client.put(
        f"/events/{season_id}/signups/{player}",
        json={"race": "HU", "draft_position": 2},
        headers=auth_headers,
    )
    assert resp.status_code == 200, resp.text


def test_a_signup_refuses_a_race_that_is_not_one(
    client: Client, auth_headers: dict[str, str], seeded: dict[str, Any]
) -> None:
    resp = client.post(
        f"/events/{seeded['season_id']}/signups",
        json={"user_ids": seeded["player_ids"][:1], "race": "Goblin"},
        headers=auth_headers,
    )

    assert resp.status_code == 400
    assert "Goblin" in resp.json()["error"]


def test_a_season_sync_reports_every_player_signed_up(
    client: Client,
    auth_headers: dict[str, str],
    seeded: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The signups of the season, not the roster of one team."""
    answer_no_stats(monkeypatch)
    signed_up = seeded["player_ids"][:3]
    sign_up(client, auth_headers, seeded["season_id"], signed_up)

    resp = client.post(
        f"/events/{seeded['season_id']}/ladder-sync", headers=auth_headers
    )

    assert resp.status_code == 200
    body = resp.json()
    assert sorted(body["synced"]) == sorted(signed_up)
    assert body["skipped"] == []
    assert body["failed"] == []


def test_a_season_nobody_signed_up_for_syncs_nothing(
    client: Client,
    auth_headers: dict[str, str],
    seeded: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An empty report, not an error, so the button reads the same either way."""
    answer_no_stats(monkeypatch)

    resp = client.post(
        f"/events/{seeded['season_id']}/ladder-sync", headers=auth_headers
    )

    assert resp.status_code == 200
    assert resp.json() == {
        "synced": [],
        "skipped": [],
        "failed": [],
        "total": 0,
        "next_offset": None,
    }


def test_a_second_season_sync_skips_the_players_the_first_stamped(
    client: Client,
    auth_headers: dict[str, str],
    seeded: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A double click costs no w3champions call."""
    answer_no_stats(monkeypatch)
    signed_up = seeded["player_ids"][:3]
    sign_up(client, auth_headers, seeded["season_id"], signed_up)
    url = f"/events/{seeded['season_id']}/ladder-sync"
    assert client.post(url, headers=auth_headers).status_code == 200

    resp = client.post(url, headers=auth_headers)

    assert resp.status_code == 200
    body = resp.json()
    assert body["synced"] == []
    assert sorted(body["skipped"]) == sorted(signed_up)
    assert body["failed"] == []


# The race column. The five members are RANDOM, HU, OC, NE and UD, and
# the input models take a Race, so pydantic answers 422 for anything else.
# The field used to be Race | str, which let any string through to a
# column the database reads back as an enum, and one such row made
# GET /users answer 500 for every caller.


@pytest.mark.parametrize(
    "sent,suggested",
    [
        ("HUMAN", "HU"),
        ("ORC", "OC"),
        ("UNDEAD", "UD"),
        ("NIGHTELF", "NE"),
        ("Random", "RANDOM"),
    ],
)
def test_a_race_that_misses_names_the_member_it_resembles(
    client: Client, auth_headers: dict[str, str], sent: str, suggested: str
) -> None:
    """The long names are the ones a caller is most likely to send."""
    resp = client.post(
        "/users",
        json={
            "name": "Bad",
            "battleTag": "Bad#9999",
            "discordTag": "bad",
            "discordId": "9999",
            "race": sent,
        },
        headers=auth_headers,
    )
    assert resp.status_code == 422
    assert f"Did you mean '{suggested}'?" in resp.json()["error"]


def test_a_race_that_resembles_nothing_lists_the_members(
    client: Client, auth_headers: dict[str, str]
) -> None:
    resp = client.post(
        "/users",
        json={
            "name": "Bad",
            "battleTag": "Bad#9999",
            "discordTag": "bad",
            "discordId": "9999",
            "race": "zzz",
        },
        headers=auth_headers,
    )
    assert resp.status_code == 422
    assert "Valid races are RANDOM, HU, OC, NE, UD." in resp.json()["error"]


@pytest.mark.parametrize("race", ["RANDOM", "HU", "OC", "NE", "UD"])
def test_a_player_created_with_a_valid_race_reads_back_as_that_string(
    client: Client, auth_headers: dict[str, str], race: str
) -> None:
    """The response carries the plain value, not "Race.HU"."""
    created = post(
        client,
        auth_headers,
        "/users",
        {
            "name": "Good",
            "battleTag": "Good#1",
            "discordTag": "good",
            "discordId": "1",
            "race": race,
        },
    )
    assert created["race"] == race
    assert get(client, f"/users/{created['id']}")["race"] == race
    assert get(client, "/users")[0]["race"] == race


def test_a_player_race_update_is_held_to_the_same_values(
    client: Client, auth_headers: dict[str, str], league: dict[str, Any]
) -> None:
    player_id = league["player_a_id"]
    resp = client.put(
        f"/users/{player_id}", json={"race": "HUMAN"}, headers=auth_headers
    )
    assert resp.status_code == 422

    put(client, auth_headers, f"/users/{player_id}", {"race": "NE"})
    assert get(client, f"/users/{player_id}")["race"] == "NE"


def test_a_result_with_one_score_missing_is_refused(
    client: Client, auth_headers: dict[str, str], league: dict[str, Any]
) -> None:
    """A half-entered result is refused, and the series keeps no score."""
    resp = client.put(
        f"/series/{league['series_id']}",
        json={"player1_score": 1},
        headers=auth_headers,
    )
    assert resp.status_code == 400, resp.text
    assert resp.json() == {"error": "A result needs both map scores"}
    assert get(client, f"/series/{league['series_id']}")["player1_score"] is None


def test_a_result_is_capped_at_the_maps_a_win_takes(
    client: Client, auth_headers: dict[str, str], league: dict[str, Any]
) -> None:
    """A 3-1 is over for a Bo3 season, and pays 4 standard once the season is a Bo5."""
    path = f"/series/{league['series_id']}"
    resp = client.put(
        path, json={"player1_score": 3, "player2_score": 1}, headers=auth_headers
    )
    assert resp.status_code == 400, resp.text
    assert resp.json() == {
        "error": "A series of this season ends at 2 map wins, or 0-0 when it was never played"
    }

    season = client.put(
        f"/events/{league['season_id']}",
        json={"map_rules": "veto,veto,veto,veto,veto"},
        headers=auth_headers,
    )
    assert season.status_code == 200, season.text
    resp = client.put(
        path, json={"player1_score": 3, "player2_score": 1}, headers=auth_headers
    )
    assert resp.status_code == 200, resp.text
    assert (resp.json()["player1_points"], resp.json()["player2_points"]) == (4, 1)


def test_a_team_season_takes_any_number_of_captains(
    client: Client, auth_headers: dict[str, str], league: dict[str, Any]
) -> None:
    """Three slots used to be the ceiling; the captain rows have none."""
    everyone = [league["player_a_id"], league["player_b_id"]]
    for number in (3, 4):
        extra = post(
            client,
            auth_headers,
            "/users",
            {
                "name": f"Captain {number}",
                "battleTag": f"Captain#100{number}",
                "discordTag": f"captain{number}",
                "discordId": f"100{number}",
                "race": "NE",
            },
        )
        everyone.append(extra["id"])

    path = f"/events/{league['season_id']}/teams/{league['team_a_id']}/captains"
    resp = client.put(path, json={"captain_ids": everyone}, headers=auth_headers)
    assert resp.status_code == 200, resp.text
    assert [
        captain["id"]
        for captain in resp.json()["captains_by_season"][str(league["season_id"])]
    ] == sorted(everyone)

    resp = client.put(path, json={"captain_ids": []}, headers=auth_headers)
    assert resp.status_code == 200, resp.text
    assert resp.json()["captains_by_season"] == {str(league["season_id"]): []}
