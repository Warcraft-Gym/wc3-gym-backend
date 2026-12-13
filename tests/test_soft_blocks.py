"""A player's own soft blocks, and the free time a series' players share.

The seeded open series is P2 (Alpha) against P4 (Beta) in round 1, which runs
from 5 to 11 January 2026. No seeded player has a timezone.
"""

import json
from collections.abc import Callable, Iterator
from datetime import date, time
from typing import Any

import pytest
from httpx2 import Client
from sqlalchemy import event

from app.core.db import Session
from app.models.base import ident
from app.models.enums import Race
from app.models.match import Match
from app.models.season import Season
from app.models.series import Series
from app.models.user import User
from app.models.user_block import UserBlock, UserBusy
from app.models.user_team_season import DBUserTeamSeason
from app.services.availability import NO_SCHEDULING, AvailabilityService
from tests.seed import active, add_season
from tests.test_discord_auth import SESSION, stub_login

WORK = {"label": "Work", "weekdays": 31, "start_local": "09:00", "end_local": "17:00"}


def set_zone(user_id: int, zone: str | None) -> None:
    with Session.begin() as session:
        user = session.get(User, user_id)
        assert user is not None
        user.timezone = zone


def add_block(client: Client, headers: dict[str, str], **fields: object) -> Any:  # noqa: ANN401  # a JSON body
    resp = client.post("/player-blocks/repeating", json=WORK | fields, headers=headers)
    assert resp.status_code == 201, resp.text
    return resp.json()


def test_a_player_adds_edits_and_deletes_a_repeating_block(
    client: Client, seeded: dict[str, Any], member: Callable[..., dict[str, str]]
) -> None:
    set_zone(seeded["player_ids"][0], "Europe/London")
    headers = member()

    made = add_block(client, headers)
    assert made == WORK | {
        "id": made["id"],
        "start_local": "09:00:00",
        "end_local": "17:00:00",
    }

    resp = client.put(
        f"/player-blocks/repeating/{made['id']}",
        json={"end_local": "17:30", "label": None},
        headers=headers,
    )
    assert resp.status_code == 200, resp.text
    assert (resp.json()["end_local"], resp.json()["label"]) == ("17:30:00", None)

    listed = client.get("/player-blocks", headers=headers).json()
    assert [row["id"] for row in listed["repeating"]] == [made["id"]]
    assert listed["busy"] == []

    resp = client.delete(f"/player-blocks/repeating/{made['id']}", headers=headers)
    assert resp.status_code == 204, resp.text
    assert client.get("/player-blocks", headers=headers).json()["repeating"] == []


def test_a_player_adds_edits_and_deletes_busy_days(
    client: Client, seeded: dict[str, Any], member: Callable[..., dict[str, str]]
) -> None:
    set_zone(seeded["player_ids"][0], "America/New_York")
    headers = member()

    resp = client.post(
        "/player-blocks/busy",
        json={"label": "Holiday", "first_day": "2026-01-06", "last_day": "2026-01-08"},
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    busy_id = resp.json()["id"]

    resp = client.put(
        f"/player-blocks/busy/{busy_id}",
        json={"last_day": "2026-01-09"},
        headers=headers,
    )
    assert resp.status_code == 200, resp.text
    listed = client.get("/player-blocks", headers=headers).json()
    assert listed["busy"] == [
        {
            "id": busy_id,
            "label": "Holiday",
            "first_day": "2026-01-06",
            "last_day": "2026-01-09",
        }
    ]

    resp = client.delete(f"/player-blocks/busy/{busy_id}", headers=headers)
    assert resp.status_code == 204, resp.text
    assert client.get("/player-blocks", headers=headers).json()["busy"] == []


@pytest.mark.parametrize(
    "path,body",
    [
        ("repeating", WORK),
        ("busy", {"first_day": "2026-01-06", "last_day": "2026-01-08"}),
    ],
)
def test_a_block_needs_a_timezone_first(
    client: Client,
    seeded: dict[str, Any],
    member: Callable[..., dict[str, str]],
    path: str,
    body: dict[str, Any],
) -> None:
    resp = client.post(f"/player-blocks/{path}", json=body, headers=member())

    assert resp.status_code == 400, resp.text
    assert resp.json() == {"error": "Set your timezone before you add a block"}


@pytest.mark.parametrize(
    "path,body,error",
    [
        (
            "repeating",
            WORK | {"end_local": "09:00"},
            "A block must end at a different time than it starts",
        ),
        (
            "busy",
            {"first_day": "2026-01-09", "last_day": "2026-01-08"},
            "The last day must not be before the first day",
        ),
    ],
)
def test_an_empty_block_or_a_reversed_range_is_refused(
    client: Client,
    seeded: dict[str, Any],
    member: Callable[..., dict[str, str]],
    path: str,
    body: dict[str, Any],
    error: str,
) -> None:
    set_zone(seeded["player_ids"][0], "Europe/London")

    resp = client.post(f"/player-blocks/{path}", json=body, headers=member())

    assert resp.status_code == 400, resp.text
    assert resp.json() == {"error": error}


@pytest.mark.parametrize(
    "body", [{"weekdays": 0}, {"weekdays": 128}, {"label": "x" * 41}]
)
def test_a_block_outside_the_weekday_bits_or_too_long_a_label_is_refused(
    client: Client,
    seeded: dict[str, Any],
    member: Callable[..., dict[str, str]],
    body: dict[str, Any],
) -> None:
    set_zone(seeded["player_ids"][0], "Europe/London")

    resp = client.post("/player-blocks/repeating", json=WORK | body, headers=member())

    assert resp.status_code == 422, resp.text


def test_an_edit_cannot_null_a_required_field(
    client: Client, seeded: dict[str, Any], member: Callable[..., dict[str, str]]
) -> None:
    set_zone(seeded["player_ids"][0], "Europe/London")
    headers = member()
    made = add_block(client, headers)

    resp = client.put(
        f"/player-blocks/repeating/{made['id']}",
        json={"weekdays": None},
        headers=headers,
    )

    assert resp.status_code == 400, resp.text
    assert resp.json() == {"error": "weekdays cannot be null"}


def test_a_player_cannot_change_another_players_blocks(
    client: Client, seeded: dict[str, Any], member: Callable[..., dict[str, str]]
) -> None:
    set_zone(seeded["player_ids"][0], "Europe/London")
    made = add_block(client, member("1"))
    other = member("2")
    refused = {
        "error": "unauthorized",
        "message": "You can only change your own blocks",
    }

    edit = client.put(
        f"/player-blocks/repeating/{made['id']}", json={"label": "Mine"}, headers=other
    )
    delete = client.delete(f"/player-blocks/repeating/{made['id']}", headers=other)

    assert (edit.status_code, edit.json()) == (403, refused)
    assert (delete.status_code, delete.json()) == (403, refused)
    assert client.get("/player-blocks", headers=other).json()["repeating"] == []
    assert client.get("/player-blocks", headers=member("1")).json()["repeating"] == [
        made
    ]


EVENINGS = {"weekdays": 31, "start_local": "00:00", "end_local": "19:00"}
WEEKEND = {"weekdays": 96, "start_local": "23:00", "end_local": "10:00"}


def test_a_player_replaces_the_whole_week_in_one_write(
    client: Client, seeded: dict[str, Any], member: Callable[..., dict[str, str]]
) -> None:
    set_zone(seeded["player_ids"][0], "Europe/London")
    headers = member()
    add_block(client, headers)

    resp = client.put(
        "/player-blocks/repeating", json=[EVENINGS, WEEKEND], headers=headers
    )

    assert resp.status_code == 200, resp.text
    week = resp.json()
    assert [
        (row["weekdays"], row["start_local"], row["end_local"]) for row in week
    ] == [
        (31, "00:00:00", "19:00:00"),
        (96, "23:00:00", "10:00:00"),
    ]
    assert client.get("/player-blocks", headers=headers).json()["repeating"] == week


def test_an_empty_week_clears_the_blocks_and_needs_no_timezone(
    client: Client, seeded: dict[str, Any], member: Callable[..., dict[str, str]]
) -> None:
    set_zone(seeded["player_ids"][0], "Europe/London")
    headers = member()
    add_block(client, headers)
    set_zone(seeded["player_ids"][0], None)

    resp = client.put("/player-blocks/repeating", json=[], headers=headers)

    assert (resp.status_code, resp.json()) == (200, [])
    assert client.get("/player-blocks", headers=headers).json()["repeating"] == []


@pytest.mark.parametrize(
    "zone,week,error",
    [
        (
            "Europe/London",
            [EVENINGS, WORK | {"end_local": "09:00"}],
            "A block must end at a different time than it starts",
        ),
        (None, [EVENINGS], "Set your timezone before you add a block"),
    ],
)
def test_a_refused_week_keeps_the_old_one(
    client: Client,
    seeded: dict[str, Any],
    member: Callable[..., dict[str, str]],
    zone: str | None,
    week: list[dict[str, Any]],
    error: str,
) -> None:
    set_zone(seeded["player_ids"][0], "Europe/London")
    headers = member()
    old = add_block(client, headers)
    set_zone(seeded["player_ids"][0], zone)

    resp = client.put("/player-blocks/repeating", json=week, headers=headers)

    assert (resp.status_code, resp.json()) == (400, {"error": error})
    assert client.get("/player-blocks", headers=headers).json()["repeating"] == [old]


def test_a_week_of_more_than_fifty_rows_is_refused(
    client: Client, seeded: dict[str, Any], member: Callable[..., dict[str, str]]
) -> None:
    set_zone(seeded["player_ids"][0], "Europe/London")

    resp = client.put("/player-blocks/repeating", json=[WORK] * 51, headers=member())

    assert resp.status_code == 422, resp.text


def test_a_replace_leaves_another_players_blocks_alone(
    client: Client, seeded: dict[str, Any], member: Callable[..., dict[str, str]]
) -> None:
    set_zone(seeded["player_ids"][0], "Europe/London")
    set_zone(seeded["player_ids"][1], "Europe/Berlin")
    mine = add_block(client, member("1"))

    resp = client.put("/player-blocks/repeating", json=[EVENINGS], headers=member("2"))

    assert resp.status_code == 200, resp.text
    assert client.get("/player-blocks", headers=member("1")).json()["repeating"] == [
        mine
    ]


def test_an_admin_reads_any_players_blocks_and_a_member_does_not(
    client: Client,
    seeded: dict[str, Any],
    member: Callable[..., dict[str, str]],
    auth_headers: dict[str, str],
) -> None:
    player = seeded["player_ids"][0]
    set_zone(player, "Europe/London")
    made = add_block(client, member())

    resp = client.get(f"/users/{player}/blocks", headers=auth_headers)
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"repeating": [made], "busy": []}

    assert client.get(f"/users/{player}/blocks", headers=member("2")).status_code == 403


def free_time(
    client: Client, series_id: int, headers: dict[str, str], **query: str
) -> Any:  # noqa: ANN401  # a JSON body
    resp = client.get(
        f"/player-series/{series_id}/free-time", params=query, headers=headers
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_blank_means_open(
    client: Client, seeded: dict[str, Any], member: Callable[..., dict[str, str]]
) -> None:
    """No zone and no blocks: the whole round is free for both."""
    body = free_time(client, seeded["series_open_id"], member("2"))

    assert body == {
        "start": "2026-01-05T00:00:00Z",
        "end": "2026-01-12T00:00:00Z",
        "hours": 168.0,
        "ranges": [{"start": "2026-01-05T00:00:00Z", "end": "2026-01-12T00:00:00Z"}],
        "blocked1": [],
        "blocked2": [],
    }


def test_the_event_zone_moves_the_round_window(
    client: Client, seeded: dict[str, Any], member: Callable[..., dict[str, str]]
) -> None:
    """The free-time read takes the round window of the event's zone: midnight
    in Auckland on 5 January is 11:00 UTC the day before."""
    with Session.begin() as session:
        event = session.get(Season, seeded["season_id"])
        assert event is not None
        event.round_end_zone = "Pacific/Auckland"

    body = free_time(client, seeded["series_open_id"], member("2"))

    assert (body["start"], body["end"]) == (
        "2026-01-04T11:00:00Z",
        "2026-01-11T11:00:00Z",
    )


def test_a_player_with_blocks_but_no_timezone_counts_as_free(
    client: Client, seeded: dict[str, Any], member: Callable[..., dict[str, str]]
) -> None:
    p2 = seeded["player_ids"][1]
    set_zone(p2, "Europe/London")
    add_block(client, member("2"), weekdays=127)
    set_zone(p2, None)

    assert free_time(client, seeded["series_open_id"], member("2"))["hours"] == 168.0


def test_the_free_time_names_whose_block_is_whose(
    client: Client, seeded: dict[str, Any], member: Callable[..., dict[str, str]]
) -> None:
    """A block lands in its own side's list, the other side stays empty, and no
    label or id travels. P2 is player 1 of the open series, P4 player 2."""
    p2, p4 = seeded["player_ids"][1], seeded["player_ids"][3]
    for player in (p2, p4):
        set_zone(player, "Europe/London")
    asleep = {
        "label": "Asleep",
        "weekdays": 127,
        "start_local": "00:00",
        "end_local": "08:00",
    }
    night = {"start": "2026-01-05T00:00:00Z", "end": "2026-01-05T08:00:00Z"}

    made = add_block(client, member("2"), **asleep)
    on_p2 = client.get(
        f"/player-series/{seeded['series_open_id']}/free-time", headers=member("4")
    )
    client.delete(f"/player-blocks/repeating/{made['id']}", headers=member("2"))
    add_block(client, member("4"), **asleep)
    on_p4 = client.get(
        f"/player-series/{seeded['series_open_id']}/free-time", headers=member("2")
    )

    assert set(on_p2.json()) == {
        "start",
        "end",
        "hours",
        "ranges",
        "blocked1",
        "blocked2",
    }
    assert "Asleep" not in on_p2.text
    assert on_p2.json()["hours"] == on_p4.json()["hours"] == 7 * 16
    assert on_p2.json()["ranges"] == on_p4.json()["ranges"]
    assert on_p2.json()["ranges"][0] == {
        "start": "2026-01-05T08:00:00Z",
        "end": "2026-01-06T00:00:00Z",
    }
    assert (on_p2.json()["blocked1"][0], on_p2.json()["blocked2"]) == (night, [])
    assert (on_p4.json()["blocked2"][0], on_p4.json()["blocked1"]) == (night, [])


def test_each_side_answers_its_own_blocks(
    client: Client, seeded: dict[str, Any], member: Callable[..., dict[str, str]]
) -> None:
    """Two players who block overlapping hours: each list holds that player's
    own hours, and the shared ranges hold what neither blocked."""
    for player in (seeded["player_ids"][1], seeded["player_ids"][3]):
        set_zone(player, "Europe/London")
    add_block(client, member("2"), weekdays=127)
    add_block(client, member("4"), weekdays=127, start_local="12:00", end_local="20:00")

    body = free_time(client, seeded["series_open_id"], member("2"))

    assert len(body["blocked1"]) == len(body["blocked2"]) == 7
    assert body["blocked1"][0] == {
        "start": "2026-01-05T09:00:00Z",
        "end": "2026-01-05T17:00:00Z",
    }
    assert body["blocked2"][0] == {
        "start": "2026-01-05T12:00:00Z",
        "end": "2026-01-05T20:00:00Z",
    }
    assert body["hours"] == 7 * 13
    assert body["ranges"][0] == {
        "start": "2026-01-05T00:00:00Z",
        "end": "2026-01-05T09:00:00Z",
    }


def test_a_block_across_the_window_edge_is_clipped(
    client: Client, seeded: dict[str, Any], member: Callable[..., dict[str, str]]
) -> None:
    """Busy days that start before the round and end after it read as the part
    inside the window only."""
    set_zone(seeded["player_ids"][1], "Europe/London")
    for first, last in (("2026-01-03", "2026-01-06"), ("2026-01-11", "2026-01-15")):
        resp = client.post(
            "/player-blocks/busy",
            json={"first_day": first, "last_day": last},
            headers=member("2"),
        )
        assert resp.status_code == 201, resp.text

    body = free_time(client, seeded["series_open_id"], member("2"))

    assert body["blocked1"] == [
        {"start": "2026-01-05T00:00:00Z", "end": "2026-01-07T00:00:00Z"},
        {"start": "2026-01-11T00:00:00Z", "end": "2026-01-12T00:00:00Z"},
    ]
    assert body["blocked2"] == []
    assert body["hours"] == 4 * 24


def test_a_window_can_be_asked_for(
    client: Client, seeded: dict[str, Any], member: Callable[..., dict[str, str]]
) -> None:
    body = free_time(
        client,
        seeded["series_open_id"],
        member("2"),
        start="2026-03-09T00:00:00Z",
        end="2026-03-10T00:00:00Z",
    )

    assert body["hours"] == 24.0


@pytest.mark.parametrize(
    "query",
    [
        {"start": "2026-03-09T00:00:00Z"},
        {"start": "2026-03-09T00:00:00Z", "end": "2026-03-09T00:00:00Z"},
        {"start": "2026-03-01T00:00:00Z", "end": "2026-04-02T00:00:00Z"},
    ],
)
def test_a_half_empty_or_too_long_window_is_refused(
    client: Client,
    seeded: dict[str, Any],
    member: Callable[..., dict[str, str]],
    query: dict[str, str],
) -> None:
    resp = client.get(
        f"/player-series/{seeded['series_open_id']}/free-time",
        params=query,
        headers=member("2"),
    )

    assert resp.status_code == 400, resp.text


def test_a_player_reads_only_a_series_they_play(
    client: Client, seeded: dict[str, Any], member: Callable[..., dict[str, str]]
) -> None:
    """P3 plays the other series, and captains nothing."""
    resp = client.get(
        f"/player-series/{seeded['series_open_id']}/free-time", headers=member("3")
    )

    assert resp.status_code == 403, resp.text
    assert resp.json() == {"error": "not_authorized_for_this_series"}


def test_an_admin_reads_any_series(
    client: Client, seeded: dict[str, Any], auth_headers: dict[str, str]
) -> None:
    assert free_time(client, seeded["series_open_id"], auth_headers)["hours"] == 168.0


@pytest.fixture
def captain(
    client: Client,
    seeded: dict[str, Any],
    auth_headers: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> dict[str, str]:
    """P1 captains Alpha this season, and his session sends these headers."""
    monkeypatch.delenv("DISCORD_BOT_TOKEN", raising=False)
    resp = client.put(
        f"/events/{seeded['season_id']}/teams/{seeded['team_a_id']}/captains",
        json={"captain_ids": [seeded["player_ids"][0]]},
        headers=auth_headers,
    )
    assert resp.status_code == 200, resp.text

    stub_login(monkeypatch, account={"id": "1", "username": "p1", "avatar": None})
    return SESSION


def test_a_captain_reads_a_series_of_his_team(
    client: Client, seeded: dict[str, Any], captain: dict[str, str]
) -> None:
    """P1 does not play the open series; P2 plays it for Alpha."""
    body = free_time(client, seeded["series_open_id"], captain)
    assert body["hours"] == 168.0
    assert body["blocked1"] == [] and body["blocked2"] == []


def test_a_captain_does_not_read_a_series_of_another_team(
    client: Client, seeded: dict[str, Any], captain: dict[str, str]
) -> None:
    """The same two teams met in another season; P1's seat is this season's."""
    with Session.begin() as session:
        season = Season(name="Other Season", series_per_round=2)
        session.add(season)
        session.flush()
        match = Match(
            team1_id=seeded["team_a_id"],
            team2_id=seeded["team_b_id"],
            season_id=ident(season),
            playday=1,
        )
        session.add(match)
        session.flush()
        series = Series(
            match_id=ident(match),
            player1_id=seeded["player_ids"][1],
            player2_id=seeded["player_ids"][3],
            host_player_id=seeded["player_ids"][1],
        )
        session.add(series)
        session.flush()
        series_id = ident(series)

    resp = client.get(f"/player-series/{series_id}/free-time", headers=captain)

    assert resp.status_code == 403, resp.text


def test_an_event_without_scheduling_refuses_the_free_time(
    client: Client, seeded: dict[str, Any], member: Callable[..., dict[str, str]]
) -> None:
    with Session.begin() as session:
        season = session.get(Season, seeded["season_id"])
        assert season is not None
        season.scheduling_enabled = False

    resp = client.get(
        f"/player-series/{seeded['series_open_id']}/free-time", headers=member("2")
    )

    assert resp.status_code == 403, resp.text
    assert resp.json() == {"error": "scheduling_disabled", "message": NO_SCHEDULING}


@pytest.fixture
def statements() -> Iterator[list[str]]:
    """Every SQL statement the app sends while the test runs."""
    seen: list[str] = []
    with Session() as session:
        engine = session.get_bind()

    def record(conn: object, cursor: object, statement: str, *args: object) -> None:
        seen.append(statement)

    event.listen(engine, "before_cursor_execute", record)
    yield seen
    event.remove(engine, "before_cursor_execute", record)


def test_nothing_writes_the_round_answer(
    client: Client,
    seeded: dict[str, Any],
    member: Callable[..., dict[str, str]],
    statements: list[str],
) -> None:
    """A busy range over the whole round is still only a hint."""
    p2 = seeded["player_ids"][1]
    set_zone(p2, "Europe/London")
    headers = member("2")

    made = add_block(client, headers)
    client.put(
        f"/player-blocks/repeating/{made['id']}", json={"label": "Job"}, headers=headers
    )
    client.post(
        "/player-blocks/busy",
        json={"first_day": "2026-01-05", "last_day": "2026-01-11"},
        headers=headers,
    )
    body = free_time(client, seeded["series_open_id"], headers)
    client.delete(f"/player-blocks/repeating/{made['id']}", headers=headers)

    assert body["hours"] == 0
    assert statements
    assert not [sql for sql in statements if "round_availability" in sql]
    # Round 1 reads as blocked out, derived on the read: no row names a writer
    rows = AvailabilityService().for_user(p2, seeded["season_id"])
    assert [
        (row.playday, row.available, row.blocked_out, row.set_by_user_id)
        for row in rows
    ] == [(1, False, True, None)]


def test_a_series_with_no_sides_has_no_free_time(
    client: Client, seeded: dict[str, Any], member: Callable[..., dict[str, str]]
) -> None:
    """A generated bracket series fills its sides when its feeders are scored,
    so until then there is no second player to share a window with."""
    series_id = seeded["series_open_id"]
    with Session.begin() as session:
        series = session.get(Series, series_id)
        assert series is not None
        series.player2_id = None

    resp = client.get(f"/player-series/{series_id}/free-time", headers=member("2"))
    assert resp.status_code == 400, resp.text


def pair_free_time(
    client: Client,
    seeded: dict[str, Any],
    headers: dict[str, str],
    pair: tuple[int, int],
    playday: int = 1,
) -> Any:  # noqa: ANN401  # a JSON body
    return client.get(
        f"/events/{seeded['season_id']}/rounds/{playday}/free-time",
        params={"player1_id": pair[0], "player2_id": pair[1]},
        headers=headers,
    )


def test_a_captain_reads_the_free_time_of_a_pair_of_his_round(
    client: Client, seeded: dict[str, Any], captain: dict[str, str]
) -> None:
    """P1 captains Alpha, and P2 plays for Alpha; the answer has the series
    read's shape, and nobody blocked anything, so the whole round is open."""
    p2, p3 = seeded["player_ids"][1], seeded["player_ids"][2]

    resp = pair_free_time(client, seeded, captain, (p2, p3))

    assert resp.status_code == 200, resp.text
    assert resp.json() == {
        "start": "2026-01-05T00:00:00Z",
        "end": "2026-01-12T00:00:00Z",
        "hours": 168.0,
        "ranges": [{"start": "2026-01-05T00:00:00Z", "end": "2026-01-12T00:00:00Z"}],
        "blocked1": [],
        "blocked2": [],
    }
    assert pair_free_time(client, seeded, captain, (p3, p2)).status_code == 200


def test_the_pair_free_time_is_never_stored_in_a_shared_cache(
    client: Client, seeded: dict[str, Any], captain: dict[str, str]
) -> None:
    p2, p3 = seeded["player_ids"][1], seeded["player_ids"][2]

    resp = pair_free_time(client, seeded, captain, (p2, p3))

    assert resp.headers["cache-control"] == "private, max-age=30"
    assert resp.headers["vary"] == "Authorization"


def test_the_pair_names_whose_block_is_whose(
    client: Client, seeded: dict[str, Any], captain: dict[str, str]
) -> None:
    """Each list holds the blocked hours of the player named in that place of
    the pair, and no label or id travels. P2 sleeps until eight, P3 works
    from noon to eight in the evening, every day, both on London time."""
    p2, p3 = seeded["player_ids"][1], seeded["player_ids"][2]
    for player in (p2, p3):
        set_zone(player, "Europe/London")
    with Session.begin() as session:
        session.add_all(
            [
                UserBlock(
                    user_id=p2,
                    label="Asleep",
                    weekdays=127,
                    start_local=time(0, 0),
                    end_local=time(8, 0),
                ),
                UserBlock(
                    user_id=p3,
                    weekdays=127,
                    start_local=time(12, 0),
                    end_local=time(20, 0),
                ),
            ]
        )
    asleep = {"start": "2026-01-05T00:00:00Z", "end": "2026-01-05T08:00:00Z"}
    working = {"start": "2026-01-05T12:00:00Z", "end": "2026-01-05T20:00:00Z"}

    body = pair_free_time(client, seeded, captain, (p2, p3)).json()
    turned = pair_free_time(client, seeded, captain, (p3, p2)).json()

    assert "Asleep" not in json.dumps(body)
    assert (body["blocked1"][0], body["blocked2"][0]) == (asleep, working)
    assert (turned["blocked1"][0], turned["blocked2"][0]) == (working, asleep)
    assert body["hours"] == turned["hours"] == 7 * 8
    assert body["ranges"][0] == {
        "start": "2026-01-05T08:00:00Z",
        "end": "2026-01-05T12:00:00Z",
    }


def test_the_pair_hours_cover_the_round_asked_for(
    client: Client, seeded: dict[str, Any], captain: dict[str, str]
) -> None:
    """Round 1 runs from 5 to 11 January 2026 and round 2 the week after."""
    p2, p3 = seeded["player_ids"][1], seeded["player_ids"][2]
    set_zone(p2, "Europe/London")
    with Session.begin() as session:
        session.add(
            UserBusy(user_id=p2, first_day=date(2026, 1, 5), last_day=date(2026, 1, 11))
        )

    round_one = pair_free_time(client, seeded, captain, (p2, p3)).json()
    assert round_one["hours"] == 0.0
    assert round_one["ranges"] == []
    assert round_one["blocked1"] == [
        {"start": "2026-01-05T00:00:00Z", "end": "2026-01-12T00:00:00Z"}
    ]
    round_two = pair_free_time(client, seeded, captain, (p2, p3), playday=2).json()
    assert round_two["hours"] == 168.0
    assert round_two["blocked1"] == []


def test_a_captain_does_not_read_a_pair_of_two_other_players(
    client: Client, seeded: dict[str, Any], captain: dict[str, str]
) -> None:
    """P3 and P4 both play for Beta; P1 captains Alpha."""
    p3, p4 = seeded["player_ids"][2], seeded["player_ids"][3]

    resp = pair_free_time(client, seeded, captain, (p3, p4))

    assert resp.status_code == 403, resp.text
    assert resp.json() == {"error": "not_authorized_for_this_pair"}


def test_a_captain_does_not_read_a_pair_of_another_event(
    client: Client, seeded: dict[str, Any], captain: dict[str, str]
) -> None:
    """P1's seat is Alpha in the seeded event only, and Alpha fields P2 in the
    other event too; a seat carries no rights outside its own event."""
    p2, p3 = seeded["player_ids"][1], seeded["player_ids"][2]
    with Session.begin() as session:
        other = add_season(session, 1, name="Other Event", series_per_round=2)
        event_id = ident(other)
        session.add(
            DBUserTeamSeason(
                user_id=p2, team_id=seeded["team_a_id"], season_id=event_id
            )
        )

    resp = client.get(
        f"/events/{event_id}/rounds/1/free-time",
        params={"player1_id": p2, "player2_id": p3},
        headers=captain,
    )

    assert resp.status_code == 403, resp.text
    assert resp.json() == {"error": "not_authorized_for_this_pair"}


def outsider() -> int:
    """A player of no team in the seeded event."""
    with Session.begin() as session:
        user = User(
            name="P5",
            battle_tags=active("P5#5555"),
            discordTag="p5",
            discordId="5",
            race=Race.HU,
        )
        session.add(user)
        session.flush()
        return ident(user)


def test_a_captain_does_not_read_a_pair_that_holds_an_outsider(
    client: Client, seeded: dict[str, Any], captain: dict[str, str]
) -> None:
    """P2 plays for the captain's own team, and P5 takes no part in the event;
    pairing the two would otherwise read any user in the app."""
    p2 = seeded["player_ids"][1]

    resp = pair_free_time(client, seeded, captain, (p2, outsider()))

    assert resp.status_code == 403, resp.text
    assert resp.json() == {"error": "not_authorized_for_this_pair"}


def test_a_captain_reads_a_pair_that_holds_a_player_of_another_team(
    client: Client, seeded: dict[str, Any], captain: dict[str, str]
) -> None:
    """P2 plays for Alpha, which P1 captains, and P3 for Beta; both take part."""
    p2, p3 = seeded["player_ids"][1], seeded["player_ids"][2]

    resp = pair_free_time(client, seeded, captain, (p2, p3))

    assert resp.status_code == 200, resp.text
    assert resp.json()["hours"] == 168.0


def test_an_admin_does_not_read_a_pair_that_holds_an_outsider(
    client: Client, seeded: dict[str, Any], auth_headers: dict[str, str]
) -> None:
    """An admin passes the captain rule; both players still take part."""
    p3 = seeded["player_ids"][2]

    resp = pair_free_time(client, seeded, auth_headers, (p3, outsider()))

    assert resp.status_code == 403, resp.text
    assert resp.json() == {"error": "not_authorized_for_this_pair"}


def test_a_player_of_the_pair_does_not_read_it(
    client: Client, seeded: dict[str, Any], member: Callable[..., dict[str, str]]
) -> None:
    """The pair read is a captain's tool; a player captains nothing here."""
    p2, p3 = seeded["player_ids"][1], seeded["player_ids"][2]

    resp = pair_free_time(client, seeded, member("2"), (p2, p3))

    assert resp.status_code == 403, resp.text


def test_an_admin_reads_a_pair_of_any_team_in_the_event(
    client: Client, seeded: dict[str, Any], auth_headers: dict[str, str]
) -> None:
    """An admin holds no seat, and P3 and P4 both play for Beta."""
    p3, p4 = seeded["player_ids"][2], seeded["player_ids"][3]

    resp = pair_free_time(client, seeded, auth_headers, (p3, p4))

    assert resp.status_code == 200, resp.text
    assert resp.json()["hours"] == 168.0


def test_an_event_without_scheduling_refuses_the_pair_hours(
    client: Client, seeded: dict[str, Any], auth_headers: dict[str, str]
) -> None:
    with Session.begin() as session:
        season = session.get(Season, seeded["season_id"])
        assert season is not None
        season.scheduling_enabled = False
    p2, p3 = seeded["player_ids"][1], seeded["player_ids"][2]

    resp = pair_free_time(client, seeded, auth_headers, (p2, p3))

    assert resp.status_code == 403, resp.text
    assert resp.json()["error"] == "scheduling_disabled"


def test_a_round_that_does_not_exist_is_not_found(
    client: Client, seeded: dict[str, Any], auth_headers: dict[str, str]
) -> None:
    p2, p3 = seeded["player_ids"][1], seeded["player_ids"][2]

    resp = pair_free_time(client, seeded, auth_headers, (p2, p3), playday=99)

    assert resp.status_code == 404, resp.text
