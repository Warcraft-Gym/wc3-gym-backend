import logging
from collections.abc import Iterable
from datetime import datetime, timedelta
from itertools import pairwise
from typing import TYPE_CHECKING

from sqlalchemy import (
    ColumnElement,
    CompoundSelect,
    Select,
    func,
    or_,
    select,
    union,
    update,
)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session as OrmSession
from sqlalchemy.orm import noload, selectinload
from sqlalchemy.orm.strategy_options import _AbstractLoad
from sqlmodel import col

from app.core.battle_tags import STAND_IN_ID_PREFIX, has_login, is_real_tag
from app.core.db import Session, rel
from app.core.exceptions import (
    ApiError,
    BadRequestError,
    ExternalServiceError,
    NotFoundError,
    W3CThrottledError,
)
from app.core.query import QueryElement, QueryUtil
from app.models.base import ident
from app.models.cup_team import CupTeam, CupTeamMember
from app.models.enums import EventKind, Race
from app.models.event_entrant import EventEntrant
from app.models.link_prompt import LinkPromptPublic
from app.models.relationships import DBUserSeasonSignup
from app.models.season import Season
from app.models.types import utcnow
from app.models.user import (
    User,
    UserCreate,
    UserListPublic,
    UserPublic,
    UserReduced,
    UserUpdate,
)
from app.models.user_battle_tag import MergePlan, UserBattleTag
from app.models.user_team_season import DBUserTeamSeason
from app.models.w3c_stats import (
    W3CStats,
    W3CStatsCreate,
)
from app.services import derived, link_prompts, merge
from app.services.battle_tags import (
    active_row,
    attach_tag,
    drop_tag,
    move_tag,
    person_by_tag,
    set_active_tag,
)
from app.services.w3c import REQUEST_TIMEOUT, W3CService
from app.services.w3c_stats import fill, w3c_season, window_rows

if TYPE_CHECKING:
    from app.services.settings import SettingsService

logger = logging.getLogger(__name__)

# Threads that call w3champions at once. The work is network wait, so four
# of them cost no CPU and keep a team of 18 players under five seconds.
W3C_SYNC_WORKERS = 4

# A button absorbs a double click and a second admin, and still refreshes
# a roster before its match.
SYNC_MAX_AGE = timedelta(minutes=10)

# The main tag changes only through Battle.net, so an unverified tag never becomes it
MAIN_TAG_UNVERIFIED = "Only a tag verified with Battle.net can be your main tag."


def _members() -> CompoundSelect[tuple[int]]:
    """Who the nightly sync walks: everyone signed up for a GNL season, and every
    player of a cup that is not finished or cancelled yet, so a cup's runners read
    fresh ladder games of each player until the cup is played."""
    open_cups = select(col(Season.id)).where(
        col(Season.kind) == EventKind.cup,
        col(Season.closed_at).is_(None),
        col(Season.cancelled_at).is_(None),
    )
    return union(
        select(col(DBUserSeasonSignup.user_id)),
        select(col(EventEntrant.user_id)).where(
            col(EventEntrant.event_id).in_(open_cups),
            col(EventEntrant.user_id).is_not(None),
            col(EventEntrant.withdrawn_at).is_(None),
        ),
        select(col(CupTeamMember.user_id))
        .join(CupTeam, col(CupTeam.id) == col(CupTeamMember.team_id))
        .where(col(CupTeam.event_id).in_(open_cups)),
    )


def stalest_members(started: datetime) -> list[UserReduced]:
    """The next sync wave: the members synced longest ago, none synced since `started`."""
    with Session() as session:
        rows = session.execute(
            select(
                col(User.id),
                col(User.name),
                col(User.battleTag),
                col(User.ladder_synced_at),
            )
            .where(col(User.id).in_(_members()))
            .order_by(col(User.ladder_synced_at).asc().nulls_first(), col(User.id))
            .limit(W3C_SYNC_WORKERS)
        ).all()
    return [
        UserReduced(id=r.id, name=r.name, battleTag=r.battleTag)
        for r in rows
        if r.ladder_synced_at is None or r.ladder_synced_at < started
    ]


# The season columns SeasonSummaryPublic reads; a read of any other raises
_SIGNUP_SEASON = (
    rel(Season.name),
    rel(Season.league_short_name),
    rel(Season.league_name),
    rel(Season.round_count),
    rel(Season.start_date),
    rel(Season.end_date),
    rel(Season.round_end_zone),
    rel(Season.map_rules),
)


def summary_loads(
    event_id: int | None, *, signups: bool = False, window: int | None = None
) -> tuple[_AbstractLoad, ...]:
    """The loads of a player summary, relative to a User: the tags, and the
    team row of `event_id` alone, none without one. `signups` adds the signups
    a list row names; `window` loads the W3C rows of that rating window."""
    team_seasons = rel(User.team_seasons)
    signup_seasons = rel(User.signup_seasons)
    w3c_stats = rel(User.w3c_stats)
    return (
        selectinload(team_seasons.and_(col(DBUserTeamSeason.season_id) == event_id))
        if event_id is not None
        else noload(team_seasons),
        selectinload(rel(User.battle_tags)),
        selectinload(signup_seasons)
        .joinedload(rel(DBUserSeasonSignup.season))
        .load_only(*_SIGNUP_SEASON, raiseload=True)
        if signups
        else noload(signup_seasons),
        window_rows(window) if window is not None else noload(w3c_stats),
    )


def load_players(
    session: OrmSession, user_ids: Iterable[int | None], event_id: int | None
) -> None:
    """Read those players again with the rows of their summary. The caller
    holds them through a relation it joined bare, so the rows land on the
    objects that relation answers."""
    wanted = {user_id for user_id in user_ids if user_id}
    if wanted:
        session.scalars(
            select(User)
            .options(*summary_loads(event_id))
            .where(col(User.id).in_(wanted))
            .execution_options(populate_existing=True)
        ).all()


def _list_publics(
    session: OrmSession, users: Iterable[User], current: int
) -> list[UserListPublic]:
    """The list rows of those users, with their ladder summary."""
    publics = [UserListPublic.from_user(user) for user in users]
    fill(session, publics, current)
    return publics


def _public(session: OrmSession, user: User) -> UserPublic:
    """One user, with the season record of every team he played for, his
    trophies, and his ladder summary with the stale races."""
    public = UserPublic.from_user(user)
    derived.fill_gnl_stats(session, [public])
    derived.fill_trophies(session, [public])
    fill(session, [public], w3c_season(session), stale=True)
    return public


def _user(session: OrmSession, user_id: int) -> User:
    """The user with the rows of his own read, read again even when the session
    holds him, so a write answers what the read answers."""
    user = (
        session.scalars(
            select(User)
            .options(
                selectinload(rel(User.team_seasons)).noload("*"),
                noload(rel(User.w3c_stats)),
                selectinload(rel(User.signup_seasons)).joinedload(
                    rel(DBUserSeasonSignup.season)
                ),
                selectinload(rel(User.battle_tags)),
            )
            .where(col(User.id) == user_id)
            .execution_options(populate_existing=True)
        )
        .unique()
        .first()
    )
    if not user:
        raise NotFoundError(f"User not found: {user_id}")
    return user


class UserService:
    def __init__(self, settings_app_service: "SettingsService | None" = None) -> None:
        self.settings_app_service = settings_app_service

    def add(self, user: UserCreate, source: str = "admin") -> UserPublic:
        """A new person, and their tag as the active one."""
        with Session.begin() as session:
            row = User.add(session, user.model_dump())
            attach_tag(session, row, user.battleTag, source)
            return _public(session, _user(session, ident(row)))

    def update(
        self, user_id: int, user: UserUpdate, source: str = "admin"
    ) -> UserPublic:
        """Change the fields sent. A tag sent becomes the active one; a tag
        the person held before stays theirs."""
        fields = user.model_dump(exclude_unset=True)
        tag = fields.pop("battleTag", None)
        with Session.begin() as session:
            row = User.update(session, user_id, **fields)
            if not row:
                raise NotFoundError("User not found")
            if tag:
                attach_tag(session, row, tag, source)
            return _public(session, _user(session, user_id))

    def set_avatar(self, user_id: int, avatar_url: str | None) -> None:
        """The Discord avatar the login just read: one UPDATE, nothing derived."""
        with Session.begin() as session:
            User.update(session, user_id, avatar_url=avatar_url)

    def set_fantasy_tiers(
        self, season_id: int, cuts: list[int], tiers: dict[int, int]
    ) -> None:
        """Replace one season's whole allocation: the cuts, and listed players get
        their tier, the rest none."""
        by_tier: dict[int, list[int]] = {}
        for user_id, tier in tiers.items():
            by_tier.setdefault(tier, []).append(user_id)
        signups = update(DBUserSeasonSignup).where(
            col(DBUserSeasonSignup.season_id) == season_id
        )
        with Session.begin() as session:
            season = session.get(Season, season_id)
            if season is None:
                raise NotFoundError("Season not found")
            if not 1 <= len(cuts) <= 5 or any(a >= b for a, b in pairwise(cuts)):
                raise BadRequestError("Cuts must be 1 to 5 strictly ascending MMRs")
            if tiers and max(tiers.values()) > len(cuts) + 1:
                raise BadRequestError(f"The cuts make only {len(cuts) + 1} tiers")
            signed_up = set(
                session.scalars(
                    select(col(DBUserSeasonSignup.user_id)).where(
                        col(DBUserSeasonSignup.season_id) == season_id
                    )
                )
            )
            if missing := set(tiers) - signed_up:
                raise BadRequestError(
                    f"{len(missing)} players are not signed up for this season"
                )
            season.fantasy_tier_cuts = cuts
            season.fantasy_tiers_applied_at = utcnow()
            session.execute(signups.values(fantasy_tier=None))
            for tier, ids in by_tier.items():
                session.execute(
                    signups.where(col(DBUserSeasonSignup.user_id).in_(ids)).values(
                        fantasy_tier=tier
                    )
                )

    def delete(self, user_id: int) -> None:
        with Session.begin() as session:
            User.delete(session, user_id)

    def set_banned(self, user_id: int, banned: bool) -> None:
        """Stamp or clear the ban. A banned player still signs up; the entrant
        row of the event warns and an admin decides."""
        with Session.begin() as session:
            row = session.get(User, user_id)
            if row is None:
                raise NotFoundError(f"User not found by id: {user_id}")
            row.banned_at = utcnow() if banned else None

    def get(self, key: int | str) -> UserPublic:
        """One user by id, or by any tag they hold when the key is not all digits.

        A battle tag always carries a `#`, so the two never collide.
        """
        key = str(key).strip()
        with Session.begin() as session:
            if key.isdecimal():
                user_id: int | None = int(key)
            else:
                held = person_by_tag(session, key)
                user_id = held.id if held is not None else None
            if user_id is None:
                raise NotFoundError(f"User not found: {key}")
            return _public(session, _user(session, user_id))

    def search(
        self, query: QueryElement | None, limit: int | None = None, offset: int = 0
    ) -> list[UserListPublic]:
        return self._where(
            QueryUtil.convert_query_to_db_filter(User, query),
            limit=limit,
            offset=offset,
        )

    def find_by_ids(self, user_ids: Iterable[int | None]) -> list[UserListPublic]:
        """The users of those ids, read in one statement."""
        ids = [user_id for user_id in user_ids if user_id is not None]
        if not ids:
            return []
        return self._where(col(User.id).in_(ids))

    def find_by_discord_id(self, discord_id: str) -> list[UserListPublic]:
        return self._where(col(User.discordId) == discord_id)

    def id_by_discord_id(self, discord_id: str) -> int | None:
        """The id of the player behind a Discord account, in one statement.

        A route that only identifies its caller reads this; find_by_discord_id
        also loads his whole W3C history and every season he signed up for.
        """
        with Session.begin() as session:
            return session.scalar(
                select(col(User.id)).where(col(User.discordId) == discord_id)
            )

    def verified_row(
        self, discord_id: str, account_id: str, tag: str, race: Race | None
    ) -> int:
        """The row a member signup writes, its tag verified, in one write.

        The login's own row first. Else the earlier player with no login who
        holds the tag takes the login and keeps their name. Else a new row,
        named after the tag without its number. The Battle.net verify then
        joins, moves or refuses as a link does, and a refusal leaves no row.
        """
        with Session.begin() as session:
            row = session.scalars(
                select(User).where(col(User.discordId) == discord_id)
            ).first()
            if row is None:
                held = person_by_tag(session, tag)
                if held is not None and not has_login(held.discordId):
                    held.discordId = discord_id
                    row = held
            if row is None:
                row = User.add(
                    session,
                    {
                        "name": tag.partition("#")[0],
                        "discordId": discord_id,
                        "race": race or Race.RANDOM,
                    },
                )
            link_prompts.verify(session, row, account_id, tag)
            return ident(row)

    def verified_tag(self, user_id: int) -> str | None:
        """The player's main tag when Battle.net verified it, else None."""
        with Session() as session:
            row = active_row(session, user_id)
            return row.tag if row is not None and row.bnet_account_id else None

    def discord_name_match(
        self, row_id: int, discord_name: str
    ) -> tuple[bool, int | None]:
        """Whether the login's Discord name may be stored on its row, and the
        earlier player to suggest.

        An earlier player holding only the Discord name is a guess: it lets go
        of the name and becomes a suggestion. A namesake with a login of its
        own is another person, so the name is left off.
        """
        with Session.begin() as session:
            named = session.scalars(
                select(User).where(
                    func.lower(func.trim(col(User.discordTag)))
                    == discord_name.strip().lower()
                )
            ).first()
            if named is None or named.id == row_id:
                return True, None
            if has_login(named.discordId):
                return False, None
            named.discordTag = None
            session.flush()
            return True, named.id

    def _where(
        self,
        filter: ColumnElement[bool] | None,
        limit: int | None = None,
        offset: int = 0,
    ) -> list[UserListPublic]:
        if filter is None:
            return []
        with Session.begin() as session:
            current = w3c_season(session)
            # Offset paging is deterministic only with a fixed order
            statement = (
                select(User)
                .options(*summary_loads(None, signups=True))
                .where(filter)
                .order_by(col(User.id))
                .offset(offset)
                .limit(limit)
            )
            users = session.scalars(statement).unique().all()
            return _list_publics(session, users, current)

    def get_all(
        self,
        limit: int | None = None,
        offset: int = 0,
        no_discord: bool = False,
        tag_source: str | None = None,
    ) -> tuple[list[UserListPublic], int]:
        """The users, or one page of them, and the total row count.

        no_discord keeps the people with no login; tag_source keeps the people
        who hold a tag row of that source.
        """
        filters: list[ColumnElement[bool]] = []
        if no_discord:
            discord_id = func.trim(col(User.discordId))
            filters.append(
                or_(
                    col(User.discordId).is_(None),
                    discord_id == "",
                    discord_id.startswith(STAND_IN_ID_PREFIX),
                )
            )
        if tag_source:
            filters.append(
                col(User.id).in_(
                    select(col(UserBattleTag.user_id)).where(
                        col(UserBattleTag.source) == tag_source
                    )
                )
            )
        with Session.begin() as session:
            total = (
                session.scalar(select(func.count()).select_from(User).where(*filters))
                or 0
            )
            current = w3c_season(session)
            # Offset paging is deterministic only with a fixed order
            statement = (
                select(User)
                .options(*summary_loads(None, signups=True))
                .where(*filters)
                .order_by(col(User.id))
                .offset(offset)
                .limit(limit)
            )
            users = session.scalars(statement).unique().all()
            return _list_publics(session, users, current), total

    def _own(self, session: OrmSession, discord_id: str) -> User:
        user = session.scalars(
            select(User).where(col(User.discordId) == discord_id)
        ).first()
        if user is None:
            raise NotFoundError("No profile for this account")
        return user

    def _own_tag(self, session: OrmSession, user: User, tag_id: int) -> UserBattleTag:
        row = session.get(UserBattleTag, tag_id)
        if row is None or row.user_id != user.id:
            raise NotFoundError(f"No tag {tag_id} on your profile")
        return row

    def add_own_tag(self, discord_id: str, tag: str) -> UserPublic:
        """A tag the member also played as: a new unverified row with source
        `claim`, active only when they hold no active tag. An earlier player
        holding it joins the member at once; another login holding it is 409."""
        tag = tag.strip()
        if not is_real_tag(tag) or not self.validate_battle_tag(tag):
            raise NotFoundError(f"W3Champions does not know {tag}")
        with Session.begin() as session:
            user = self._own(session, discord_id)
            link_prompts.claim(session, user, tag)
            user_id = user.id
        return self.get(str(user_id))

    def link_own_bnet(self, discord_id: str, account_id: str, tag: str) -> UserPublic:
        """Record the member's Battle.net account on its tag; taken answers 409."""
        with Session.begin() as session:
            user = self._own(session, discord_id)
            link_prompts.verify(session, user, account_id, tag)
            user_id = user.id
        return self.get(str(user_id))

    def suggest_person(self, person_id: int, user_id: int) -> None:
        """Suggest an earlier player to a login by the Discord name they share."""
        with Session.begin() as session:
            person = session.get(User, person_id)
            if person is not None and not has_login(person.discordId):
                link_prompts.suggest(session, person, "discord", user_id=user_id)

    def own_prompts(self, discord_id: str) -> list[LinkPromptPublic]:
        """The member's open suggestions and notices."""
        with Session() as session:
            return link_prompts.open_for(session, self._own(session, discord_id))

    def answer_own_prompt(
        self, discord_id: str, prompt_id: int, accept: bool
    ) -> UserPublic:
        """Accept or dismiss one of the member's prompts."""
        with Session.begin() as session:
            user = self._own(session, discord_id)
            link_prompts.answer(session, user, prompt_id, accept)
            user_id = user.id
        return self.get(str(user_id))

    def activate_own_tag(self, discord_id: str, tag_id: int) -> UserPublic:
        """Make one of the member's verified tags the active one."""
        with Session.begin() as session:
            user = self._own(session, discord_id)
            row = self._own_tag(session, user, tag_id)
            if row.bnet_account_id is None:
                raise ApiError(409, {"error": MAIN_TAG_UNVERIFIED})
            set_active_tag(session, user, row)
            user_id = user.id
        return self.get(str(user_id))

    def remove_own_tag(self, discord_id: str, tag_id: int) -> UserPublic:
        """Remove an unverified, inactive tag of the member and its games."""
        with Session.begin() as session:
            user = self._own(session, discord_id)
            drop_tag(session, self._own_tag(session, user, tag_id))
            user_id = user.id
        return self.get(str(user_id))

    def give_tag(self, user_id: int, tag_id: int, to_user_id: int) -> UserPublic:
        """An admin gives one tag row of a person to another person."""
        with Session.begin() as session:
            row = session.get(UserBattleTag, tag_id)
            if row is None or row.user_id != user_id:
                raise NotFoundError(f"No tag {tag_id} on user {user_id}")
            if to_user_id == user_id:
                raise BadRequestError("The tag is already on this person")
            to = session.get(User, to_user_id)
            if to is None:
                raise NotFoundError(f"User not found: {to_user_id}")
            move_tag(session, row, to, "admin")
            # only the player's own Battle.net sign-in verifies a tag
            row.bnet_account_id = None
        return self.get(str(to_user_id))

    def merge_into(
        self, user_id: int, into_user_id: int, dry_run: bool
    ) -> MergePlan | UserPublic:
        """Merge one person into another; a dry run answers the plan alone."""
        if user_id == into_user_id:
            raise BadRequestError("A person cannot be merged into themselves")
        with Session.begin() as session:
            source = session.get(User, user_id)
            target = session.get(User, into_user_id)
            if source is None or target is None:
                missing = user_id if source is None else into_user_id
                raise NotFoundError(f"User not found: {missing}")
            if dry_run:
                return merge.plan(session, source, target)[0]
            merge.merge(session, source, target)
        return self.get(str(into_user_id))

    def validate_battle_tag(self, battle_tag: str) -> bool:
        """
        Validate that a BattleTag exists on W3Champions without persisting anything.
        Returns True if player exists, False otherwise.
        """
        w3c_service = W3CService(settings_app_service=self.settings_app_service)
        try:
            return w3c_service.validate_player(battle_tag)
        except Exception as e:
            logger.debug(f"BattleTag validation failed for {battle_tag}: {e!s}")
            return False

    def update_w3c_stats(
        self, user: UserReduced, timeout: float = REQUEST_TIMEOUT
    ) -> None:
        w3c_service = W3CService(
            settings_app_service=self.settings_app_service, timeout=timeout
        )

        # Resolve the season once, so both fetches agree and w3champions is
        # asked for the season list at most once per player.
        try:
            current_season = w3c_service.current_season()
        except Exception as e:
            logger.warning(f"No W3C season to sync {user.battleTag} against: {e}")
            raise

        if not user.battleTag:
            raise BadRequestError(f"User {user.id} has no battle tag to sync")
        seasons = (current_season, current_season - 1)
        all_stats = []
        refusals: list[Exception] = []
        for season in seasons:
            try:
                stats = w3c_service.get_player_stats(
                    user.battleTag, season_override=season
                )
                if stats:
                    all_stats.extend(stats)
            except W3CThrottledError:
                raise
            except Exception as e:
                logger.warning(
                    f"Failed to fetch season {season} W3C stats for {user.battleTag}: {e}"
                )
                refusals.append(e)

        # A season that answers nothing is an unranked player, so only a sync
        # w3champions refused for every season is a failure the caller reports.
        if len(refusals) == len(seasons):
            raise refusals[0]

        flag = self._w3c_flag(w3c_service, user)

        # One transaction reads and writes the rows of this player, so no
        # other sync can insert between the read and the write.
        with Session.begin() as session:
            for s in all_stats:
                self._write_w3c_stats(session, user.id, s)
            if flag:
                # A country the player or an admin named is never replaced
                session.execute(
                    update(User)
                    .where(
                        col(User.id) == user.id,
                        or_(col(User.country).is_(None), col(User.country) == ""),
                    )
                    .values(country=flag)
                )
            # The stamp says when the app last asked, not that stats were found
            session.execute(
                update(User)
                .where(col(User.id) == user.id)
                .values(w3c_synced_at=utcnow())
            )

    @staticmethod
    def _w3c_flag(w3c_service: W3CService, user: UserReduced) -> str | None:
        """The w3champions flag of a player who has no country, else nothing."""
        with Session() as session:
            named = session.scalar(
                select(col(User.country)).where(col(User.id) == user.id)
            )
        if named or not user.battleTag:
            return None
        try:
            return w3c_service.country(user.battleTag)
        except ExternalServiceError as e:
            logger.info(f"No W3C flag for {user.battleTag}: {e}")
            return None

    def _write_w3c_stats(
        self, session: OrmSession, user_id: int, w3c_stats: W3CStatsCreate
    ) -> None:
        """Update the row of this race and season, or insert it."""
        values = {**w3c_stats.model_dump(), "user_id": user_id}
        existing = session.scalars(self._w3c_stats_key(user_id, w3c_stats)).all()
        if existing:
            for row in existing:
                W3CStats.update_object(session, row, **values)
            return
        try:
            # A savepoint, so a lost race rolls back the insert alone
            with session.begin_nested():
                W3CStats.add(session, values)
        except IntegrityError:
            # Another sync inserted the row first, so update that row
            row = session.scalars(
                self._w3c_stats_key(user_id, w3c_stats).with_for_update()
            ).first()
            if row is None:
                raise
            W3CStats.update_object(session, row, **values)

    @staticmethod
    def _w3c_stats_key(
        user_id: int, w3c_stats: W3CStatsCreate
    ) -> Select[tuple[W3CStats]]:
        """The rows the unique index holds to one: user, race and season."""
        return select(W3CStats).where(
            col(W3CStats.user_id) == user_id,
            col(W3CStats.race) == w3c_stats.race,
            col(W3CStats.wc3_season) == w3c_stats.wc3_season,
        )

    def backfill_w3c_history(
        self, user: UserReduced, timeout: float = REQUEST_TIMEOUT
    ) -> None:
        """Store the player's stats of every past W3C season the app lacks.

        The sync reads the live window only, so the lifetime games of a race,
        which an event's race_games_min reads, need the seasons before it. A
        past season never changes, so this runs once per player and per season
        that leaves the window; the stamp says how far the stored history goes.
        """
        if not user.battleTag:
            return
        w3c_service = W3CService(
            settings_app_service=self.settings_app_service, timeout=timeout
        )
        through = w3c_service.current_season() - 2
        with Session() as session:
            row = session.get(User, user.id)
            held = row.w3c_history_through if row is not None else None
        if held is not None and held >= through:
            return
        seasons = [
            season
            for season in w3c_service.participated_seasons(user.battleTag)
            if (held or 0) < season <= through
        ]
        stats = []
        for season in seasons:
            stats.extend(
                w3c_service.get_player_stats(user.battleTag, season_override=season)
            )
        with Session.begin() as session:
            for one in stats:
                self._write_w3c_stats(session, user.id, one)
            session.execute(
                update(User)
                .where(col(User.id) == user.id)
                .values(w3c_history_through=through)
            )

    def update_w3c_stats_by_id(self, user_id: int) -> UserPublic:
        self.update_w3c_stats(self.get(user_id))
        return self.get(user_id)
