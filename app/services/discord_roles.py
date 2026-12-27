"""The Discord roles a season's rules earn, and the sync to the guild.

Each season holds its own rules (app.models.discord_role_binding): its season
role, a role per team and its fantasy role. The season view lists every rule
the season can have, bound or not, with whom a sync gives the role, whom it
takes it from and whom it cannot reach; a sync applies that for the rules
named. A sync touches only the roles the season's rules name.

One season at most, the one the discord_role_sync_season setting names, also
follows every roster, captain seat and fantasy team as it changes: each write
calls sync_accounts after its transaction commits.

With no DISCORD_BOT_TOKEN the guild answers nothing: the view shows who earns
each role, and nothing is written.
"""

import logging
from collections import defaultdict
from collections.abc import Iterable, Sequence
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session as OrmSession
from sqlmodel import col

from app.core.db import Session
from app.core.exceptions import ApiError, BadRequestError, NotFoundError
from app.models.base import ident
from app.models.discord_role_binding import (
    DiscordRoleBinding,
    DiscordRoleBindingCreate,
    DiscordRoleBindingPublic,
    DiscordRoleBindingUpdate,
    RoleAccount,
    RoleChange,
    RoleSyncResult,
    SeasonRoles,
    SeasonRule,
)
from app.models.enums import EventKind, RoleKind
from app.models.fantasy_team import FantasyTeam
from app.models.relationships import DBTeamSeasonCaptain
from app.models.season import Season
from app.models.settings import Settings
from app.models.team import Team
from app.models.team_season import DBTeamSeason
from app.models.user import User
from app.models.user_team_season import DBUserTeamSeason
from app.services import discord

logger = logging.getLogger(__name__)

# The setting that names the season automatic sync follows; unset, none does
AUTO_SEASON = "discord_role_sync_season"

# A rule is its kind and, for a team rule, its team
RuleKey = tuple[RoleKind, int | None]


def _current_season(session: OrmSession) -> int | None:
    """The current GNL season, as the admin pages resolve it."""
    value = session.scalar(
        select(col(Settings.value)).where(col(Settings.key) == "current_gnl_season")
    )
    if value and value.isdigit():
        return int(value)
    return session.scalar(
        select(func.max(col(Season.id))).where(col(Season.kind) == EventKind.gnl)
    )


def current_season() -> int | None:
    """The current GNL season, read in a session of its own."""
    with Session.begin() as session:
        return _current_season(session)


def _auto_season(session: OrmSession) -> int | None:
    """The season automatic sync follows, or None while it is off."""
    value = session.scalar(
        select(col(Settings.value)).where(col(Settings.key) == AUTO_SEASON)
    )
    return int(value) if value and value.isdigit() else None


def _key(binding: DiscordRoleBinding | DiscordRoleBindingCreate) -> RuleKey:
    return binding.kind, binding.team_id


def _earners(session: OrmSession, season_id: int) -> dict[RuleKey, set[int]]:
    """Who earns each rule of the season, by user id, in three queries.

    A roster row or a captain seat earns the season role and that team's
    role; a fantasy team earns the fantasy role.
    """
    earned: dict[RuleKey, set[int]] = defaultdict(set)
    rosters = select(
        col(DBUserTeamSeason.user_id), col(DBUserTeamSeason.team_id)
    ).where(col(DBUserTeamSeason.season_id) == season_id)
    seats = select(
        col(DBTeamSeasonCaptain.user_id), col(DBTeamSeasonCaptain.team_id)
    ).where(col(DBTeamSeasonCaptain.season_id) == season_id)
    for user_id, team_id in [*session.execute(rosters), *session.execute(seats)]:
        earned[(RoleKind.gnl_participant, None)].add(user_id)
        earned[(RoleKind.team, team_id)].add(user_id)
    for captain_id in session.scalars(
        select(col(FantasyTeam.captain_id)).where(
            col(FantasyTeam.season_id) == season_id
        )
    ):
        if captain_id is not None:
            earned[(RoleKind.fantasy, None)].add(captain_id)
    return earned


def _bindings(session: OrmSession, season_id: int) -> Sequence[DiscordRoleBinding]:
    return session.scalars(
        select(DiscordRoleBinding)
        .where(col(DiscordRoleBinding.season_id) == season_id)
        .order_by(col(DiscordRoleBinding.id))
    ).all()


def _season_teams(
    session: OrmSession, season_id: int, bound: set[int]
) -> Sequence[Team]:
    """The teams that field the season, hold a roster or a captain in it, or
    have a rule in it, by name."""
    team_ids = (
        set(
            session.scalars(
                select(col(DBTeamSeason.team_id)).where(
                    col(DBTeamSeason.season_id) == season_id
                )
            )
        )
        | set(
            session.scalars(
                select(col(DBUserTeamSeason.team_id)).where(
                    col(DBUserTeamSeason.season_id) == season_id
                )
            )
        )
        | set(
            session.scalars(
                select(col(DBTeamSeasonCaptain.team_id)).where(
                    col(DBTeamSeasonCaptain.season_id) == season_id
                )
            )
        )
        | bound
    )
    return session.scalars(
        select(Team).where(col(Team.id).in_(team_ids)).order_by(col(Team.name))
    ).all()


def _members() -> list[dict[str, Any]] | None:
    """The guild's members, None without a bot token; 502 when Discord is silent."""
    if not discord.connected():
        return None
    members = discord.guild_member_list()
    if members is None:
        raise ApiError(502, {"error": discord.GUILD_SILENT})
    return members


def season_view(season_id: int) -> SeasonRoles:
    """Every rule the season can have, and what a sync of each would change now."""
    members = _members()
    held = (
        {m["user"]["id"]: set(m.get("roles", [])) for m in members}
        if members is not None
        else {}
    )
    names = {m["user"]["id"]: discord.member_name(m) for m in members or []}
    with Session.begin() as session:
        if session.get(Season, season_id) is None:
            raise NotFoundError(f"Season not found by id: {season_id}")
        bindings = {_key(row): row for row in _bindings(session, season_id)}
        earned = _earners(session, season_id)
        teams = _season_teams(
            session,
            season_id,
            {key[1] for key in bindings if key[1] is not None},
        )
        bound_roles = {row.discord_role for row in bindings.values()}
        holders = {
            discord_id for discord_id, roles in held.items() if roles & bound_roles
        }
        earner_ids = set().union(*earned.values())
        users = session.scalars(
            select(User).where(
                or_(
                    col(User.id).in_(earner_ids),
                    col(User.discordId).in_(holders),
                )
            )
        ).all()
        by_id = {ident(user): user for user in users}
        by_discord = {user.discordId: user for user in users if user.discordId}

        keys: list[tuple[RuleKey, str]] = [
            ((RoleKind.gnl_participant, None), "Season role"),
            *(((RoleKind.team, ident(team)), team.name) for team in teams),
            ((RoleKind.fantasy, None), "Fantasy league"),
        ]
        rules = []
        for key, label in keys:
            binding = bindings.get(key)
            rule = SeasonRule(
                kind=key[0],
                team_id=key[1],
                label=label,
                binding_id=binding.id if binding else None,
                discord_role=binding.discord_role if binding else None,
            )
            role = rule.discord_role
            earning = sorted(earned.get(key, set()), key=lambda uid: by_id[uid].name)
            for uid in earning:
                user = by_id[uid]
                account = RoleAccount(
                    user_id=uid, discord_id=user.discordId or "", name=user.name
                )
                if not user.discordId:
                    rule.skipped.append(
                        account.model_copy(update={"reason": "no_discord"})
                    )
                elif members is not None and user.discordId not in held:
                    rule.skipped.append(
                        account.model_copy(update={"reason": "not_in_server"})
                    )
                elif role is not None and role in held.get(user.discordId, set()):
                    rule.keep.append(account)
                else:
                    rule.add.append(account)
            if role is not None:
                earning_ids = {by_id[uid].discordId for uid in earning}
                for discord_id in sorted(held):
                    if role in held[discord_id] and discord_id not in earning_ids:
                        user = by_discord.get(discord_id)
                        rule.remove.append(
                            RoleAccount(
                                user_id=ident(user) if user else None,
                                discord_id=discord_id,
                                name=user.name if user else names[discord_id],
                            )
                        )
            rules.append(rule)
        return SeasonRoles(
            season_id=season_id,
            auto_season_id=_auto_season(session),
            connected=members is not None,
            rules=rules,
        )


def _apply(changes: list[RoleChange]) -> RoleSyncResult:
    """Write each change, and name the ones Discord refused."""
    refused = [
        change
        for change in changes
        if not discord.set_role(change.discord_id, change.discord_role, change.grant)
    ]
    return RoleSyncResult(applied=len(changes) - len(refused), refused=refused)


def sync(season_id: int, binding_ids: Iterable[int] | None = None) -> RoleSyncResult:
    """Grant and take back what the season view says, for those rules or every bound one."""
    view = season_view(season_id)
    if not view.connected:
        raise ApiError(503, {"error": "Discord is not connected"})
    named = set(binding_ids) if binding_ids is not None else None
    changes = [
        RoleChange(
            user_id=account.user_id,
            discord_id=account.discord_id,
            name=account.name,
            discord_role=rule.discord_role,
            grant=grant,
        )
        for rule in view.rules
        if rule.discord_role is not None and (named is None or rule.binding_id in named)
        for accounts, grant in ((rule.add, True), (rule.remove, False))
        for account in accounts
    ]
    return _apply(changes)


def sync_accounts(user_ids: Iterable[int]) -> RoleSyncResult:
    """Bring those accounts in line with the rules of the season automatic
    sync follows; nothing while it follows none."""
    ids = set(user_ids)
    if not ids or not discord.connected():
        return RoleSyncResult()
    with Session.begin() as session:
        season_id = _auto_season(session)
        if season_id is None:
            return RoleSyncResult()
        bindings = _bindings(session, season_id)
        if not bindings:
            return RoleSyncResult()
        earned = _earners(session, season_id)
        accounts = session.execute(
            select(col(User.id), col(User.discordId), col(User.name))
            .where(col(User.id).in_(ids), col(User.discordId) != "")
            .order_by(col(User.id))
        ).all()
        rules = [(_key(row), row.discord_role) for row in bindings]
    # A few accounts read their own members; more read the guild once
    guild = discord.guild_members() if len(accounts) > 5 else None
    changes = []
    for user_id, discord_id, name in accounts:
        held = (
            guild.get(discord_id)
            if guild is not None
            else discord.member_roles(discord_id)
        )
        if held is None:
            continue
        for key, role in rules:
            earns = user_id in earned.get(key, set())
            if earns != (role in held):
                changes.append(
                    RoleChange(
                        user_id=user_id,
                        discord_id=discord_id,
                        name=name,
                        discord_role=role,
                        grant=earns,
                    )
                )
    return _apply(changes)


def team_roles(season_id: int) -> dict[int, str]:
    """The role each team's rule names in that season."""
    with Session.begin() as session:
        return {
            row.team_id: row.discord_role
            for row in _bindings(session, season_id)
            if row.kind is RoleKind.team and row.team_id is not None
        }


def bindings(season_id: int) -> list[DiscordRoleBindingPublic]:
    with Session.begin() as session:
        return [
            DiscordRoleBindingPublic.model_validate(row)
            for row in _bindings(session, season_id)
        ]


def _manageable(discord_role: str) -> None:
    """Refuse a role the bot sits below; a role the guild does not name is allowed."""
    role = next((one for one in discord.guild_roles() if one.id == discord_role), None)
    if role is not None and not role.manageable:
        raise BadRequestError(
            "The bot cannot manage that role: it sits above the bot in Discord"
        )


def _check(session: OrmSession, data: DiscordRoleBindingCreate) -> None:
    """Refuse a rule the season cannot hold, or one it holds already."""
    if data.kind is RoleKind.team:
        if data.team_id is None:
            raise BadRequestError("A team rule needs the team that earns it")
    else:
        data.team_id = None
    if session.get(Season, data.season_id) is None:
        raise NotFoundError(f"Season not found by id: {data.season_id}")
    if any(_key(row) == _key(data) for row in _bindings(session, data.season_id)):
        raise BadRequestError("That rule has a role already; change its role instead")


def _write(session: OrmSession) -> None:
    """Flush, and say so when the season uses the role for another rule."""
    try:
        session.flush()
    except IntegrityError as error:
        raise BadRequestError(
            "Another rule of this season uses that role already"
        ) from error


def add_binding(data: DiscordRoleBindingCreate) -> DiscordRoleBindingPublic:
    _manageable(data.discord_role)
    with Session.begin() as session:
        _check(session, data)
        binding = DiscordRoleBinding(**data.model_dump())
        session.add(binding)
        _write(session)
        return DiscordRoleBindingPublic.model_validate(binding)


def update_binding(
    binding_id: int, data: DiscordRoleBindingUpdate
) -> DiscordRoleBindingPublic:
    _manageable(data.discord_role)
    with Session.begin() as session:
        binding = session.get(DiscordRoleBinding, binding_id)
        if binding is None:
            raise NotFoundError(f"Discord role binding not found by id: {binding_id}")
        binding.discord_role = data.discord_role
        _write(session)
        return DiscordRoleBindingPublic.model_validate(binding)


def delete_binding(binding_id: int) -> None:
    with Session.begin() as session:
        if not DiscordRoleBinding.delete(session, binding_id):
            raise NotFoundError(f"Discord role binding not found by id: {binding_id}")
