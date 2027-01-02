from datetime import date, datetime
from typing import Annotated

from sqlalchemy import Index
from sqlmodel import Field, SQLModel

from app.core.achievements import Achievement
from app.models.base import DBModel
from app.models.enums import Race
from app.models.types import AwareUTC, EnumValue, UTCDateTime
from app.models.w3c_stats import W3CSyncResult


class W3CLadderMatchBase(SQLModel):
    w3c_match_id: str = Field(max_length=24)
    wc3_season: int
    start_time: Annotated[datetime, AwareUTC] = Field(sa_type=UTCDateTime)
    duration_s: int
    map_name: str | None = Field(default=None, max_length=50)
    # The race this player selected, RANDOM when he picked random
    race: Race | None = None
    # The race he played, a random pick resolved to what it rolled
    played_race: Race | None = None
    opp_battletag: str | None = Field(default=None, max_length=50)
    # The race the opponent selected, RANDOM when he picked random
    opp_race: Race | None = None
    # The race the opponent played, a random pick resolved
    opp_played_race: Race | None = None
    won: bool
    mmr_before: int | None = None
    mmr_after: int | None = None


class W3CLadderMatch(W3CLadderMatchBase, DBModel, table=True):
    __tablename__ = "w3c_ladder_matches"
    # One row per player per match, the season read pages by player and date,
    # and the MMR-at-instant read seeks by player, race and date
    __table_args__ = (
        Index(
            "uq_w3c_ladder_matches_match_user",
            "w3c_match_id",
            "user_id",
            unique=True,
        ),
        Index("ix_w3c_ladder_matches_user_id_start_time", "user_id", "start_time"),
        Index(
            "ix_w3c_ladder_matches_user_id_race_start_time",
            "user_id",
            "race",
            "start_time",
        ),
    )

    id: int | None = Field(default=None, primary_key=True)
    user_id: int = Field(foreign_key="users.id")
    # The user_battle_tag row the game was fetched under
    battle_tag_id: int | None = Field(
        default=None, foreign_key="user_battle_tag.id", ondelete="SET NULL"
    )


class W3CLadderMatchCreate(W3CLadderMatchBase):
    # The player this row belongs to; the sync service maps it to user_id
    battleTag: str


class LadderSyncResult(W3CSyncResult):
    """One chunk of a season sync, and where the next chunk starts."""

    total: int = 0
    next_offset: int | None = None


class LadderMmr(SQLModel):
    """Where the MMR of the window opened, its range, and where it stands."""

    start: int | None = None
    min: int | None = None
    max: int | None = None
    current: int | None = None


class LadderDay(SQLModel):
    """One day of one player: wins, losses and the MMR he ended the day on."""

    d: date
    w: int = 0
    l: int = 0  # the client draws w and l as one bar per day
    mmr: int | None = None


class LadderPlayer(SQLModel):
    """One player's ladder record over the scope the route was asked for."""

    id: int
    name: str | None = None
    battleTag: str | None = None
    # The two-letter code the flag beside his name is drawn from
    country: str | None = None
    race: Annotated[str | None, EnumValue] = None
    # Ladder points plus achievement points, the total wc3.no publishes
    points: int = 0
    # The 3/1 rule on its own, without the achievements
    ladder_points: int = 0
    wins: int = 0
    losses: int = 0
    games: int = 0
    mmr: LadderMmr = LadderMmr()
    per_day: list[LadderDay] = []
    # Wins and losses against each race, keyed by the race the opponent selected
    vs_race: dict[str, list[int]] = {}
    # The rules of core.achievements this player earned, oldest first
    achievements: list[Achievement] = []
    # The oldest ladder sync stamp of the w3champions seasons this scope needs
    synced_at: datetime | None = None


class W3CSeasonLadder(SQLModel):
    """One player's ladder over the w3champions season the app rates against, on
    one race: what a cup's runner reads beside the run page. Only the matches
    the app already holds count, so a player no sync has read answers zeros."""

    race: Annotated[str | None, EnumValue] = None
    wc3_season: int
    wins: int = 0
    losses: int = 0
    games: int = 0
    mmr: LadderMmr = LadderMmr()
    # The newest counted games, newest first, as W and L
    form: str = ""
    # Wins and losses against each race, keyed by the race the opponent selected
    vs_race: dict[str, list[int]] = {}


class SeasonPlayer(LadderPlayer):
    """One signup of the season with his ladder record, and the tag of his team."""

    team: str | None = None
    team_id: int | None = None
    # Where the team's logo is served from; null until one is uploaded
    team_icon_url: str | None = None


class UserLadder(LadderPlayer):
    """One player's own ladder read: his row and the rules his season pays."""

    # Every player rule of the season; his locked ones are these less his earned
    achievement_rules: list[Achievement] = []


class LadderTeam(SQLModel):
    """One team of the season, with the ladder record of every player on it."""

    id: int
    name: str | None = None
    # The name to print where there is room; `name` is the tag the tables use
    long_name: str | None = None
    # Where the team's logo is served from; null until one is uploaded
    icon_url: str | None = None
    points: int = 0
    ladder_points: int = 0
    games: int = 0
    players: list[LadderPlayer] = []
    # The team rules of core.achievements this team earned; they add to nothing
    achievements: list[Achievement] = []


class LadderSeasonDay(SQLModel):
    """One day of the season, and the matches played on it counted once each."""

    d: date
    g: int = 0  # the client draws one bar per day


class LadderSeason(SQLModel):
    """The season the ladder answer covers."""

    id: int
    start_date: date | None = None
    end_date: date | None = None
    # The oldest ladder sync stamp of the roster, null while one is unread
    synced_at: datetime | None = None


class SeasonLadder(SQLModel):
    """The GNL > Ladder page: one season, its teams and its players."""

    season: LadderSeason
    # Distinct matches, so a match between two GNL players counts once
    total_games: int = 0
    # 7 weekdays by 24 hours, UTC, distinct matches. Row 0 is Sunday.
    by_hour: list[list[int]] = []
    # One entry per day of the season window, distinct matches, 0 on empty days
    per_day: list[LadderSeasonDay] = []
    # Every rule of the season; a player's locked ones are these less his earned
    achievement_rules: list[Achievement] = []
    # The team rules the season pays, drawn beside the player ones
    team_achievement_rules: list[Achievement] = []
    teams: list[LadderTeam] = []
