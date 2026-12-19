"""The series one member cast: `GET /users/{user_id}/casts`.

The player page's Casts card reads it. Each row is the upcoming list's row,
with only that member's cast in `casts`, newest first and the untimed last.
"""

from datetime import timedelta
from typing import Any

import pytest
from httpx2 import Client

from app.core.db import Session
from app.models.base import ident
from app.models.enums import EventKind
from app.models.series import Series
from app.models.series_cast import SeriesCast
from app.models.types import utcnow
from tests.test_discord_cast_post import as_member, claim
from tests.test_home_hub import CHANNEL, VOD, event_with_series, fixture_series
from tests.test_query_budget import count_statements

# What a claim of twitch.tv/gnlcaster stores
CLAIMED = "https://twitch.tv/gnlcaster"
OTHER = "https://www.twitch.tv/othercaster"
YOUTUBE = "https://www.youtube.com/live/abc123XYZ"


@pytest.fixture
def cast(
    client: Client, seeded: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> dict[str, Any]:
    """P1 claims a cup series still to play, the seeded played series with its
    VOD and the seeded open series, which has no time. P2 claims the cup series too."""
    _, second, third, _ = seeded["player_ids"]
    with Session() as session:
        cup = event_with_series(
            session,
            name="Autumn Cup",
            short_name="W3C",
            kind=EventKind.cup,
            stage_name="Group stage",
            round_name=None,
            players=(second, third),
            when=utcnow() + timedelta(days=1),
        )
        session.commit()
        cup_id = ident(cup)
    as_member(monkeypatch, "1")
    claim(client, cup_id)
    claim(client, seeded["series_played_id"], vod_url=VOD)
    claim(client, seeded["series_open_id"])
    as_member(monkeypatch, "2")
    claim(client, cup_id, channel_url=OTHER)
    return {**seeded, "cup_series_id": cup_id}


def read(client: Client, user_id: int, query: str = "") -> tuple[list[Any], str]:
    resp = client.get(f"/users/{user_id}/casts{query}")
    assert resp.status_code == 200, resp.text
    return resp.json(), resp.headers["X-Total-Count"]


def test_a_member_gets_each_series_they_cast_newest_first_with_only_their_own_cast(
    client: Client, cast: dict[str, Any]
) -> None:
    first = cast["player_ids"][0]
    rows, total = read(client, first)

    # the series still to play is the newest, and the one with no time comes last
    assert [row["id"] for row in rows] == [
        cast["cup_series_id"],
        cast["series_played_id"],
        cast["series_open_id"],
    ]
    assert total == "3"
    assert [[own["user_id"] for own in row["casts"]] for row in rows] == [[first]] * 3
    cup, played, untimed = rows
    (own,) = cup["casts"]
    assert (own["name"], own["channel_url"]) == ("P1", CLAIMED)
    assert "vod_url" not in own
    assert (cup["event"], cup["stage"], cup["round"]) == (
        "Autumn Cup",
        "Group stage",
        "Round 2",
    )
    assert played["casts"][0]["vod_url"] == VOD
    assert (played["player1_score"], played["player2_score"]) == (2, 1)
    assert (played["event"], played["round"], played["team1"]["name"]) == (
        "Season 1",
        "Round 1",
        "Alpha",
    )
    assert "date_time" not in untimed
    # the row carries the claims in `casts`, never the hub's one cast
    assert "cast" not in cup


def test_another_members_cast_on_the_same_series_is_not_in_casts(
    client: Client, cast: dict[str, Any]
) -> None:
    first, second, _, _ = cast["player_ids"]
    rows, total = read(client, second)
    assert total == "1"
    (row,) = rows
    assert row["id"] == cast["cup_series_id"]
    assert [(c["user_id"], c["channel_url"]) for c in row["casts"]] == [(second, OTHER)]

    cup = read(client, first)[0][0]
    assert [c["user_id"] for c in cup["casts"]] == [first]


def test_a_played_series_cast_on_a_youtube_stream_carries_it_as_its_vod(
    client: Client, seeded: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    third = seeded["player_ids"][2]
    as_member(monkeypatch, "3")
    claim(client, seeded["series_open_id"], channel_url=YOUTUBE)
    (row,), _ = read(client, third)
    assert "vod_url" not in row["casts"][0]

    with Session() as session:
        series = session.get(Series, seeded["series_open_id"])
        assert series is not None
        series.player1_score, series.player2_score = 2, 0
        session.commit()

    (row,), _ = read(client, third)
    (claim_row,) = row["casts"]
    assert (claim_row["channel_url"], claim_row["vod_url"]) == (YOUTUBE, YOUTUBE)
    # a derived VOD was never pasted, so it has no time
    assert "vod_added_at" not in claim_row


def test_a_page_answers_its_rows_and_the_header_counts_them_all(
    client: Client, cast: dict[str, Any]
) -> None:
    first = cast["player_ids"][0]
    rows, total = read(client, first, "?limit=1&offset=1")
    assert [row["id"] for row in rows] == [cast["series_played_id"]]
    assert total == "3"

    assert read(client, first, "?offset=3") == ([], "3")
    assert client.get(f"/users/{first}/casts?limit=51").status_code == 422


def test_a_series_of_an_unpublished_event_is_left_out(
    client: Client, cast: dict[str, Any]
) -> None:
    """A draft pairing holds no claim at all: a cast names a series."""
    first, second, _, _ = cast["player_ids"]
    with Session() as session:
        hidden = event_with_series(
            session,
            name="Hidden Cup",
            short_name="HC",
            kind=EventKind.cup,
            stage_name=None,
            round_name=None,
            players=(first, second),
            when=utcnow() + timedelta(days=2),
            published=False,
        )
        session.add(
            SeriesCast(series_id=ident(hidden), user_id=first, channel_url=CHANNEL)
        )
        session.commit()

    rows, total = read(client, first)
    # it would sort first if it rode at all
    assert [row["id"] for row in rows] == [
        cast["cup_series_id"],
        cast["series_played_id"],
        cast["series_open_id"],
    ]
    assert total == "3"


def test_an_unknown_member_answers_404_and_a_member_with_no_casts_an_empty_list(
    client: Client, seeded: dict[str, Any]
) -> None:
    resp = client.get("/users/999999/casts")
    assert resp.status_code == 404
    assert resp.json() == {"error": "User not found: 999999"}

    assert read(client, seeded["player_ids"][3]) == ([], "0")


def test_the_list_is_cached_at_the_edge_and_costs_the_same_for_one_row_or_twenty(
    client: Client, seeded: dict[str, Any]
) -> None:
    """One statement reads the member and the count; the page then costs what
    one upcoming list costs: its statement, its loads, the round names and the
    rating pass, which spends one statement per finished event of the page."""
    from app.services import home

    first, second, third, _ = seeded["player_ids"]
    with Session() as session:
        for index in range(20):
            scored = index % 2 == 0
            series = fixture_series(
                session,
                seeded,
                index=index,
                players=(second, third),
                when=utcnow() - timedelta(days=index + 1),
                scored=scored,
            )
            session.add(
                SeriesCast(
                    series_id=ident(series),
                    user_id=first,
                    channel_url=CHANNEL,
                    vod_url=VOD if scored else None,
                )
            )
        session.commit()

    resp = client.get(f"/users/{first}/casts")
    assert resp.headers["cache-control"] == (
        "public, s-maxage=120, stale-while-revalidate=600"
    )
    assert resp.headers["access-control-allow-origin"] == "*"

    with count_statements() as twenty:
        rows, total = home.casts_of(first, limit=20, offset=0)
    assert (len(rows), total) == (20, 20)
    with count_statements() as one:
        assert len(home.casts_of(first, limit=1, offset=0)[0]) == 1
    # every row is a fixture of the one finished seeded season
    assert twenty[0] == one[0] == 14

    with count_statements() as past_the_end:
        assert home.casts_of(first, limit=20, offset=20) == ([], 20)
    assert past_the_end[0] == 1
