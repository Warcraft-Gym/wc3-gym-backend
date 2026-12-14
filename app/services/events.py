"""The events module reads and writes: leagues, events, their stages and phase.

A GNL season is one event of the GNL league, so these reads run over the same
rows the season pages read; the season payloads are unchanged and keep their
own phase word. The event phase is computed on every read and never stored.
"""

import random
import re
from collections import Counter
from collections.abc import Iterable, Sequence
from datetime import UTC, date, datetime, time, timedelta
from typing import Any, NamedTuple

from sqlalchemy import (
    ColumnElement,
    Exists,
    Row,
    and_,
    case,
    delete,
    distinct,
    exists,
    func,
    or_,
    select,
    tuple_,
    update,
)
from sqlalchemy.orm import Mapped, aliased, load_only, noload, selectinload
from sqlalchemy.orm import Session as OrmSession
from sqlalchemy.orm.attributes import instance_state
from sqlmodel import col

from app.core.battle_tags import fold, has_login
from app.core.checkin_hint import (
    availability_hints,
    checkin_refusal,
    checkin_window,
    round_checkin,
    round_window,
)
from app.core.db import Session, rel
from app.core.divisions import cut
from app.core.exceptions import ApiError, BadRequestError, NotFoundError
from app.core.outcome import scored
from app.core.query import QueryElement, QueryUtil
from app.core.security import is_admin
from app.models.base import ident
from app.models.cup_series import CupSeries, CupSeriesSide, CupVetoStep
from app.models.cup_settings import CupPinWrite, CupSettings
from app.models.cup_team import CupTeam, CupTeamInvite, CupTeamMember, team_summary
from app.models.draft_series import DraftSeries
from app.models.enums import (
    EntrantKind,
    EventKind,
    Race,
    SeedSource,
    SignupPolicy,
    StageFormat,
)
from app.models.event_division import (
    EventDivision,
    EventDivisionPublic,
    EventDivisionWrite,
)
from app.models.event_entrant import (
    EntrantAdd,
    EntrantPlacement,
    EntrantSignup,
    EventEntrant,
    EventEntrantPublic,
    SeedWrite,
    TeamMemberPublic,
)
from app.models.event_history import KothHistoryEvent
from app.models.event_stage import EventStage, EventStagePublic, EventStageWrite
from app.models.league import League, LeagueCreate, LeaguePublic, LeagueUpdate
from app.models.map import Map, MapPublic
from app.models.match import Match
from app.models.relationships import (
    DBEventRound,
    DBMapSeason,
    DBTeamSeasonCaptain,
    DBUserSeasonSignup,
    EventRoundPublic,
    SeasonRoundPublic,
    event_rounds,
)
from app.models.round_availability import DBRoundAvailability
from app.models.season import (
    NO_SERIES,
    AvailabilityHint,
    CaptainFixture,
    EventCreate,
    EventPhase,
    EventPublic,
    EventUpdate,
    MemberAction,
    MemberCupTeam,
    MemberEventRow,
    OrganizedEventPublic,
    Season,
    checkin_fields,
    series_counts,
    series_counts_by_event,
    series_scored,
    tier_count,
)
from app.models.series import Series
from app.models.series_veto_step import DBSeriesVetoStep
from app.models.team import Team
from app.models.team_season import DBTeamSeason
from app.models.team_summary import TeamSummaryPublic
from app.models.types import utcnow
from app.models.user import User, UserSummaryPublic
from app.models.user_battle_tag import UserBattleTag
from app.models.user_team_season import DBUserTeamSeason
from app.models.w3c_stats import W3CStats, W3CStatsPublic
from app.services import (
    cup_divisions,
    cup_engine,
    cup_ladder,
    cup_reads,
    cup_recurrence,
    cup_rounds,
    cup_waitlist,
    organizers,
    stage_engine,
)
from app.services.battle_tags import FOLDED_TAG, active_row, attach_tag, person_by_tag
from app.services.series_rules import hold_pool
from app.services.settings import SettingsService
from app.services.users import summary_loads
from app.services.w3c import W3CService
from app.services.w3c_refresh import refresh_rating
from app.services.w3c_stats import (
    in_window,
    summarize,
    w3c_season,
    window,
    window_rows,
)

# The shape of a battle tag: a name, then # and the player's number
BATTLE_TAG = re.compile(r"[^\s#]+#\d{3,8}")

# Maps and rounds are event relationships. The legacy season reads loaded
# them first, but the canonical event payload now carries them too.
_EVENT_OPTIONS = (
    noload(rel(Season.user_teams)),
    noload(rel(Season.teams)),
    selectinload(rel(Season.maps)).joinedload(rel(DBMapSeason.map)),
    selectinload(rel(Season.rounds)),
    noload(rel(Season.signup_users)),
)

# The event columns the member home reads; a read of any other raises
_MEMBER_COLUMNS = load_only(
    rel(Season.kind),
    rel(Season.name),
    rel(Season.league_short_name),
    rel(Season.league_name),
    rel(Season.start_date),
    rel(Season.starts_at),
    rel(Season.end_date),
    rel(Season.published),
    rel(Season.closed_at),
    rel(Season.cancelled_at),
    rel(Season.entrant_kind),
    rel(Season.signups_open),
    rel(Season.checkin_enabled),
    rel(Season.checkin_opens_minutes),
    rel(Season.checkin_closes_minutes),
    rel(Season.checkin_closed_at),
    rel(Season.early_checkin),
    rel(Season.series_per_round),
    rel(Season.page_url),
    rel(Season.round_end_zone),
    rel(Season.team_size),
    raiseload=True,
)

# A player's own signup to a team cup, which takes a team instead
TEAM_CUP_SIGNUP = "This cup signs teams up; sign a team up"
VERIFY_TO_ENTER = 'Verify your battle tag with Battle.net before you sign up: "Verify with Battle.net" on your profile.'

# How many minutes before it starts a cup that names no window opens its check-in
CUP_CHECKIN_MINUTES = 120

# Newest first by when the event starts; an event with neither date sorts last
NEWEST_FIRST = (
    func.coalesce(col(Season.starts_at), col(Season.start_date)).desc().nulls_last(),
    col(Season.id).desc(),
)


def archived_filter(archived: bool) -> ColumnElement[bool]:
    """Keep only the events the KOTH archive maps, or only the others."""
    mapped = col(Season.id).in_(select(col(KothHistoryEvent.event_id)))
    return mapped if archived else ~mapped


# The archived flag of each listed event, read as a column of the list statement
ARCHIVED = archived_filter(True).label("archived")


def phase_of(
    session: OrmSession,
    event: Season,
    counts: tuple[int, int, int] | None = None,
    last_stage: bool | None = None,
) -> EventPhase:
    """The phase of an event, read off what is stored rather than a status column.

    The rungs run from the last one back: an unpublished event is a draft, an
    event an admin closed or whose last stage is played out or whose end has
    passed is finished, one with a series started, or a drawn cup whose start
    has come, is running, then the signup window and the check-in window of
    the next dated round. Seeded is the resting rung.

    Finished takes the last stage: a scored stage with an empty stage after it
    is still running. An event that played nothing is finished once its end
    has passed, which is its end date, else the day it starts on.

    An event whose teams are drafted is finished by the close alone: its
    series are drafted round by round, so neither the last result it holds nor
    its end date ends it.

    Pass `counts` and `last_stage` to reuse one grouped read over a page of
    events.
    """
    if not event.published:
        return "draft"
    if event.closed_at is not None:
        return "finished"
    total, started, scored = (
        counts if counts is not None else series_counts(session, event.id)
    )
    if event.entrant_kind is not EntrantKind.drafted_teams:
        drawn = (
            last_stage
            if last_stage is not None
            else last_stage_drawn(session, [event.id]).get(event.id, True)
        )
        end = event.end_date or (None if total else _start(event))
        if (total and total == scored and drawn) or (end and end < _today()):
            return "finished"
    # A cup series carries no time, so it starts only once it is scored; a drawn
    # cup is running from its start all the same
    if started or (event.kind is EventKind.cup and total and _start_has_come(event)):
        return "running"
    if event.signups_open:
        return "signups_open"
    if event.checkin_enabled:
        # list reads load rounds; a bare event reads them here
        rounds = (
            event.rounds
            if "rounds" not in instance_state(event).unloaded
            else event_rounds(session, ident(event))
        )
        if checkin_open(event, rounds, total > 0):
            return "checkin"
    return "seeded"


def _signups_open(event: Season, phase: EventPhase) -> bool:
    """The stored flag, shut while the event is a draft and once it reads
    finished: a published event takes sign-ups, a draft takes none."""
    return event.signups_open and phase not in ("draft", "finished")


# The stage columns the chain test reads; a later select loads the rest, a session.get each missing column
_STAGE_PLAN = load_only(
    rel(EventStage.event_id),
    rel(EventStage.position),
    rel(EventStage.format),
    rel(EventStage.third_place),
    rel(EventStage.grand_final_modifier),
    rel(EventStage.placement_lives),
    rel(EventStage.series_per_entrant_per_round),
    rel(EventStage.swiss_rounds),
    rel(EventStage.lobby_size),
    rel(EventStage.group_advance),
)


def last_stage_drawn(
    session: OrmSession, event_ids: Sequence[int | None]
) -> dict[int | None, bool]:
    """Whether the last stage of each event is played out, in one grouped read.

    An event whose stages are not written reads True: its rounds carry its
    series and it plays no stage after them. A cup whose playoff is still to
    be drawn reads False, which keeps it running rather than finished. A stage
    that plans as a chain reads False as well: the admin keeps naming series
    until he closes the event, so the chain is played out when he says so.
    """
    ids = [event_id for event_id in event_ids if event_id is not None]
    if not ids:
        return {}
    # A round holds a cup's series or the series of a KOTH or GNL stage, never both
    held = func.count(func.distinct(col(Series.id))) + func.count(
        func.distinct(col(CupSeries.id))
    )
    rows = session.execute(
        select(EventStage, held)
        .options(_STAGE_PLAN)
        .select_from(EventStage)
        .outerjoin(DBEventRound, col(DBEventRound.stage_id) == col(EventStage.id))
        .outerjoin(Series, col(Series.round_id) == col(DBEventRound.id))
        .outerjoin(CupSeries, col(CupSeries.round_id) == col(DBEventRound.id))
        .where(col(EventStage.event_id).in_(ids))
        .group_by(col(EventStage.id))
    ).all()
    last: dict[int | None, tuple[int, bool]] = {}
    for stage, held in rows:
        played_out = bool(held) and not stage_engine._plans_as_chain(stage)
        if stage.position >= last.get(stage.event_id, (0, False))[0]:
            last[stage.event_id] = (stage.position, played_out)
    return {event_id: played_out for event_id, (_, played_out) in last.items()}


def open_rounds(event: Season, rounds: Iterable[DBEventRound]) -> list[DBEventRound]:
    """The dated rounds of an event that are not over, earliest first: a round
    runs until midnight after its last day in the event's zone."""
    now = utcnow()
    dated = sorted(
        (row for row in rounds if row.start_date is not None),
        key=lambda row: (row.start_date, row.number),
    )
    return [row for row in dated if now < (round_window(event, row) or (now, now))[1]]


def next_round(event: Season, rounds: Iterable[DBEventRound]) -> DBEventRound | None:
    """The next dated round of the event: the earliest one that is not over.

    A round with no dates is no round to check into, and a stage that holds no
    rounds at all leaves the event checking in to itself.
    """
    return next(iter(open_rounds(event, rounds)), None)


def checkin_open(event: Season, rounds: Sequence[DBEventRound], drawn: bool) -> bool:
    """Whether a player may check in now, in whichever shape the event takes.

    An event whose next round carries dates checks in to that round, until
    the round ends; every other event checks in to itself, until `drawn`
    says it holds a series. An event with nothing to check into is shut, and
    early check-in takes a player before the window opens.
    """
    round_ = next_round(event, rounds)
    undated = any(row.start_date is None for row in rounds)
    if round_ is None and not undated and _start(event) is None:
        return False
    window = checkin_window(event, round_)
    shut = drawn and round_ is None
    return checkin_refusal(window, utcnow(), event.early_checkin, shut) is None


def _start(event: Season) -> date | None:
    """The day the event starts: its start date, or the day its time falls on."""
    return event.start_date or _day(event)


def _today() -> date:
    return utcnow().date()


def _signup_counts(
    session: OrmSession, event_ids: Sequence[int]
) -> dict[int, tuple[int, int, int]]:
    """For each event, the players in, the ones of them checked in, and the
    ones on the waitlist, in one grouped statement. A player counts once
    however many races they entered, as the event read counts them; a
    withdrawn row counts nowhere."""
    if not event_ids:
        return {}
    player = func.coalesce(
        col(EventEntrant.user_id),
        col(EventEntrant.team_id),
        -col(EventEntrant.cup_team_id),
    )
    present = col(EventEntrant.withdrawn_at).is_(None)
    live = and_(present, col(EventEntrant.waitlisted_at).is_(None))
    checked_in = and_(live, col(EventEntrant.checked_in_at).is_not(None))
    waiting = and_(present, col(EventEntrant.waitlisted_at).is_not(None))
    rows = session.execute(
        select(
            col(EventEntrant.event_id),
            func.count(distinct(case((live, player)))),
            func.count(distinct(case((checked_in, player)))),
            func.count(distinct(case((waiting, player)))),
        )
        .where(col(EventEntrant.event_id).in_(event_ids))
        .group_by(col(EventEntrant.event_id))
    )
    return {event_id: (inn, checked, wait) for event_id, inn, checked, wait in rows}


def _start_has_come(event: Season) -> bool:
    """Whether the event's start is now or past: its start time, else its day."""
    if event.starts_at is not None:
        return event.starts_at <= utcnow()
    start = _start(event)
    return start is not None and start <= _today()


class EventService:
    def get_all(
        self,
        kind: EventKind | None = None,
        league_id: int | None = None,
        published: bool | None = None,
        archived: bool | None = None,
        limit: int | None = None,
        offset: int = 0,
        claims: dict[str, Any] | None = None,
    ) -> tuple[list[EventPublic], int]:
        """One page of events, newest start first, each with its computed phase,
        and the count of every event the filter keeps.

        An unpublished event is a draft only an admin reads, so a caller who
        is not one sees the published rows whatever the filter asks for.
        """
        filters: list[ColumnElement[bool]] = []
        if kind is not None:
            filters.append(col(Season.kind) == kind)
        if league_id is not None:
            filters.append(col(Season.league_id) == league_id)
        if published is not None:
            filters.append(col(Season.published).is_(published))
        if archived is not None:
            filters.append(archived_filter(archived))
        if not is_admin(claims):
            filters.append(col(Season.published).is_(True))
        statement = (
            select(Season)
            .options(*_EVENT_OPTIONS)
            .where(*filters)
            .order_by(*NEWEST_FIRST)
        )
        with Session.begin() as session:
            total = (
                session.scalar(select(func.count()).select_from(Season).where(*filters))
                or 0
            )
            rows = session.execute(
                statement.add_columns(ARCHIVED).offset(offset).limit(limit)
            ).all()
            return _publics(session, rows), total

    def by_ids(self, event_ids: Sequence[int]) -> list[EventPublic]:
        """Those events, newest first, drafts included: the caller runs them."""
        if not event_ids:
            return []
        with Session.begin() as session:
            rows = session.execute(
                select(Season)
                .options(*_EVENT_OPTIONS)
                .add_columns(ARCHIVED)
                .where(col(Season.id).in_(event_ids))
                .order_by(*NEWEST_FIRST)
            ).all()
            return _publics(session, rows)

    def organized(self, event_ids: Sequence[int]) -> list[OrganizedEventPublic]:
        """Those events as `by_ids` reads them, each with how many players are
        in, checked in and waiting, counted for all of them in one statement."""
        events = self.by_ids(event_ids)
        if not events:
            return []
        with Session.begin() as session:
            counts = _signup_counts(session, [event.id for event in events])
        return [
            OrganizedEventPublic.model_validate(
                event.model_dump()
                | dict(
                    zip(
                        ("entrant_count", "checked_in_count", "waitlist_count"),
                        counts.get(event.id, (0, 0, 0)),
                        strict=True,
                    )
                )
            )
            for event in events
        ]

    def search(
        self,
        query: QueryElement | None,
        limit: int | None = None,
        offset: int = 0,
        claims: dict[str, Any] | None = None,
    ) -> list[EventPublic]:
        """Search event fields and apply the same draft visibility as the list."""
        filter = QueryUtil.convert_query_to_db_filter(Season, query)
        if filter is None:
            return []
        statement = (
            select(Season)
            .options(*_EVENT_OPTIONS)
            .where(filter)
            .order_by(col(Season.id).desc())
        )
        if not is_admin(claims):
            statement = statement.where(col(Season.published).is_(True))
        with Session.begin() as session:
            rows = session.execute(
                statement.add_columns(ARCHIVED).offset(offset).limit(limit)
            ).all()
            return _publics(session, rows)

    def get(self, event_id: int, claims: dict[str, Any] | None = None) -> EventPublic:
        """One event with its stages, its divisions and how many entrants it holds.

        A draft is its runners' own, an admin's or an organizer's of the event,
        so every other caller is answered not found, and the qualifiers under a
        published event follow the same rule.
        """
        with Session.begin() as session:
            event = _event(session, event_id, full=True)
            admin = is_admin(claims)
            if (
                not event.published
                and not admin
                and not organizers.runs(claims, event_id)
            ):
                raise NotFoundError(f"Event not found by id: {event_id}")
            public = _public(session, event, full=True, drafts=admin)
            public.archived = (
                event.kind is EventKind.koth
                and session.get(KothHistoryEvent, event_id) is not None
            )
            return public

    def add(self, data: EventCreate, created_by: str | None = None) -> EventPublic:
        """Create an event and the stages it plays, or one default stage.

        A body that leaves `stages` out plays one default stage. A body that
        sends an explicit empty list plays no stage at all, which is what a
        signup-only event is.
        """
        with Session.begin() as session:
            fields = data.model_dump(
                exclude={
                    "stages",
                    "round_count",
                    "map_ids",
                    "uses_divisions",
                    "legs",
                    "points_by_place",
                    "recurrence",
                    "custom_game",
                }
            )
            if "checkin_opens_minutes" not in data.model_fields_set:
                # left out, the check-in opens checkin_days before the start
                del fields["checkin_opens_minutes"]
            checkin_fields(fields)
            _hold_bounds(fields)
            if fields.get("entrant_kind") is None:
                fields["entrant_kind"] = _league_entrant_kind(
                    session, fields.get("league_id")
                )
            event = Season(**fields)
            session.add(event)
            session.flush()
            stages = (
                data.stages
                if "stages" in data.model_fields_set
                else [_default_stage(event)]
            )
            cup = cup_divisions.is_cup(event)
            if data.custom_game:
                if not cup:
                    raise BadRequestError("Only a cup is played as a custom game")
                if len(set(data.map_ids)) != 1:
                    raise BadRequestError(ONE_MAP)
                # every game is played on the cup's one map, so nothing is vetoed
                event.veto_by_best_of = False
            if cup and data.legs:
                # every round of the cup plays its own copy of the stages, and
                # checks its players in per round rather than once for the cup
                cup_rounds.write_legs(session, event, data.legs, stages)
                event.checkin_enabled = False
                if "early_checkin" not in data.model_fields_set:
                    # a player checks in for a round from the day they sign up
                    event.early_checkin = True
            else:
                _write_stages(session, event, stages)
            _write_pool(session, ident(event), data.map_ids)
            if cup:
                cup_divisions.write_settings(
                    session,
                    event,
                    data.uses_divisions,
                    cup_rounds.points_text(data.points_by_place) if data.legs else None,
                    data.custom_game,
                )
                if not data.model_fields_set & {
                    "checkin_days",
                    "checkin_opens_minutes",
                }:
                    # a cup that names no window opens its check-in shortly before it starts
                    event.sqlmodel_update(
                        checkin_fields({"checkin_opens_minutes": CUP_CHECKIN_MINUTES})
                    )
            if data.recurrence is not None:
                if not cup:
                    raise BadRequestError("Only a cup repeats")
                # the cup and its rule are written together, so neither stands alone
                cup_recurrence.create_in(
                    session, event, data.recurrence, created_by or "admin"
                )
            _hold_window(event)
            hold_pool(session, event)
            return _answer(session, ident(event))

    def update(self, event_id: int, data: EventUpdate) -> EventPublic:
        """Change the event fields the body names.

        A cup's Edit cup save also sends its stages, its map pool, its custom
        game choice and its points table, and they are written together, so
        the pool is checked against the stages once both are in.
        """
        with Session.begin() as session:
            event = _event(session, event_id, full=True)
            fields = data.model_dump(
                exclude_unset=True,
                exclude={
                    "round_count",
                    "uses_divisions",
                    "custom_game",
                    "points_by_place",
                    "stages",
                    "map_ids",
                },
            )
            cup = cup_divisions.is_cup(event)
            if cup:
                _hold_cup_mode(session, event, fields, data)
            elif data.model_fields_set & CUP_ONLY:
                raise BadRequestError("Only a cup takes these settings")
            if "league_id" in fields and fields["league_id"] != event.league_id:
                linked_team = session.scalar(
                    select(col(DBTeamSeason.team_id))
                    .where(col(DBTeamSeason.season_id) == event_id)
                    .limit(1)
                )
                entered_team = session.scalar(
                    select(col(EventEntrant.team_id))
                    .where(
                        col(EventEntrant.event_id) == event_id,
                        col(EventEntrant.team_id).is_not(None),
                    )
                    .limit(1)
                )
                if linked_team is not None or entered_team is not None:
                    raise BadRequestError(
                        "Remove the event's teams before changing its league"
                    )
            # a cup's sign-up rules lock at its draw: the field they let in is set
            if cup_divisions.is_cup(event) and any(
                fields[key] != getattr(event, key)
                for key in SIGNUP_RULES & fields.keys()
            ):
                cup_divisions.hold_undrawn(session, event_id, RULES_DRAWN)
            event.sqlmodel_update(checkin_fields(fields))
            _hold_bounds(event.model_dump())
            _hold_window(event)
            if data.model_fields_set & {"pick_ban", "map_rules"}:
                from app.services.series_veto import check_order

                check_order(event)
            if "round_count" in data.model_fields_set:
                from app.services.seasons import fill_rounds

                fill_rounds(session, event, data.round_count or 0)
            if data.uses_divisions is not None and cup:
                cup_divisions.set_uses_divisions(session, event, data.uses_divisions)
            if "starts_at" in fields and cup:
                # a cup over rounds starts with its first round
                cup_rounds.follow_start(session, event)
            if cup:
                _edit_cup(session, event, data)
            if cup and data.model_fields_set & {"entrant_cap", "uses_divisions"}:
                # a cup's places follow its cap and its divisions
                session.flush()
                cup_waitlist.settle(session, event)
            session.flush()
            hold_pool(session, event)
            return _answer(session, ident(event))

    def delete(self, event_id: int) -> None:
        """Delete an event and let its owned rows follow their foreign keys; a
        cup also takes its announcement rows and a rule it was the last cup of."""
        with Session.begin() as session:
            event = _event(session, event_id)
            if cup_divisions.is_cup(event):
                from app.services import cup_announcements

                cup_announcements.forget_cup(session, event_id)
                cup_recurrence.forget_cup(session, event_id)
            session.delete(event)
            session.flush()

    def set_stages(
        self, event_id: int, stages: Sequence[EventStageWrite]
    ) -> EventPublic:
        """Write the event's stage list; the order of the body is the order played.

        The stage at a position is updated in place, so its id holds and the
        rounds, fixtures and series that name it stay. Positions past the end
        are added, and a stage the shorter list drops is refused if it still
        holds rounds. An empty list clears them; the default stage is written
        on create only.
        """
        with Session.begin() as session:
            event = _event(session, event_id)
            if cup_divisions.is_cup(event) and _plays_ffa(stages) != _plays_ffa(
                _stages_of(session, event_id)
            ):
                _hold_unentered(session, event_id)
            _set_stages(session, event, stages)
            hold_pool(session, event)
            return _answer(session, ident(event))

    def set_pool(self, event_id: int, map_ids: list[int]) -> EventPublic:
        """Replace the map pool with these maps, in this order.

        A pool that a veto already reads would change under it, so the pool is
        set before any series of the event holds a veto step.
        """
        with Session.begin() as session:
            event = _event(session, event_id)
            if cup_divisions.custom_game(session, event) and len(set(map_ids)) != 1:
                raise BadRequestError(ONE_MAP)
            _set_pool(session, event, map_ids)
            hold_pool(session, event)
            return _answer(session, event_id)

    def get_leagues(self) -> list[LeaguePublic]:
        """Every league, without its events."""
        with Session.begin() as session:
            leagues = session.scalars(select(League).order_by(col(League.id))).all()
            return [LeaguePublic.model_validate(league) for league in leagues]

    def get_league(
        self,
        league_id: int,
        archived: bool | None = None,
        claims: dict[str, Any] | None = None,
    ) -> LeaguePublic:
        """One league and the events that are its runs, newest start first.

        A draft run reads for an admin only, as the event list does.
        """
        with Session.begin() as session:
            league = session.get(League, league_id)
            if league is None:
                raise NotFoundError(f"League not found by id: {league_id}")
            statement = (
                select(Season)
                .options(*_EVENT_OPTIONS)
                .where(col(Season.league_id) == league_id)
                .order_by(*NEWEST_FIRST)
            )
            if archived is not None:
                statement = statement.where(archived_filter(archived))
            if not is_admin(claims):
                statement = statement.where(col(Season.published).is_(True))
            rows = session.execute(statement.add_columns(ARCHIVED)).all()
            public = LeaguePublic.model_validate(league)
            public.events = _nested(_publics(session, rows))
            return public

    def add_league(self, data: LeagueCreate) -> LeaguePublic:
        with Session.begin() as session:
            league = League(**data.model_dump())
            session.add(league)
            session.flush()
            return LeaguePublic.model_validate(league)

    def update_league(self, league_id: int, data: LeagueUpdate) -> LeaguePublic:
        with Session.begin() as session:
            league = session.get(League, league_id)
            if league is None:
                raise NotFoundError(f"League not found by id: {league_id}")
            league.sqlmodel_update(data.model_dump(exclude_unset=True))
            session.flush()
            return LeaguePublic.model_validate(league)

    def events_for_member(self, user_id: int | None) -> list[MemberEventRow]:
        """The member home's published events, newest first, every kind in one list.

        One function over the event rows replaces the season and KOTH split.
        An archived KOTH night has no account behind its entrants, so it is left out.
        The caller's own state rides on each row: the entrant, the check-in
        shape and window, the next round and the one action the page offers.
        A caller with no id has joined nothing and reads a signup or a view.
        """
        # A round ends up to a day after its UTC date; open_rounds drops the ones over
        since = _today() - timedelta(days=1)
        with Session.begin() as session:
            events = session.scalars(
                select(Season)
                .where(col(Season.published).is_(True), archived_filter(False))
                .options(
                    _MEMBER_COLUMNS,
                    selectinload(
                        rel(Season.rounds).and_(
                            or_(
                                col(DBEventRound.start_date).is_(None),
                                func.coalesce(
                                    col(DBEventRound.end_date),
                                    col(DBEventRound.start_date),
                                )
                                >= since,
                            )
                        )
                    ),
                )
                .order_by(col(Season.id).desc())
            ).all()
            joined, races, teams, gone = _joined_events(session, user_id)
            formats = _cup_formats(session, events)
            ids = [event.id for event in events]
            counts = series_counts_by_event(session, ids)
            drawn = last_stage_drawn(session, ids)
            rounds = {event.id: next_round(event, event.rounds) for event in events}
            # Only an event whose check-in is on and dated shows a hint
            hints = _round_hints(
                session,
                user_id,
                {
                    event.id: round_
                    for event in events
                    if event.checkin_enabled
                    and event.id is not None
                    and (round_ := rounds.get(event.id)) is not None
                },
            )
            answered = _round_answers(session, user_id, rounds)
            fixtures, every = _captain_fixtures(session, user_id, events)
            return [
                _member_row(
                    session,
                    event,
                    counts.get(event.id, NO_SERIES),
                    drawn.get(event.id, True),
                    event.id in joined,
                    joined.get(event.id),
                    races.get(event.id, []),
                    rounds.get(event.id),
                    hints.get(event.id),
                    _answer_time(event, rounds.get(event.id), answered),
                    fixtures.get(event.id) if event.id is not None else None,
                    every.get(event.id, []) if event.id is not None else [],
                    teams.get(ident(event)),
                    formats.get(ident(event), (False, False)),
                    left=event.id in gone and event.id not in joined,
                )
                for event in events
            ]

    # ============ Entrants ============
    def get_entrants(
        self, event_id: int, claims: dict[str, Any] | None = None
    ) -> list[EventEntrantPublic]:
        """Every entrant of the event, seeded ones first, with their warnings.

        An event that hides its seeds answers a caller who does not run it no
        seed numbers, and the list in signup order.
        """
        with Session.begin() as session:
            event = _event(session, event_id)
            shown = organizers.shows_seeds(claims, event)
            order = (
                (col(EventEntrant.seed).nulls_last(), col(EventEntrant.id))
                if shown
                else (col(EventEntrant.id),)
            )
            rows = session.scalars(
                select(EventEntrant)
                .where(col(EventEntrant.event_id) == event_id)
                .order_by(*order)
            ).all()
            return _entrant_publics(session, event, rows, shown)

    def add_entrant(
        self, event_id: int, data: EntrantSignup, claims: dict[str, Any] | None
    ) -> EventEntrantPublic:
        """Sign the caller up, or the team the caller captains."""
        _refresh_for(event_id, data, claims)
        if data.battle_tag and data.team_id is None and data.race is not None:
            with Session.begin() as session:
                event = _event(session, event_id)
                # Closed signups, a draft and a team cup refuse first, and ask nothing
                walk_in = (
                    event.signup_policy is SignupPolicy.anyone
                    and event.signups_open
                    and event.published
                    and not (event.kind is EventKind.cup and event.team_size)
                )
            if walk_in:
                _hold_known_tag(data.battle_tag)
        with Session.begin() as session:
            event = _event(session, event_id)
            if not _signups_open(event, phase_of(session, event)):
                raise BadRequestError("Signups are closed for this event")
            if data.team_id is not None:
                if not is_admin(claims) and data.team_id not in _captains(claims):
                    raise ApiError(
                        403, {"error": "Only a captain of the team enters it"}
                    )
                row = _enter(session, event, data, team_id=data.team_id)
            else:
                # a team cup enters teams: its captain signs one up with its players
                if event.kind is EventKind.cup and event.team_size:
                    raise BadRequestError(TEAM_CUP_SIGNUP)
                user = _signup_user(session, event, data, claims)
                # a player's own cup entry needs a tag Battle.net verified; a tag
                # typed on an event open to anyone names no login
                typed = event.signup_policy is SignupPolicy.anyone and data.battle_tag
                if event.kind is EventKind.cup and not typed:
                    _hold_verified(session, ident(user), own=True)
                row = _enter(
                    session,
                    event,
                    data,
                    user_id=ident(user),
                    may_wait=event.kind is EventKind.cup,
                )
            entrant_id = ident(row)
            shown = organizers.shows_seeds(claims, event)
            public = _entrant_publics(session, event, [row], shown)[0]
        return _after_signup(event_id, entrant_id) or public

    def add_entrant_as_admin(
        self, event_id: int, data: EntrantAdd, synced: bool = False
    ) -> EventEntrantPublic:
        """Enter any player or team, whether signups stand open or not.

        A caller that has just read this player from w3champions says so, and
        the follow-up the event's kind runs asks w3champions no second time.
        An event that checks eligibility holds a hand-added player to it too.
        A cup's hand-added player joins its line like a signup; a runner lets
        one that waits in with `admit_entrant`.
        """
        _refresh_for(event_id, data, None)
        with Session.begin() as session:
            event = _event(session, event_id)
            if data.team_id is not None:
                row = _enter(session, event, data, team_id=data.team_id)
            else:
                row = _enter(
                    session,
                    event,
                    data,
                    user_id=ident(_named_user(session, event, data)),
                    may_wait=event.kind is EventKind.cup,
                )
            entrant_id = ident(row)
            public = _entrant_publics(session, event, [row])[0]
        return _after_signup(event_id, entrant_id, synced) or public

    def withdraw(
        self, event_id: int, claims: dict[str, Any] | None, race: Race | None = None
    ) -> None:
        """Withdraw the caller's own entrant rows: a cup not drawn yet forgets
        them, and any other event stamps them withdrawn and keeps them.

        A race names one row of an event that takes one entry per race; no
        race withdraws every active row of the caller. A KOTH night takes a
        withdraw until it closes or expires, and the rows forfeit what they owe;
        so do the rows of a drawn cup, every open series it still holds.
        """
        with Session.begin() as session:
            event = _event(session, event_id)
            user = _caller(session, claims)
            rows = (
                []
                if user is None
                else session.scalars(
                    select(EventEntrant).where(
                        col(EventEntrant.event_id) == event.id,
                        col(EventEntrant.user_id) == user.id,
                        col(EventEntrant.withdrawn_at).is_(None),
                        *([col(EventEntrant.race) == race] if race else []),
                    )
                ).all()
            )
            if not rows:
                raise NotFoundError("No signup to withdraw")
            if event.kind is EventKind.koth:
                _leave_night(session, event, rows)
            else:
                _withdraw_rows(session, event, rows)

    def admit_entrant(self, event_id: int, entrant_id: int) -> EventEntrantPublic:
        """A runner lets one entrant in off the waitlist, past the places if
        need be, and the line never sends it back.

        A cup over rounds lets a player in between its rounds. Once a cup
        played on one evening is drawn its field is set: a waiting player comes
        in by taking the place of one who has not played, through the replace
        write.
        """
        with Session.begin() as session:
            event = _event(session, event_id)
            row = _entrant(session, event_id, entrant_id)
            if row.waitlisted_at is None or row.withdrawn_at is not None:
                raise BadRequestError("This entrant is not on the waitlist")
            if cup_waitlist.is_set(session, event):
                raise BadRequestError(cup_waitlist.DRAWN)
            cup_waitlist.hold_in(session, row)
            return _entrant_publics(session, event, [row])[0]

    def withdraw_entrant(self, event_id: int, entrant_id: int) -> None:
        """A runner withdraws one entrant, as the entrant's own withdraw does: a
        cup not drawn yet forgets the row, and on a drawn cup the row stays and
        forfeits what it still owes."""
        with Session.begin() as session:
            event = _event(session, event_id)
            if event.kind is EventKind.koth:
                raise BadRequestError("A KOTH night removes a player on its run page")
            row = _entrant(session, event_id, entrant_id)
            if row.withdrawn_at is not None:
                raise BadRequestError("This entrant has withdrawn already")
            _withdraw_rows(session, event, [row])

    def check_in(
        self, event_id: int, entrant_id: int, claims: dict[str, Any] | None
    ) -> EventEntrantPublic:
        """Stamp an entrant as checked in: the caller's own row, or an admin's call.

        This is the event shape of the check-in. An event whose next round
        carries dates checks in per round, through PUT /player-availability.
        A player's own check-in is refused outside the event's window and once
        the event holds a series; a runner's never is.
        """
        with Session.begin() as session:
            event = _event(session, event_id)
            if next_round(event, event_rounds(session, event_id)) is not None:
                raise BadRequestError(
                    "This event checks in per round. Answer the round instead."
                )
            row = _entrant(session, event_id, entrant_id)
            runs = organizers.runs(claims, event_id)
            if not runs:
                user = _caller(session, claims)
                member = (
                    user is not None
                    and row.cup_team_id is not None
                    and session.get(CupTeamMember, (row.cup_team_id, ident(user)))
                    is not None
                )
                if user is None or (row.user_id != user.id and not member):
                    raise ApiError(403, {"error": "Check in your own signup"})
            # a signup on a cup's waitlist checks in too, so a runner can let it
            # in for a player who does not show; the draw seats it only then
            if event.checkin_enabled and not runs:
                refusal = checkin_refusal(
                    checkin_window(event),
                    utcnow(),
                    event.early_checkin,
                    series_counts(session, event_id)[0] > 0,
                )
                if refusal is not None:
                    raise ApiError(403, {"error": "checkin_closed", "message": refusal})
            cup_reads.hold_complete_team(session, event, row)
            row.checked_in_at = utcnow()
            session.flush()
            shown = organizers.shows_seeds(claims, event)
            return _entrant_publics(session, event, [row], shown)[0]

    def check_in_everyone(
        self, event_id: int, claims: dict[str, Any] | None
    ) -> list[EventEntrantPublic]:
        """A runner checks every entrant of a cup in at once, for a cup whose
        players did not check in themselves; the draw takes the players who
        checked in. A cup team short of players stays out, as it would on its
        own check-in."""
        with Session.begin() as session:
            event = _event(session, event_id)
            if event.kind is not EventKind.cup:
                raise BadRequestError("Only a cup checks everyone in at once")
            if not event.checkin_enabled:
                raise BadRequestError("This cup takes no check-in")
            rows = session.scalars(
                select(EventEntrant).where(
                    col(EventEntrant.event_id) == event_id,
                    col(EventEntrant.withdrawn_at).is_(None),
                    col(EventEntrant.waitlisted_at).is_(None),
                    col(EventEntrant.checked_in_at).is_(None),
                )
            ).all()
            players = cup_reads.team_players(
                session, [row.cup_team_id for row in rows if row.cup_team_id]
            )
            now = utcnow()
            for row in rows:
                team = row.cup_team_id
                if team and event.team_size and players.get(team, 0) < event.team_size:
                    continue
                row.checked_in_at = now
        return self.get_entrants(event_id, claims)

    def close_checkin(self, event_id: int, closed: bool) -> EventPublic:
        """Close the event's own check-in to players by hand, or reopen it.

        A second close keeps the first stamp. An event that checks in per
        dated round or per round of a cup has no check-in of its own to close,
        nor has an event whose check-in is off. The reopen always clears the
        stamp, which every dated round of the event reads too.
        """
        with Session.begin() as session:
            event = _event(session, event_id)
            if (
                closed
                and next_round(event, event_rounds(session, event_id)) is not None
            ):
                raise BadRequestError(
                    "This event checks in per round, until the round ends; "
                    f"PUT /events/{event_id} with checkin_closes_minutes closes it earlier"
                )
            if closed and cup_rounds.has_legs(session, event_id):
                raise BadRequestError(
                    "This cup checks in per round; close a round with "
                    f"POST /events/{event_id}/legs/{{leg_id}}/checkin/close"
                )
            if closed and not event.checkin_enabled:
                raise BadRequestError("Check-in is off for this event")
            event.checkin_closed_at = (
                (event.checkin_closed_at or utcnow()) if closed else None
            )
            session.flush()
            return _answer(session, event_id)

    def replace_entrant(
        self, event_id: int, entrant_id: int, data: EntrantAdd
    ) -> EventEntrantPublic:
        """Put another player in the place of one who has not played yet.

        The new player takes the seed, the division, every series and every
        lobby seat of the old one, so a drawn bracket keeps its shape; a veto the
        old player began in a series still open starts over. The new player is
        held to the event's rules as a hand-added player is, and the old row
        leaves.
        """
        _refresh_for(event_id, data, None)
        with Session.begin() as session:
            event = _event(session, event_id)
            old = _entrant(session, event_id, entrant_id)
            series = list(
                session.scalars(
                    select(CupSeries).where(
                        or_(
                            col(CupSeries.entrant1_id) == entrant_id,
                            col(CupSeries.entrant2_id) == entrant_id,
                        )
                    )
                )
            )
            # every lobby seat of the old entrant, with its lobby, in one read
            seats = session.execute(
                select(CupSeriesSide, CupSeries)
                .join(CupSeries, col(CupSeries.id) == col(CupSeriesSide.series_id))
                .where(col(CupSeriesSide.entrant_id) == entrant_id)
            ).all()
            played = [
                row
                for row in series
                if scored(row) and row.entrant1_id and row.entrant2_id
            ]
            if played or any(scored(lobby) for _, lobby in seats):
                raise BadRequestError(
                    "This player has played a match already, so the place stays theirs"
                )
            sides = {
                ident(row): 1 if row.entrant1_id == entrant_id else 2 for row in series
            }
            seed, division_id = old.seed, old.division_id
            checked_in = old.checked_in_at
            # the new player takes the old one's place in a cup's line, so nobody else moves
            place = cup_waitlist.take_place(session, old)
            # a seat drops the old row first, so the session and the table agree
            for seat, _ in seats:
                seat.entrant_id = None
            session.delete(old)
            session.flush()
            new = _enter(
                session,
                event,
                data,
                user_id=ident(_named_user(session, event, data)),
                joined_at=place,
            )
            new.seed = seed
            new.division_id = division_id
            new.checked_in_at = utcnow() if event.checkin_enabled else checked_in
            session.flush()
            for seat, _ in seats:
                seat.entrant_id = ident(new)
                seat.user_id = new.user_id or 0
            for row in series:
                side = sides[ident(row)]
                setattr(row, f"entrant{side}_id", ident(new))
                setattr(row, f"player{side}_id", new.user_id)
                if not scored(row):
                    session.execute(
                        delete(CupVetoStep).where(
                            col(CupVetoStep.series_id) == ident(row)
                        )
                    )
            session.flush()
            return _entrant_publics(session, event, [new])[0]

    def remove_entrant(self, event_id: int, entrant_id: int) -> None:
        """Delete one entrant row; an admin removes what a withdrawal would keep.
        A cup team goes with it, its players and its open invites, so every
        player of it is free again, and a cup's line moves up into its place."""
        with Session.begin() as session:
            cup_waitlist.drop(session, _entrant(session, event_id, entrant_id))
            cup_waitlist.settle(session, _event(session, event_id))

    def place_entrant(
        self, event_id: int, entrant_id: int, data: EntrantPlacement
    ) -> EventEntrantPublic:
        """Move one entrant into a division; the move is placement by hand."""
        with Session.begin() as session:
            event = _event(session, event_id)
            row = _entrant(session, event_id, entrant_id)
            cup = cup_divisions.is_cup(event)
            if cup and data.division_id is not None:
                cup_divisions.hold_divisions_on(session, event)
            if data.division_id is not None:
                division = session.get(EventDivision, data.division_id)
                if division is None or division.event_id != event_id:
                    raise BadRequestError(
                        f"Division not found by id: {data.division_id}"
                    )
            moved = data.division_id != row.division_id
            if moved and session.scalar(
                select(
                    exists().where(
                        col(EventStage.event_id) == event_id,
                        col(EventStage.seeds_locked_at).is_not(None),
                    )
                )
            ):
                raise ApiError(409, {"error": "The seeds of this event are locked"})
            row.division_id = data.division_id
            # A cup pins the division apart from the seed; another kind holds one flag
            if cup:
                cup_divisions.set_pins(
                    session, ident(row), division=data.manual_placement
                )
            else:
                row.manual_placement = data.manual_placement
            # A row moved into a division stands at the end of its line
            if moved:
                row.seed = (
                    None
                    if data.division_id is None
                    else _end_seed(session, event_id, data.division_id, ident(row))
                )
                # A division's king is a row of that division
                stage_engine.uncrown(session, [ident(row)])
            session.flush()
            return _entrant_publics(session, event, [row])[0]

    def set_pins(
        self, event_id: int, entrant_id: int, data: CupPinWrite
    ) -> EventEntrantPublic:
        """Write a cup player's pins; only a cup pins apart from its placement."""
        with Session.begin() as session:
            event = _event(session, event_id)
            if not cup_divisions.is_cup(event):
                raise BadRequestError("Only a cup pins its players")
            row = _entrant(session, event_id, entrant_id)
            if data.division_pinned is not None:
                cup_divisions.hold_divisions_on(session, event)
            cup_divisions.set_pins(
                session,
                ident(row),
                division=data.division_pinned,
                seed=data.seed_pinned,
            )
            return _entrant_publics(session, event, [row])[0]

    # ============ Divisions and seeds ============
    def set_divisions(
        self, event_id: int, divisions: Sequence[EventDivisionWrite]
    ) -> EventPublic:
        """Replace the division list; the order of the body is their position."""
        with Session.begin() as session:
            event = _event(session, event_id)
            cup = cup_divisions.is_cup(event)
            if cup:
                # A cup's divisions are its choice, and its draw holds them
                cup_divisions.hold_divisions_on(session, event)
                cup_divisions.hold_undrawn(session, event_id)
                cup_divisions.reset_division_pins(session, event_id)
            session.execute(
                update(EventEntrant)
                .where(col(EventEntrant.event_id) == event_id)
                .values(
                    {"division_id": None}
                    if cup
                    else {"division_id": None, "manual_placement": False}
                )
            )
            gone = select(col(EventDivision.id)).where(
                col(EventDivision.event_id) == event_id
            )
            for model in (Series, CupSeries, Match):
                session.execute(
                    update(model)
                    .where(col(model.division_id).in_(gone))
                    .values(division_id=None)
                )
            session.execute(
                delete(EventDivision).where(col(EventDivision.event_id) == event_id)
            )
            session.add_all(
                EventDivision(event_id=event_id, position=position, **row.model_dump())
                for position, row in enumerate(divisions, start=1)
            )
            session.flush()
            return _answer(session, ident(event))

    def assign_divisions(self, event_id: int) -> EventPublic:
        """Cut the entrants into the divisions from the MMR of their signup race.

        An entrant an admin placed by hand keeps the division it was given,
        and one no band of the cut takes stays unplaced. The answer carries
        the divisions with the entrants each now holds.
        """
        with Session.begin() as session:
            event = _event(session, event_id)
            if cup_divisions.is_cup(event):
                cup_divisions.hold_divisions_on(session, event)
                cup_divisions.hold_undrawn(session, event_id)
            divisions = _divisions(session, event_id)
            if not divisions:
                raise BadRequestError("The event has no divisions to assign")
            live = _live_entrants(session, event_id)
            by_hand = (
                cup_divisions.division_pinned(session, live)
                if cup_divisions.is_cup(event)
                else {ident(row) for row in live if row.manual_placement}
            )
            rows = [row for row in live if ident(row) not in by_hand]
            # A hand-placed entrant takes one of its division's seats
            placed = Counter(row.division_id for row in live if ident(row) in by_hand)
            mmrs = _mmrs(session, rows)
            bands = cut(
                [(ident(row), mmrs[ident(row)]) for row in rows],
                [
                    (
                        division.lower_bound,
                        None
                        if division.size is None
                        else max(division.size - placed[division.id], 0),
                    )
                    for division in divisions
                ],
            )
            for row in rows:
                band = bands.get(ident(row))
                # The cut leaves out an entrant no band of it takes
                row.division_id = None if band is None else divisions[band].id
            session.flush()
            return _answer(session, ident(event))

    def set_seeds(
        self, event_id: int, stage_id: int, data: SeedWrite
    ) -> list[EventEntrantPublic]:
        """Number the entrants 1..n inside each division and stamp the source.

        An entrant the order leaves out loses its seed, which is what seeding
        from the stage before writes: only the places that came through play.
        An entrant placed by hand keeps its seed and the others take the free
        numbers, except from the stage before, whose standings decide alone.
        """
        with Session.begin() as session:
            event = _event(session, event_id)
            stage = _stage(session, event_id, stage_id)
            if stage.seeds_locked_at is not None:
                raise ApiError(409, {"error": "The seeds of this stage are locked"})
            rows = _write_seeds(session, event, stage, data)
            return _entrant_publics(session, event, rows)

    def redraw_seeds(
        self, event_id: int, stage_id: int, data: SeedWrite, confirm: bool = False
    ) -> list[EventEntrantPublic]:
        """Change the seeds of a cup's first stage after its draw, and draw it
        again from them, in one transaction.

        The draw goes, the seeds are written as `set_seeds` writes them, and
        the stage is drawn as Generate draws it; a stage that pairs by round
        draws its first round. A write that names a division takes back and
        draws that division alone, and every other division keeps its series
        and results. Series with results among the ones taken back answer 409
        until the call confirms, as the undo of a draw does, and a refused
        draw keeps the draw that stood.
        """
        with Session.begin() as session:
            event = _event(session, event_id)
            if not cup_divisions.is_cup(event):
                raise BadRequestError("Only a cup's draw follows its seeds")
            stage = _stage(session, event_id, stage_id)
            if cup_engine.previous_stage(session, event_id, stage) is not None:
                raise BadRequestError(
                    "A later stage plays what the stage before sends on; "
                    "it has no seeds to change"
                )
            drawn = cup_engine.stage_drawn(session, stage_id)
            if drawn and data.division_id is not None:
                # one division is drawn again; the others keep their draw and results
                written: list[EventEntrant] = []
                cup_engine.redraw_division_in(
                    session,
                    event_id,
                    stage_id,
                    data.division_id,
                    confirm,
                    lambda: written.extend(_write_seeds(session, event, stage, data)),
                    self.seed_for_draw,
                )
                written.sort(key=lambda row: (row.division_id or 0, row.seed or 0))
                return _entrant_publics(session, event, written)
            if drawn:
                cup_engine.undo_in(session, event_id, stage_id, confirm)
            rows = _write_seeds(session, event, stage, data)
            if cup_engine.draws_by_round(stage):
                cup_engine.draw_round_in(
                    session, event_id, stage_id, self.seed_for_draw
                )
            else:
                cup_engine.generate_in(session, event_id, stage_id, self.seed_for_draw)
            # the draw seeds whoever the order left without a seed, after it
            rows.sort(key=lambda row: (row.division_id or 0, row.seed or 0))
            return _entrant_publics(session, event, rows)

    def lock_seeds(self, event_id: int, stage_id: int) -> EventStagePublic:
        """Stamp the stage as locked; a later seed write is refused."""
        with Session.begin() as session:
            stage = _stage(session, event_id, stage_id)
            stage.seeds_locked_at = utcnow()
            session.flush()
            return EventStagePublic.model_validate(stage)

    def unlock_seeds(self, event_id: int, stage_id: int) -> EventStagePublic:
        """Open the seeds of the stage again; a stage that holds series refuses."""
        with Session.begin() as session:
            stage = _stage(session, event_id, stage_id)
            if cup_engine.stage_drawn(session, stage_id):
                raise ApiError(
                    409, {"error": "The stage holds series; take its draw back first"}
                )
            stage.seeds_locked_at = None
            session.flush()
            return EventStagePublic.model_validate(stage)

    def seed_for_draw(self, session: OrmSession, stage: EventStage) -> None:
        """Seed every live entrant without a seed by the stage's seed source.

        mmr puts the newest rating first and the unrated last, random shuffles,
        and manual refuses until every entrant has a seed. Each takes the
        numbers after the last seed of its division. Only the first stage
        fills, before its first round: a later one plays what `advance` seeded.
        It runs in the draw's transaction, so a refused draw keeps no seed.
        """
        drawn = session.scalar(
            select(col(DBEventRound.id))
            .where(col(DBEventRound.stage_id) == ident(stage))
            .limit(1)
        )
        if drawn is not None or cup_engine.previous_stage(
            session, stage.event_id, stage
        ):
            return
        # a stage of a cup's round seeds the players checked in for that round
        rows = cup_rounds.leg_field(
            session, stage, _live_entrants(session, stage.event_id)
        )
        unseeded = [row for row in rows if row.seed is None]
        if not unseeded:
            return
        source = SeedSource(stage.seed_source)
        if source is SeedSource.manual:
            raise ApiError(409, {"error": "Seed every entrant first"})
        mmrs = _mmrs(session, unseeded)
        order = _by_mmr(unseeded, mmrs)
        if source is SeedSource.random:
            random.shuffle(order)
        last: dict[int | None, int] = {}
        for row in rows:
            if row.seed is not None:
                last[row.division_id] = max(last.get(row.division_id, 0), row.seed)
        for row in order:
            last[row.division_id] = last.get(row.division_id, 0) + 1
            row.seed = last[row.division_id]
            row.seed_source = source.value
            row.mmr_at_seed = mmrs[ident(row)]
        session.flush()


def _write_seeds(
    session: OrmSession, event: Season, stage: EventStage, data: SeedWrite
) -> list[EventEntrant]:
    """The seed write of `set_seeds`, inside the caller's transaction: the rows
    it seeded, in division and seed order."""
    event_id = ident(event)
    rows = cup_rounds.leg_field(session, stage, _live_entrants(session, event_id))
    if data.division_id is not None:
        rows = [row for row in rows if row.division_id == data.division_id]
    mmrs = _mmrs(session, rows)
    order = (
        _from_previous_stage(session, event_id, stage, rows)
        if data.source is SeedSource.previous_stage
        else _seed_order(rows, mmrs, data)
    )
    kept = (
        cup_divisions.seed_pinned(session, rows)
        if cup_divisions.is_cup(event)
        else {ident(row) for row in rows if row.manual_placement}
    )
    pinned = (
        {}
        if data.source is SeedSource.previous_stage
        else {
            ident(row): row.seed
            for row in rows
            if ident(row) in kept and row.seed is not None
        }
    )
    held: dict[int | None, set[int | None]] = {}
    for row in rows:
        if ident(row) in pinned:
            held.setdefault(row.division_id, set()).add(row.seed)
    taken: dict[int | None, int] = {}
    for row in order:
        if ident(row) in pinned:
            continue
        number = taken.get(row.division_id, 0) + 1
        while number in held.get(row.division_id, set()):
            number += 1
        taken[row.division_id] = number
        row.seed = number
        row.seed_source = data.source.value
        row.mmr_at_seed = mmrs[ident(row)]
    seeded = {ident(row) for row in order} | set(pinned)
    for row in rows:
        if ident(row) not in seeded:
            row.seed = None
    session.flush()
    rows.sort(key=lambda row: (row.division_id or 0, row.seed or 0))
    return rows


def _nested(events: list[EventPublic]) -> list[EventPublic]:
    """The league's events with each child under its parent, parents in order.

    A qualifier is a child of the event it feeds, so the league page lists the
    run once and its qualifiers inside it. A child whose parent is not in the
    list stays where it is.
    """
    by_id = {event.id: event for event in events}
    for event in events:
        parent = by_id.get(event.parent_id) if event.parent_id else None
        if parent is not None:
            parent.children.append(event)
    return [
        event for event in events if not event.parent_id or event.parent_id not in by_id
    ]


def _league_entrant_kind(session: OrmSession, league_id: int | None) -> EntrantKind:
    """The entrant kind a new event copies from its league; solo without one."""
    league = session.get(League, league_id) if league_id else None
    return league.entrant_kind if league else EntrantKind.solo


def _withdraw_rows(
    session: OrmSession, event: Season, rows: Sequence[EventEntrant]
) -> None:
    """A cup not drawn yet forgets the rows, so a player signs up and leaves
    without trace. Any other rows are stamped withdrawn, and a drawn cup's forfeit
    the series they still owe. A cup's line moves up into the places they leave."""
    if event.kind is EventKind.cup and not cup_divisions.drawn(session, ident(event)):
        for row in rows:
            cup_waitlist.drop(session, row)
        cup_waitlist.settle(session, event)
        return
    for row in rows:
        row.withdrawn_at = utcnow()
    session.flush()
    stage_engine.uncrown(session, [ident(row) for row in rows])
    if event.kind is EventKind.cup:
        cup_engine.forfeit_open(session, [ident(row) for row in rows])
        cup_waitlist.settle(session, event)


def _leave_night(
    session: OrmSession, event: Season, rows: Sequence[EventEntrant]
) -> None:
    """Withdraw rows from a KOTH night that is still tonight; see `live.leave`."""
    from app.services.koth import live, night

    if not night.is_tonight(event):
        raise BadRequestError("The event is closed")
    live.leave(session, ident(event), rows)


def _event(session: OrmSession, event_id: int, full: bool = False) -> Season:
    """The event row; `full` reads it again with its pool and rounds."""
    event = session.get(
        Season,
        event_id,
        options=_EVENT_OPTIONS if full else None,
        populate_existing=full,
    )
    if event is None:
        raise NotFoundError(f"Event not found by id: {event_id}")
    return event


def _answer(session: OrmSession, event_id: int) -> EventPublic:
    """What every event write answers: the event read again after the flush."""
    return _public(session, _event(session, event_id, full=True), full=True)


def _stage(session: OrmSession, event_id: int, stage_id: int) -> EventStage:
    stage = session.get(EventStage, stage_id)
    if stage is None or stage.event_id != event_id:
        raise NotFoundError(f"Stage not found by id: {stage_id}")
    return stage


def _divisions(session: OrmSession, event_id: int) -> list[EventDivision]:
    """The event's divisions, the strongest first."""
    return list(
        session.scalars(
            select(EventDivision)
            .where(col(EventDivision.event_id) == event_id)
            .order_by(col(EventDivision.position))
        )
    )


def _live_entrants(session: OrmSession, event_id: int) -> list[EventEntrant]:
    """Every entrant of the event that has not withdrawn and waits on no
    waitlist, in signup order."""
    return list(
        session.scalars(
            select(EventEntrant)
            .where(
                col(EventEntrant.event_id) == event_id,
                col(EventEntrant.withdrawn_at).is_(None),
                col(EventEntrant.waitlisted_at).is_(None),
            )
            .order_by(col(EventEntrant.id))
        )
    )


def _write_stages(
    session: OrmSession,
    event: Season,
    stages: Sequence[EventStageWrite],
    start: int = 1,
) -> None:
    """Write the stages in the order the body gives them.

    `start` is the position of the first one, so a longer list appends. An
    empty list writes nothing; the caller decides whether a default stage
    stands in for it.
    """
    rows = list(stages)
    session.add_all(
        EventStage(event_id=ident(event), position=position, **stage.model_dump())
        for position, stage in enumerate(rows, start=start)
    )
    session.flush()


def _write_pool(session: OrmSession, event_id: int, map_ids: list[int]) -> None:
    """Link the maps to the event as its pool, in the order given."""
    if len(map_ids) != len(set(map_ids)):
        raise BadRequestError("The map pool names each map once")
    for position, map_id in enumerate(map_ids):
        if session.get(Map, map_id) is None:
            raise NotFoundError(f"Map not found by id: {map_id}")
        session.add(DBMapSeason(season_id=event_id, map_id=map_id, position=position))
    session.flush()


def _stages_of(session: OrmSession, event_id: int) -> list[EventStage]:
    return list(
        session.scalars(
            select(EventStage)
            .where(col(EventStage.event_id) == event_id)
            .order_by(col(EventStage.position))
        )
    )


def _set_stages(
    session: OrmSession,
    event: Season,
    stages: Sequence[EventStageWrite],
    one_round: bool = False,
) -> None:
    """Write the event's stage list in place; a cup over rounds writes the
    format of every round, from one round's stages when `one_round` says so."""
    event_id = ident(event)
    if cup_divisions.is_cup(event) and cup_rounds.has_legs(session, event_id):
        cup_rounds.set_leg_stages(session, event_id, stages, one_round)
        return
    rows = list(stages)
    current = _stages_of(session, event_id)
    for row, stage in zip(current, rows, strict=False):
        row.sqlmodel_update(stage.model_dump())
    dropped = current[len(rows) :]
    if dropped:
        _refuse_rounds(session, dropped)
        for row in dropped:
            session.delete(row)
    if len(rows) > len(current):
        _write_stages(session, event, rows[len(current) :], start=len(current) + 1)
    session.flush()


def _set_pool(session: OrmSession, event: Season, map_ids: list[int]) -> None:
    """Replace the map pool, refused once a series has started its veto."""
    event_id = ident(event)
    vetoed = session.scalar(
        select(col(CupVetoStep.series_id))
        .join(CupSeries, col(CupSeries.id) == col(CupVetoStep.series_id))
        .join(DBEventRound, col(DBEventRound.id) == col(CupSeries.round_id))
        .where(col(DBEventRound.season_id) == event_id)
        .limit(1)
        if event.kind is EventKind.cup
        else select(col(DBSeriesVetoStep.series_id))
        .join(Series, col(Series.id) == col(DBSeriesVetoStep.series_id))
        .join(DBEventRound, col(DBEventRound.id) == col(Series.round_id))
        .where(col(DBEventRound.season_id) == event_id)
        .limit(1)
    )
    if vetoed is not None:
        raise BadRequestError(
            "A series of this event has started its veto; the pool stays"
        )
    session.execute(delete(DBMapSeason).where(col(DBMapSeason.season_id) == event_id))
    _write_pool(session, event_id, map_ids)
    session.flush()


def _plays_ffa(stages: Iterable[EventStage | EventStageWrite]) -> bool:
    return any(stage.format is StageFormat.ffa for stage in stages)


def _hold_unentered(session: OrmSession, event_id: int) -> None:
    """Refuse a change to a cup's game mode once anyone has signed up: the
    entrants signed up as players or as teams of its size."""
    entered = session.scalar(
        select(col(EventEntrant.id))
        .where(col(EventEntrant.event_id) == event_id)
        .limit(1)
    )
    if entered is not None:
        raise ApiError(409, {"error": MODE_LOCKED})


def _hold_cup_mode(
    session: OrmSession, event: Season, fields: dict[str, Any], data: EventUpdate
) -> None:
    """A cup's game mode, its team size, entrant kind, custom game and free
    for all, changes until the first sign-up."""
    changed = any(
        fields[key] != getattr(event, key) for key in CUP_MODE & fields.keys()
    )
    if data.custom_game is not None:
        changed |= data.custom_game != cup_divisions.custom_game(session, event)
    if data.stages is not None:
        changed |= _plays_ffa(data.stages) != _plays_ffa(
            _stages_of(session, ident(event))
        )
    if changed:
        _hold_unentered(session, ident(event))


def _edit_cup(session: OrmSession, event: Season, data: EventUpdate) -> None:
    """Write what Edit cup sends beside the event fields: the custom game
    choice, the stages, the pool and the points table. The stages, the pool
    and the points change until the draw."""
    event_id = ident(event)
    if data.custom_game is not None:
        cup_divisions.set_custom_game(session, event, data.custom_game)
    if cup_divisions.custom_game(session, event):
        # every game is played on the cup's one map, so nothing is vetoed
        event.veto_by_best_of = False
    if data.stages is not None:
        cup_divisions.hold_undrawn(session, event_id, FORMAT_DRAWN)
        # Edit cup sends one round's stages, whatever their number
        _set_stages(session, event, data.stages, one_round=True)
    if data.map_ids is not None:
        cup_divisions.hold_undrawn(session, event_id, FORMAT_DRAWN)
        _set_pool(session, event, data.map_ids)
    if data.points_by_place is not None:
        if not cup_rounds.has_legs(session, event_id):
            raise BadRequestError("Only a cup played over rounds pays points per place")
        cup_divisions.hold_undrawn(session, event_id, POINTS_DRAWN)
        cup_divisions.set_points(
            session, event, cup_rounds.points_text(data.points_by_place)
        )
    if data.model_fields_set & {"custom_game", "map_ids"} and cup_divisions.custom_game(
        session, event
    ):
        pool = session.scalar(
            select(func.count())
            .select_from(DBMapSeason)
            .where(col(DBMapSeason.season_id) == event_id)
        )
        if pool != 1:
            raise BadRequestError(ONE_MAP)


def _refuse_rounds(session: OrmSession, dropped: Sequence[EventStage]) -> None:
    """Refuse to drop a stage that still holds rounds.

    A round takes its fixtures, series and answers with it, so a list that
    shortens past a scheduled stage would take the results too.
    """
    stages = {ident(stage): stage for stage in dropped}
    held = sorted(
        stage_id
        for stage_id in session.scalars(
            select(col(DBEventRound.stage_id))
            .where(col(DBEventRound.stage_id).in_(stages))
            .distinct()
        )
        if stage_id is not None
    )
    if held:
        names = ", ".join(
            stages[stage_id].name or str(stages[stage_id].position) for stage_id in held
        )
        raise BadRequestError(
            f"stage {names} still holds rounds; delete them before the list shortens"
        )


def _default_stage(event: Season) -> EventStageWrite:
    """The stage an event with no stage list plays: its own maps, round robin."""
    rules = event.map_rules.split(",") if event.map_rules else []
    return EventStageWrite(
        format=StageFormat.round_robin,
        best_of=len(rules) or 3,
        map_rules=event.map_rules,
    )


def _day(event: Season) -> date | None:
    """The day a cup or a KOTH night starts, for an event that carries no dates."""
    return event.starts_at.date() if event.starts_at else None


def _left_seat(entrant: int | Mapped[int | None]) -> Exists:
    """Whether the entrant holds a lobby seat with no place: the seat a
    withdrawal after the draw leaves Left."""
    return exists().where(
        col(CupSeriesSide.entrant_id) == entrant, col(CupSeriesSide.place).is_(None)
    )


def _joined_events(
    session: OrmSession, user_id: int | None
) -> tuple[
    dict[int, EventEntrant | None],
    dict[int, list[str]],
    dict[int, MemberCupTeam],
    set[int],
]:
    """The player's entrant row per event he joined, the races of every one of
    his rows there, and the cup team he plays a team cup in; a GNL signup has
    none of them.

    A key with no row is a season the player signed up for, which carries no
    entrant; an event he never entered is no key at all. A player of a cup team
    joined the cup through the team's row. The same read answers the three
    maps, so an event that takes one entry per race costs no statement, and
    neither does a team. The same read also answers the events where the
    player's entrant withdrew from a drawn lobby and holds a Left seat.
    """
    if user_id is None:
        return {}, {}, {}, set()
    member = and_(
        col(CupTeamMember.team_id) == col(EventEntrant.cup_team_id),
        col(CupTeamMember.user_id) == user_id,
    )
    roster = aliased(CupTeamMember)
    players = (
        select(func.count())
        .select_from(roster)
        .where(col(roster.team_id) == col(EventEntrant.cup_team_id))
        .correlate(EventEntrant)
        .scalar_subquery()
    )
    entered = session.execute(
        select(EventEntrant, col(CupTeam.name), col(CupTeamMember.captain), players)
        .options(
            load_only(
                rel(EventEntrant.event_id),
                rel(EventEntrant.race),
                rel(EventEntrant.checked_in_at),
                rel(EventEntrant.waitlisted_at),
                rel(EventEntrant.cup_team_id),
                rel(EventEntrant.withdrawn_at),
                raiseload=True,
            )
        )
        .outerjoin(CupTeamMember, member)
        .outerjoin(CupTeam, col(CupTeam.id) == col(CupTeamMember.team_id))
        .where(
            or_(
                col(EventEntrant.user_id) == user_id,
                col(CupTeamMember.user_id).is_not(None),
            ),
            or_(
                col(EventEntrant.withdrawn_at).is_(None),
                _left_seat(col(EventEntrant.id)).correlate(EventEntrant),
            ),
        )
        .order_by(col(EventEntrant.id))
    )
    joined: dict[int, EventEntrant | None] = {}
    races: dict[int, list[str]] = {}
    teams: dict[int, MemberCupTeam] = {}
    left: set[int] = set()
    for row, team_name, captain, count in entered:
        if row.withdrawn_at is not None:
            left.add(row.event_id)
            continue
        joined[row.event_id] = row
        if row.cup_team_id is not None and team_name is not None:
            teams[row.event_id] = MemberCupTeam(
                id=row.cup_team_id,
                name=team_name,
                captain=bool(captain),
                players=count or 0,
            )
        if row.race is not None:
            races.setdefault(row.event_id, []).append(row.race.value)
    signed = session.scalars(
        select(col(DBUserSeasonSignup.season_id)).where(
            col(DBUserSeasonSignup.user_id) == user_id
        )
    )
    for season_id in signed:
        joined.setdefault(season_id, None)
    return joined, races, teams, left


def _cup_formats(
    session: OrmSession, events: Sequence[Season]
) -> dict[int, tuple[bool, bool]]:
    """Whether each cup of the list plays free for all lobbies, and whether it
    is a custom game cup, in one read; a list with no cup reads nothing."""
    cups = [ident(event) for event in events if event.kind is EventKind.cup]
    if not cups:
        return {}
    lobbies = (
        exists()
        .where(
            col(EventStage.event_id) == col(Season.id),
            col(EventStage.format) == StageFormat.ffa,
        )
        .correlate(Season)
    )
    found = {
        event_id: (bool(ffa), bool(custom))
        for event_id, ffa, custom in session.execute(
            select(col(Season.id), lobbies, col(CupSettings.custom_game))
            .outerjoin(CupSettings, col(CupSettings.event_id) == col(Season.id))
            .where(col(Season.id).in_(cups))
        )
    }
    return {event_id: found.get(event_id, (False, False)) for event_id in cups}


def _round_hints(
    session: OrmSession,
    user_id: int | None,
    rounds: dict[int, DBEventRound],
) -> dict[int, AvailabilityHint]:
    """The caller's hint for the next round of every event that shows one.

    The round shape stores the check-in as a round_availability row, so the
    member rows read it there and never off the entrant stamp. The caller
    passes only the events that show a hint, and one read of the caller's
    blocks answers them all.
    """
    if user_id is None or not rounds:
        return {}
    user = session.get(
        User, user_id, options=[load_only(rel(User.timezone), raiseload=True)]
    )
    if user is None:
        return {}
    return availability_hints(session, user, rounds)


def _round_answers(
    session: OrmSession,
    user_id: int | None,
    rounds: dict[int | None, DBEventRound | None],
) -> dict[int, datetime | None]:
    """The events whose next round the caller has answered, and when, in one
    statement.

    The hint says whether the answer stands; this says when it was written.
    """
    wanted = {
        (event_id, round_.number)
        for event_id, round_ in rounds.items()
        if event_id is not None and round_ is not None
    }
    if user_id is None or not wanted:
        return {}
    rows = session.execute(
        select(
            col(DBRoundAvailability.season_id),
            col(DBRoundAvailability.playday),
            col(DBRoundAvailability.answered_at),
        ).where(
            col(DBRoundAvailability.user_id) == user_id,
            col(DBRoundAvailability.season_id).in_({key[0] for key in wanted}),
        )
    ).all()
    return {
        event_id: answered_at
        for event_id, playday, answered_at in rows
        if (event_id, playday) in wanted
    }


def _answer_time(
    event: Season,
    round_: DBEventRound | None,
    answered: dict[int, datetime | None],
) -> datetime | None:
    """When the caller's answer for the next round stands from.

    The row carries its own stamp; a row written before that column falls back
    to the moment the round's check-in opened.
    """
    if event.id not in answered or round_ is None:
        return None
    stamped = answered[event.id]
    if stamped is not None:
        return stamped
    opens = checkin_window(event, round_).opens
    if opens is None and round_.start_date is not None:
        return datetime.combine(round_.start_date, time(), tzinfo=UTC)
    return opens


def _captain_fixtures(
    session: OrmSession, user_id: int | None, events: Sequence[Season]
) -> tuple[dict[int, CaptainFixture], dict[int, list[CaptainFixture]]]:
    """The fixtures of the caller's own team in every event he captains in.

    The first map holds the next fixture with places left of each event that
    still has a round to play. The second holds every fixture of each event
    that is not closed, in round order, so the home leads to the team's match
    of any round, drafted or not, running or over.

    Six statements answer the whole list whatever it holds: the caller's
    seats, the rounds of the listed events, the fixtures of those events, their
    teams, the published and played series of those fixtures, and their open
    drafts. The rounds not over are already loaded on the events.
    """
    if user_id is None:
        return {}, {}
    by_id = {event.id: event for event in events if event.id is not None}
    if not by_id:
        return {}, {}
    seats = {
        event_id: team_id
        for event_id, team_id in session.execute(
            select(
                col(DBTeamSeasonCaptain.season_id), col(DBTeamSeasonCaptain.team_id)
            ).where(
                col(DBTeamSeasonCaptain.user_id) == user_id,
                col(DBTeamSeasonCaptain.season_id).in_(by_id),
            )
        ).all()
    }
    wanted = {
        event_id: rounds
        for event_id in seats
        if (rounds := open_rounds(by_id[event_id], by_id[event_id].rounds))
    }
    # the same seats the /me nav lists: every event that is not closed
    listed = {event_id for event_id in seats if by_id[event_id].closed_at is None}
    if not wanted and not listed:
        return {}, {}
    numbered: dict[int, dict[int, DBEventRound]] = {event_id: {} for event_id in listed}
    if listed:
        for round_ in session.scalars(
            select(DBEventRound).where(col(DBEventRound.season_id).in_(listed))
        ):
            numbered[round_.season_id][round_.number] = round_
    matches = session.scalars(
        select(Match)
        .options(
            load_only(
                rel(Match.season_id),
                rel(Match.playday),
                rel(Match.team1_id),
                rel(Match.team2_id),
                raiseload=True,
            )
        )
        .where(
            col(Match.season_id).in_(wanted.keys() | listed),
            or_(
                col(Match.team1_id).in_(seats.values()),
                col(Match.team2_id).in_(seats.values()),
            ),
        )
        .order_by(col(Match.playday), col(Match.id))
    ).all()
    teams = _fixture_teams(session, matches)
    ids = [ident(match) for match in matches]
    series = _fixture_series(session, ids)
    drafted = _draft_counts(session, ids)

    def row(
        event: Season, fixture: Match, round_: DBEventRound | None
    ) -> CaptainFixture:
        published, played = series.get(ident(fixture), (0, 0))
        return CaptainFixture(
            match_id=ident(fixture),
            playday=fixture.playday,
            round_start=round_.start_date if round_ else None,
            round_end=round_.end_date if round_ else None,
            team1=teams[fixture.team1_id],
            team2=teams[fixture.team2_id],
            series_per_round=event.series_per_round,
            published=published,
            drafted=drafted.get(ident(fixture), 0),
            played=played,
        )

    found: dict[int, CaptainFixture] = {}
    every: dict[int, list[CaptainFixture]] = {}
    for event_id in wanted.keys() | listed:
        event = by_id[event_id]
        own = [
            match
            for match in matches
            if match.season_id == event_id
            and seats[event_id] in (match.team1_id, match.team2_id)
        ]
        if event_id in listed:
            every[event_id] = [
                row(event, match, numbered[event_id].get(match.playday))
                for match in own
            ]
        by_round = {match.playday: match for match in own}
        for round_ in wanted.get(event_id, []):
            fixture = by_round.get(round_.number)
            if fixture is None:
                continue
            if series.get(ident(fixture), (0, 0))[0] >= event.series_per_round:
                continue
            found[event_id] = row(event, fixture, round_)
            break
    return found, every


def _fixture_teams(
    session: OrmSession, matches: Sequence[Match]
) -> dict[int, TeamSummaryPublic]:
    """The teams of those fixtures, each once, in one read; a join would repeat
    the caller's own team on every fixture."""
    ids = {match.team1_id for match in matches} | {match.team2_id for match in matches}
    if not ids:
        return {}
    teams = session.scalars(select(Team).where(col(Team.id).in_(ids)))
    return {ident(team): TeamSummaryPublic.from_team(team) for team in teams}


def _fixture_series(
    session: OrmSession, match_ids: Sequence[int]
) -> dict[int, tuple[int, int]]:
    """How many series each fixture published and how many of them carry a
    result, in one grouped read."""
    if not match_ids:
        return {}
    match_id = col(Series.match_id)
    rows = session.execute(
        select(
            match_id,
            func.count(),
            func.coalesce(func.sum(case((series_scored(), 1), else_=0)), 0),
        )
        .where(match_id.in_(match_ids))
        .group_by(match_id)
    ).all()
    return {fixture: (published, played) for fixture, published, played in rows}


def _draft_counts(session: OrmSession, match_ids: Sequence[int]) -> dict[int, int]:
    """How many open drafts each fixture holds, in one grouped read."""
    if not match_ids:
        return {}
    match_id = col(DraftSeries.match_id)
    rows = session.execute(
        select(match_id, func.count()).where(match_id.in_(match_ids)).group_by(match_id)
    ).all()
    return {fixture: count for fixture, count in rows}


def _member_row(
    session: OrmSession,
    event: Season,
    counts: tuple[int, int, int],
    last_stage: bool,
    joined: bool,
    entrant: EventEntrant | None,
    races: list[str],
    round_: DBEventRound | None,
    hint: AvailabilityHint | None,
    answered_at: datetime | None,
    fixture: CaptainFixture | None,
    fixtures: list[CaptainFixture],
    team: MemberCupTeam | None = None,
    cup_format: tuple[bool, bool] = (False, False),
    left: bool = False,
) -> MemberEventRow:
    """One member home row: the event, and what the caller may do with it."""
    phase = phase_of(session, event, counts, last_stage)
    is_open = event.checkin_enabled and checkin_open(event, event.rounds, counts[0] > 0)
    shape = (
        None
        if not event.checkin_enabled
        else "round"
        if round_ is not None
        else "event"
    )
    window = checkin_window(event, round_) if shape else None
    if shape != "round":
        hint = None
    answered = hint in ("answered_yes", "answered_no")
    # The round shape takes its check-in through PUT /player-availability
    checked_in_at = (
        (answered_at if answered else None)
        if shape == "round" and round_ is not None
        else (entrant.checked_in_at if entrant else None)
    )
    return MemberEventRow(
        kind=event.kind,
        id=ident(event),
        name=event.name,
        league_short_name=event.league_short_name,
        league_name=event.league_name,
        start=_start(event),
        end=event.end_date,
        phase=phase,
        signups_open=_signups_open(event, phase),
        joined=joined,
        url=event.page_url,
        entrant_id=ident(entrant) if entrant else None,
        entrant_races=races,
        checked_in_at=checked_in_at,
        checkin_shape=shape,
        checkin_open=is_open,
        checkin_opens_at=window.opens if window else None,
        checkin_closes_at=window.closes if window else None,
        next_round=EventRoundPublic.from_row(round_) if round_ else None,
        availability_hint=hint,
        action=_member_action(
            phase,
            event,
            joined,
            checked_in_at,
            is_open,
            waiting=entrant is not None and entrant.waitlisted_at is not None,
            team=team is not None,
            short=team is not None
            and bool(event.team_size)
            and team.players < (event.team_size or 0),
            left=left,
        ),
        waitlisted=entrant is not None and entrant.waitlisted_at is not None,
        captain_fixture=fixture,
        captain_matches=fixtures,
        team_size=event.team_size if event.kind is EventKind.cup else None,
        cup_team=team,
        ffa=cup_format[0],
        custom_game=cup_format[1],
    )


def _member_action(
    phase: EventPhase,
    event: Season,
    joined: bool,
    checked_in_at: datetime | None,
    checkin_open_now: bool,
    waiting: bool = False,
    team: bool = False,
    short: bool = False,
    left: bool = False,
) -> MemberAction:
    """The one action the member home offers, so every page agrees on it.

    A player of a cup team checks the team in, and leaves or withdraws it on
    the cup's team panel, so the home offers them no withdraw. A team still
    waiting for an invited player takes no check-in yet. An entrant who
    `left` a drawn lobby keeps its Left seat and takes no return signup.
    """
    # A KOTH night runs while it takes signups, so its first series closes no
    # door; nor does a cup's, whose late signups wait on its waitlist
    open_door = (
        event.kind in (EventKind.koth, EventKind.cup)
        and event.signups_open
        and not joined
    )
    if phase == "finished" or left:
        return "view"
    # A signup on the waitlist checks in as one that is in, so a runner can let
    # it in for a no-show; a team checks in once it is complete. Otherwise it
    # may leave the waitlist, which is what `waitlisted` offers
    if waiting:
        if phase == "running":
            return "waitlisted"
        if checked_in_at is not None:
            return "checked_in"
        return "check_in" if checkin_open_now and not short else "waitlisted"
    if team:
        if checked_in_at is not None:
            return "checked_in"
        open_now = checkin_open_now and phase != "running" and not short
        return "check_in" if open_now else "view"
    if phase == "running" and not open_door:
        return "view"
    if joined:
        if checked_in_at is not None:
            return "checked_in"
        return "check_in" if checkin_open_now else "withdraw"
    return "sign_up" if event.signups_open else "closed"


def _publics(
    session: OrmSession, rows: Sequence[Row[tuple[Season, bool]]]
) -> list[EventPublic]:
    """A page of event payloads, each with the archived flag read beside it,
    one grouped series count behind their phases, and one grouped read of how
    each cup plays, so a list names a cup's mode."""
    ids = [event.id for event, _ in rows]
    counts = series_counts_by_event(session, ids)
    drawn = last_stage_drawn(session, ids)
    formats = _cup_formats(session, [event for event, _ in rows])
    publics: list[EventPublic] = []
    for event, archived in rows:
        public = _public(
            session,
            event,
            counts=counts.get(event.id, NO_SERIES),
            last_stage=drawn.get(event.id, True),
        )
        public.archived = archived
        if ident(event) in formats:
            public.ffa, public.custom_game = formats[ident(event)]
        publics.append(public)
    return publics


def _public(
    session: OrmSession,
    event: Season,
    full: bool = False,
    counts: tuple[int, int, int] | None = None,
    drafts: bool = True,
    last_stage: bool | None = None,
) -> EventPublic:
    """One event payload; the stages, the divisions and the entrant count only
    when it is the subject of the read. `drafts` false leaves the unpublished
    qualifiers out for a caller who is not an admin.
    """
    # The ORM relationships are link/row models; translate them below into
    # their public map and round shapes instead of asking Pydantic to coerce
    # the relationship objects directly.
    public = EventPublic.model_validate(event, update={"maps": [], "rounds": []})
    resolved_counts = counts if counts is not None else series_counts(session, event.id)
    public.phase = phase_of(session, event, resolved_counts, last_stage)
    public.signups_open = _signups_open(event, public.phase)
    public.unscored_series = resolved_counts[0] - resolved_counts[2]
    if cup_divisions.is_cup(event):
        public.drawn = resolved_counts[0] > 0
    public.round_count = event.round_count
    public.fantasy_tiers = tier_count(event.fantasy_tier_cuts)
    public.fantasy_tier_cuts = event.fantasy_tier_cuts or []
    public.maps = [
        MapPublic.model_validate(link.map)
        for link in (event.maps or [])
        if link and link.map
    ]
    public.rounds = [
        SeasonRoundPublic.from_row(row, None, round_checkin(event, row))
        for row in (event.rounds or [])
    ]
    if event.checkin_enabled:
        window = checkin_window(event, next_round(event, event.rounds or []))
        public.checkin_opens_at, public.checkin_closes_at = window
    if not full:
        return public
    public.checkin_open = event.checkin_enabled and checkin_open(
        event, event.rounds, resolved_counts[0] > 0
    )
    public.uses_divisions = cup_divisions.uses_divisions(session, event)
    public.custom_game = cup_divisions.custom_game(session, event)
    if cup_divisions.is_cup(event):
        public.ffa = _cup_formats(session, [event])[ident(event)][0]
        public.cup_legs = cup_rounds.legs_of(session, ident(event)) or None
        if public.cup_legs:
            public.points_by_place = cup_rounds.points_of(
                cup_divisions.points_text(session, event)
            )
        public.cup_recurrence = cup_recurrence.ref_of(session, ident(event))
    public.stages = [
        EventStagePublic.model_validate(row)
        for row in session.scalars(
            select(EventStage)
            .where(col(EventStage.event_id) == event.id)
            .order_by(col(EventStage.position))
        )
    ]
    # A count is of players, not rows: an event is solo or team, so the one
    # id an entrant carries names the player, and a race is not a second one
    player = func.coalesce(
        col(EventEntrant.user_id),
        col(EventEntrant.team_id),
        -col(EventEntrant.cup_team_id),
    )
    live = (
        col(EventEntrant.event_id) == event.id,
        col(EventEntrant.withdrawn_at).is_(None),
        col(EventEntrant.waitlisted_at).is_(None),
    )
    by_division = {
        division_id: total
        for division_id, total in session.execute(
            select(col(EventEntrant.division_id), func.count(distinct(player)))
            .where(*live)
            .group_by(col(EventEntrant.division_id))
        )
    }
    public.divisions = [
        EventDivisionPublic.model_validate(
            row, update={"entrant_count": by_division.get(row.id, 0)}
        )
        for row in _divisions(session, ident(event))
    ]
    public.entrant_count = session.scalar(
        select(func.count(distinct(player))).where(*live)
    )
    # The qualifiers that feed this event, newest first
    children = (
        select(Season)
        .where(col(Season.parent_id) == event.id)
        .order_by(col(Season.id).desc())
    )
    if not drafts:
        children = children.where(col(Season.published).is_(True))
    public.children = [
        EventPublic.model_validate(row, update={"maps": [], "rounds": []})
        for row in session.scalars(children)
    ]
    return public


def _captains(claims: dict[str, Any] | None) -> set[int]:
    """The teams the caller captains, from the seats the login resolved."""
    # The team alone, never the season of the seat: a captain enters his team
    # into any event, and a cup writes no team season row to be seated on
    return {seat["team_id"] for seat in (claims or {}).get("seats", [])}


def _caller(session: OrmSession, claims: dict[str, Any] | None) -> User | None:
    """The player row behind the session, found by the Discord id of its login."""
    discord_id = (claims or {}).get("sub")
    if not discord_id or discord_id == "admin":
        return None
    return session.scalars(
        select(User).where(col(User.discordId) == discord_id)
    ).first()


def _signup_race(data: EntrantSignup) -> Race:
    """The race a player row signs up on; one player plays one race."""
    if data.race is None:
        raise BadRequestError("Name the race you sign up on")
    return data.race


def _by_battle_tag(session: OrmSession, battle_tag: str, race: Race) -> User:
    """The person who holds that battle tag, created when the tag is new.

    An `anyone` event takes a battle tag the way the KOTH chat command does,
    so a player with no account still enters and keeps one row across events.
    Any tag the person holds finds them, so a member's second tag enters them.
    The tag is the identity, so a tag that is not shaped like one writes no
    player: a typo would sign a second player up under the same name.
    """
    tag = battle_tag.strip()
    if BATTLE_TAG.fullmatch(tag) is None:
        raise BadRequestError(
            f"'{tag}' is not a battle tag. A battle tag looks like Name#1234."
        )
    user = person_by_tag(session, tag)
    if user is not None:
        # The rating reads take his W3C rows of the live window
        return session.scalars(
            select(User)
            .options(window_rows(w3c_season(session)))
            .where(col(User.id) == ident(user))
            .execution_options(populate_existing=True)
        ).one()
    user = User(
        name=tag.split("#")[0] or tag,
        discordTag="",
        discordId="",
        race=race,
        w3c_stats=[],
    )
    session.add(user)
    attach_tag(session, user, tag, "signup")
    return user


def _hold_known_tag(battle_tag: str) -> None:
    """Refuse a walk-in's new tag when W3Champions does not know it.

    A self-service door calls this before the transaction that writes the
    player, so the ask holds no transaction open. A tag a player holds is never
    asked about, and a tag of the wrong shape is left to `_by_battle_tag`. No
    answer from W3Champions refuses nothing, so a signup never fails while it
    is down. When exactly one player holds a tag of the same name before the
    `#`, the refusal names that player's tag.
    """
    # The KOTH module reads this one, so the import waits until the call
    from app.services.koth.signup import SYNC_TIMEOUT

    tag = battle_tag.strip()
    if BATTLE_TAG.fullmatch(tag) is None:
        return
    with Session.begin() as session:
        if person_by_tag(session, tag) is not None:
            return
    w3c = W3CService(settings_app_service=SettingsService(), timeout=SYNC_TIMEOUT)
    if w3c.knows_player(tag) is not False:
        return
    named = fold(tag.split("#")[0]) + "#"
    with Session.begin() as session:
        rows = session.scalars(
            select(UserBattleTag)
            .where(func.substr(FOLDED_TAG, 1, len(named)) == named)
            .order_by(col(UserBattleTag.id))
        ).all()
        # The one holder's active tag of that name, else their oldest one
        other = (
            next((row.tag for row in rows if row.is_active), rows[0].tag)
            if len({row.user_id for row in rows}) == 1
            else None
        )
    hint = f"Did you mean {other}?" if other else "Check the number after the #."
    raise BadRequestError(f"W3Champions does not know {tag}. {hint}")


def _stats_for(
    user: User, race: Race | None, season: int, games_seasons: int | None = None
) -> tuple[int | None, int]:
    """The player's current W3C rating on that race, and the games behind it.

    Both read the live window, `season` and the one before it: the rating is
    the newest window row that carries one, the games are the sum of the
    window rows, or of the newest `games_seasons` of them where the event
    names a shorter span.
    """
    rows = [
        stat
        for stat in (user.w3c_stats or [])
        if stat.race == race and stat.wc3_season in window(season)
    ]
    played = [stat for stat in rows if stat.mmr]
    rating = max(played, key=lambda stat: stat.wc3_season).mmr if played else None
    counted = [
        stat
        for stat in rows
        if games_seasons is None or stat.wc3_season > season - games_seasons
    ]
    return rating, sum(stat.games or 0 for stat in counted)


def _lifetime_games(
    session: OrmSession, user_ids: Iterable[int]
) -> dict[int, dict[Race, int]]:
    """Every player's games per race over every W3C season the app holds."""
    ids = set(user_ids)
    if not ids:
        return {}
    lifetime: dict[int, dict[Race, int]] = {}
    for user_id, race, games in session.execute(
        select(col(W3CStats.user_id), col(W3CStats.race), func.sum(col(W3CStats.games)))
        .where(col(W3CStats.user_id).in_(ids))
        .group_by(col(W3CStats.user_id), col(W3CStats.race))
    ):
        lifetime.setdefault(user_id, {})[race] = int(games or 0)
    return lifetime


class Rated(NamedTuple):
    """A player as an event that counts races by their games rates them: the
    highest window rating of a race with enough lifetime games, that race, the
    window games over every race, and whether any race counted at all."""

    mmr: int | None
    race: Race | None
    games: int
    counted: bool


def _rated(
    user: User,
    lifetime: dict[Race, int],
    minimum: int,
    season: int,
    games_seasons: int | None = None,
) -> Rated:
    """Rate the player on the races they have really played.

    A race counts once its lifetime games reach `minimum`, so a high rating
    from a handful of games on another race never stands for the player; the
    best current rating among the counting races does. The games floor reads
    the window over every race.
    """
    counting = [race for race, games in lifetime.items() if games >= minimum]
    rated = [
        (mmr, race)
        for race in counting
        if (mmr := _stats_for(user, race, season)[0]) is not None
    ]
    best = max(rated, key=lambda pair: pair[0]) if rated else None
    games = sum(_stats_for(user, race, season, games_seasons)[1] for race in Race)
    return Rated(
        best[0] if best else None, best[1] if best else None, games, bool(counting)
    )


def _warnings(
    event: Season, user: User | None, mmr: int | None, games: int
) -> list[str]:
    """What an admin should look at on this entrant; none of it refused the signup."""
    warnings = []
    if user is not None and event.min_games is not None and games < event.min_games:
        warnings.append("under_min_games")
    if event.mmr_max is not None and mmr is not None and mmr > event.mmr_max:
        warnings.append("over_mmr_max")
    if event.mmr_min is not None and mmr is not None and mmr < event.mmr_min:
        warnings.append("under_mmr_min")
    if user is not None and user.banned_at is not None:
        warnings.append("banned")
    # a player already in when the event turned verification on stays, marked
    if event.bnet_required and user is not None and not _verified(user):
        warnings.append("not_verified")
    return warnings


def _entrant_publics(
    session: OrmSession,
    event: Season,
    rows: Sequence[EventEntrant],
    shown: bool = True,
) -> list[EventEntrantPublic]:
    """The entrant payloads of one event, with the players and teams behind them.

    Three reads fill every row: the players with their W3C stats, the teams,
    and the rosters the rating of a team entrant is the mean of. `shown` off
    answers every seed null.
    """
    season = w3c_season(session)
    users = _users_for(session, rows, season, event.id)
    teams = _teams_of(session, rows)
    means = _team_mmrs(session, rows, season, event.race_games_min)
    lifetime = (
        _lifetime_games(session, [row.user_id for row in rows if row.user_id])
        if event.race_games_min is not None
        else None
    )
    publics = [
        _entrant_public(
            event, row, users, teams, means, season, shown=shown, lifetime=lifetime
        )
        for row in rows
    ]
    rosters = _cup_rosters(session, event, rows, season)
    for public, row in zip(publics, rows, strict=True):
        if row.cup_team_id in rosters:
            public.roster, public.invited = rosters[row.cup_team_id]
    if cup_divisions.is_cup(event):
        held = cup_divisions.pins(session, [ident(row) for row in rows])
        for public in publics:
            pin = held.get(public.id)
            public.division_pinned = bool(pin and pin.division_pinned)
            public.seed_pinned = bool(pin and pin.seed_pinned)
    return publics


def _teams_of(
    session: OrmSession, rows: Sequence[EventEntrant]
) -> dict[int, TeamSummaryPublic]:
    """The team behind every team entrant, keyed by the entrant: a league
    team, or a team made for one cup. A read a kind, and none without teams."""
    found: dict[int, TeamSummaryPublic] = {}
    league = {row.team_id for row in rows if row.team_id}
    if league:
        by_id = {
            ident(team): TeamSummaryPublic.from_team(team)
            for team in session.scalars(select(Team).where(col(Team.id).in_(league)))
        }
        found |= {
            ident(row): by_id[row.team_id] for row in rows if row.team_id in by_id
        }
    cup = {row.cup_team_id for row in rows if row.cup_team_id}
    if cup:
        by_cup = {
            ident(team): team_summary(team)
            for team in session.scalars(select(CupTeam).where(col(CupTeam.id).in_(cup)))
        }
        found |= {
            ident(row): by_cup[row.cup_team_id]
            for row in rows
            if row.cup_team_id in by_cup
        }
    return found


def _cup_rosters(
    session: OrmSession, event: Season, rows: Sequence[EventEntrant], season: int
) -> dict[int, tuple[list[TeamMemberPublic], list[UserSummaryPublic]]]:
    """The roster and the open invites of every team of a team cup, in three reads.

    Each player carries the rating the cup checks them on: the best race with
    enough lifetime games where the cup counts races, else their main race.
    """
    teams = {row.cup_team_id for row in rows if row.cup_team_id is not None}
    if not teams or not event.team_size:
        return {}
    members = session.execute(
        select(
            col(CupTeamMember.team_id),
            col(CupTeamMember.user_id),
            col(CupTeamMember.captain),
        )
        .where(col(CupTeamMember.team_id).in_(teams))
        .order_by(col(CupTeamMember.user_id))
    ).all()
    roster = [(team_id, user_id) for team_id, user_id, _ in members]
    captains = {(team_id, user_id) for team_id, user_id, captain in members if captain}
    invites = session.execute(
        select(col(CupTeamInvite.team_id), col(CupTeamInvite.user_id))
        .where(col(CupTeamInvite.team_id).in_(teams))
        .order_by(col(CupTeamInvite.invited_at))
    ).all()
    ids = {user_id for _, user_id in roster} | {user_id for _, user_id in invites}
    users = {
        ident(user): user
        for user in session.scalars(
            select(User)
            .options(*summary_loads(ident(event), window=season))
            .where(col(User.id).in_(ids))
        )
    }
    lifetime = _lifetime_games(session, ids) if event.race_games_min else {}

    def rating(user: User) -> int | None:
        if event.race_games_min:
            return _rated(
                user, lifetime.get(ident(user), {}), event.race_games_min, season
            ).mmr
        return _stats_for(user, user.race, season)[0]

    found: dict[int, tuple[list[TeamMemberPublic], list[UserSummaryPublic]]] = {
        team_id: ([], []) for team_id in teams
    }
    for team_id, user_id in roster:
        user = users.get(user_id)
        summary = _summarized(user, season, ident(event))
        if user is None or summary is None:
            continue
        # the captain leads the roster
        members = found[team_id][0]
        member = TeamMemberPublic(
            user=summary, captain=(team_id, user_id) in captains, mmr=rating(user)
        )
        members.insert(0, member) if member.captain else members.append(member)
    for team_id, user_id in invites:
        summary = _summarized(users.get(user_id), season, ident(event))
        if summary is not None:
            found[team_id][1].append(summary)
    return found


def _users_for(
    session: OrmSession,
    rows: Sequence[EventEntrant],
    current: int,
    event_id: int | None = None,
) -> dict[int | None, User]:
    """The players behind those entrant rows, with the window W3C stats their
    MMR reads and the summary rows of `event_id`."""
    user_ids = {row.user_id for row in rows if row.user_id}
    return {
        user.id: user
        for user in session.scalars(
            select(User)
            .options(*summary_loads(event_id, window=current))
            .where(col(User.id).in_(user_ids))
        ).unique()
    }


def race_ratings(
    session: OrmSession,
    sides: Iterable[tuple[int | None, str | None]],
    current: int | None = None,
) -> dict[tuple[int, str], int]:
    """The current rating of every (player, race) pair named, keyed by the pair.

    The list form of the rule `_stats_for` states for one player: the newest
    window row that carries a rating on that race. Two reads whatever the
    number of pairs, one where the caller passes the `current` season, and the
    statement carries the rated seasons alone, so a list payload rates each
    row without reading a stat it does not need. A pair with no rating is left
    out.
    """
    pairs = {(user_id, race) for user_id, race in sides if user_id and race}
    if not pairs:
        return {}
    season = w3c_season(session) if current is None else current
    rated = (
        select(
            col(W3CStats.user_id).label("user_id"),
            col(W3CStats.race).label("race"),
            col(W3CStats.mmr).label("mmr"),
            func.row_number()
            .over(
                partition_by=(col(W3CStats.user_id), col(W3CStats.race)),
                order_by=col(W3CStats.wc3_season).desc(),
            )
            .label("rank"),
        )
        .where(
            tuple_(col(W3CStats.user_id), col(W3CStats.race)).in_(
                [(user_id, Race.from_text(race)) for user_id, race in pairs]
            ),
            col(W3CStats.mmr) > 0,
            in_window(season),
        )
        .subquery()
    )
    rows = session.execute(
        select(rated.c.user_id, rated.c.race, rated.c.mmr).where(rated.c.rank == 1)
    ).all()
    return {
        (user_id, race.value): mmr
        for user_id, race, mmr in rows
        if (user_id, race.value) in pairs
    }


def race_games(
    session: OrmSession,
    sides: Iterable[tuple[int | None, str | None]],
    seasons: int | None,
    current: int,
) -> dict[tuple[int, str], int]:
    """The ladder games every (player, race) pair named has on record, keyed
    by the pair.

    The list form of the games half of `_stats_for`: the window rows on that
    race, or the newest `seasons` of them where the event names a shorter
    span, in the `current` season's window. One read whatever the number of
    pairs. A pair with no window row is left out.
    """
    pairs = {(user_id, race) for user_id, race in sides if user_id and race}
    if not pairs:
        return {}
    where = [
        col(W3CStats.user_id).in_({user_id for user_id, _ in pairs}),
        col(W3CStats.race).in_({Race.from_text(race) for _, race in pairs}),
        in_window(current),
    ]
    if seasons is not None:
        where.append(col(W3CStats.wc3_season) > current - seasons)
    rows = session.execute(
        select(
            col(W3CStats.user_id),
            col(W3CStats.race),
            func.sum(col(W3CStats.games)),
        )
        .where(*where)
        .group_by(col(W3CStats.user_id), col(W3CStats.race))
    ).all()
    return {
        (user_id, race.value): int(games or 0)
        for user_id, race, games in rows
        if (user_id, race.value) in pairs
    }


def _mmrs(session: OrmSession, rows: Sequence[EventEntrant]) -> dict[int, int | None]:
    """Each entrant against the rating of the race it signed up on.

    A team answers the mean of its roster, so a division cut and a seed order
    read one number for every entrant, whoever stands behind it.
    """
    season = w3c_season(session)
    users = _users_for(session, rows, season)
    event = session.get(Season, rows[0].event_id) if rows else None
    teams = _team_mmrs(
        session, rows, season, event.race_games_min if event is not None else None
    )
    return {ident(row): _entrant_mmr(row, users, teams, season) for row in rows}


def _entrant_mmr(
    row: EventEntrant,
    users: dict[int | None, User],
    teams: dict[int, int | None],
    season: int,
) -> int | None:
    """The rating of one entrant: the team mean, or the player on its signup race."""
    if row.team_id is not None or row.cup_team_id is not None:
        return teams.get(ident(row))
    if row.user_id not in users:
        return None
    return _stats_for(users[row.user_id], row.race, season)[0]


def _team_mmrs(
    session: OrmSession,
    rows: Sequence[EventEntrant],
    season: int,
    race_games_min: int | None = None,
) -> dict[int, int | None]:
    """Every team entrant, by entrant id, against the mean rating of its roster.

    The list is read as a whole, never one read per team: the rosters (a
    league team's user_team_season against the event, a cup team's members)
    and the races those members signed up on. A member is rated the way a solo
    entrant is, on his signup race or on the race his profile names when he
    made no signup, and a team no member of which is rated answers None, as an
    unrated player does.
    """
    teamed = [row for row in rows if row.team_id is not None or row.cup_team_id]
    if not teamed:
        return {}
    events = {row.event_id for row in teamed}
    stats = rel(User.w3c_stats).and_(in_window(season))
    # (entrant, user) pairs: the rows of each roster, read once per kind of team
    seats: list[tuple[int, User]] = []
    league = {(row.team_id, row.event_id): ident(row) for row in teamed if row.team_id}
    if league:
        for member in session.scalars(
            select(DBUserTeamSeason)
            .options(selectinload(rel(DBUserTeamSeason.user)).selectinload(stats))
            .where(
                col(DBUserTeamSeason.team_id).in_({team for team, _ in league}),
                col(DBUserTeamSeason.season_id).in_(events),
            )
        ):
            entrant = league.get((member.team_id, member.season_id))
            if entrant is not None:
                seats.append((entrant, member.user))
    cup = {row.cup_team_id: ident(row) for row in teamed if row.cup_team_id}
    if cup:
        for team_id, user in session.execute(
            select(col(CupTeamMember.team_id), User)
            .join(User, col(User.id) == col(CupTeamMember.user_id))
            .options(selectinload(stats))
            .where(col(CupTeamMember.team_id).in_(cup))
        ):
            seats.append((cup[team_id], user))
    players = {ident(user) for _, user in seats}
    races = {
        user_id: race
        for user_id, race in session.execute(
            select(col(DBUserSeasonSignup.user_id), col(DBUserSeasonSignup.race)).where(
                col(DBUserSeasonSignup.season_id).in_(events),
                col(DBUserSeasonSignup.user_id).in_(players),
            )
        ).all()
    }
    rated: dict[int, list[int]] = {ident(row): [] for row in teamed}
    # a cup that counts races by their games rates each member on the best of them
    lifetime = _lifetime_games(session, players) if race_games_min else {}
    for entrant, user in seats:
        race = races.get(ident(user)) or user.race
        mmr = (
            _rated(user, lifetime.get(ident(user), {}), race_games_min, season).mmr
            if race_games_min
            else _stats_for(user, race, season)[0]
        )
        if mmr is not None:
            rated[entrant].append(mmr)
    return {
        entrant: round(sum(mmrs) / len(mmrs)) if mmrs else None
        for entrant, mmrs in rated.items()
    }


def _by_mmr(
    rows: Sequence[EventEntrant], mmrs: dict[int, int | None]
) -> list[EventEntrant]:
    """The entrants strongest first, the signup order breaking a tie."""
    return sorted(rows, key=lambda row: (-(mmrs[ident(row)] or 0), ident(row)))


def _seed_order(
    rows: Sequence[EventEntrant], mmrs: dict[int, int | None], data: SeedWrite
) -> list[EventEntrant]:
    """The whole entrant list in seed order; the stage numbers it per division.

    A qualifier seeds from the entrant list of a parent event, which is not
    wired yet, so it refuses with `not_built`. An entrant the order list
    leaves out follows on MMR.
    """
    if data.source is SeedSource.qualifier:
        raise ApiError(
            400,
            {
                "error": "not_built",
                "message": "Seeding from a qualifier waits on the parent event",
            },
        )
    if data.source is SeedSource.random:
        shuffled = list(rows)
        random.shuffle(shuffled)
        return shuffled
    if data.source not in (SeedSource.manual, SeedSource.invitation):
        return _by_mmr(rows, mmrs)
    named = data.order or []
    if not named and data.source is SeedSource.manual:
        raise BadRequestError("Manual seeding takes an order of entrant ids")
    by_id = {ident(row): row for row in rows}
    unknown = [entrant_id for entrant_id in named if entrant_id not in by_id]
    if unknown:
        raise BadRequestError(f"Not an entrant of this event: {unknown[0]}")
    rest = [row for row in rows if ident(row) not in set(named)]
    return [by_id[entrant_id] for entrant_id in named] + _by_mmr(rest, mmrs)


def _from_previous_stage(
    session: OrmSession,
    event_id: int,
    stage: EventStage,
    rows: Sequence[EventEntrant],
) -> list[EventEntrant]:
    """The entrants the stage before sends on, in the order `advance` seeds them.

    The order is the standings of that stage, top `advance_count` places per
    division, so a playoff seeded by hand and one seeded by `advance` read the
    same, and `advancing` refuses both while that stage still owes a result.
    Nothing is generated here.
    """
    before = cup_engine.previous_stage(session, event_id, stage)
    if before is None:
        raise BadRequestError("This stage is the first one of the event")
    by_id = {ident(row): row for row in rows}
    return [
        by_id[entrant_id]
        for division in cup_engine.advancing(session, event_id, before)
        for entrant_id in division
        if entrant_id in by_id
    ]


def _summarized(
    user: User | None, current: int, event_id: int | None
) -> UserSummaryPublic | None:
    """The user of an entrant row, with his ladder summary from the window rows
    _users_for loaded for his rating."""
    if user is None:
        return None
    public = UserSummaryPublic.from_user(user, event_id)
    rows = [W3CStatsPublic.model_validate(stat) for stat in user.w3c_stats]
    public.race_mmrs, public.main_race = summarize(rows, current)
    return public


def _entrant_public(
    event: Season,
    row: EventEntrant,
    users: dict[int | None, User],
    teams: dict[int, TeamSummaryPublic],
    means: dict[int, int | None],
    season: int,
    shown: bool = True,
    lifetime: dict[int, dict[Race, int]] | None = None,
) -> EventEntrantPublic:
    """One entrant payload: the identity, the rating it is seeded on, the warnings.

    An event that counts races by their games warns on the best of them; the
    rating shown and seeded on stays the race the player entered with.
    """
    user = users.get(row.user_id)
    mmr, games = (
        _stats_for(user, row.race, season, event.min_games_seasons)
        if user
        else (None, 0)
    )
    if row.team_id is not None or row.cup_team_id is not None:
        mmr = means.get(ident(row))
    warn_mmr, warn_games = mmr, games
    if user is not None and lifetime is not None and event.race_games_min is not None:
        rated = _rated(
            user,
            lifetime.get(ident(user), {}),
            event.race_games_min,
            season,
            event.min_games_seasons,
        )
        warn_mmr, warn_games = rated.mmr, rated.games
    return EventEntrantPublic(
        id=ident(row),
        event_id=row.event_id,
        user=_summarized(user, season, event.id),
        team=teams.get(ident(row)),
        race=row.race,
        note=row.note,
        channel=row.channel,
        mmr=mmr,
        mmr_synced_at=user.w3c_synced_at if user else None,
        warnings=_warnings(event, user, warn_mmr, warn_games),
        seed=row.seed if shown else None,
        seed_source=row.seed_source if shown else None,
        mmr_at_seed=row.mmr_at_seed if shown else None,
        division_id=row.division_id,
        manual_placement=row.manual_placement,
        checked_in_at=row.checked_in_at,
        withdrawn_at=row.withdrawn_at,
        waitlisted_at=row.waitlisted_at,
        qualified_from_event_id=row.qualified_from_event_id,
    )


def _entrant(session: OrmSession, event_id: int, entrant_id: int) -> EventEntrant:
    row = session.get(EventEntrant, entrant_id)
    if row is None or row.event_id != event_id:
        raise NotFoundError(f"Entrant not found by id: {entrant_id}")
    return row


def _after_signup(
    event_id: int, entrant_id: int, synced: bool = False
) -> EventEntrantPublic | None:
    """What the kind module of the event does with the row a door just wrote.

    Only a KOTH night follows a signup up, so the doors call this blind and
    answer their own payload when nothing came back.
    """
    # The KOTH module reads this one, so the import waits until the call
    from app.services.koth.signup import follow

    return follow(event_id, entrant_id, synced)


def _end_seed(
    session: OrmSession, event_id: int, division_id: int, entrant_id: int
) -> int:
    """One past the last seed of that division, so the row stands at the end."""
    last = session.scalar(
        select(func.max(col(EventEntrant.seed))).where(
            col(EventEntrant.event_id) == event_id,
            col(EventEntrant.division_id) == division_id,
            col(EventEntrant.id) != entrant_id,
        )
    )
    return (last or 0) + 1


def _signup_user(
    session: OrmSession,
    event: Season,
    data: EntrantSignup,
    claims: dict[str, Any] | None,
) -> User:
    """The player a self signup enters: the battle tag, or the session's own row."""
    if event.signup_policy is SignupPolicy.anyone and data.battle_tag:
        return _by_battle_tag(session, data.battle_tag, _signup_race(data))
    if claims is None:
        raise ApiError(401, {"error": "Missing Authorization Header"})
    user = _caller(session, claims)
    if user is None:
        raise ApiError(
            403, {"error": "No player profile is linked to this Discord account"}
        )
    return user


def _named_user(session: OrmSession, event: Season, data: EntrantAdd) -> User:
    """The player a runner names: a user id, or a battle tag to find or create.

    A cup that takes members only takes a player with a Discord login alone,
    so a hand-add never enters a person who cannot check in or report.
    """
    if data.user_id is not None:
        user = session.get(User, data.user_id)
        if user is None:
            raise NotFoundError(f"User not found by id: {data.user_id}")
    elif data.battle_tag:
        user = _by_battle_tag(session, data.battle_tag, _signup_race(data))
    else:
        raise BadRequestError("Name a user_id, a battle_tag or a team_id")
    _hold_member(event, user)
    return user


def _hold_member(event: Season, user: User) -> None:
    """Refuse a player with no Discord login on a cup that takes members only;
    a team cup holds each of its players to it too."""
    if (
        cup_divisions.is_cup(event)
        and event.signup_policy is SignupPolicy.members
        and not has_login(user.discordId)
    ):
        raise BadRequestError(
            f"{user.name} has no Discord login, and this cup takes Gym members only."
        )


SIGNUP_RULES = {
    "signup_policy",
    "eligibility_required",
    "bnet_required",
    "mmr_min",
    "mmr_max",
    "min_games",
    "min_games_seasons",
    "race_games_min",
}
RULES_DRAWN = (
    "The cup is drawn, so its sign-up rules are set; undo the draw to change them"
)
# The game mode of a cup: what its players signed up as
CUP_MODE = {"team_size", "entrant_kind"}
MODE_LOCKED = "Players have signed up, so the cup's game mode stays"
FORMAT_DRAWN = (
    "The cup is drawn, so its format and maps are set; undo the draw to change them"
)
POINTS_DRAWN = "A round is drawn, so the points table stays"
ONE_MAP = "A custom game cup is played on one map"
# What an update takes for a cup alone
CUP_ONLY = {"custom_game", "points_by_place", "stages", "map_ids"}

RACE_NAMES = {
    "HU": "Human",
    "OC": "Orc",
    "NE": "Night Elf",
    "UD": "Undead",
    "RANDOM": "Random",
}


def _hold_bounds(fields: dict[str, Any]) -> None:
    """Refuse bounds that cannot hold together.

    A battle tag alone proves no Battle.net account, so an event that takes
    verified players only takes members only. The lowest MMR is no higher than
    the highest.
    """
    if fields.get("bnet_required") and fields.get("signup_policy") in (
        SignupPolicy.anyone,
        SignupPolicy.anyone.value,
    ):
        raise BadRequestError(
            "An event that takes players verified with Battle.net takes Gym members only: a battle tag alone proves no Battle.net account"
        )
    low, high = fields.get("mmr_min"), fields.get("mmr_max")
    if low is not None and high is not None and low > high:
        raise BadRequestError("The lowest MMR cannot be above the highest")


def _hold_window(event: Season) -> None:
    """Refuse a check-in window that closes before it opens."""
    opens, closes = event.checkin_opens_minutes, event.checkin_closes_minutes
    if opens is not None and closes is not None and opens <= closes:
        raise ApiError(
            422,
            {
                "error": "checkin_closes_minutes: the check-in closes after it "
                "opens, so it needs fewer minutes than checkin_opens_minutes"
            },
        )


def _refresh_for(
    event_id: int, data: EntrantSignup, claims: dict[str, Any] | None
) -> None:
    """Ask W3Champions for the player's rating of the day before an event that
    checks eligibility decides on it, and on every cup, whose runners read the
    rating beside the run page. A cup also names the player for a read of their
    ladder games once the answer is out. Any other event reads nothing here."""
    with Session.begin() as session:
        event = _event(session, event_id)
        cup = cup_divisions.is_cup(event)
        if data.team_id is not None or not (cup or event.eligibility_required):
            return
        named = getattr(data, "user_id", None)
        user = (
            session.get(User, named) if named is not None else _caller(session, claims)
        )
        tag = active_row(session, ident(user)) if user is not None else None
        target = (
            (ident(user), tag.tag) if user is not None and tag is not None else None
        )
        # a race that counts by its lifetime games needs the seasons before the window
        history = event.eligibility_required and event.race_games_min is not None
    if target is not None:
        refresh_rating(*target, history)
        if cup:
            cup_ladder.want(target[0])


def _hold_verified(session: OrmSession, user_id: int, own: bool = False) -> None:
    """Refuse a player whose active battle tag Battle.net has not verified: on
    an event that takes verified players only, a self signup and a hand-add
    alike; on any cup, the player's `own` entry."""
    tag = active_row(session, user_id)
    if tag is None or tag.bnet_account_id is None:
        if own:
            raise BadRequestError(VERIFY_TO_ENTER)
        user = session.get(User, user_id)
        name = user.name if user is not None else "This player"
        raise BadRequestError(
            f'{name} has no battle tag verified with Battle.net, and this event takes verified players only. They verify it on their profile with "Verify with Battle.net".'
        )


def _verified(user: User) -> bool:
    """Whether Battle.net verified the player's active tag; the tags are loaded."""
    return any(row.is_active and row.bnet_account_id for row in user.battle_tags)


def _hold_eligible(
    session: OrmSession, event: Season, user_id: int, race: Race
) -> None:
    """Refuse a player an event that checks eligibility does not take.

    W3Champions rates the player's active battle tag on the race of the signup,
    or, when the event sets `race_games_min`, on the best of the races with that
    many lifetime games. The rating sits inside the event's bounds and the games
    reach the event's minimum. The rule holds for a hand-added player as for a
    self signup.
    """
    season = w3c_season(session)
    user = session.scalars(
        select(User)
        .options(window_rows(season))
        .where(col(User.id) == user_id)
        .execution_options(populate_existing=True)
    ).one()
    tag = active_row(session, user_id)
    if tag is None:
        raise BadRequestError(
            f"{user.name} has no battle tag, so this event cannot check the rating."
        )
    if event.race_games_min is not None:
        rated = _rated(
            user,
            _lifetime_games(session, [user_id]).get(user_id, {}),
            event.race_games_min,
            season,
            event.min_games_seasons,
        )
        if not rated.counted:
            raise BadRequestError(
                f"No race of {tag.tag} has {event.race_games_min} games on W3Champions yet, so this event cannot rate them."
            )
        if rated.mmr is None or rated.race is None:
            raise BadRequestError(
                f"W3Champions has no current rating for {tag.tag} on a race with {event.race_games_min} games or more, so this event cannot take the signup."
            )
        mmr, games = rated.mmr, rated.games
        name = f"{RACE_NAMES.get(rated.race.value, rated.race.value)}, the best of their races with {event.race_games_min} games or more"
        played = f"{user.name} played {games} games recently"
    else:
        name = RACE_NAMES.get(race.value, race.value)
        rating, games = _stats_for(user, race, season, event.min_games_seasons)
        if rating is None:
            raise BadRequestError(
                f"W3Champions has no rating for {tag.tag} on {name}, so this event cannot take the signup."
            )
        mmr = rating
        played = f"{user.name} played {games} games on {name} recently"
    bounds = (
        f"from {event.mmr_min} to {event.mmr_max}"
        if event.mmr_min is not None and event.mmr_max is not None
        else f"from {event.mmr_min}"
        if event.mmr_min is not None
        else f"up to {event.mmr_max}"
    )
    if (event.mmr_min is not None and mmr < event.mmr_min) or (
        event.mmr_max is not None and mmr > event.mmr_max
    ):
        raise BadRequestError(
            f"{user.name} is rated {mmr} on {name}; this event takes players rated {bounds}."
        )
    if event.min_games is not None and games < event.min_games:
        raise BadRequestError(f"{played}; this event needs at least {event.min_games}.")


def _enter(
    session: OrmSession,
    event: Season,
    data: EntrantSignup,
    user_id: int | None = None,
    team_id: int | None = None,
    may_wait: bool = False,
    cup_team_id: int | None = None,
    joined_at: datetime | None = None,
) -> EventEntrant:
    """Write the entrant row, or reopen the one that withdrew.

    An event whose teams are drafted takes no direct entrant: its field is
    drafted from the players who signed up to it. A full event refuses, but a
    cup refuses none: its entrant joins the cup's line, which puts a signup or
    hand-add that `may_wait` on the waitlist until a place takes it, and holds
    a swap, which may not wait, in at once. A swap keeps the place `joined_at`
    of the entrant it replaces. A row on the waitlist is let in by a write
    that may not wait, which reuses it.
    """
    if event.entrant_kind is EntrantKind.drafted_teams:
        raise BadRequestError(
            "This event drafts its teams, so it takes no direct signup"
        )
    if team_id is not None and event.kind is EventKind.cup:
        raise BadRequestError("A cup enters the teams made for it, not a league team")
    if team_id is not None:
        team = session.get(Team, team_id)
        if team is None:
            raise NotFoundError(f"Team not found by id: {team_id}")
        if event.league_id is None or team.league_id != event.league_id:
            raise BadRequestError(
                f"Team {team_id} belongs to league {team.league_id}, not event league {event.league_id}"
            )
    # A player plays one race; a team fields the races of its roster
    teamed = team_id is not None or cup_team_id is not None
    race = data.race if teamed else _signup_race(data)
    side = (
        col(EventEntrant.user_id) == user_id
        if user_id is not None
        else col(EventEntrant.team_id) == team_id
        if team_id is not None
        else col(EventEntrant.cup_team_id) == cup_team_id
    )
    if event.bnet_required and user_id is not None:
        _hold_verified(session, user_id)
    if event.eligibility_required and user_id is not None and race is not None:
        _hold_eligible(session, event, user_id, race)
    statement = select(EventEntrant).where(col(EventEntrant.event_id) == event.id, side)
    if event.multi_entry and user_id is not None:
        # One row per race, so the second race of a player is a row of its own
        statement = statement.where(col(EventEntrant.race) == race)
    existing = session.scalars(statement).first()
    # A seat withdrawn after the draw stays Left, so its entrant takes no return signup
    if (
        existing is not None
        and existing.withdrawn_at is not None
        and session.scalar(select(_left_seat(ident(existing))))
    ):
        raise BadRequestError("A player who left a drawn lobby cannot sign up again")
    live = existing is not None and existing.withdrawn_at is None
    waiting = live and existing is not None and existing.waitlisted_at is not None
    if live and (not waiting or may_wait):
        raise BadRequestError(
            "This entrant is on the waitlist already"
            if waiting
            else "This entrant is already signed up"
        )
    cup = event.kind is EventKind.cup
    if not cup and not waiting:
        _room_for_one_more(session, event)
    if cup and waiting and existing is not None and joined_at is None:
        # a waiting entrant let in by hand keeps its place in the line
        joined_at = cup_waitlist.joined_at(session, existing)
    if existing is not None:
        # The unique key is one row per entrant, so a return signup reopens it
        existing.withdrawn_at = None
        # A player who left and comes back stands at the end of the line again
        existing.seed = None
        existing.race = race
        existing.note = data.note
        existing.channel = data.channel
        row = existing
    else:
        row = EventEntrant(
            event_id=ident(event),
            user_id=user_id,
            team_id=team_id,
            cup_team_id=cup_team_id,
            race=race,
            note=data.note,
            channel=data.channel,
        )
        session.add(row)
    session.flush()
    if cup:
        cup_waitlist.join(session, event, row, held=not may_wait, at=joined_at)
    return row


def _room_for_one_more(session: OrmSession, event: Season) -> None:
    """Refuse the signup that would pass the entrant cap."""
    if _full(session, event):
        raise BadRequestError(f"The event is full at {event.entrant_cap} entrants")


def _full(session: OrmSession, event: Season) -> bool:
    """Whether the event holds as many entrants as its cap; no cap is never full.

    The cap counts entrants, not rows, so the second race of a player on an
    event that takes one entry per race takes no second seat, and an entrant
    on the waitlist takes none either.
    """
    if event.entrant_cap is None:
        return False
    taken = session.scalar(
        select(
            func.count(
                func.distinct(
                    func.coalesce(
                        col(EventEntrant.user_id),
                        -col(EventEntrant.team_id),
                        -col(EventEntrant.cup_team_id),
                    )
                )
            )
        )
        .select_from(EventEntrant)
        .where(
            col(EventEntrant.event_id) == event.id,
            col(EventEntrant.withdrawn_at).is_(None),
            col(EventEntrant.waitlisted_at).is_(None),
        )
    )
    return taken is not None and taken >= event.entrant_cap
