"""Store the w3champions ladder matches of the GNL players.

The ladder page aggregates these rows at read time, so the sync only has to
put every match of every player on a team in the table once.
"""

import logging
from collections import defaultdict
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from typing import TYPE_CHECKING

from sqlalchemy import (
    CTE,
    ColumnElement,
    CompoundSelect,
    DateTime,
    Row,
    Select,
    SQLColumnExpression,
    Subquery,
    and_,
    case,
    cast,
    distinct,
    extract,
    func,
    or_,
    select,
    tuple_,
    type_coerce,
    update,
)
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session as OrmSession
from sqlmodel import col

from app.core import achievement_rules, achievements, ladder, team_achievements
from app.core.achievement_rules import Context
from app.core.db import Session, submit_in_context
from app.core.exceptions import (
    BadRequestError,
    ExternalServiceError,
    NotFoundError,
    W3CThrottledError,
)
from app.models.base import ident
from app.models.enums import Race
from app.models.ladder_achievement import LadderAchievement
from app.models.ladder_sync import LadderSync
from app.models.map import Map
from app.models.relationships import (
    DBMapSeason,
    DBTeamSeasonCaptain,
    DBUserSeasonSignup,
)
from app.models.season import Season
from app.models.team import Team
from app.models.team_season import DBTeamSeason
from app.models.types import utcnow
from app.models.user import User, UserReduced
from app.models.user_battle_tag import UserBattleTag
from app.models.user_team_season import DBUserTeamSeason
from app.models.w3c_ladder_match import (
    LadderDay,
    LadderMmr,
    LadderPlayer,
    LadderSeason,
    LadderSeasonDay,
    LadderSyncResult,
    LadderTeam,
    SeasonLadder,
    SeasonPlayer,
    UserLadder,
    W3CLadderMatch,
    W3CLadderMatchCreate,
    W3CSeasonLadder,
)
from app.models.w3c_stats import W3CSyncFailure, W3CSyncResult
from app.services.users import SYNC_MAX_AGE, W3C_SYNC_WORKERS, UserService
from app.services.w3c import THROTTLED_MESSAGE, W3CService
from app.services.w3c_stats import w3c_season

# Per rule id, the numbers a scope's price rows override
ParamSet = Mapping[str, Mapping[str, int]]
# The oldest w3champions season the app stores. Season 11 opened in April
# 2022, before GNL S10, so the seasons imported from the old league sheets
# all sit inside it. A season already read to its end is never read again,
# so reaching further back costs each player one pass, once.
FIRST_W3C_SEASON = 11
# The window of a player's whole stored ladder history
ALL_TIME = datetime.combine(date.min, time.min, UTC)
# Rows per match insert; 14 columns keeps it under the 65,535 Postgres bind limit
WRITE_CHUNK = 1_000

if TYPE_CHECKING:
    from app.services.settings import SettingsService

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class _Plan:
    """What one sync run asks w3champions for.

    `seasons` names the w3champions seasons to read; without one the walk
    starts at `walk_from` and discovers them.
    """

    since: datetime
    open_season: int
    seasons: tuple[int, ...] | None
    walk_from: int


class LadderService:
    """Ladder matches are written by the sync alone, so this service has no
    CRUD. The reads aggregate them in SQL and store nothing."""

    def __init__(self, settings_app_service: "SettingsService | None" = None) -> None:
        self.settings_app_service = settings_app_service
        self.user_app_service = UserService(settings_app_service=settings_app_service)

    def season_ladder(self, season_id: int) -> SeasonLadder:
        """The ladder of one season: its teams, its players and its hours.

        Thirteen statements, whatever the number of players: the season, the
        signups with their team, the achievement set this season pays, the
        w3champions seasons the window sits in, the sync stamps of the roster,
        one group each for the totals, the MMR spans, the player days, the
        races, the hours and the season days, then the achievement badges
        and the season's captains.
        """
        with Session.begin() as session:
            season = session.get(Season, season_id)
            if season is None:
                raise NotFoundError("Season not found")

            roster = _roster(session, season_id)

            user_ids = [row.user_id for row in roster]
            window = _window(season)
            stamps = _stamps(session, user_ids, _w3c_seasons_for(session, season))
            scope = _scope(user_ids, window, season_id)
            totals = _totals(session, scope)
            spans = _mmr_span(session, _mmr_scope(user_ids, window, season_id))
            days = _per_day(session, scope)
            races = _vs_race(session, scope)
            by_hour = _by_hour(session, scope)
            games = _games_per_day(session, scope)
            paid, params = _paid(session, season_id)
            ctx = _context(session, roster, season, params)
            earned = _earned(session, scope, ctx, paid, _any_race(user_ids, window))
            team_badges = team_achievements.earned(
                session, scope, ctx, paid, totals, spans, days, races, earned
            )
            return SeasonLadder(
                season=LadderSeason(
                    id=ident(season),
                    start_date=season.start_date,
                    end_date=season.end_date,
                    synced_at=_season_stamp(stamps, user_ids),
                ),
                # A match starts on one day, so the days add up to the total
                total_games=sum(games.values()),
                by_hour=by_hour,
                per_day=_season_days(season, games),
                achievement_rules=_rules(paid, params, False, ctx.pool),
                team_achievement_rules=_rules(paid, params, True),
                teams=_teams(
                    roster, totals, spans, days, races, earned, stamps, team_badges
                ),
            )

    def season_players(self, season_id: int) -> list[SeasonPlayer]:
        """Every signup of the season with his ladder record, by name.

        The draft page reads this, so it skips the achievements, the hours and
        the season days the ladder page draws. Eight statements, whatever the
        number of players: the season, the signups with their team, the
        w3champions seasons the window sits in, the sync stamps of the roster,
        then one group each for the totals, the MMR spans, the player days and
        the races.
        """
        with Session.begin() as session:
            season = session.get(Season, season_id)
            if season is None:
                raise NotFoundError("Season not found")

            roster = _roster(session, season_id)
            user_ids = [row.user_id for row in roster]
            window = _window(season)
            stamps = _stamps(session, user_ids, _w3c_seasons_for(session, season))
            scope = _scope(user_ids, window, season_id)
            totals = _totals(session, scope)
            spans = _mmr_span(session, _mmr_scope(user_ids, window, season_id))
            days = _per_day(session, scope)
            races = _vs_race(session, scope)

            players = []
            for row in roster:
                player = _player(
                    SeasonPlayer,
                    row,
                    totals.get(row.user_id),
                    spans.get(row.user_id),
                    days.get(row.user_id, []),
                    races.get(row.user_id, {}),
                    synced_at=stamps.get(row.user_id),
                )
                # The team he plays for, null while he is on none
                player.team = row.team_name
                player.team_id = row.team_id
                player.team_icon_url = row.team_icon_url
                players.append(player)
            return sorted(players, key=lambda player: player.name or "")

    def season_roster(self, season_id: int) -> Sequence[Row]:
        """Every signup of the season with his team, by name: one statement.

        The Discord autocomplete reads this on every keystroke, so it takes
        the roster alone and none of the ladder aggregation season_players
        draws for the draft page.
        """
        with Session.begin() as session:
            return sorted(_roster(session, season_id), key=lambda row: row.name or "")

    def off_race_records(self, user_id: int, season_id: int) -> dict[str, list[int]]:
        """One player's wins and losses in the season's window on every race
        but the one the league scores him on, keyed by the race he selected."""
        with Session.begin() as session:
            season = session.get(Season, season_id)
            if season is None:
                raise NotFoundError("Season not found")
            window = _window(season)
            rows = session.execute(
                select(
                    col(W3CLadderMatch.race).label("race"),
                    func.sum(case((col(W3CLadderMatch.won), 1), else_=0)).label("wins"),
                    func.sum(case((col(W3CLadderMatch.won), 0), else_=1)).label(
                        "losses"
                    ),
                )
                .where(
                    col(W3CLadderMatch.user_id) == user_id,
                    col(W3CLadderMatch.race).is_not(None),
                    ~_league_race(season_id),
                    col(W3CLadderMatch.start_time) >= window[0],
                    col(W3CLadderMatch.start_time) <= window[1],
                    ladder.counted_clause(col(W3CLadderMatch.duration_s)),
                )
                .group_by(col(W3CLadderMatch.race))
            ).all()
            return {
                row.race.value: [int(row.wins or 0), int(row.losses or 0)]
                for row in rows
            }

    def user_ladder(
        self,
        user_id: int,
        season_id: int | None = None,
    ) -> UserLadder:
        """One player's record, on his signup race alone, because that is the
        race the league scores.

        A season names the window; without one the answer is his whole
        history. Seven statements, twelve with a season, which adds the
        season, the w3champions seasons its window sits in, its roster and its
        captains for the achievements that read a team.
        """
        with Session.begin() as session:
            user = session.execute(
                select(
                    col(User.id).label("user_id"),
                    col(User.name).label("name"),
                    col(User.battleTag).label("battleTag"),
                    col(User.country).label("country"),
                    col(User.race).label("race"),
                ).where(col(User.id) == user_id)
            ).first()
            if user is None:
                raise NotFoundError("User not found")

            window = None
            wc3_seasons = None
            season = None
            if season_id is not None:
                season = session.get(Season, season_id)
                if season is None:
                    raise NotFoundError("Season not found")
                window = _window(season)
                wc3_seasons = _w3c_seasons_for(session, season)

            stamps = _stamps(session, [user_id], wc3_seasons)
            scope = _scope([user_id], window, season_id)
            totals = _totals(session, scope)
            spans = _mmr_span(session, _mmr_scope([user_id], window, season_id))
            roster = _roster(session, season_id) if season_id is not None else []
            paid, params = _paid(session, season_id)
            ctx = _context(session, roster, season, params)
            earned = _earned(
                session,
                scope,
                ctx,
                paid,
                _any_race([user_id], window) if season is not None else None,
            )
            answer = _player(
                UserLadder,
                user,
                totals.get(user_id),
                spans.get(user_id),
                _per_day(session, scope).get(user_id, []),
                _vs_race(session, scope).get(user_id, {}),
                earned.get(user_id, []),
                stamps.get(user_id),
            )
            if season_id is not None:
                # A season reads the race he registered on, null when he did not
                signed = next((r for r in roster if r.user_id == user_id), None)
                answer.race = signed.race.value if signed and signed.race else None
                answer.achievement_rules = _rules(paid, params, False, ctx.pool)
            return answer

    def w3c_season_ladder(
        self, user_id: int, race: Race | None = None
    ) -> W3CSeasonLadder:
        """One player's ladder over the w3champions season the app rates
        against, on the race named, else on his profile race.

        It reads the matches the app holds and asks w3champions nothing; the
        matches are synced for a GNL season's window, so a player outside one
        answers zeros. Six statements, seven while the w3champions season setting
        is unset: the player, the season, the record, the MMR span, the record
        against each race and the form.
        """
        with Session.begin() as session:
            user = session.get(User, user_id)
            if user is None:
                raise NotFoundError("User not found")
            played = race or user.race
            season = w3c_season(session)
            if played is None:
                return W3CSeasonLadder(wc3_season=season, vs_race=_empty_races())
            # the rated scope keeps the matches too short to count, which still move the MMR
            rated: list[ColumnElement[bool]] = [
                col(W3CLadderMatch.user_id) == user_id,
                col(W3CLadderMatch.wc3_season) == season,
                col(W3CLadderMatch.race) == played,
            ]
            counted = [*rated, ladder.counted_clause(col(W3CLadderMatch.duration_s))]
            total = _totals(session, counted).get(user_id)
            span = _mmr_span(session, rated).get(user_id)
            races = _vs_race(session, counted).get(user_id)
            form = _form(session, counted).get(user_id, "")
        games = int(total.games or 0) if total is not None else 0
        wins = int(total.wins or 0) if total is not None else 0
        return W3CSeasonLadder(
            race=played.value,
            wc3_season=season,
            wins=wins,
            losses=games - wins,
            games=games,
            mmr=_mmr(span),
            form=form,
            vs_race=races or _empty_races(),
        )

    def sync_season(
        self,
        season_id: int,
        offset: int = 0,
        limit: int = W3C_SYNC_WORKERS,
        max_age: timedelta = SYNC_MAX_AGE,
    ) -> LadderSyncResult:
        """Sync one chunk of the players signed up for the season, on a team or not."""
        with Session.begin() as session:
            if session.get(Season, season_id) is None:
                raise NotFoundError("Season not found")
            # The draft reads the MMR of players no team holds yet
            roster = _roster(session, season_id)
        total = len(roster)
        rows = roster[offset : offset + limit]
        users = [
            UserReduced(id=row.user_id, name=row.name, battleTag=row.battleTag)
            for row in rows
        ]

        result = self.sync_season_users(season_id, users, max_age)
        done = offset + len(rows)
        next_offset = done if done < total else None
        return LadderSyncResult(
            **result.model_dump(), total=total, next_offset=next_offset
        )

    def sync_season_users(
        self, season_id: int, users: Sequence[UserReduced], max_age: timedelta
    ) -> W3CSyncResult:
        """Sync these players against the window of one season.

        The window starts at the season start date, so a run backfills as
        well as it refreshes. A player synced more recently than max_age is
        skipped untouched; a max_age of zero syncs everyone.
        """
        with Session.begin() as session:
            season = session.get(Season, season_id)
            if season is None:
                raise NotFoundError("Season not found")
            # A season without dates reads every match the walk reaches
            since, end = _fetch_window(season)
            open_window = end >= utcnow()
            seasons = _w3c_seasons_for(session, season)
            # The bootstrap start: a closed window is dated by the matches
            # already stored, an open one ends in the pinned season
            walk_from = None if open_window else _walk_start(session, end)

        pending, skipped = self._pending(users, max_age, seasons)
        if pending and seasons and open_window:
            # w3champions can have opened a season no stored match names yet
            open_season = W3CService(
                settings_app_service=self.settings_app_service
            ).current_season()
            seasons = sorted({*seasons, open_season}, reverse=True)

        result = self.sync_users(pending, since, seasons, walk_from)
        result.skipped = skipped
        return result

    def sync_members(
        self, users: Sequence[UserReduced], max_age: timedelta
    ) -> W3CSyncResult:
        """Sync these players over their whole stored ladder history.

        Every w3champions season from the open one down to the first stored
        one is asked for; the ledger skips a season read to its end, so a
        known player costs one page a run and a new one a call per season,
        once.
        """
        pending, skipped = self._pending(users, max_age)
        seasons: list[int] = []
        if pending:
            open_season = W3CService(
                settings_app_service=self.settings_app_service
            ).current_season()
            seasons = list(range(open_season, FIRST_W3C_SEASON - 1, -1))
        result = self.sync_users(pending, ALL_TIME, seasons)
        result.skipped = skipped
        return result

    def sync_current_season(
        self, users: Sequence[UserReduced], max_age: timedelta
    ) -> W3CSyncResult:
        """Sync these players over the w3champions season the app rates against
        alone: what a cup reads of a player outside any GNL window.

        The ledger keeps the season's stamp, so a player synced for it more
        recently than max_age is skipped and a later run reads only the new
        matches.
        """
        with Session() as session:
            season = w3c_season(session)
        pending, skipped = self._pending(users, max_age, [season])
        result = self.sync_users(pending, ALL_TIME, [season])
        result.skipped = skipped
        return result

    def _pending(
        self,
        users: Sequence[UserReduced],
        max_age: timedelta,
        seasons: Sequence[int] | None = None,
    ) -> tuple[list[UserReduced], list[int]]:
        """The players to sync and the ids synced more recently than max_age;
        a max_age of zero syncs everyone.

        `seasons` names the w3champions seasons the window needs. Freshness is
        then read from the ledger, which says which seasons a player was read
        for. His own stamp cannot: it says only when he was last asked, so a
        run over one window marked him fresh and the next window skipped him
        with a season of its own never read.
        """
        fresh_since = utcnow() - max_age
        user_ids = [user.id for user in users]
        with Session.begin() as session:
            if seasons:
                synced_at = _stamps(session, user_ids, list(seasons))
            else:
                synced_at = {
                    user_id: stamp
                    for user_id, stamp in session.execute(
                        select(col(User.id), col(User.ladder_synced_at)).where(
                            col(User.id).in_(user_ids)
                        )
                    )
                }
        pending: list[UserReduced] = []
        skipped: list[int] = []
        for user in users:
            stamp = synced_at.get(user.id)
            if stamp is not None and stamp > fresh_since:
                skipped.append(user.id)
            else:
                pending.append(user)
        return pending, skipped

    def sync_user(self, user_id: int) -> None:
        """Sync one player now: his stats, and his matches of the season
        running today. Outside a season his stats are all there is to read."""
        with Session.begin() as session:
            row = session.get(User, user_id)
            if row is None:
                raise NotFoundError("User not found")
            user = UserReduced.from_user_reduced(row)
            today = utcnow().date()
            season_id = session.scalar(
                select(col(Season.id)).where(
                    Season.start_date <= today, Season.end_date >= today
                )
            )

        if season_id is None:
            self.user_app_service.update_w3c_stats(user)
            return
        result = self.sync_season_users(season_id, [user], timedelta(0))
        if result.failed:
            raise ExternalServiceError(result.failed[0].reason)

    def sync_users(
        self,
        users: Sequence[UserReduced],
        since: datetime,
        seasons: Sequence[int] | None = None,
        walk_from: int | None = None,
    ) -> W3CSyncResult:
        """Sync these players: their stats, and the matches they started at or
        after `since`.

        `seasons` names the w3champions seasons of a GNL window. Naming none,
        which is a window with no stored match to date it, walks down from
        `walk_from` and discovers them.
        """
        result = W3CSyncResult()
        if not users:
            return result

        w3c_service = W3CService(settings_app_service=self.settings_app_service)
        open_season = w3c_service.current_season()
        named = tuple(seasons) if seasons else None
        plan = _Plan(
            since=since,
            open_season=open_season,
            seasons=named,
            walk_from=walk_from or open_season,
        )
        synced: set[int] = set()
        failures: dict[int, str] = {}
        throttled = False

        # Each worker opens its own session; the threads share the engine only
        with ThreadPoolExecutor(W3C_SYNC_WORKERS) as pool:
            futures = {
                submit_in_context(pool, self._sync_user, u, w3c_service, plan): u
                for u in users
            }
            for future in as_completed(futures):
                if future.cancelled():
                    continue
                user = futures[future]
                try:
                    future.result()
                except W3CThrottledError:
                    throttled = True
                    for other in futures:
                        other.cancel()
                except Exception as e:
                    # The reason reaches the client, so it names the class of a
                    # database error and no statement
                    database = isinstance(e, SQLAlchemyError)
                    reason = (
                        f"Database error ({type(e).__name__})" if database else str(e)
                    )
                    failures[user.id] = reason
                    message = (
                        f"Failed to sync ladder matches for user {user.name} "
                        f"(BattleTag: {user.battleTag}): {reason}"
                    )
                    # A database error keeps its traceback in the server log
                    if database:
                        logger.exception(message)
                    else:
                        logger.warning(message)
                else:
                    synced.add(user.id)

        if throttled:
            stopped = [u for u in users if u.id not in synced and u.id not in failures]
            for user in stopped:
                failures[user.id] = THROTTLED_MESSAGE
            logger.warning(
                f"W3Champions throttled the sync, {len(stopped)} player(s) not synced"
            )

        # The report follows the order the caller passed, not the order the
        # workers finished in.
        for user in users:
            if user.id in synced:
                result.synced.append(user.id)
            else:
                result.failed.append(
                    W3CSyncFailure(
                        id=user.id,
                        name=user.name,
                        battleTag=user.battleTag,
                        reason=failures[user.id],
                    )
                )
        return result

    def _sync_user(
        self,
        user: UserReduced,
        w3c_service: W3CService,
        plan: _Plan,
    ) -> None:
        """Sync this player: his w3champions stats, then the matches he still
        owes the plan, under every tag he holds.

        The stats and the MMR come from the active tag alone. Each tag's
        matches are stamped with it, so the totals add up across tags. A
        throttle part way through the plan still writes the seasons read
        before it, and then refuses the player.
        """
        # One worker per player, so the stats and the matches are one sync
        self.user_app_service.update_w3c_stats(user)

        with Session.begin() as session:
            tags: list[tuple[int | None, str]] = [
                (row.id, row.tag)
                for row in session.execute(
                    select(col(UserBattleTag.id), col(UserBattleTag.tag))
                    .where(col(UserBattleTag.user_id) == user.id)
                    .order_by(
                        col(UserBattleTag.is_active).desc(), col(UserBattleTag.id)
                    )
                )
            ]
            ledger = {
                row.wc3_season: row
                for row in session.execute(
                    select(
                        col(LadderSync.wc3_season),
                        col(LadderSync.synced_at),
                        col(LadderSync.complete),
                        col(LadderSync.read_from),
                    ).where(col(LadderSync.user_id) == user.id)
                )
            }

        if not tags:
            raise BadRequestError(f"User {user.id} has no battle tag to sync")
        wanted = []
        for season in plan.seasons or ():
            row = ledger.get(season)
            is_open = season == plan.open_season
            if not _read_to_the_end(row, is_open, plan.since):
                wanted.append((season, _since_of(row, is_open, plan.since)))

        throttled: W3CThrottledError | None = None
        # The ledger is per person: a season is read once every tag read it
        complete: dict[int, bool] | None = None
        own: list[tuple[int | None, list[W3CLadderMatchCreate]]] = []
        for tag_id, tag in tags:
            try:
                if plan.seasons is None:
                    matches, done = w3c_service.walk_player_matches(
                        tag, plan.walk_from, plan.since, FIRST_W3C_SEASON
                    )
                else:
                    matches, done = w3c_service.get_player_matches(tag, wanted)
            except W3CThrottledError as refusal:
                # The seasons read before the refusal are written and stamped,
                # so the next run asks for the ones it never reached
                if refusal.fetched is None and not own:
                    raise
                matches, done = refusal.fetched or ([], {})
                throttled = refusal
            # A worker writes this player alone; writing the opponent's rows
            # too made two workers order the same users in reverse and deadlock
            folded = tag.lower()
            own.append((tag_id, [m for m in matches if m.battleTag.lower() == folded]))
            complete = (
                done
                if complete is None
                else {
                    season: finished and done[season]
                    for season, finished in complete.items()
                    if season in done
                }
            )
            if throttled is not None:
                break

        stamp = utcnow()
        with Session.begin() as session:
            for tag_id, rows in own:
                self._write_matches(session, user.id, rows, tag_id)
            # The ledger names the seasons this run read; a skipped one keeps
            # the stamp of the run that read it
            for season, done in (complete or {}).items():
                self._stamp(session, user.id, season, stamp, done, plan.since)
            # The stamp says when the app last asked, not that matches were found
            session.execute(
                update(User)
                .where(col(User.id) == user.id)
                .values(ladder_synced_at=stamp)
            )
        if throttled is not None:
            raise throttled

    def _stamp(
        self,
        session: OrmSession,
        user_id: int,
        season: int,
        stamp: datetime,
        complete: bool,
        read_from: datetime,
    ) -> None:
        """Record that this player's w3champions season was read just now,
        and the earliest instant any run read it from."""
        row = session.scalar(
            select(LadderSync).where(
                col(LadderSync.user_id) == user_id, col(LadderSync.wc3_season) == season
            )
        )
        if row is None:
            LadderSync.add(
                session,
                {
                    "user_id": user_id,
                    "wc3_season": season,
                    "synced_at": stamp,
                    "complete": complete,
                    "read_from": read_from,
                },
            )
            return
        row.synced_at = stamp
        row.complete = complete
        if row.read_from is None or read_from < row.read_from:
            row.read_from = read_from

    def _write_matches(
        self,
        session: OrmSession,
        user_id: int,
        rows: list[W3CLadderMatchCreate],
        battle_tag_id: int | None = None,
    ) -> None:
        """Insert the matches this player has no row for yet, in bulk, each
        stamped with the tag it was fetched under.

        ON CONFLICT DO NOTHING skips a match already stored, one repeated in
        the batch and one a concurrent run wrote first; any other integrity
        error fails the sync.
        """
        dialect = session.get_bind().dialect.name
        insert = pg_insert if dialect == "postgresql" else sqlite_insert
        values = [
            row.model_dump(exclude={"battleTag"})
            | {"user_id": user_id, "battle_tag_id": battle_tag_id}
            for row in rows
        ]
        for start in range(0, len(values), WRITE_CHUNK):
            session.execute(
                insert(W3CLadderMatch)
                .values(values[start : start + WRITE_CHUNK])
                .on_conflict_do_nothing(index_elements=["w3c_match_id", "user_id"])
            )


def _window(season: Season) -> tuple[datetime, datetime]:
    """The season as an instant range; a missing date opens that end."""
    return (
        datetime.combine(season.start_date or date.min, time.min, UTC),
        datetime.combine(season.end_date or date.max, time.max, UTC),
    )


def _fetch_window(season: Season) -> tuple[datetime, datetime]:
    """What the sync reads: the season, reaching back to the fantasy tiers'
    Apply date so the MMR each player held on it is on record."""
    start, end = _window(season)
    applied = season.fantasy_tiers_applied_at
    return (min(start, applied) if applied else start, end)


def mmr_on(
    session: OrmSession,
    user_ids: Sequence[int],
    instant: datetime,
    wc3_seasons: Sequence[int],
) -> dict[tuple[int, Race | None], int]:
    """Each player's MMR on one instant, per race he selected: what he took
    into his first rated match at or after it, else what his last rated match
    before it left him with. A w3champions season opening between the two
    resets the MMR, so the match before it is the one that counts then. Only
    the matches of `wc3_seasons` count; no rated match on a race among them
    means no MMR on it."""
    rated = [
        col(W3CLadderMatch.user_id).in_(user_ids),
        col(W3CLadderMatch.wc3_season).in_(wc3_seasons),
        col(W3CLadderMatch.mmr_before).is_not(None),
        col(W3CLadderMatch.mmr_after).is_not(None),
        _active_tag(),
    ]
    key = (col(W3CLadderMatch.user_id), col(W3CLadderMatch.race))
    before = (
        select(
            *key,
            col(W3CLadderMatch.wc3_season).label("wc3_season"),
            col(W3CLadderMatch.mmr_after).label("mmr"),
            func.row_number()
            .over(
                partition_by=key,
                order_by=(
                    col(W3CLadderMatch.start_time).desc(),
                    col(W3CLadderMatch.id).desc(),
                ),
            )
            .label("n"),
        )
        .where(*rated, col(W3CLadderMatch.start_time) < instant)
        .subquery()
    )
    after = (
        select(
            *key,
            col(W3CLadderMatch.wc3_season).label("wc3_season"),
            col(W3CLadderMatch.mmr_before).label("mmr"),
            func.row_number()
            .over(
                partition_by=key,
                order_by=(col(W3CLadderMatch.start_time), col(W3CLadderMatch.id)),
            )
            .label("n"),
        )
        .where(*rated, col(W3CLadderMatch.start_time) >= instant)
        .subquery()
    )

    def first(ranked: Subquery) -> dict[tuple[int, Race | None], tuple[int, int]]:
        return {
            (user_id, race): (wc3_season, mmr)
            for user_id, race, wc3_season, mmr in session.execute(
                select(
                    ranked.c.user_id, ranked.c.race, ranked.c.wc3_season, ranked.c.mmr
                ).where(ranked.c.n == 1)
            )
        }

    last_before, first_after = first(before), first(after)
    result: dict[tuple[int, Race | None], int] = {}
    for player in last_before.keys() | first_after.keys():
        opened, closed = first_after.get(player), last_before.get(player)
        if opened and (closed is None or opened[0] == closed[0]):
            result[player] = opened[1]
        elif closed:
            result[player] = closed[1]
    return result


def mmr_at(
    user_id: SQLColumnExpression[int | None] | int,
    race: SQLColumnExpression[Race | None] | Race,
    instant: SQLColumnExpression[datetime | None] | datetime,
    wc3_seasons: Sequence[int] | Select[tuple[int]] | CompoundSelect,
) -> ColumnElement[int | None]:
    """The rule `mmr_on` states, for one player and race at one instant, as a
    scalar subquery over the row it hangs off. A list of rows costs no
    statement of its own and sends no ladder row."""
    start, match_id = col(W3CLadderMatch.start_time), col(W3CLadderMatch.id)
    rated = (
        col(W3CLadderMatch.user_id) == user_id,
        col(W3CLadderMatch.race) == race,
        col(W3CLadderMatch.wc3_season).in_(wc3_seasons),
        col(W3CLadderMatch.mmr_before).is_not(None),
        col(W3CLadderMatch.mmr_after).is_not(None),
        _active_tag(),
    )

    def first(
        column: SQLColumnExpression[int | None], after: bool
    ) -> ColumnElement[int | None]:
        return (
            select(column)
            .where(*rated, start >= instant if after else start < instant)
            .order_by(
                *((start, match_id) if after else (start.desc(), match_id.desc()))
            )
            .limit(1)
            .correlate_except(W3CLadderMatch)
            .scalar_subquery()
        )

    opened = first(col(W3CLadderMatch.wc3_season), after=True)
    closed = first(col(W3CLadderMatch.wc3_season), after=False)
    # no match before, or one in the same w3champions season: the match after counts
    return case(
        (
            func.coalesce(closed, opened) == opened,
            first(col(W3CLadderMatch.mmr_before), after=True),
        ),
        else_=first(col(W3CLadderMatch.mmr_after), after=False),
    )


def w3c_seasons(
    session: OrmSession, event_ids: Sequence[int] | Select[tuple[int | None]]
) -> CTE:
    """The w3champions seasons of the stored matches inside each event's
    `_fetch_window`, one (event_id, wc3_season) row each."""
    start = col(W3CLadderMatch.start_time)
    day = func.date(_utc(session, start))
    return (
        select(
            col(Season.id).label("event_id"),
            col(W3CLadderMatch.wc3_season).label("wc3_season"),
        )
        .where(
            col(Season.id).in_(event_ids),
            or_(
                col(Season.start_date).is_(None),
                day >= col(Season.start_date),
                start >= col(Season.fantasy_tiers_applied_at),
            ),
            or_(col(Season.end_date).is_(None), day <= col(Season.end_date)),
        )
        .distinct()
        .cte("w3c_seasons")
    )


def _read_to_the_end(row: Row | None, open_season: bool, start: datetime) -> bool:
    """A closed w3champions season read to its end, from the start of this
    window or earlier, is never read again.

    The open season always is: it takes new matches after every run. A row
    that does not say where it was read from is read again.
    """
    return (
        row is not None
        and row.complete
        and not open_season
        and row.read_from is not None
        and row.read_from <= start
    )


def _since_of(row: Row | None, open_season: bool, start: datetime) -> datetime:
    """The open season is read again from its own stamp; every other season is
    read from the start of the window. A window that starts before the
    earliest read of the season reads it from the window start."""
    if row is None or row.read_from is None or start < row.read_from:
        return start
    return row.synced_at if open_season else start


def _w3c_seasons_for(session: OrmSession, season: Season) -> list[int]:
    """The w3champions seasons this GNL window sits in, newest first.

    A window is dated by the matches already stored in it, so a window with
    none names no season and the walk discovers them instead.
    """
    bound = w3c_seasons(session, [ident(season)])
    return list(
        session.scalars(select(bound.c.wc3_season).order_by(bound.c.wc3_season.desc()))
    )


def _stamps(
    session: OrmSession, user_ids: Sequence[int], seasons: Sequence[int] | None
) -> dict[int, datetime | None]:
    """Per player, how fresh his ladder is: the oldest stamp over the
    w3champions seasons the window needs, and None while one of them is unread.

    The all-time answer names no seasons, so it reads every season he has.
    """
    where = [col(LadderSync.user_id).in_(user_ids)]
    if seasons is not None:
        where.append(col(LadderSync.wc3_season).in_(seasons))
    rows = session.execute(
        select(
            col(LadderSync.user_id).label("user_id"),
            func.min(LadderSync.synced_at).label("oldest"),
            func.count().label("read"),
        )
        .where(*where)
        .group_by(col(LadderSync.user_id))
    ).all()
    needed = len(seasons) if seasons is not None else 1
    return {row.user_id: (row.oldest if row.read >= needed else None) for row in rows}


def _season_stamp(
    stamps: dict[int, datetime | None], user_ids: Sequence[int]
) -> datetime | None:
    """The season is as fresh as its least fresh player, and unsynced while one
    rostered player has a season of the window unread."""
    read = [stamps.get(user_id) for user_id in user_ids]
    stamped = [stamp for stamp in read if stamp is not None]
    return min(stamped) if stamped and len(stamped) == len(read) else None


def _walk_start(session: OrmSession, end: datetime) -> int | None:
    """The W3C season the GNL window ends in: the newest stored season that
    began at or before `end`. None while no match is stored."""
    return session.scalar(
        select(col(W3CLadderMatch.wc3_season))
        .group_by(col(W3CLadderMatch.wc3_season))
        .having(func.min(W3CLadderMatch.start_time) <= end)
        .order_by(col(W3CLadderMatch.wc3_season).desc())
        .limit(1)
    )


def _roster(session: OrmSession, season_id: int) -> Sequence[Row]:
    """Everyone signed up for the season, with the team he plays for and the
    race he registered on."""
    return session.execute(
        select(
            col(User.id).label("user_id"),
            col(User.name).label("name"),
            col(User.battleTag).label("battleTag"),
            col(User.country).label("country"),
            col(DBUserSeasonSignup.race).label("race"),
            col(Team.id).label("team_id"),
            col(Team.name).label("team_name"),
            col(Team.long_name).label("team_long_name"),
            col(Team.icon_url).label("team_icon_url"),
        )
        .join(DBUserSeasonSignup, col(DBUserSeasonSignup.user_id) == User.id)
        .outerjoin(
            DBUserTeamSeason,
            and_(
                col(DBUserTeamSeason.user_id) == col(User.id),
                col(DBUserTeamSeason.season_id) == season_id,
            ),
        )
        .outerjoin(Team, col(Team.id) == DBUserTeamSeason.team_id)
        .where(col(DBUserSeasonSignup.season_id) == season_id)
        .order_by(col(User.id))
    ).all()


def _league_race(season_id: int | None) -> ColumnElement[bool]:
    """A player scores on the race he selected in game, and on no other.

    The league locks a player to one race, so a match on another race is
    practice and pays nothing. The race compared is the selected one, so a
    player registered RANDOM scores on his random picks alone and a player
    registered on a normal race gets no random pick that rolled it. This is
    the rule wc3.no scores by, proven by tests/test_ladder_oracle.

    A season scores the race he signed up with that season, so a past season
    keeps its numbers when he registers on another race later, and a season
    that holds no race for him scores nothing. The all-time answer spans
    seasons and has no signup to read, so it scores `users.race`.

    The race is matched with a row value against the whole set of league
    races, so the database reads it once per player instead of once per match.
    """
    if season_id is None:
        races = select(col(User.id), col(User.race))
    else:
        races = select(
            col(DBUserSeasonSignup.user_id), col(DBUserSeasonSignup.race)
        ).where(col(DBUserSeasonSignup.season_id) == season_id)
    return tuple_(col(W3CLadderMatch.user_id), col(W3CLadderMatch.race)).in_(races)


def _mmr_scope(
    user_ids: Sequence[int],
    window: tuple[datetime, datetime] | None,
    season_id: int | None,
) -> list[ColumnElement[bool]]:
    """Every match the MMR span reads: these players, on their league race, in
    this window, however short.

    A match too short to score still moves the player's MMR, so the span that
    reports what his MMR did is wider than the scope that pays him for it.
    """
    where: list[ColumnElement[bool]] = [
        col(W3CLadderMatch.user_id).in_(user_ids),
        _league_race(season_id),
    ]
    if window is not None:
        where.append(col(W3CLadderMatch.start_time) >= window[0])
        where.append(col(W3CLadderMatch.start_time) <= window[1])
    return where


def _scope(
    user_ids: Sequence[int],
    window: tuple[datetime, datetime] | None,
    season_id: int | None,
) -> list[ColumnElement[bool]]:
    """The rows one ladder answer scores: the MMR scope, less the matches too
    short to be a game. Points and achievements both read this."""
    return [
        *_mmr_scope(user_ids, window, season_id),
        ladder.counted_clause(col(W3CLadderMatch.duration_s)),
    ]


def _totals(session: OrmSession, scope: list[ColumnElement[bool]]) -> dict[int, Row]:
    """The record and the points of every player, in one group."""
    rows = session.execute(
        select(
            col(W3CLadderMatch.user_id).label("user_id"),
            func.count().label("games"),
            func.sum(case((col(W3CLadderMatch.won), 1), else_=0)).label("wins"),
            func.sum(
                ladder.points_case(
                    col(W3CLadderMatch.won), col(W3CLadderMatch.duration_s)
                )
            ).label("points"),
        )
        .where(*scope)
        .group_by(col(W3CLadderMatch.user_id))
    ).all()
    return {row.user_id: row for row in rows}


def _active_tag() -> ColumnElement[bool]:
    """A match fetched under its person's active tag. The MMR reads only
    these; an unstamped match counts as the active tag's."""
    return or_(
        col(W3CLadderMatch.battle_tag_id).is_(None),
        col(W3CLadderMatch.battle_tag_id).in_(
            select(col(UserBattleTag.id)).where(col(UserBattleTag.is_active))
        ),
    )


def _mmr_span(session: OrmSession, scope: list[ColumnElement[bool]]) -> dict[int, Row]:
    """Where every player's MMR opened, its range, and where it stands.

    Reads the rated matches only. w3champions publishes no MMR for a placement
    match, at either end, so the span runs from the first rated match to the
    last and a player still placing has none at all.
    """
    rated = [*scope, col(W3CLadderMatch.mmr_before).is_not(None), _active_tag()]
    ordered = (
        select(
            col(W3CLadderMatch.user_id).label("user_id"),
            col(W3CLadderMatch.mmr_before).label("mmr_before"),
            col(W3CLadderMatch.mmr_after).label("mmr_after"),
            func.row_number()
            .over(
                partition_by=col(W3CLadderMatch.user_id),
                order_by=(col(W3CLadderMatch.start_time), col(W3CLadderMatch.id)),
            )
            .label("oldest"),
            func.row_number()
            .over(
                partition_by=col(W3CLadderMatch.user_id),
                order_by=(
                    col(W3CLadderMatch.start_time).desc(),
                    col(W3CLadderMatch.id).desc(),
                ),
            )
            .label("newest"),
        )
        .where(*rated)
        .subquery()
    )
    rows = session.execute(
        select(
            ordered.c.user_id.label("user_id"),
            func.max(case((ordered.c.oldest == 1, ordered.c.mmr_before))).label(
                "start"
            ),
            func.max(case((ordered.c.newest == 1, ordered.c.mmr_after))).label(
                "current"
            ),
            func.min(ordered.c.mmr_before).label("min_before"),
            func.max(ordered.c.mmr_before).label("max_before"),
            func.min(ordered.c.mmr_after).label("min_after"),
            func.max(ordered.c.mmr_after).label("max_after"),
        ).group_by(ordered.c.user_id)
    ).all()
    return {row.user_id: row for row in rows}


def _utc(
    session: OrmSession, column: SQLColumnExpression[datetime]
) -> SQLColumnExpression[datetime]:
    """Postgres reads a timestamptz in the session time zone; pin it to UTC."""
    if session.get_bind().dialect.name == "postgresql":
        return func.timezone("UTC", column)
    return column


def midnight_utc(
    session: OrmSession, day: SQLColumnExpression[date | None]
) -> SQLColumnExpression[datetime | None]:
    """A date column as its first instant in UTC; SQLite compares the stored text as is."""
    if session.get_bind().dialect.name == "postgresql":
        return func.timezone("UTC", cast(day, DateTime()))
    return type_coerce(day, DateTime())


def _per_day(
    session: OrmSession, scope: list[ColumnElement[bool]]
) -> dict[int, list[Row]]:
    """Every player's days in order, with the MMR he opened and closed each on.

    ponytail: the day MMR reads every tag; filter it to the active tag if a
    player's two tags ever play on one day."""
    day = func.date(_utc(session, col(W3CLadderMatch.start_time)))
    ordered = (
        select(
            col(W3CLadderMatch.user_id).label("user_id"),
            day.label("day"),
            col(W3CLadderMatch.won).label("won"),
            col(W3CLadderMatch.mmr_before).label("mmr_before"),
            col(W3CLadderMatch.mmr_after).label("mmr_after"),
            func.row_number()
            .over(
                partition_by=(col(W3CLadderMatch.user_id), day),
                order_by=(col(W3CLadderMatch.start_time), col(W3CLadderMatch.id)),
            )
            .label("oldest"),
            func.row_number()
            .over(
                partition_by=(col(W3CLadderMatch.user_id), day),
                order_by=(
                    col(W3CLadderMatch.start_time).desc(),
                    col(W3CLadderMatch.id).desc(),
                ),
            )
            .label("newest"),
        )
        .where(*scope)
        .subquery()
    )
    rows = session.execute(
        select(
            ordered.c.user_id.label("user_id"),
            ordered.c.day.label("day"),
            func.sum(case((ordered.c.won, 1), else_=0)).label("wins"),
            func.sum(case((ordered.c.won, 0), else_=1)).label("losses"),
            func.max(case((ordered.c.oldest == 1, ordered.c.mmr_before))).label(
                "first_mmr"
            ),
            func.max(case((ordered.c.newest == 1, ordered.c.mmr_after))).label(
                "last_mmr"
            ),
        )
        .group_by(ordered.c.user_id, ordered.c.day)
        .order_by(ordered.c.user_id, ordered.c.day)
    ).all()
    days: dict[int, list[Row]] = defaultdict(list)
    for row in rows:
        days[row.user_id].append(row)
    return days


def _vs_race(
    session: OrmSession, scope: list[ColumnElement[bool]]
) -> dict[int, dict[str, list[int]]]:
    """Every player's record against each race the opponents selected."""
    rows = session.execute(
        select(
            col(W3CLadderMatch.user_id).label("user_id"),
            col(W3CLadderMatch.opp_race).label("opp_race"),
            func.sum(case((col(W3CLadderMatch.won), 1), else_=0)).label("wins"),
            func.sum(case((col(W3CLadderMatch.won), 0), else_=1)).label("losses"),
        )
        .where(*scope)
        .group_by(col(W3CLadderMatch.user_id), col(W3CLadderMatch.opp_race))
    ).all()
    races: dict[int, dict[str, list[int]]] = defaultdict(_empty_races)
    for row in rows:
        # A match w3champions gave no opponent race for belongs to no bucket
        if row.opp_race is not None:
            races[row.user_id][row.opp_race.value] = [
                int(row.wins or 0),
                int(row.losses or 0),
            ]
    return races


def season_vs_race(
    session: OrmSession, user_ids: Sequence[int], season: Season
) -> dict[int, dict[str, list[int]]]:
    """Every player's record against each opponent race, on the race he signed
    the season up on and inside the season's window.

    The grouping the season ladder reads, for a whole list of players in one
    statement: the draft board rates sixteen players at the cost of one.
    """
    if not user_ids:
        return {}
    return _vs_race(session, _scope(user_ids, _window(season), ident(season)))


def recent_form(
    session: OrmSession, user_ids: Sequence[int], season_id: int, count: int = 10
) -> dict[int, str]:
    """Each player's newest counted ladder games on his signup race, newest
    first, as W and L.

    One statement for the whole list, ranked over the (user_id, start_time)
    index, and it carries one letter per game rather than the match rows.
    """
    if not user_ids:
        return {}
    return _form(session, _scope(user_ids, None, season_id), count)


def _form(
    session: OrmSession, scope: list[ColumnElement[bool]], count: int = 10
) -> dict[int, str]:
    """The newest `count` matches of the scope per player, newest first, as W and L."""
    ranked = (
        select(
            col(W3CLadderMatch.user_id).label("user_id"),
            col(W3CLadderMatch.won).label("won"),
            func.row_number()
            .over(
                partition_by=col(W3CLadderMatch.user_id),
                order_by=(
                    col(W3CLadderMatch.start_time).desc(),
                    col(W3CLadderMatch.id).desc(),
                ),
            )
            .label("n"),
        )
        .where(*scope)
        .subquery()
    )
    form: dict[int, str] = defaultdict(str)
    for user_id, won in session.execute(
        select(ranked.c.user_id, ranked.c.won)
        .where(ranked.c.n <= count)
        .order_by(ranked.c.user_id, ranked.c.n)
    ):
        form[user_id] += "W" if won else "L"
    return dict(form)


def _by_hour(session: OrmSession, scope: list[ColumnElement[bool]]) -> list[list[int]]:
    """Distinct matches by UTC weekday and hour. Row 0 is Sunday."""
    started = _utc(session, col(W3CLadderMatch.start_time))
    weekday = extract("dow", started)
    hour = extract("hour", started)
    rows = session.execute(
        select(
            weekday.label("weekday"),
            hour.label("hour"),
            func.count(distinct(col(W3CLadderMatch.w3c_match_id))).label("games"),
        )
        .where(*scope)
        .group_by(weekday, hour)
    ).all()
    matrix = [[0] * 24 for _ in range(7)]
    for row in rows:
        matrix[int(row.weekday)][int(row.hour)] = int(row.games)
    return matrix


def _games_per_day(
    session: OrmSession, scope: list[ColumnElement[bool]]
) -> dict[date, int]:
    """Distinct matches per UTC day, so a match between two GNL players
    counts once, the way the season total counts it."""
    day = func.date(_utc(session, col(W3CLadderMatch.start_time)))
    rows = session.execute(
        select(
            day.label("day"),
            func.count(distinct(col(W3CLadderMatch.w3c_match_id))).label("games"),
        )
        .where(*scope)
        .group_by(day)
    ).all()
    return {_as_date(row.day): int(row.games or 0) for row in rows}


def _season_days(season: Season, games: dict[date, int]) -> list[LadderSeasonDay]:
    """Every day of the season window, 0 on the days nobody played.

    A season missing a date has no window to draw, so it answers the days it
    has matches on.
    """
    start = season.start_date or (min(games) if games else None)
    end = season.end_date or (max(games) if games else None)
    if start is None or end is None:
        return []
    days = [start + timedelta(days=n) for n in range((end - start).days + 1)]
    return [LadderSeasonDay(d=day, g=games.get(day, 0)) for day in days]


def _captain_tags(session: OrmSession, season_id: int) -> frozenset[str]:
    """The battle tags of every captain of the season, in lower case."""
    tags = session.scalars(
        select(col(User.battleTag))
        .join(DBTeamSeasonCaptain, col(DBTeamSeasonCaptain.user_id) == col(User.id))
        .where(col(DBTeamSeasonCaptain.season_id) == season_id)
    )
    return frozenset(tag.lower() for tag in tags if tag)


def _opponents(roster: Sequence[Row]) -> dict[int, frozenset[str]]:
    """Per player, the tags of everyone signed up on another team."""
    by_team: dict[int | None, set[str]] = defaultdict(set)
    for row in roster:
        if row.battleTag:
            by_team[row.team_id].add(row.battleTag.lower())
    everyone: set[str] = set().union(*by_team.values()) if by_team else set()
    return {row.user_id: frozenset(everyone - by_team[row.team_id]) for row in roster}


def _paid(
    session: OrmSession, season_id: int | None
) -> tuple[achievements.PaidSet, ParamSet]:
    """What this scope pays for each rule, and the numbers it overrides.

    A season reads its own rows; the all-time scope reads the rows that name
    no season. A scope with no rows pays nothing, which is how a season drops
    a rule: by not having one.
    """
    where = (
        col(LadderAchievement.season_id) == season_id
        if season_id is not None
        else col(LadderAchievement.season_id).is_(None)
    )
    rows = session.execute(
        select(
            col(LadderAchievement.rule_id),
            col(LadderAchievement.points),
            col(LadderAchievement.params),
        ).where(where)
    ).all()
    return (
        {row.rule_id: row.points for row in rows},
        {row.rule_id: row.params for row in rows if row.params},
    )


def _rules(
    paid: achievements.PaidSet, params: ParamSet, team: bool, pool: Sequence[str] = ()
) -> list[achievements.Achievement]:
    """The player or the team catalogue this scope draws, at the prices and
    numbers this scope pays, in catalogue order; the map rule once per map."""
    rules = [
        replace(
            rule,
            points=paid[rule.id],
            params={**rule.params, **params.get(rule.id, {})},
            description=rule.text(params.get(rule.id)),
        )
        for rule in achievements.ACHIEVEMENTS
        if rule.id in paid and (rule.id in achievements.TEAM_IDS) is team
    ]
    return [
        expanded
        for rule in rules
        for expanded in (
            [replace(achievements.per_map(name), points=rule.points) for name in pool]
            if rule.id == achievements.MAP_WIN.id
            else [rule]
        )
    ]


def _any_race(
    user_ids: Sequence[int], window: tuple[datetime, datetime] | None
) -> list[ColumnElement[bool]]:
    """The scope with every race the player selected, for the off-race rules."""
    where: list[ColumnElement[bool]] = [
        col(W3CLadderMatch.user_id).in_(user_ids),
        ladder.counted_clause(col(W3CLadderMatch.duration_s)),
    ]
    if window is not None:
        where.append(col(W3CLadderMatch.start_time) >= window[0])
        where.append(col(W3CLadderMatch.start_time) <= window[1])
    return where


def _context(
    session: OrmSession,
    roster: Sequence[Row],
    season: Season | None,
    params: ParamSet,
) -> Context:
    """What the rules read beside the matches. Two statements with a season:
    the captains and the map pool; none over a lifetime."""
    if season is None:
        return Context(lifetime=True, params=params)
    season_id = ident(season)
    captains = _captain_tags(session, season_id)
    teams: dict[int, list[int]] = defaultdict(list)
    tags: dict[int, list[str]] = defaultdict(list)
    for row in roster:
        if row.team_id is None:
            continue
        teams[row.team_id].append(row.user_id)
        if row.battleTag:
            tags[row.team_id].append(row.battleTag.lower())
    pool = session.scalars(
        select(col(Map.name))
        .join(DBMapSeason, col(DBMapSeason.map_id) == col(Map.id))
        .where(col(DBMapSeason.season_id) == season_id)
    ).all()
    return Context(
        window=_window(season),
        pool=[name for name in pool if name],
        teams=dict(teams),
        tags=dict(tags),
        captains=captains,
        captain_ids=[
            row.user_id for row in roster if (row.battleTag or "").lower() in captains
        ],
        league_race={row.user_id: row.race for row in roster},
        params=params,
    )


def _earned(
    session: OrmSession,
    scope: list[ColumnElement[bool]],
    ctx: Context,
    paid: achievements.PaidSet,
    any_race: list[ColumnElement[bool]] | None,
) -> dict[int, list[achievements.Achievement]]:
    """Every player's achievements, which the database evaluates in one
    statement whatever the number of players or matches. A player with no
    match earns nothing."""
    return achievement_rules.earned(session, scope, paid, ctx, any_race)


def team_achievement_points(session: OrmSession, season_id: int) -> dict[int, int]:
    """The achievement points every team of the season holds: the badge points
    its players earned, which is what a LadderTeam counts over its ladder
    points. Team badges pay nothing here. A team with no badge reads 0.

    Seven statements, whatever the number of players: the season, its teams,
    the roster, the prices, the captains, the map pool, then the badges the
    database evaluates in one.
    """
    season = session.get(Season, season_id)
    if season is None:
        raise NotFoundError("Season not found")
    points = dict.fromkeys(
        session.scalars(
            select(col(DBTeamSeason.team_id)).where(
                col(DBTeamSeason.season_id) == season_id
            )
        ),
        0,
    )
    roster = _roster(session, season_id)
    user_ids = [row.user_id for row in roster]
    window = _window(season)
    paid, params = _paid(session, season_id)
    ctx = _context(session, roster, season, params)
    earned = _earned(
        session,
        _scope(user_ids, window, season_id),
        ctx,
        paid,
        _any_race(user_ids, window),
    )
    for row in roster:
        if row.team_id in points:
            points[row.team_id] += achievements.total_points(
                earned.get(row.user_id, [])
            )
    return points


def _empty_races() -> dict[str, list[int]]:
    """Every race at 0-0, so the client draws a full row."""
    return {race.value: [0, 0] for race in Race}


def _as_date(value: object) -> date:
    """The day of a group, which Postgres answers as a date and SQLite as text."""
    return value if isinstance(value, date) else date.fromisoformat(str(value)[:10])


def _mmr(span: Row | None) -> LadderMmr:
    """The MMR the window opened at, its range, and where it stands."""
    if span is None:
        return LadderMmr()
    lows = [v for v in (span.min_before, span.min_after) if v is not None]
    highs = [v for v in (span.max_before, span.max_after) if v is not None]
    return LadderMmr(
        start=span.start,
        min=min(lows) if lows else None,
        max=max(highs) if highs else None,
        current=span.current,
    )


def _player[T: LadderPlayer](
    shape: type[T],
    user: Row,
    total: Row | None,
    span: Row | None,
    days: list[Row],
    races: dict[str, list[int]],
    earned: Sequence[achievements.Achievement] = (),
    synced_at: datetime | None = None,
) -> T:
    """One player row of an answer. A player with no match reads zeros."""
    ladder_points = int(total.points or 0) if total is not None else 0
    return shape(
        id=user.user_id,
        name=user.name,
        battleTag=user.battleTag,
        country=user.country,
        race=user.race,
        points=ladder_points + achievements.total_points(earned),
        ladder_points=ladder_points,
        achievements=list(earned),
        wins=int(total.wins or 0) if total is not None else 0,
        losses=int((total.games or 0) - (total.wins or 0)) if total is not None else 0,
        games=int(total.games or 0) if total is not None else 0,
        mmr=_mmr(span),
        per_day=[
            LadderDay(
                d=_as_date(day.day),
                w=int(day.wins or 0),
                l=int(day.losses or 0),
                mmr=day.last_mmr,
            )
            for day in days
        ],
        vs_race=races or _empty_races(),
        synced_at=synced_at,
    )


def _teams(
    roster: Sequence[Row],
    totals: dict[int, Row],
    spans: dict[int, Row],
    days: dict[int, list[Row]],
    races: dict[int, dict[str, list[int]]],
    earned: dict[int, list[achievements.Achievement]],
    stamps: dict[int, datetime | None],
    team_badges: Mapping[int, Sequence[achievements.Achievement]] | None = None,
) -> list[LadderTeam]:
    """The teams of the season, each with the players signed up on it.

    A player signed up on no team of the season joins no team card; his
    matches still count in the season total.
    """
    teams: dict[int, LadderTeam] = {}
    for row in roster:
        if row.team_id is None:
            continue
        team = teams.setdefault(
            row.team_id,
            LadderTeam(
                id=row.team_id,
                name=row.team_name,
                long_name=row.team_long_name,
                icon_url=row.team_icon_url,
                achievements=list((team_badges or {}).get(row.team_id, ())),
            ),
        )
        player = _player(
            LadderPlayer,
            row,
            totals.get(row.user_id),
            spans.get(row.user_id),
            days.get(row.user_id, []),
            races.get(row.user_id, {}),
            earned.get(row.user_id, []),
            stamps.get(row.user_id),
        )
        team.players.append(player)
        team.points += player.points
        team.ladder_points += player.ladder_points
        team.games += player.games
    for team in teams.values():
        team.players.sort(key=lambda player: (-player.points, player.name or ""))
    return sorted(teams.values(), key=lambda team: (-team.points, team.name or ""))
