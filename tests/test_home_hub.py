"""The home hub read: four short series lists of the GNL in one answer.

`GET /home/series` needs no token. It answers what is booked next, what a
caster claimed, what was cast and has a VOD, and what was played last, of GNL
events only. A draft pairing and an unpublished event never ride in it, and the
answer stays small enough to travel on every visit to the home page. The
upcoming list, `GET /home/series/upcoming`, holds every booked series of every
event kind.
"""

import gzip
import json
from datetime import datetime, timedelta
from typing import Any

import pytest
from httpx2 import Client
from sqlalchemy.orm import Session as OrmSession

from app.core.db import Session
from app.models.base import ident
from app.models.draft_series import DraftSeries
from app.models.enums import EntrantKind, EventKind, LeagueKind, Race, StageFormat
from app.models.event_stage import EventStage
from app.models.league import League
from app.models.match import Match
from app.models.relationships import DBEventRound, DBUserSeasonSignup
from app.models.season import Season
from app.models.series import Series
from app.models.series_cast import SeriesCast
from app.models.series_replay import DBSeriesReplay
from app.models.team import Team
from app.models.types import utcnow
from app.models.user import User
from app.models.w3c_stats import W3CStats
from tests.test_query_budget import count_statements

VOD = "https://www.twitch.tv/videos/12345"
CHANNEL = "https://www.twitch.tv/gnlcaster"

# The wire body of every home page visit stays under this; the raw body is larger
EGRESS_CEILING = 4096
# A new field on a row shows here first, before the edge compresses the answer
RAW_CEILING = 10752


def event_with_series(
    session: OrmSession,
    *,
    name: str,
    short_name: str,
    kind: EventKind,
    stage_name: str | None,
    round_name: str | None,
    players: tuple[int, int],
    when: datetime,
    published: bool = True,
) -> Series:
    """One event of its own league, with one stage, one round and one series.

    The series names no fixture, the way a cup or a KOTH night plays it.
    """
    league = League(
        name=f"{name} League", short_name=short_name, kind=LeagueKind.custom
    )
    session.add(league)
    session.flush()
    event = Season(
        name=name,
        league_id=ident(league),
        kind=kind,
        entrant_kind=EntrantKind.solo,
        series_per_round=1,
        published=published,
    )
    session.add(event)
    session.flush()
    stage = EventStage(
        event_id=ident(event),
        position=1,
        name=stage_name,
        format=StageFormat.single_elimination,
    )
    session.add(stage)
    session.flush()
    round_row = DBEventRound(
        stage_id=ident(stage), season_id=ident(event), number=2, name=round_name
    )
    session.add(round_row)
    session.flush()
    series = Series(
        round_id=ident(round_row),
        player1_id=players[0],
        player2_id=players[1],
        host_player_id=players[0],
        date_time=when,
    )
    session.add(series)
    session.flush()
    return series


def icon(index: int) -> str:
    """A team icon URL of the length the blob store writes, about ninety characters."""
    return (
        "https://q7w2x9k4m1n8p3v6.public.blob.vercel-storage.com"
        f"/team-icons/team-{index:02d}-Ab3xK9zQ2w6tYu.png"
    )


def fixture_series(
    session: OrmSession,
    seeded: dict[str, Any],
    *,
    index: int,
    players: tuple[int, int],
    when: datetime,
    scored: bool,
) -> Series:
    """One GNL fixture of two teams of its own, each with an icon, and its series."""
    teams = [
        Team(
            name=f"Tower Rush {index * 2 + side}",
            league_id=seeded["league_id"],
            icon_url=icon(index * 2 + side),
        )
        for side in (0, 1)
    ]
    session.add_all(teams)
    session.flush()
    match = Match(
        team1_id=ident(teams[0]),
        team2_id=ident(teams[1]),
        season_id=seeded["season_id"],
        playday=index % 4 + 1,
    )
    session.add(match)
    session.flush()
    series = Series(
        match_id=ident(match),
        player1_id=players[0],
        player2_id=players[1],
        host_player_id=players[0],
        date_time=when,
        player1_score=2 if scored else None,
        player2_score=1 if scored else None,
    )
    session.add(series)
    session.flush()
    return series


def stored(session: OrmSession, series_id: int, *games: int) -> None:
    """A stored replay of each of those games of the series."""
    session.add_all(
        DBSeriesReplay(
            series_id=series_id,
            game_no=game_no,
            key=f"replays/{series_id}/game{game_no}.w3g",
        )
        for game_no in games
    )


@pytest.fixture
def hub(seeded: dict[str, Any]) -> dict[str, Any]:
    """A GNL series, a cup series and a KOTH series booked in that order. The
    hub lists hold the GNL one alone; the upcoming list holds all three.

    The GNL players hold a season signup and a W3C rating, so their row names
    a race and a rating.
    """
    now = utcnow()
    first, second, third, fourth = seeded["player_ids"]
    with Session() as session:
        gnl = session.get(Series, seeded["series_open_id"])
        assert gnl is not None
        gnl.date_time = now + timedelta(hours=1)
        # the GNL season runs, so its rows read the current rating
        season = session.get(Season, seeded["season_id"])
        assert season is not None
        season.end_date = (now + timedelta(days=30)).date()
        session.add_all(
            DBUserSeasonSignup(
                user_id=user_id, season_id=seeded["season_id"], race=race
            )
            for user_id, race in ((second, Race.OC), (fourth, Race.UD))
        )
        session.add_all(
            [
                W3CStats(user_id=second, race=Race.OC, wc3_season=20, mmr=1400),
                W3CStats(user_id=fourth, race=Race.UD, wc3_season=20, mmr=1300),
            ]
        )
        cup = event_with_series(
            session,
            name="Autumn Cup",
            short_name="W3C",
            kind=EventKind.cup,
            stage_name="Group stage",
            round_name=None,
            players=(first, third),
            when=now + timedelta(hours=2),
        )
        koth = event_with_series(
            session,
            name="Weekly KOTH",
            short_name="KOTH",
            kind=EventKind.koth,
            stage_name=None,
            round_name="Bracket A",
            players=(first, fourth),
            when=now + timedelta(hours=3),
        )
        session.commit()
        ids = {"cup_series_id": ident(cup), "koth_series_id": ident(koth)}
    return {**seeded, **ids, "now": now}


def read(client: Client) -> dict[str, Any]:
    resp = client.get("/home/series")
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_the_upcoming_list_answers_every_event_kind_in_time_order(
    client: Client, hub: dict[str, Any]
) -> None:
    """The upcoming list labels each event kind; the hub answers the GNL row
    alone, in the same shape."""
    rows = read_upcoming(client)
    assert [row["id"] for row in rows] == [
        hub["series_open_id"],
        hub["cup_series_id"],
        hub["koth_series_id"],
    ]

    gnl, cup, koth = rows
    # The label in parts, the fixture teams, and no key at all for an empty field
    assert (gnl["league"], gnl["event"], gnl.get("stage"), gnl["round"]) == (
        "SL",
        "Season 1",
        None,
        "Round 1",
    )
    assert (gnl["team1"]["name"], gnl["team2"]["name"]) == ("Alpha", "Beta")
    assert (cup["league"], cup["event"], cup["stage"], cup["round"]) == (
        "W3C",
        "Autumn Cup",
        "Group stage",
        "Round 2",
    )
    assert (koth.get("stage"), koth["round"]) == (None, "Bracket A")
    # A series the entrants play themselves names no team
    assert "team1" not in cup and "team2" not in cup

    # One player shape: id, name, country, the race the row names, one rating
    assert gnl["player1"] == {
        "id": hub["player_ids"][1],
        "name": "P2",
        "country": "US",
        "race": "OC",
        "mmr": 1400,
    }
    assert gnl["player2"]["mmr"] == 1300
    assert "player1_score" not in gnl

    (hub_row,) = read(client)["next"]
    assert "cast" not in hub_row
    assert hub_row == {key: value for key, value in gnl.items() if key != "casts"}


def test_a_draft_pairing_and_an_unpublished_event_never_show(
    client: Client, hub: dict[str, Any]
) -> None:
    now = hub["now"]
    first, second, third, _ = hub["player_ids"]
    with Session() as session:
        session.add(
            DraftSeries(
                match_id=hub["match_id"],
                date_time=now + timedelta(minutes=5),
                player1_id=first,
                player2_id=third,
                host_player_id=first,
            )
        )
        event_with_series(
            session,
            name="Hidden Season",
            short_name="HS",
            kind=EventKind.gnl,
            stage_name=None,
            round_name=None,
            players=(first, second),
            when=now + timedelta(minutes=10),
            published=False,
        )
        session.commit()

    # Both would sort ahead of the booked GNL series, and neither is in the answer
    assert [row["id"] for row in read(client)["next"]] == [hub["series_open_id"]]


def test_a_claimed_series_rides_in_casts_upcoming(
    client: Client, hub: dict[str, Any]
) -> None:
    with Session() as session:
        session.add(
            SeriesCast(
                series_id=hub["series_open_id"],
                user_id=hub["player_ids"][0],
                channel_url=CHANNEL,
            )
        )
        session.commit()

    body = read(client)
    (row,) = body["casts_upcoming"]
    assert row["id"] == hub["series_open_id"]
    assert row["cast"] == {"name": "P1", "url": CHANNEL}
    # The same series still sits in the next list, with the same cast
    assert body["next"][0]["cast"]["url"] == CHANNEL
    assert body["casts_recent"] == []


def test_a_finished_casted_series_shows_with_its_score(
    client: Client, hub: dict[str, Any]
) -> None:
    with Session() as session:
        # The channel-only claim is written first, so a fallback names the wrong caster
        session.add_all(
            [
                SeriesCast(
                    series_id=hub["series_played_id"],
                    user_id=hub["player_ids"][1],
                    channel_url=CHANNEL,
                ),
                SeriesCast(
                    series_id=hub["series_played_id"],
                    user_id=hub["player_ids"][0],
                    channel_url=CHANNEL,
                    vod_url=VOD,
                ),
            ]
        )
        # A played series whose only claim holds no VOD is not a recent cast
        channel_only = fixture_series(
            session,
            hub,
            index=9,
            players=(hub["player_ids"][0], hub["player_ids"][2]),
            when=hub["now"] - timedelta(days=1),
            scored=True,
        )
        session.add(
            SeriesCast(
                series_id=ident(channel_only),
                user_id=hub["player_ids"][0],
                channel_url=CHANNEL,
            )
        )
        session.commit()

    body = read(client)
    # The channel-only series is newer, so it would sort first if it rode at all
    assert [row["id"] for row in body["casts_recent"]] == [hub["series_played_id"]]
    row = body["casts_recent"][0]
    assert (row["player1_score"], row["player2_score"]) == (2, 1)
    assert row["cast"] == {"name": "P1", "url": VOD}
    assert hub["series_played_id"] not in [next_row["id"] for next_row in body["next"]]


def played_with_one_cast(hub: dict[str, Any], channel_url: str) -> int:
    """A played series of yesterday whose only claim links `channel_url`; its id."""
    with Session() as session:
        played = fixture_series(
            session,
            hub,
            index=9,
            players=(hub["player_ids"][0], hub["player_ids"][2]),
            when=hub["now"] - timedelta(days=1),
            scored=True,
        )
        session.add(
            SeriesCast(
                series_id=ident(played),
                user_id=hub["player_ids"][0],
                channel_url=channel_url,
            )
        )
        session.commit()
        return ident(played)


def test_a_youtube_stream_cast_rides_in_casts_recent(
    client: Client, hub: dict[str, Any]
) -> None:
    stream = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    played_id = played_with_one_cast(hub, stream)
    (row,) = read(client)["casts_recent"]
    assert row["id"] == played_id
    assert row["cast"] == {"name": "P1", "url": stream}


@pytest.mark.parametrize("channel_url", [CHANNEL, "https://www.youtube.com/@gnlcaster"])
def test_a_channel_cast_with_no_vod_stays_out_of_casts_recent(
    client: Client, hub: dict[str, Any], channel_url: str
) -> None:
    played_with_one_cast(hub, channel_url)
    assert read(client)["casts_recent"] == []


def test_recent_holds_the_played_series_newest_first(
    client: Client, hub: dict[str, Any]
) -> None:
    """Newest first, the later id first at the same time, of published GNL
    events only, a fixture or a stage series. A series with no result or no
    time never rides in it."""
    now = hub["now"]
    first, second, third, fourth = hub["player_ids"]
    with Session() as session:
        gnl = fixture_series(
            session,
            hub,
            index=9,
            players=(first, third),
            when=now - timedelta(days=1),
            scored=True,
        )
        playoff = event_with_series(
            session,
            name="Season 1 Playoffs",
            short_name="SP",
            kind=EventKind.gnl,
            stage_name=None,
            round_name=None,
            players=(second, fourth),
            when=now - timedelta(days=1),
        )
        playoff.player1_score, playoff.player2_score = 2, 0
        # Each of these is newer than every row that rides
        untimed = fixture_series(
            session,
            hub,
            index=10,
            players=(second, fourth),
            when=now - timedelta(hours=1),
            scored=True,
        )
        untimed.date_time = None
        hidden = event_with_series(
            session,
            name="Hidden Season",
            short_name="HS",
            kind=EventKind.gnl,
            stage_name=None,
            round_name=None,
            players=(first, second),
            when=now - timedelta(hours=2),
            published=False,
        )
        hidden.player1_score, hidden.player2_score = 2, 1
        fixture_series(
            session,
            hub,
            index=11,
            players=(first, fourth),
            when=now - timedelta(hours=3),
            scored=False,
        )
        session.commit()
        gnl_id, playoff_id = ident(gnl), ident(playoff)

    rows = read(client)["recent"]
    assert [row["id"] for row in rows] == [playoff_id, gnl_id, hub["series_played_id"]]
    assert (rows[0]["event"], rows[0]["player1_score"]) == ("Season 1 Playoffs", 2)


def test_recent_holds_at_most_five(client: Client, hub: dict[str, Any]) -> None:
    """Six played series of this week and the seeded one: the five newest ride."""
    with Session() as session:
        made = [
            ident(
                fixture_series(
                    session,
                    hub,
                    index=index,
                    players=(hub["player_ids"][0], hub["player_ids"][2]),
                    when=hub["now"] - timedelta(days=index),
                    scored=True,
                )
            )
            for index in range(1, 7)
        ]
        session.commit()

    assert [row["id"] for row in read(client)["recent"]] == made[:5]


def test_a_played_row_tells_whether_it_has_replays(
    client: Client, hub: dict[str, Any]
) -> None:
    """Both played lists mark a row with a stored replay, never with how many:
    two files of a best of three would tell a sweep. A row with none and a
    booked row carry no mark."""
    with Session() as session:
        session.add(
            SeriesCast(
                series_id=hub["series_played_id"],
                user_id=hub["player_ids"][0],
                channel_url=CHANNEL,
                vod_url=VOD,
            )
        )
        stored(session, hub["series_played_id"], 1, 2)
        # A result taken back keeps its replays, so a booked series may hold one
        stored(session, hub["series_open_id"], 1)
        bare = fixture_series(
            session,
            hub,
            index=9,
            players=(hub["player_ids"][0], hub["player_ids"][2]),
            when=hub["now"] - timedelta(days=1),
            scored=True,
        )
        session.commit()
        bare_id = ident(bare)

    body = read(client)
    newest, oldest = body["recent"]
    assert (newest["id"], oldest["id"]) == (bare_id, hub["series_played_id"])
    assert "replays" not in newest
    assert oldest["replays"] is True
    assert oldest["cast"] == {"name": "P1", "url": VOD}
    (cast,) = body["casts_recent"]
    assert (cast["id"], cast["replays"]) == (hub["series_played_id"], True)
    assert body["next"][0]["id"] == hub["series_open_id"]
    assert all("replays" not in row for row in body["next"])


def test_a_played_row_names_the_most_games_its_format_allows(
    client: Client, hub: dict[str, Any]
) -> None:
    """The rule of the replay slots: a best of three holds three games, a best
    of five five, and a series with no fixture the best-of-three default. A
    booked row names none."""
    from app.services import replays

    _, second, _, fourth = hub["player_ids"]
    with Session() as session:
        playoff = event_with_series(
            session,
            name="Season 1 Playoffs",
            short_name="SP",
            kind=EventKind.gnl,
            stage_name=None,
            round_name=None,
            players=(second, fourth),
            when=hub["now"] - timedelta(days=1),
        )
        playoff.player1_score, playoff.player2_score = 2, 0
        session.commit()
        playoff_id = ident(playoff)

    body = read(client)
    rows = {row["id"]: row["games"] for row in body["recent"]}
    assert rows == {playoff_id: 3, hub["series_played_id"]: 3}
    assert rows == {key: replays.max_games(key) for key in rows}
    assert all("games" not in row for row in body["next"])

    with Session() as session:
        season = session.get(Season, hub["season_id"])
        assert season is not None
        season.map_rules = "veto,veto,veto,veto,veto"
        session.commit()
    rows = {row["id"]: row["games"] for row in read(client)["recent"]}
    assert rows == {playoff_id: 3, hub["series_played_id"]: 5}
    assert rows == {key: replays.max_games(key) for key in rows}


def test_a_channel_cast_with_no_vod_rides_in_recent_with_no_cast(
    client: Client, hub: dict[str, Any]
) -> None:
    """The card of a played series opens a VOD or nothing, never a channel."""
    played_id = played_with_one_cast(hub, CHANNEL)
    body = read(client)
    assert body["casts_recent"] == []
    row = body["recent"][0]
    assert row["id"] == played_id
    assert "cast" not in row


def played_by_day(hub: dict[str, Any], days: range, vods: set[int]) -> list[int]:
    """A played fixture for each of `days` days ago, newest first, with a VOD
    cast on the days in `vods`; their ids."""
    first, _, third, _ = hub["player_ids"]
    made = []
    with Session() as session:
        for day in days:
            row = fixture_series(
                session,
                hub,
                index=day,
                players=(first, third),
                when=hub["now"] - timedelta(days=day),
                scored=True,
            )
            if day in vods:
                session.add(
                    SeriesCast(
                        series_id=ident(row),
                        user_id=first,
                        channel_url=CHANNEL,
                        vod_url=VOD,
                    )
                )
            made.append(ident(row))
        session.commit()
    return made


def test_both_played_lists_stay_full_when_they_share_no_row(
    client: Client, hub: dict[str, Any]
) -> None:
    """The four newest series with a VOD are all older than the five newest played."""
    ids = played_by_day(hub, range(1, 10), vods={6, 7, 8, 9})
    body = read(client)
    assert [row["id"] for row in body["recent"]] == ids[:5]
    assert [row["id"] for row in body["casts_recent"]] == ids[5:]
    assert all("cast" not in row for row in body["recent"])


def test_a_newest_played_series_with_a_vod_rides_in_both_lists(
    client: Client, hub: dict[str, Any]
) -> None:
    ids = played_by_day(hub, range(1, 8), vods={1, 7})
    body = read(client)
    assert [row["id"] for row in body["recent"]] == ids[:5]
    assert [row["id"] for row in body["casts_recent"]] == [ids[0], ids[6]]
    assert body["recent"][0] == body["casts_recent"][0]
    assert body["recent"][0]["cast"] == {"name": "P1", "url": VOD}


def test_the_played_lists_hold_gnl_series_only(
    client: Client, hub: dict[str, Any]
) -> None:
    """A cup and a KOTH night played yesterday, each cast with a VOD, stay out
    of both played lists, while the GNL series played earlier rides in both.
    The booked cup and KOTH series stay out of the booked list."""
    first, second, third, fourth = hub["player_ids"]
    with Session() as session:
        session.add(
            SeriesCast(
                series_id=hub["series_played_id"],
                user_id=first,
                channel_url=CHANNEL,
                vod_url=VOD,
            )
        )
        for name, short_name, kind, players in (
            ("Winter Cup", "WC", EventKind.cup, (first, second)),
            ("Friday KOTH", "FK", EventKind.koth, (third, fourth)),
        ):
            other = event_with_series(
                session,
                name=name,
                short_name=short_name,
                kind=kind,
                stage_name=None,
                round_name=None,
                players=players,
                when=hub["now"] - timedelta(days=1),
            )
            other.player1_score, other.player2_score = 2, 0
            session.add(
                SeriesCast(
                    series_id=ident(other),
                    user_id=first,
                    channel_url=CHANNEL,
                    vod_url=VOD,
                )
            )
        session.commit()

    body = read(client)
    assert [row["id"] for row in body["recent"]] == [hub["series_played_id"]]
    assert [row["id"] for row in body["casts_recent"]] == [hub["series_played_id"]]
    assert [row["id"] for row in body["next"]] == [hub["series_open_id"]]


def test_newer_cup_series_do_not_push_a_gnl_series_out_of_recent(
    client: Client, hub: dict[str, Any]
) -> None:
    """The cap of five counts GNL series alone."""
    first, second, _, _ = hub["player_ids"]
    with Session() as session:
        for index in range(5):
            cup = event_with_series(
                session,
                name=f"Weekly Cup {index}",
                short_name=f"WC{index}",
                kind=EventKind.cup,
                stage_name=None,
                round_name=None,
                players=(first, second),
                when=hub["now"] - timedelta(hours=index + 1),
            )
            cup.player1_score, cup.player2_score = 2, 1
        session.commit()

    assert [row["id"] for row in read(client)["recent"]] == [hub["series_played_id"]]


def test_the_booked_lists_hold_gnl_series_only(
    client: Client, hub: dict[str, Any]
) -> None:
    """The booked cup and KOTH series, each claimed, stay out of both booked
    lists while the claimed GNL series rides in both; the upcoming list holds
    all three."""
    first = hub["player_ids"][0]
    with Session() as session:
        session.add_all(
            SeriesCast(series_id=hub[key], user_id=first, channel_url=CHANNEL)
            for key in ("series_open_id", "cup_series_id", "koth_series_id")
        )
        session.commit()

    body = read(client)
    assert [row["id"] for row in body["next"]] == [hub["series_open_id"]]
    assert [row["id"] for row in body["casts_upcoming"]] == [hub["series_open_id"]]
    assert [row["id"] for row in read_upcoming(client)] == [
        hub["series_open_id"],
        hub["cup_series_id"],
        hub["koth_series_id"],
    ]


def test_sooner_cup_series_do_not_push_a_gnl_series_out_of_next(
    client: Client, hub: dict[str, Any]
) -> None:
    """The cap of five counts GNL series alone."""
    first, second, _, _ = hub["player_ids"]
    with Session() as session:
        for index in range(5):
            event_with_series(
                session,
                name=f"Weekly Cup {index}",
                short_name=f"WC{index}",
                kind=EventKind.cup,
                stage_name=None,
                round_name=None,
                players=(first, second),
                when=hub["now"] + timedelta(minutes=10 * (index + 1)),
            )
        session.commit()

    assert [row["id"] for row in read(client)["next"]] == [hub["series_open_id"]]


def test_a_started_series_holds_its_place_for_two_hours(
    client: Client, hub: dict[str, Any]
) -> None:
    """The booked lists keep a series two hours past its start, so a cast that
    is live right now still has a card. A result drops it at once."""
    now = hub["now"]
    first, second, third, fourth = hub["player_ids"]
    with Session() as session:
        live = event_with_series(
            session,
            name="Live Playoffs",
            short_name="LP",
            kind=EventKind.gnl,
            stage_name=None,
            round_name=None,
            players=(first, second),
            when=now - timedelta(hours=1),
        )
        stale = event_with_series(
            session,
            name="Stale Playoffs",
            short_name="TP",
            kind=EventKind.gnl,
            stage_name=None,
            round_name=None,
            players=(first, third),
            when=now - timedelta(hours=3),
        )
        scored = event_with_series(
            session,
            name="Scored Playoffs",
            short_name="CP",
            kind=EventKind.gnl,
            stage_name=None,
            round_name=None,
            players=(second, fourth),
            when=now - timedelta(hours=1),
        )
        scored.player1_score, scored.player2_score = 2, 0
        session.add(
            SeriesCast(series_id=ident(live), user_id=first, channel_url=CHANNEL)
        )
        session.commit()
        live_id, stale_id, scored_id = ident(live), ident(stale), ident(scored)

    body = read(client)
    ids = [row["id"] for row in body["next"]]
    # Soonest first, so the series that already started leads the list
    assert ids[0] == live_id
    assert stale_id not in ids
    assert scored_id not in ids
    assert [row["id"] for row in body["casts_upcoming"]] == [live_id]


def test_an_empty_database_answers_four_empty_lists(client: Client) -> None:
    assert read(client) == {
        "next": [],
        "casts_upcoming": [],
        "casts_recent": [],
        "recent": [],
    }


def test_the_hub_read_is_cacheable_at_the_edge(
    client: Client, hub: dict[str, Any]
) -> None:
    resp = client.get("/home/series")
    assert resp.headers["cache-control"] == (
        "public, s-maxage=120, stale-while-revalidate=600"
    )
    # this client sends no Origin, and the copy the edge stores must still read in a browser
    assert resp.headers["access-control-allow-origin"] == "*"


def test_the_hub_costs_a_fixed_number_of_statements(
    client: Client, hub: dict[str, Any]
) -> None:
    """Thirty-one statements: three list statements with their to-one and
    collection loads each, one of them reading both played lists, one for the
    rounds and stages, one that names the played rows with a stored replay,
    and one pass that names and rates every side. None of them grows with the
    rows. The booked list holds a fixture and a stage series of the GNL, and
    the claimed list the stage series."""
    from app.services import home

    first, _, third, _ = hub["player_ids"]
    with Session() as session:
        playoff = event_with_series(
            session,
            name="Season 1 Playoffs",
            short_name="SP",
            kind=EventKind.gnl,
            stage_name="Playoffs",
            round_name=None,
            players=(first, third),
            when=hub["now"] + timedelta(hours=4),
        )
        session.add_all(
            [
                SeriesCast(
                    series_id=ident(playoff),
                    user_id=first,
                    channel_url=CHANNEL,
                ),
                SeriesCast(
                    series_id=hub["series_played_id"],
                    user_id=hub["player_ids"][0],
                    channel_url=CHANNEL,
                    vod_url=VOD,
                ),
            ]
        )
        session.commit()

    with count_statements() as tally:
        answer = home.series()
    assert [len(answer.next), len(answer.casts_upcoming)] == [2, 1]
    # one of them tells the running events from the finished ones
    assert tally[0] == 31


def test_the_worst_case_answer_stays_under_the_egress_ceiling(
    client: Client, seeded: dict[str, Any]
) -> None:
    """Every list at its cap and every row the longest kind there is.

    A GNL fixture row is the worst case: it carries two teams on top of what a
    cup row holds, each with an icon URL of the length the blob store writes.
    Fourteen fixtures fill the four lists with seventeen rows. The five newest
    played ones hold no VOD, so the recent list shares no row with the cast
    one, every played row has stored replays, and no two fixtures share a
    team.
    """
    now = utcnow()
    first, second, third, fourth = seeded["player_ids"]
    with Session() as session:
        # Names of the length players and teams really use
        for index, user_id in enumerate(seeded["player_ids"]):
            player = session.get(User, user_id)
            assert player is not None
            player.name = f"Contender{index:02d}"
            session.add(
                DBUserSeasonSignup(
                    user_id=user_id, season_id=seeded["season_id"], race=Race.OC
                )
            )
            session.add(
                W3CStats(user_id=user_id, race=Race.OC, wc3_season=20, mmr=1400 + index)
            )
        for index in range(14):
            booked = index < 5
            row = fixture_series(
                session,
                seeded,
                index=index,
                players=(first, third) if booked else (second, fourth),
                when=now + timedelta(hours=index + 1)
                if booked
                else now - timedelta(days=index),
                scored=not booked,
            )
            # Three of the booked rows are claimed, and the four oldest played have a VOD
            if booked and index < 3:
                session.add(
                    SeriesCast(series_id=ident(row), user_id=first, channel_url=CHANNEL)
                )
            if index >= 10:
                session.add(
                    SeriesCast(
                        series_id=ident(row),
                        user_id=first,
                        channel_url=CHANNEL,
                        vod_url=VOD,
                    )
                )
            if not booked:
                stored(session, ident(row), 1, 2, 3)
        session.commit()

    answer = read(client)
    assert [len(answer[key]) for key in answer] == [5, 3, 4, 5]
    assert not {row["id"] for row in answer["recent"]} & {
        row["id"] for row in answer["casts_recent"]
    }
    body = json.dumps(answer, separators=(",", ":")).encode()
    # The edge and every browser speak gzip, so the packed body is what crosses the wire
    packed = gzip.compress(body)
    assert len(packed) < EGRESS_CEILING, (len(body), len(packed))
    assert len(body) < RAW_CEILING, len(body)


def read_upcoming(client: Client) -> list[dict[str, Any]]:
    resp = client.get("/home/series/upcoming")
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_the_upcoming_list_holds_every_booked_series_with_its_claims(
    client: Client, hub: dict[str, Any]
) -> None:
    """The hub's booked list without its cap: every event kind in time order,
    each row with every claim on it, so a caster claims from the list."""
    first, second, third, _ = hub["player_ids"]
    with Session() as session:
        session.add(
            SeriesCast(
                series_id=hub["cup_series_id"], user_id=first, channel_url=CHANNEL
            )
        )
        # a draft pairing and an unpublished event never show
        session.add(
            DraftSeries(
                match_id=hub["match_id"],
                date_time=hub["now"] + timedelta(minutes=5),
                player1_id=first,
                player2_id=third,
                host_player_id=first,
            )
        )
        event_with_series(
            session,
            name="Hidden Cup",
            short_name="HC",
            kind=EventKind.cup,
            stage_name=None,
            round_name=None,
            players=(first, second),
            when=hub["now"] + timedelta(minutes=10),
            published=False,
        )
        session.commit()

    rows = read_upcoming(client)

    # the played series of the seed is over, so it is no longer upcoming
    assert [row["id"] for row in rows] == [
        hub["series_open_id"],
        hub["cup_series_id"],
        hub["koth_series_id"],
    ]
    gnl, cup, _ = rows
    assert (gnl["event"], gnl["round"], gnl["team1"]["name"]) == (
        "Season 1",
        "Round 1",
        "Alpha",
    )
    assert gnl["casts"] == []
    (claim,) = cup["casts"]
    assert (claim["user_id"], claim["name"], claim["channel_url"]) == (
        first,
        "P1",
        CHANNEL,
    )
    # the one hub cast is replaced by the claims
    assert "cast" not in cup


def test_the_upcoming_list_is_cached_at_the_edge_and_costs_one_list(
    client: Client, hub: dict[str, Any]
) -> None:
    """One list statement, its loads, the round names and the rating pass."""
    from app.services import home

    resp = client.get("/home/series/upcoming")
    assert resp.headers["cache-control"] == (
        "public, s-maxage=120, stale-while-revalidate=600"
    )
    with count_statements() as tally:
        assert len(home.upcoming()) == 3
    # one of them tells the running events from the finished ones
    assert tally[0] == 16
