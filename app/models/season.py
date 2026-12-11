from collections.abc import Iterable
from datetime import date, datetime
from typing import TYPE_CHECKING, Annotated, Any, Literal, NamedTuple, Self

from pydantic import ConfigDict, NonNegativeInt, PositiveInt
from sqlalchemy import (
    JSON,
    Index,
    and_,
    case,
    column,
    false,
    func,
    or_,
    select,
    table,
    text,
    true,
    union_all,
)
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.orm import Session, column_property
from sqlalchemy.sql.elements import ColumnElement
from sqlmodel import Field, Relationship, SQLModel, col

from app.models.base import DBModel, ident
from app.models.cup_recurrence import CupRecurrenceRef, CupRecurrenceWrite
from app.models.cup_rounds import CupLegPublic, CupLegWrite
from app.models.enums import EntrantKind, EventKind, Race, SignupPolicy
from app.models.event_division import EventDivisionPublic
from app.models.event_stage import EventStagePublic, EventStageWrite
from app.models.map import MapPublic
from app.models.relationships import (
    DBEventRound,
    EventRoundPublic,
    SeasonRoundPublic,
)
from app.models.team_summary import TeamSummaryPublic
from app.models.types import (
    AwareUTC,
    EnumValue,
    KnownScoreSystem,
    KnownTimeZone,
    MapRules,
    NoneToList,
    NumToStr,
    UTCDateTime,
    utcnow,
)

if TYPE_CHECKING:
    from app.models.relationships import (
        DBMapSeason,
        DBUserSeasonSignup,
    )
    from app.models.team_season import DBTeamSeason
    from app.models.user_team_season import DBUserTeamSeason


class SeasonBase(SQLModel):
    name: str = Field(max_length=50)
    # How many series one fixture holds, and a fixture pairs two team
    # entrants, so it reads only on a team event. How many rounds the season has
    # is not stored: the round rows are the count.
    series_per_round: int
    pick_ban: str | None = Field(default=None, max_length=100)
    start_date: date | None = None
    end_date: date | None = None
    discordRole: str | None = Field(default=None, max_length=50)
    # One rule per game of a series: veto, loser, host or fixed
    map_rules: str | None = Field(default=None, max_length=100)
    # The scale the series points use; an unknown value would re-score the season
    score_system: str = Field(
        default="standard",
        max_length=20,
        sa_column_kwargs={"server_default": "standard"},
    )
    # Whether the season offers the fantasy grind pick: a second team, paid by rank
    fantasy_grind: bool = Field(
        default=False, sa_column_kwargs={"server_default": false()}
    )
    # Off: a signup to the season is a request an admin may grant
    signups_open: bool = Field(
        default=True, sa_column_kwargs={"server_default": true()}
    )
    # Off: the event takes no availability answers
    scheduling_enabled: bool = Field(
        default=True, sa_column_kwargs={"server_default": true()}
    )
    # checkin_opens_minutes in whole days, rounded down; a write of it alone sets the minutes
    checkin_days: int | None = Field(
        default=3, ge=0, sa_column_kwargs={"server_default": "3"}
    )


# The minutes of a day, which checkin_days counts in
DAY_MINUTES = 1440


def checkin_fields(fields: dict[str, Any]) -> dict[str, Any]:
    """An event write with `checkin_days` and `checkin_opens_minutes` in step.

    Days written without the minutes set the minutes, and the days always
    follow the minutes, rounded down, so a client that knows only the days
    reads and writes the same window.
    """
    if "checkin_days" in fields and "checkin_opens_minutes" not in fields:
        days = fields["checkin_days"]
        fields["checkin_opens_minutes"] = None if days is None else days * DAY_MINUTES
    if "checkin_opens_minutes" in fields:
        opens = fields["checkin_opens_minutes"]
        fields["checkin_days"] = None if opens is None else opens // DAY_MINUTES
    return fields


def tier_count(cuts: list[int] | None) -> int:
    """How many fantasy tiers the cuts make, 0 before the first allocation."""
    return len(cuts) + 1 if cuts else 0


def tier_of(mmr: int, cuts: list[int]) -> int:
    """The tier an MMR falls in: tier 1 opens at the last cut, the lowest below the first."""
    return len(cuts) + 1 - sum(mmr >= cut for cut in cuts)


# Derived on every read, never stored: open until a series is scored or past its time,
# overdue past the end date, complete once an admin closed the season
SeasonPhase = Literal["open", "commenced", "overdue", "complete"]


class SeasonProgress(NamedTuple):
    phase: SeasonPhase
    # The series that still carry no result
    unscored_series: int


class OpenSeason(NamedTuple):
    """A season the /me answer lists: a published one no admin closed, with its phase."""

    id: int
    name: str
    league_short_name: str | None
    phase: SeasonPhase
    signups_open: bool
    scheduling_enabled: bool
    checkin_days: int | None
    start_date: date | None
    end_date: date | None


class Season(SeasonBase, DBModel, table=True):
    # A GNL season is one event of the GNL league; "season" stays its name in the payloads
    __tablename__ = "event"
    # lets pydantic pass over the running hybrid below
    model_config = ConfigDict(ignored_types=(hybrid_property,))
    if TYPE_CHECKING:
        # Mapped below the class, where Season.id exists; declared here so a
        # type checker sees it
        round_count: int
        league_short_name: str | None
        league_name: str | None

    # The import matches a season by name, so two seasons cannot share one
    __table_args__ = (Index("uq_seasons_name", text("lower(trim(name))"), unique=True),)

    id: int | None = Field(default=None, primary_key=True)
    # The event columns. They stay off SeasonBase, so the GNL season payloads
    # keep their fields; EventPublic below is what reads them.
    league_id: int | None = Field(default=None, index=True, foreign_key="league.id")
    kind: EventKind = Field(
        default=EventKind.gnl, sa_column_kwargs={"server_default": "gnl"}
    )
    # The event this one feeds: a qualifier is a child of the event it qualifies for
    parent_id: int | None = Field(
        default=None, index=True, foreign_key="event.id", ondelete="SET NULL"
    )
    # Who may enter: a member with an account, or any battle tag
    signup_policy: SignupPolicy = Field(
        default=SignupPolicy.members, sa_column_kwargs={"server_default": "members"}
    )
    # Copied from the league when the event is created; the league may change later
    entrant_kind: EntrantKind = Field(
        default=EntrantKind.solo, sa_column_kwargs={"server_default": "solo"}
    )
    # Off: a draft only an admin sees
    published: bool = Field(default=True, sa_column_kwargs={"server_default": true()})
    # Off: the round check-in never asks, and every round stays open
    checkin_enabled: bool = Field(
        default=True, sa_column_kwargs={"server_default": true()}
    )
    # On, a player may enter once per race; each row seeds on its own race
    multi_entry: bool = Field(
        default=False, sa_column_kwargs={"server_default": false()}
    )
    # When an admin closed the event; a closed event reads finished
    closed_at: Annotated[datetime | None, AwareUTC] = Field(
        default=None, sa_type=UTCDateTime
    )
    # When a runner called the event off; a cancelled event is closed and pays no place
    cancelled_at: Annotated[datetime | None, AwareUTC] = Field(
        default=None, sa_type=UTCDateTime
    )
    # The rules or landing page of the event, shown as one "Page" link
    page_url: str | None = Field(default=None, max_length=500)
    stream_url: str | None = Field(default=None, max_length=500)
    # The Discord message the event card was last posted as; a repost edits it
    discord_event_id: str | None = Field(default=None, max_length=50)
    description: str | None = Field(default=None, max_length=2000)
    # A cup or a KOTH night starts at a time; a GNL season keeps its dates
    starts_at: Annotated[datetime | None, AwareUTC] = Field(
        default=None, sa_type=UTCDateTime
    )
    # On: a player may check in before the check-in window opens
    early_checkin: bool = Field(
        default=False, sa_column_kwargs={"server_default": false()}
    )
    # How many minutes before the start the check-in opens; null opens it from sign-up
    checkin_opens_minutes: int | None = Field(
        default=3 * DAY_MINUTES, sa_column_kwargs={"server_default": "4320"}
    )
    # How many minutes before the start it closes; null closes it at the draw or the round's end
    checkin_closes_minutes: int | None = None
    # When a runner closed the event's own check-in by hand; null while it follows its window
    checkin_closed_at: Annotated[datetime | None, AwareUTC] = Field(
        default=None, sa_type=UTCDateTime
    )
    # IANA name; a round of this event ends at midnight in this zone
    round_end_zone: str | None = Field(default=None, max_length=64)
    # Eligibility bounds. They warn on the entrant row and never refuse a signup.
    min_games: int | None = None
    # How many of the newest W3C seasons min_games counts over; null counts them all
    min_games_seasons: int | None = None
    # The lifetime games a race needs before its rating counts; null reads the
    # race of the signup alone, as a GNL season does
    race_games_min: int | None = None
    mmr_min: int | None = None
    mmr_max: int | None = None
    # On: a signup outside the bounds is refused, not only warned, and the player
    # needs a battle tag W3Champions rates on the race
    eligibility_required: bool = Field(
        default=False, sa_column_kwargs={"server_default": false()}
    )
    # On: a player enters with an active battle tag verified through Battle.net
    bnet_required: bool = Field(
        default=False, sa_column_kwargs={"server_default": false()}
    )
    # On: each series vetoes its maps by its own best-of, and game 1 plays the
    # map the veto leaves; off: the event's pick_ban and the round's map, as a
    # GNL season plays them
    veto_by_best_of: bool = Field(
        default=False, sa_column_kwargs={"server_default": false()}
    )
    # On: seed numbers read only for the event's admins and organizers
    hide_seeds: bool = Field(
        default=False, sa_column_kwargs={"server_default": false()}
    )
    # How many players a team of a team cup fields, 2 to 4; null is a 1v1 event
    team_size: int | None = None
    entrant_cap: int | None = None
    # The fewest entrants the event is played with; the draw refuses below it
    entrant_min: int | None = None
    # Where the event is played, as the entrants read it
    region: str | None = Field(default=None, max_length=20)
    # The ascending MMR each fantasy tier opens at; the tier count is one more
    fantasy_tier_cuts: list[int] | None = Field(default=None, sa_type=JSON)
    # When the tiers were applied; an unpinned tier derives from the MMR on this date
    fantasy_tiers_applied_at: Annotated[datetime | None, AwareUTC] = Field(
        default=None, sa_type=UTCDateTime
    )
    user_teams: list["DBUserTeamSeason"] = Relationship(
        back_populates="season",
        sa_relationship_kwargs={"lazy": "raise_on_sql", "cascade": "all, delete"},
    )
    teams: list["DBTeamSeason"] = Relationship(
        back_populates="season",
        sa_relationship_kwargs={"lazy": "raise_on_sql", "cascade": "all, delete"},
    )
    maps: list["DBMapSeason"] = Relationship(
        back_populates="season",
        sa_relationship_kwargs={
            "lazy": "raise_on_sql",
            "cascade": "all, delete",
            "order_by": "DBMapSeason.position",
        },
    )
    rounds: list["DBEventRound"] = Relationship(
        back_populates="season",
        sa_relationship_kwargs={
            "lazy": "raise_on_sql",
            "cascade": "all, delete",
            "order_by": "DBEventRound.number",
        },
    )

    def progress(self, session: Session) -> SeasonProgress:
        """The season's phase from its series; a season with no series is open."""
        return progress_by_seasons(session, [self])[self.id]

    @hybrid_property
    def running(self) -> bool:
        """Not closed and its end date not passed; only a running event reads the current W3C season."""
        return self.closed_at is None and (
            self.end_date is None or self.end_date >= utcnow().date()
        )

    @running.inplace.expression
    @classmethod
    def _running_expression(cls) -> ColumnElement[bool]:
        return and_(
            col(cls.closed_at).is_(None),
            or_(col(cls.end_date).is_(None), col(cls.end_date) >= utcnow().date()),
        )

    signup_users: list["DBUserSeasonSignup"] = Relationship(
        back_populates="season",
        sa_relationship_kwargs={"lazy": "raise_on_sql", "cascade": "all, delete"},
    )


# The counts of an event whose series are not written yet
NO_SERIES = (0, 0, 0)


def series_scored() -> ColumnElement[bool]:
    """A series carries a result: both scores, or a result marked unavailable."""
    from app.models.series import Series

    return or_(
        and_(
            col(Series.player1_score).is_not(None),
            col(Series.player2_score).is_not(None),
        ),
        col(Series.result_unavailable).is_(True),
    )


def series_counts_by_event(
    session: Session, event_ids: Iterable[int | None]
) -> dict[int | None, tuple[int, int, int]]:
    """How many series each event holds, how many started, how many are scored.

    Every series names its round and every round names its event, so the count
    joins through the round and takes a generated bracket series, which has no
    fixture, the same way as a GNL one, and a cup's series from its own table.
    A series has started once it is scored or its time has passed; a cup
    series carries no time, so it counts as started only once it is scored.
    An event with no series has no row here.
    """
    from app.models.cup_series import CupSeries
    from app.models.relationships import DBEventRound
    from app.models.series import Series

    ids = [event_id for event_id in event_ids if event_id is not None]
    if not ids:
        return {}
    scored = series_scored()
    started = or_(scored, col(Series.date_time) <= utcnow())
    cup_scored = and_(
        col(CupSeries.player1_score).is_not(None),
        col(CupSeries.player2_score).is_not(None),
    )
    flag = case((scored, 1), else_=0)
    cup_flag = case((cup_scored, 1), else_=0)
    both = union_all(
        select(
            col(DBEventRound.season_id).label("event_id"),
            case((started, 1), else_=0).label("started"),
            flag.label("scored"),
        )
        .select_from(Series)
        .join(DBEventRound, col(DBEventRound.id) == col(Series.round_id))
        .where(col(DBEventRound.season_id).in_(ids)),
        select(
            col(DBEventRound.season_id).label("event_id"),
            cup_flag.label("started"),
            cup_flag.label("scored"),
        )
        .select_from(CupSeries)
        .join(DBEventRound, col(DBEventRound.id) == col(CupSeries.round_id))
        .where(col(DBEventRound.season_id).in_(ids)),
    ).subquery()
    rows = session.execute(
        select(
            both.c.event_id,
            func.count(),
            func.coalesce(func.sum(both.c.started), 0),
            func.coalesce(func.sum(both.c.scored), 0),
        ).group_by(both.c.event_id)
    ).all()
    return {row[0]: (row[1], row[2], row[3]) for row in rows}


def series_counts(session: Session, event_id: int | None) -> tuple[int, int, int]:
    """The same three counts for one event; at most one row comes back."""
    counts = series_counts_by_event(session, [event_id])
    return next(iter(counts.values()), NO_SERIES)


def progress_by_seasons(
    session: Session, seasons: Iterable["Season"]
) -> dict[int | None, SeasonProgress]:
    """The phase of every one of those seasons, from one grouped aggregate.

    Season.progress calls it for a single season, so a list answer costs one
    statement instead of one per season.
    """
    seasons = list(seasons)
    counts = series_counts_by_event(session, [season.id for season in seasons])
    return {
        season.id: _phase(season, *counts.get(season.id, NO_SERIES))
        for season in seasons
    }


def _phase(
    season: "Season", total: int, n_started: int, n_scored: int
) -> SeasonProgress:
    """The phase those series counts make; a season with no series is open.

    Only the close completes a season: its series are drafted round by round,
    so every series it holds being scored says nothing about the rounds still
    to come. A closed season keeps the count of the results it never got.
    """
    unscored = total - n_scored
    if season.closed_at is not None:
        return SeasonProgress("complete", unscored)
    if not n_started:
        return SeasonProgress("open", unscored)
    if season.end_date and season.end_date < utcnow().date():
        return SeasonProgress("overdue", unscored)
    return SeasonProgress("commenced", unscored)


# How many rounds the season is played over: the round rows are the count, so
# nothing stores it. A scalar subquery, so it survives a noload on a nested
# season, where a relationship count would answer null or load the rows.
# The price: a query that loads a Season may not also join event_round, because
# the subquery would lose its own FROM, so a series read that wants its round
# number reads the rounds first and orders in Python (stage_engine.series_of).
ROUND_COUNT = (
    select(func.count())
    .select_from(DBEventRound)
    .where(col(DBEventRound.season_id) == Season.id)
    .scalar_subquery()
    .label("round_count")
)
Season.round_count = column_property(ROUND_COUNT)

# The short name of the league the event belongs to, so every payload that
# names an event also says which league it is part of. A scalar subquery, so a
# list of events costs one statement, not one read per row. The league table is
# spelled out here because app.models.league imports this module.
LEAGUE = table("league", column("id"), column("short_name"), column("name"))
LEAGUE_SHORT_NAME = (
    select(LEAGUE.c.short_name)
    .where(LEAGUE.c.id == Season.league_id)
    .scalar_subquery()
    .label("league_short_name")
)
Season.league_short_name = column_property(LEAGUE_SHORT_NAME)
LEAGUE_NAME = (
    select(LEAGUE.c.name)
    .where(LEAGUE.c.id == Season.league_id)
    .scalar_subquery()
    .label("league_name")
)
Season.league_name = column_property(LEAGUE_NAME)


class SeasonCreate(SeasonBase):
    # The xlsx import sends numeric cells
    name: Annotated[str, NumToStr] = Field(max_length=50)
    pick_ban: Annotated[str | None, NumToStr] = Field(default=None, max_length=100)
    discordRole: Annotated[str | None, NumToStr] = Field(default=None, max_length=50)
    map_rules: Annotated[str | None, MapRules] = Field(default=None, max_length=100)
    score_system: Annotated[str, KnownScoreSystem] = Field(
        default="standard", max_length=20
    )
    # How many rounds to make. Nothing stores it; the round rows are the count.
    round_count: int | None = None


class SeasonUpdate(SQLModel):
    name: Annotated[str | None, NumToStr] = None
    series_per_round: int | None = None
    # How many rounds to keep. Nothing stores it; the round rows are the count.
    round_count: int | None = None
    pick_ban: Annotated[str | None, NumToStr] = None
    start_date: date | None = None
    end_date: date | None = None
    discordRole: Annotated[str | None, NumToStr] = None
    map_rules: Annotated[str | None, MapRules] = None
    score_system: Annotated[str | None, KnownScoreSystem] = None
    fantasy_grind: bool | None = None
    signups_open: bool | None = None
    scheduling_enabled: bool | None = None
    checkin_days: int | None = Field(default=None, ge=0)


class SeasonTeamIds(SQLModel):
    team_ids: list[int]


class SeasonMapIds(SQLModel):
    map_ids: list[int]


class FantasyTierAllocation(SQLModel):
    """One season's whole tier allocation: the cuts and every tiered player."""

    cuts: list[int]
    tiers: dict[int, PositiveInt]


class SeasonSignupRemove(SQLModel):
    """The users to remove from a season."""

    user_ids: list[int]


class SeasonSignupWrite(SeasonSignupRemove):
    """The users to sign up, all on the race they registered on."""

    race: str


class SeasonSignupUpdate(SQLModel):
    """The draft fields of one signup. A null position sorts the player by MMR."""

    draft_position: NonNegativeInt | None = None
    # True takes the player out of the pick list; a field left out keeps the flag
    draft_excluded: bool = False
    # The race the player registered on; a field left out keeps it, null is refused
    race: str | None = None


class SeasonSummaryPublic(SQLModel):
    """A season inside another object: its name, league, dates and phase."""

    id: int
    name: str
    # The short name of the season's league; null when the event has no league
    league_short_name: str | None = None
    # The full name of that league; null when the event has no league
    league_name: str | None = None
    # How many rounds the season has, counted from its round rows
    round_count: int | None = None
    # Derived from the series where a read fills it; null otherwise
    phase: SeasonPhase | None = None
    start_date: date | None = None
    end_date: date | None = None
    # IANA name; a round of this season ends at midnight in this zone
    round_end_zone: str | None = None
    # One rule per game; the fantasy score reads the best-of of a bet's series off it
    map_rules: str | None = None
    # The race of the signup this season is nested under; null everywhere else
    signup_race: Annotated[str | None, EnumValue] = None
    # The tag of that signup, null when it names none
    played_as: str | None = None

    @classmethod
    def from_season(
        cls,
        season: Season,
        signup_race: Race | None = None,
        played_as: str | None = None,
    ) -> Self:
        return cls(
            id=ident(season),
            name=season.name,
            league_short_name=season.league_short_name,
            league_name=season.league_name,
            round_count=season.round_count,
            start_date=season.start_date,
            end_date=season.end_date,
            round_end_zone=season.round_end_zone,
            map_rules=season.map_rules,
            signup_race=signup_race,
            played_as=played_as,
        )


class SeasonPublic(SeasonBase):
    id: int
    # The short name of the season's league; null when the event has no league
    league_short_name: str | None = None
    # The full name of that league; null when the event has no league
    league_name: str | None = None
    # How many rounds the season has, counted from its round rows
    round_count: int | None = None
    series_per_round: int | None = None
    score_system: str | None = None
    fantasy_grind: bool | None = None
    # Derived: one more than the cuts, 0 until the season is allocated
    fantasy_tiers: int | None = None
    fantasy_tier_cuts: Annotated[list[int], NoneToList] = []
    fantasy_tiers_applied_at: Annotated[datetime | None, AwareUTC] = None
    # Derived from the series; null until the read fills it
    phase: SeasonPhase | None = None
    unscored_series: int | None = None
    start_date: date | None = None
    end_date: date | None = None
    maps: Annotated[list[MapPublic], NoneToList] = []
    rounds: Annotated[list[SeasonRoundPublic], NoneToList] = []
    # Always empty; the public pages read this field
    user_signup: Annotated[list[Any], NoneToList] = []
    # Always null on a season answer; a signup's season summary carries them
    signup_race: Annotated[str | None, EnumValue] = None
    played_as: str | None = None

    @classmethod
    def from_season(cls, season: Season) -> Self:
        # app.core.checkin_hint reads this module, so the window is imported here
        from app.core.checkin_hint import round_checkin

        return cls(
            id=ident(season),
            name=season.name,
            league_short_name=season.league_short_name,
            league_name=season.league_name,
            round_count=season.round_count,
            series_per_round=season.series_per_round,
            pick_ban=season.pick_ban,
            start_date=season.start_date,
            end_date=season.end_date,
            maps=[
                MapPublic.model_validate(map_season.map)
                for map_season in (season.maps or [])
                if map_season and map_season.map
            ],
            rounds=[
                SeasonRoundPublic.from_row(row, None, round_checkin(season, row))
                for row in (season.rounds or [])
            ],
            discordRole=season.discordRole,
            map_rules=season.map_rules,
            score_system=season.score_system,
            fantasy_grind=season.fantasy_grind,
            signups_open=season.signups_open,
            scheduling_enabled=season.scheduling_enabled,
            checkin_days=season.checkin_days,
            fantasy_tiers=tier_count(season.fantasy_tier_cuts),
            fantasy_tier_cuts=season.fantasy_tier_cuts or [],
            fantasy_tiers_applied_at=season.fantasy_tiers_applied_at,
        )


# The event phase, derived from published, the check-in window and the series;
# nothing stores it. app/services/events.py computes it.
EventPhase = Literal[
    "draft", "signups_open", "checkin", "seeded", "running", "finished"
]

# What a member checks into: one round of the event, or the event itself
CheckinShape = Literal["event", "round"]

# What the check-in shows a player for one round; app/core/checkin_hint.py reads it
AvailabilityHint = Literal["answered_yes", "answered_no", "blocked_by_blocks", "open"]

# The one action a member's event row offers; app/services/events.py computes it
MemberAction = Literal[
    "sign_up", "withdraw", "check_in", "checked_in", "view", "closed", "waitlisted"
]


class EventPublic(SQLModel):
    """One event as the events pages read it, GNL season or not.

    The GNL payloads are SeasonPublic and stay as they are; this model is the
    one that carries the event columns. Nothing here is stored derived: the
    phase is computed from published, the check-in window and the series.
    """

    id: int
    league_id: int | None = None
    # The short name of the event's league; null when the event has no league
    league_short_name: str | None = None
    # The full name of that league; null when the event has no league
    league_name: str | None = None
    kind: EventKind = EventKind.gnl
    # The event this one feeds; a qualifier reads its parent here
    parent_id: int | None = None
    signup_policy: SignupPolicy = SignupPolicy.members
    entrant_kind: EntrantKind = EntrantKind.solo
    name: str | None = None
    description: str | None = None
    published: bool = True
    signups_open: bool = True
    scheduling_enabled: bool = True
    start_date: date | None = None
    end_date: date | None = None
    starts_at: Annotated[datetime | None, AwareUTC] = None
    checkin_enabled: bool = True
    multi_entry: bool = False
    closed_at: Annotated[datetime | None, AwareUTC] = None
    cancelled_at: Annotated[datetime | None, AwareUTC] = None
    region: str | None = None
    page_url: str | None = None
    stream_url: str | None = None
    map_rules: str | None = None
    min_games: int | None = None
    # How many of the newest W3C seasons min_games counts over; null counts them all
    min_games_seasons: int | None = None
    race_games_min: int | None = None
    mmr_min: int | None = None
    mmr_max: int | None = None
    eligibility_required: bool = False
    bnet_required: bool = False
    veto_by_best_of: bool = False
    # On: seed numbers read only for the event's admins and organizers
    hide_seeds: bool = False
    team_size: int | None = None
    entrant_cap: int | None = None
    entrant_min: int | None = None
    # checkin_opens_minutes in whole days, rounded down
    checkin_days: int | None = None
    # How many minutes before the start the check-in opens; null opens it from sign-up
    checkin_opens_minutes: int | None = None
    # How many minutes before the start it closes; null closes it at the draw or the round's end
    checkin_closes_minutes: int | None = None
    # When a player's own check-in opens; null when it is open from sign-up or the event takes none
    checkin_opens_at: Annotated[datetime | None, AwareUTC] = None
    # When it closes: the earliest of the early close, a runner's close and the event's close, else a dated round's end; null when it closes at the draw
    checkin_closes_at: Annotated[datetime | None, AwareUTC] = None
    # When a runner closed the event's own check-in by hand; null while it follows its window
    checkin_closed_at: Annotated[datetime | None, AwareUTC] = None
    # On: a player may check in before the check-in window opens
    early_checkin: bool = False
    # IANA name; a round of this event ends at midnight in this zone
    round_end_zone: str | None = None
    # How many series one fixture holds, and a fixture pairs two team
    # entrants, so it reads only on a team event.
    series_per_round: int = 1
    # The event table still carries the fields introduced for the GNL. They
    # read here as event configuration so a client never has to fetch the
    # legacy season payload for a GNL run.
    round_count: int | None = None
    pick_ban: str | None = None
    discordRole: str | None = None
    score_system: str | None = None
    fantasy_grind: bool | None = None
    fantasy_tiers: int | None = None
    fantasy_tier_cuts: Annotated[list[int], NoneToList] = []
    fantasy_tiers_applied_at: Annotated[datetime | None, AwareUTC] = None
    # The series without a score. Event phase is the canonical status; this
    # count preserves the useful part of the older season progress payload.
    unscored_series: int | None = None
    maps: Annotated[list[MapPublic], NoneToList] = []
    rounds: Annotated[list[SeasonRoundPublic], NoneToList] = []
    # Computed by the service on every read; null when the event is nested
    phase: EventPhase | None = None
    # Whether a player may check in now, early check-in included; null on a list read
    checkin_open: bool | None = None
    # The entrants who have not withdrawn; null on a list read
    entrant_count: int | None = None
    # Imported from the KOTH archive: its board is the source record; null on a write answer and a child
    archived: bool | None = None
    stages: list[EventStagePublic] = []
    divisions: list[EventDivisionPublic] = []
    # The events this one is the parent of, newest first; empty on a list read
    children: list["EventPublic"] = []
    # A cup's choice to split into divisions; null on any other kind and on a list read
    uses_divisions: bool | None = None
    # A cup played as a custom game on one map; null on any other kind
    custom_game: bool | None = None
    # A cup with a series drawn in any stage; null on any other kind
    drawn: bool | None = None
    # A cup played over rounds: the points each place of a round pays; null otherwise and on a list read
    points_by_place: list[int] | None = None
    # A cup whose stages play free for all lobbies; null on any other kind
    ffa: bool | None = None
    # A cup played over rounds: its rounds in order; null on any other event and on a list read
    cup_legs: list[CupLegPublic] | None = None
    # A cup made from a recurring rule: the rule; null otherwise and on a list read
    cup_recurrence: CupRecurrenceRef | None = None


class OrganizedEventPublic(EventPublic):
    """An event the caller runs, with how its sign-ups stand: `entrant_count`
    holds the players in, and these the ones checked in and the ones waiting.
    Each counts players, not race rows."""

    checked_in_count: int = 0
    waitlist_count: int = 0


class EventCreate(SQLModel):
    """A new event. Its stages come from the body, or one default stage is made;
    an explicit empty list writes no stage at all."""

    name: Annotated[str, NumToStr]
    league_id: int | None = None
    kind: EventKind = EventKind.gnl
    parent_id: int | None = None
    signup_policy: SignupPolicy = SignupPolicy.members
    # Left out, the service copies the entrant kind of the league
    entrant_kind: EntrantKind | None = None
    description: str | None = None
    published: bool = True
    signups_open: bool = True
    scheduling_enabled: bool = True
    start_date: date | None = None
    end_date: date | None = None
    starts_at: Annotated[datetime | None, AwareUTC] = None
    checkin_enabled: bool = True
    # On, a player may enter once per race; each row seeds on its own race
    multi_entry: bool = False
    # Sent without checkin_opens_minutes, the check-in opens this many days before the start
    checkin_days: int | None = Field(default=3, ge=0)
    # Left out with checkin_days, a cup opens 120 minutes before it starts and any other event 3 days
    checkin_opens_minutes: int | None = Field(default=None, ge=0)
    # Null closes the check-in at the draw, or a dated round's end; below checkin_opens_minutes
    checkin_closes_minutes: int | None = Field(default=None, ge=0)
    # On: a player may check in before the check-in window opens; left out, a cup with legs turns it on
    early_checkin: bool = False
    # IANA name; a round of this event ends at midnight in this zone
    round_end_zone: Annotated[str | None, KnownTimeZone] = Field(
        default=None, max_length=64
    )
    region: str | None = None
    page_url: str | None = None
    stream_url: str | None = None
    map_rules: Annotated[str | None, MapRules] = None
    min_games: int | None = None
    # How many of the newest W3C seasons min_games counts over; null counts them all
    min_games_seasons: int | None = Field(default=None, ge=1)
    race_games_min: int | None = Field(default=None, ge=1)
    mmr_min: int | None = None
    mmr_max: int | None = None
    eligibility_required: bool = False
    bnet_required: bool = False
    veto_by_best_of: bool = False
    # On: seed numbers read only for the event's admins and organizers
    hide_seeds: bool = False
    team_size: int | None = Field(default=None, ge=2, le=4)
    entrant_cap: int | None = None
    entrant_min: int | None = Field(default=None, ge=2)
    # A cup's choice to split its players into divisions; read on a cup alone
    uses_divisions: bool = False
    # A cup played over rounds: one entry per round, each a copy of `stages`,
    # and the points each place of a round pays; read on a cup alone
    legs: list[CupLegWrite] = []
    points_by_place: list[int] | None = None
    # A custom game cup: one map in `map_ids`, no veto, every game on it; read on a cup alone
    custom_game: bool = False
    # A cup that repeats on a rule from the start: the rule, set up with the cup
    recurrence: CupRecurrenceWrite | None = None
    # How many series one fixture holds, and a fixture pairs two team
    # entrants, so it reads only on a team event.
    series_per_round: int = 1
    # GNL configuration. The same event fields may be read for every kind;
    # the GNL league is the caller that gives them behaviour.
    round_count: int | None = Field(default=None, ge=0)
    map_ids: list[int] = []
    pick_ban: Annotated[str | None, NumToStr] = None
    discordRole: Annotated[str | None, NumToStr] = None
    score_system: Annotated[str, KnownScoreSystem] = "standard"
    fantasy_grind: bool = False
    stages: list[EventStageWrite] = []


class EventUpdate(SQLModel):
    """The event fields an admin may change. A field left out keeps its value."""

    name: Annotated[str | None, NumToStr] = None
    league_id: int | None = None
    kind: EventKind | None = None
    parent_id: int | None = None
    signup_policy: SignupPolicy | None = None
    entrant_kind: EntrantKind | None = None
    description: str | None = None
    published: bool | None = None
    signups_open: bool | None = None
    scheduling_enabled: bool | None = None
    start_date: date | None = None
    end_date: date | None = None
    starts_at: Annotated[datetime | None, AwareUTC] = None
    checkin_enabled: bool | None = None
    multi_entry: bool | None = None
    checkin_days: int | None = Field(default=None, ge=0)
    checkin_opens_minutes: int | None = Field(default=None, ge=0)
    checkin_closes_minutes: int | None = Field(default=None, ge=0)
    early_checkin: bool | None = None
    round_end_zone: Annotated[str | None, KnownTimeZone] = Field(
        default=None, max_length=64
    )
    region: str | None = None
    page_url: str | None = None
    stream_url: str | None = None
    map_rules: Annotated[str | None, MapRules] = None
    min_games: int | None = None
    min_games_seasons: int | None = Field(default=None, ge=1)
    race_games_min: int | None = Field(default=None, ge=1)
    mmr_min: int | None = None
    mmr_max: int | None = None
    eligibility_required: bool | None = None
    bnet_required: bool | None = None
    veto_by_best_of: bool | None = None
    hide_seeds: bool | None = None
    team_size: int | None = Field(default=None, ge=2, le=4)
    # A cup's choice to split into divisions; off takes them back before the draw
    uses_divisions: bool | None = None
    # A cup's custom game choice; with team_size and entrant_kind it changes until a player signs up
    custom_game: bool | None = None
    # A cup played over rounds: the points each place of a round pays; it changes until a round is drawn
    points_by_place: list[int] | None = None
    # A cup's stages and map pool in the same write, as Edit cup saves them; they change until the draw
    stages: list[EventStageWrite] | None = None
    map_ids: list[int] | None = None
    entrant_cap: int | None = None
    entrant_min: int | None = Field(default=None, ge=2)
    series_per_round: int | None = None
    round_count: int | None = Field(default=None, ge=0)
    pick_ban: Annotated[str | None, NumToStr] = None
    discordRole: Annotated[str | None, NumToStr] = None
    score_system: Annotated[str | None, KnownScoreSystem] = None
    fantasy_grind: bool | None = None


class EventDiscordPost(SQLModel):
    """The channel an admin posts the event card in."""

    channel_id: Annotated[str, NumToStr]


class CaptainFixture(SQLModel):
    """One fixture of the caller's own team in an event he holds a seat in.

    It rides the member row twice: as the next fixture with places left, so the
    home offers the round draft before the fixture holds any series at all, and
    in the list of every fixture, so the home leads to the team's match of any
    round.
    """

    match_id: int
    # The round the fixture is played in, by its number
    playday: int
    round_start: date | None = None
    round_end: date | None = None
    team1: TeamSummaryPublic
    team2: TeamSummaryPublic
    series_per_round: int
    # Series the fixture already published, and drafts still open on it
    published: int = 0
    drafted: int = 0
    # Published series that carry a result
    played: int = 0


class MemberCupTeam(SQLModel):
    """The cup team the caller plays a team cup in, on their member row."""

    id: int
    name: str
    # The caller captains it: they invite, take back and withdraw the team
    captain: bool = False
    # The players who accepted, the captain included; the team checks in and
    # is drawn once it holds the cup's team size
    players: int = 0


class MemberEventRow(SQLModel):
    """One row of the member home's events list, over every kind of event.

    It replaces the season and KOTH split: the rows are keyed by event id,
    which no longer collides now that a KOTH night is an event too.
    """

    kind: EventKind
    id: int
    name: str | None = None
    # The short name of the event's league; null when the event has no league
    league_short_name: str | None = None
    # The full name of that league; null when the event has no league
    league_name: str | None = None
    start: date | None = None
    end: date | None = None
    phase: EventPhase
    signups_open: bool
    # The caller holds an entrant row, plays in a cup team that does, or holds
    # a GNL signup, for this event
    joined: bool
    # The event's optional "Page" link; the home builds its own in-app link
    url: str | None = None
    # The caller's own entrant row, or their cup team's; null for a GNL signup,
    # which holds no entrant
    entrant_id: int | None = None
    # The race of every live entrant row of the caller, oldest row first
    entrant_races: list[str] = []
    # When the caller checked in; null while the check-in is not taken. The
    # event shape reads the entrant stamp, the round shape the caller's round
    # answer, which carries no time and reports when its window opened
    checked_in_at: Annotated[datetime | None, AwareUTC] = None
    # What the caller checks into: the round when the event's next round carries
    # dates, else the event; null when the event takes no check-in
    checkin_shape: CheckinShape | None = None
    # A player may check in to that shape now, early check-in included
    checkin_open: bool = False
    # When that shape's check-in opens; null when it is open from sign-up or the event takes none
    checkin_opens_at: Annotated[datetime | None, AwareUTC] = None
    # When it closes: the earliest of the early close, a runner's close and the event's close, else a dated round's end; null when it closes at the draw
    checkin_closes_at: Annotated[datetime | None, AwareUTC] = None
    # The next round of the event that carries dates; null when none does
    next_round: EventRoundPublic | None = None
    # What the next round's check-in shows the caller; null off the round shape
    availability_hint: AvailabilityHint | None = None
    # The one action the page offers the caller, from the phase, the signup
    # window, the caller's entrant or GNL signup and the check-in window:
    # `sign_up` signups are open and the caller has not entered; `withdraw` the
    # caller is in and the check-in is not open; `check_in` the window stands
    # open; `checked_in` the caller checked in already; `view` the event runs or
    # is finished, so the page reads the bracket or the standings; `closed`
    # nothing is open to the caller yet. A player of a cup team reads
    # `check_in`, `checked_in` or `view`: the team leaves on its own panel.
    # An entry on a cup's waitlist reads `waitlisted`, the leave, or
    # `check_in` and `checked_in` while its check-in stands open.
    action: MemberAction
    # The caller's entry waits on the cup's waitlist
    waitlisted: bool = False
    # The caller's own team's next fixture with places left, on an event he
    # holds a captain seat in; null for every other caller and every other event
    captain_fixture: CaptainFixture | None = None
    # Every fixture of the caller's own team, in round order, on an event he
    # holds a captain seat in that is not closed; empty for every other caller
    # and every other event
    captain_matches: list[CaptainFixture] = []
    # How many players a team of a team cup fields; null on a 1v1 cup and on
    # every other kind of event
    team_size: int | None = None
    # The cup team the caller plays in, as a player who accepted; null for a
    # solo entrant, a caller who is only invited, and every other kind
    cup_team: MemberCupTeam | None = None
    # A cup whose stages play free for all lobbies; false on every other kind
    ffa: bool = False
    # A custom game cup, played on one map with no veto; false on every other kind
    custom_game: bool = False
