"""The home hub reads: the next booked, the claimed, the cast and the newest
played series of the GNL, and the full list of booked series of the whole site,
across every event kind.

Four short lists answer the hub in one request, the two played ones in a single
read. Each read costs one statement plus the loads of a reduced series; the
round and the stage of every row come in one more, which played rows hold a
stored replay in one more, and one pass names the race of both sides and rates
it. None of them grows with the number of rows. The upcoming list is the first
of those lists across every event kind and without its cap, at the same cost as
one list. The series one member cast answer in the same rows, at the cost of
one list and one count.
"""

from datetime import datetime, timedelta
from functools import cache
from typing import Any, NamedTuple

from sqlalchemy import Integer, Select, and_, bindparam, func, or_, select
from sqlalchemy.orm import Session as OrmSession
from sqlalchemy.orm import aliased
from sqlalchemy.sql.elements import ColumnElement
from sqlmodel import col

from app.core.db import Session
from app.core.exceptions import NotFoundError
from app.models.base import ident
from app.models.enums import EventKind
from app.models.event_stage import EventStage
from app.models.home import HomeSeries, HomeSeriesRow, UpcomingSeriesRow
from app.models.league import League
from app.models.match import Match
from app.models.relationships import DBEventRound
from app.models.season import Season
from app.models.series import Series, SeriesPublic
from app.models.series_cast import SeriesCast
from app.models.series_replay import DBSeriesReplay
from app.models.types import utcnow
from app.models.user import User
from app.services import derived, replays

# How long each list is; the hub draws no more than this
NEXT = 5
CASTS_UPCOMING = 3
CASTS_RECENT = 4
RECENT = 5
# A cast link that is itself a video, as LIKE patterns over the lower-cased URL
VIDEO_LINKS = (
    "%youtube.com/watch%",
    "%youtube.com/live/%",
    "%youtu.be/%",
    "%twitch.tv/videos/%",
)

# The upcoming list stops here; a season books far fewer series at once
UPCOMING = 100

# How long a started series with no result stays in the booked lists
GRACE = timedelta(hours=2)


class _Labelled(NamedTuple):
    """One series with the event parts its context label is written from."""

    series: Series
    league: str | None
    event: str | None
    playday: int | None
    event_id: int


class _Round(NamedTuple):
    """What a series' round is called and which stage it sits in."""

    name: str | None
    number: int | None
    stage: str | None


def _unplayed() -> ColumnElement[bool]:
    """A series with neither map score written."""
    return and_(
        col(Series.player1_score).is_(None), col(Series.player2_score).is_(None)
    )


def _played() -> ColumnElement[bool]:
    """A series that carries a result."""
    return or_(
        col(Series.player1_score).is_not(None), col(Series.player2_score).is_not(None)
    )


def _published(ids: bool = False, kind: EventKind | None = None) -> Select[Any]:
    """Every series of a published event, of `kind` when given, with the event
    parts of its label; with `ids`, the series id alone, as a subquery that
    stands alone.

    A fixture names its event; a series the stage engine generated names it
    through the round it plays in. The event joins under an alias and the round
    answers as a subquery, because a statement that loads a Season may not also
    join `event_round`: the round count of a season is itself a subquery over
    that table.
    """
    # An id subquery takes an unnamed alias, so it never shadows the outer one
    event = aliased(Season) if ids else aliased(Season, name="home_event")
    round_event = (
        select(col(DBEventRound.season_id))
        .where(col(DBEventRound.id) == col(Series.round_id))
        .scalar_subquery()
    )
    columns = (
        (col(Series.id),)
        if ids
        else (
            Series,
            col(League.short_name),
            col(event.name),
            col(Match.playday),
            col(event.id),
        )
    )
    stmt = (
        select(*columns)
        .outerjoin(Match, col(Match.id) == col(Series.match_id))
        .join(event, col(event.id) == func.coalesce(col(Match.season_id), round_event))
    )
    shown = [col(event.published).is_(True)]
    if kind is not None:
        shown.append(col(event.kind) == kind)
    if ids:
        return stmt.where(*shown).correlate(None)
    return (
        stmt.outerjoin(League, col(League.id) == col(event.league_id))
        .where(*shown)
        .options(*Series._list_eager_options())
    )


def _claimed() -> Select[Any]:
    """The series a caster claimed. It stands alone: auto-correlation would
    otherwise leave the subquery without a table of its own."""
    return select(col(SeriesCast.series_id)).select_from(SeriesCast).correlate(None)


def _rows(
    session: OrmSession, stmt: Select[Any], params: dict[str, Any] | None = None
) -> list[_Labelled]:
    return [_Labelled(*row) for row in session.execute(stmt, params).unique().all()]


def _rounds(session: OrmSession, series_ids: set[int]) -> dict[int, _Round]:
    """The round and the stage of every named series, in one statement."""
    if not series_ids:
        return {}
    rows = session.execute(
        select(
            col(Series.id),
            col(DBEventRound.name),
            col(DBEventRound.number),
            col(EventStage.name),
        )
        .join(DBEventRound, col(DBEventRound.id) == col(Series.round_id))
        .outerjoin(EventStage, col(EventStage.id) == col(DBEventRound.stage_id))
        .where(col(Series.id).in_(series_ids))
    ).all()
    return {row[0]: _Round(*row[1:]) for row in rows}


def _round_label(row: _Labelled, found: _Round | None) -> str | None:
    """What the label calls the round: its name, else its number, else the playday."""
    if found and found.name:
        return found.name
    number = found.number if found and found.number is not None else row.playday
    return f"Round {number}" if number is not None else None


def _booked(now: datetime, kind: EventKind | None = None) -> Select[Any]:
    """The booked series still to play, of `kind` when given, in time order. A
    series that has started but carries no result is still what is on now."""
    return (
        _published(kind=kind)
        .where(col(Series.date_time) >= now - GRACE, _unplayed())
        .order_by(col(Series.date_time), col(Series.id))
    )


def _named(
    session: OrmSession, lists: list[list[_Labelled]]
) -> tuple[dict[int, SeriesPublic], dict[int, HomeSeriesRow]]:
    """Every series of those lists as its public row and its hub row.

    A series may sit in two lists, so the pass names and rates it once.
    """
    seen = {ident(row.series): row for rows in lists for row in rows}
    public = {key: SeriesPublic.from_series(row.series) for key, row in seen.items()}
    events = {key: row.event_id for key, row in seen.items()}
    derived.fill_signup_races(session, list(public.values()), events)
    derived.fill_mmrs(session, list(public.values()), events)
    rounds = _rounds(session, set(seen))
    made = {
        key: HomeSeriesRow.from_series(
            public[key],
            league=row.league,
            event=row.event,
            stage=rounds[key].stage if key in rounds else None,
            round_name=_round_label(row, rounds.get(key)),
        )
        for key, row in seen.items()
    }
    return public, made


def _newest_played() -> Select[Any]:
    """The ids of the played series of published GNL events that carry a
    time, newest first. Both played lists draw from it, so their caps count
    GNL series."""
    return (
        _published(ids=True, kind=EventKind.gnl)
        .where(col(Series.date_time).is_not(None), _played())
        .order_by(col(Series.date_time).desc(), col(Series.id).desc())
    )


@cache
def _played_statements() -> tuple[Select[Any], Select[Any]]:
    """Both played lists in one read, and the series of `series_ids` that hold
    a stored replay.

    The read answers the `RECENT` newest played series and the `CASTS_RECENT`
    newest of them a cast holds a VOD of, newest first, each row flagged
    `recent` and `cast` by the list it rides in.
    """
    recent = col(Series.id).in_(_newest_played().limit(RECENT))
    # A played series has a VOD: a pasted one, or the video it was cast on
    with_vod = col(Series.id).in_(
        _claimed().where(
            or_(
                col(SeriesCast.vod_url).is_not(None),
                *(
                    func.lower(col(SeriesCast.channel_url)).like(link)
                    for link in VIDEO_LINKS
                ),
            )
        )
    )
    cast = col(Series.id).in_(_newest_played().where(with_vod).limit(CASTS_RECENT))
    both = (
        _published()
        .add_columns(recent.label("recent"), cast.label("cast"))
        .where(or_(recent, cast))
        .order_by(col(Series.date_time).desc(), col(Series.id).desc())
    )
    series_id = col(DBSeriesReplay.series_id)
    stored = (
        select(series_id)
        .where(series_id.in_(bindparam("series_ids", expanding=True)))
        .distinct()
    )
    return both, stored


def series() -> HomeSeries:
    """The four lists the hub draws, of published GNL events only: what is
    booked next, what is claimed, what was cast and has a VOD, and what was
    played last. A row of the two played lists carries the most games its
    series can hold and whether it has a stored replay, never how many: that
    would tell the score."""
    now = utcnow()
    both, stored = _played_statements()
    with Session() as session:
        booked = _booked(now, EventKind.gnl)
        lists = [
            _rows(session, booked.limit(NEXT)),
            _rows(
                session,
                booked.where(col(Series.id).in_(_claimed())).limit(CASTS_UPCOMING),
            ),
        ]
        played = session.execute(both).unique().all()
        lists += [
            [_Labelled(*row[:5]) for row in played if row.cast],
            [_Labelled(*row[:5]) for row in played if row.recent],
        ]
        _, made = _named(session, lists)
        rows = [[made[ident(row.series)] for row in found] for found in lists]
        # No played series sits in a booked list, so only played rows carry these
        held = {ident(row.series): row.series for found in lists[2:] for row in found}
        if held:
            for key, found in held.items():
                made[key].games = replays.games_of(found)
            for key in session.scalars(stored, {"series_ids": list(held)}):
                made[key].replays = True
        return HomeSeries(
            next=rows[0], casts_upcoming=rows[1], casts_recent=rows[2], recent=rows[3]
        )


def upcoming() -> list[UpcomingSeriesRow]:
    """Every booked series still to play, of every published event, in time
    order, each with every claim on it."""
    with Session() as session:
        rows = _rows(session, _booked(utcnow()).limit(UPCOMING))
        public, made = _named(session, [rows])
        return [
            UpcomingSeriesRow.from_row(
                made[ident(row.series)], public[ident(row.series)].casts
            )
            for row in rows
        ]


@cache
def _cast_statements() -> tuple[Select[Any], Select[Any]]:
    """The member `user_id` with the count of the series they cast, and the
    page `limit`, `offset` of those series, newest first and the untimed last."""
    user_id = bindparam("user_id", type_=Integer)
    cast = _published().where(
        col(Series.id).in_(_claimed().where(col(SeriesCast.user_id) == user_id))
    )
    total = select(func.count()).select_from(cast.subquery()).scalar_subquery()
    member = select(col(User.id), total.label("total")).where(col(User.id) == user_id)
    page = (
        cast.order_by(col(Series.date_time).desc().nulls_last(), col(Series.id).desc())
        .limit(bindparam("limit", type_=Integer))
        .offset(bindparam("offset", type_=Integer))
    )
    return member, page


def casts_of(
    user_id: int, limit: int, offset: int
) -> tuple[list[UpcomingSeriesRow], int]:
    """One page of the series a member cast, of every published event, each
    with that member's cast alone, and their count. An unknown member raises
    NotFoundError."""
    member, page = _cast_statements()
    with Session() as session:
        found = session.execute(member, {"user_id": user_id}).first()
        if found is None:
            raise NotFoundError(f"User not found: {user_id}")
        if offset >= found.total:
            return [], found.total
        params = {"user_id": user_id, "limit": limit, "offset": offset}
        rows = _rows(session, page, params)
        public, made = _named(session, [rows])
        return [
            UpcomingSeriesRow.from_row(
                made[key],
                [cast for cast in public[key].casts if cast.user_id == user_id],
            )
            for key in (ident(row.series) for row in rows)
        ], found.total
