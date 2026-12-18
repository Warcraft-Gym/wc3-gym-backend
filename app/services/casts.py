"""The casts of a series: who streams it, on which channel.

Any member claims a series once. The owner of a claim, or an admin, changes
its channel or removes it. A cast the importer wrote has no owner, so only
an admin touches it. Each write redraws the Discord cards that list the casts.
"""

from contextlib import suppress
from datetime import datetime, timedelta

from sqlalchemy import Subquery, exists, func
from sqlalchemy.orm import Session as OrmSession
from sqlmodel import col, select

from app.core.db import Session
from app.core.exceptions import ApiError, BadRequestError, NotFoundError
from app.models.discord_post import DiscordPost
from app.models.series import Series, SeriesPublic, has_result
from app.models.series_cast import (
    CastPublic,
    SeriesCast,
    channel_host,
    is_video_url,
)
from app.models.types import _twitch_channel, utcnow
from app.models.user import User
from app.services import discord_posts

# A cast series counts as on now from half an hour before its time to four hours after
WINDOW_BEFORE = timedelta(minutes=30)
WINDOW_AFTER = timedelta(hours=4)

# How far back last_channel looks for a Twitch channel
LAST_CLAIMS = 10

# The reminder goes out this far before the start. The job behind it runs every
# few minutes, so the audience sees the card about ten minutes before the games.
REMINDER_LEAD = timedelta(minutes=15)
# A scheduled run can be late; a series that started this recently still gets its card
REMINDER_LATE = timedelta(minutes=30)


def _first_claims() -> Subquery:
    """Each claimed series with the time of its first claim, as a subquery."""
    return (
        select(
            col(SeriesCast.series_id).label("series_id"),
            func.min(col(SeriesCast.created_at)).label("at"),
        )
        .group_by(col(SeriesCast.series_id))
        .subquery()
    )


def starting_soon(now: datetime) -> list[tuple[int, datetime, datetime]]:
    """The claimed series about to start and not yet played, soonest first, each
    with its start and the time of its first claim."""
    claimed = _first_claims()
    with Session() as session:
        rows = session.execute(
            select(col(Series.id), col(Series.date_time), claimed.c.at)
            .join(claimed, claimed.c.series_id == col(Series.id))
            .where(
                col(Series.date_time) >= now - REMINDER_LATE,
                col(Series.date_time) <= now + REMINDER_LEAD,
                col(Series.player1_score).is_(None),
                col(Series.player2_score).is_(None),
            )
            .order_by(col(Series.date_time))
        ).all()
    return [(series_id, starts, at) for series_id, starts, at in rows if starts]


def missed(now: datetime, since: datetime) -> list[int]:
    """The claimed series that started between `since` and REMINDER_LATE before
    `now` without their reminder card, though claimed in time to get one."""
    claimed = _first_claims()
    carded = exists().where(
        col(DiscordPost.kind) == discord_posts.REMINDER,
        col(DiscordPost.subject_id) == col(Series.id),
    )
    with Session() as session:
        rows = session.execute(
            select(col(Series.id), col(Series.date_time), claimed.c.at)
            .join(claimed, claimed.c.series_id == col(Series.id))
            .where(
                col(Series.date_time) >= since,
                col(Series.date_time) < now - REMINDER_LATE,
                ~carded,
            )
            .order_by(col(Series.date_time))
        ).all()
    return [
        series_id
        for series_id, date_time, at in rows
        if date_time is not None and at < date_time + REMINDER_LATE
    ]


def next_reminder(now: datetime, until: datetime) -> datetime | None:
    """When the next reminder card falls due, up to `until`: REMINDER_LEAD before
    the soonest claimed series still to be played that has no card yet.

    A series already due and still without its card (a post that failed) answers
    `now`, so the next run tries again.
    """
    with Session() as session:
        rows = session.execute(
            select(col(Series.id), col(Series.date_time))
            .where(
                col(Series.id).in_(select(col(SeriesCast.series_id))),
                col(Series.date_time) >= now - REMINDER_LATE,
                col(Series.date_time) <= until + REMINDER_LEAD,
                col(Series.player1_score).is_(None),
                col(Series.player2_score).is_(None),
            )
            .order_by(col(Series.date_time))
        ).all()
    for series_id, date_time in rows:
        if date_time is not None and not discord_posts.reminded(series_id):
            return max(date_time - REMINDER_LEAD, now)
    return None


def on_now(series: SeriesPublic, now: datetime) -> bool:
    """A claimed series with no result, inside its window. No platform is asked."""
    if not series.casts or series.date_time is None:
        return False
    if has_result(series):
        return False
    return series.date_time - WINDOW_BEFORE <= now <= series.date_time + WINDOW_AFTER


def _rows(session: OrmSession, series_id: int) -> list[CastPublic]:
    series = session.get(Series, series_id)
    scored = has_result(series) if series else False
    rows = session.scalars(
        select(SeriesCast)
        .where(col(SeriesCast.series_id) == series_id)
        .order_by(col(SeriesCast.id))
    )
    return [CastPublic.from_cast(row, scored) for row in rows]


def _owned(
    session: OrmSession, series_id: int, cast_id: int, user_id: int | None, admin: bool
) -> SeriesCast:
    row = session.get(SeriesCast, cast_id)
    if not row or row.series_id != series_id:
        raise NotFoundError("Cast not found")
    if not admin and (user_id is None or row.user_id != user_id):
        raise ApiError(403, {"error": "Only the caster or an admin edits a cast"})
    return row


def for_series(series_id: int) -> list[CastPublic]:
    with Session() as session:
        if not session.get(Series, series_id):
            raise NotFoundError("Series not found")
        return _rows(session, series_id)


def claim(
    series_id: int, user_id: int, channel_url: str, vod_url: str | None = None
) -> list[CastPublic]:
    """Add the account's claim; the account claims a series once.

    A series with a result has nothing left to stream, so it is claimed with a VOD.
    A Twitch channel claimed fills the account's profile channel when that is empty.
    """
    with Session.begin() as session:
        series = session.get(Series, series_id)
        if not series:
            raise NotFoundError("Series not found")
        if not vod_url and has_result(series):
            raise BadRequestError("This series is over; a VOD link is needed")
        taken = session.scalar(
            select(SeriesCast.id).where(
                col(SeriesCast.series_id) == series_id,
                col(SeriesCast.user_id) == user_id,
            )
        )
        if taken:
            raise BadRequestError("You already cast this series")
        profile = session.get(User, user_id)
        # The profile's normaliser refuses a YouTube link and a Twitch video
        if profile and not profile.twitch_url:
            with suppress(ValueError):
                profile.twitch_url = _twitch_channel(channel_url)
        session.add(
            SeriesCast(
                series_id=series_id,
                user_id=user_id,
                channel_url=channel_url,
                vod_url=vod_url,
                vod_added_at=utcnow() if vod_url else None,
            )
        )
        session.flush()
        rows = _rows(session, series_id)
        over = has_result(series)
    # A series that is over is claimed for its VOD alone: its result card lists it
    if over:
        discord_posts.refresh_series(series_id, (discord_posts.RESULT,))
    else:
        discord_posts.post_cast(series_id)
    return rows


def update(
    series_id: int, cast_id: int, user_id: int | None, admin: bool, channel_url: str
) -> list[CastPublic]:
    with Session.begin() as session:
        row = _owned(session, series_id, cast_id, user_id, admin)
        row.channel_url = channel_url
        session.flush()
        rows = _rows(session, series_id)
    # the claim card links the channel, and the result card does when it is the video
    discord_posts.refresh_series(series_id, (discord_posts.CAST, discord_posts.RESULT))
    return rows


def set_vod(
    series_id: int,
    cast_id: int,
    user_id: int | None,
    admin: bool,
    vod_url: str | None,
) -> list[CastPublic]:
    """Paste, replace or clear the VOD. When it was added is kept: a Twitch VOD expires."""
    with Session.begin() as session:
        row = _owned(session, series_id, cast_id, user_id, admin)
        row.vod_url = vod_url
        row.vod_added_at = utcnow() if vod_url else None
        session.flush()
        rows = _rows(session, series_id)
    # the result card lists the VODs
    discord_posts.refresh_series(series_id, (discord_posts.RESULT,))
    return rows


def unclaim(series_id: int, cast_id: int, user_id: int | None, admin: bool) -> None:
    with Session.begin() as session:
        session.delete(_owned(session, series_id, cast_id, user_id, admin))
    # the cards name the casters and their VODs, so they drop the one who left
    discord_posts.refresh_series(series_id, (discord_posts.CAST, discord_posts.RESULT))


def last_channel(user_id: int) -> str | None:
    """The Twitch channel to pre-fill the next claim with: the profile's, else the
    newest claim's that is a Twitch channel and not a video.

    A YouTube link never pre-fills: a YouTube cast links the stream itself, pasted
    for each series, and that stream is its VOD.
    """
    with Session() as session:
        profile = session.get(User, user_id)
        if profile and profile.twitch_url:
            return profile.twitch_url
        urls = session.scalars(
            select(SeriesCast.channel_url)
            .where(col(SeriesCast.user_id) == user_id)
            .order_by(col(SeriesCast.id).desc())
            .limit(LAST_CLAIMS)
        )
        return next(
            (
                url
                for url in urls
                if channel_host(url) == "twitch.tv" and not is_video_url(url)
            ),
            None,
        )
