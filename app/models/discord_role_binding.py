"""Which Discord role a rule of a season earns.

Each season holds its own rules: its season role (every player on a team of
the season, captains included), a role per team (that team's roster and
captains) and its fantasy role (every fantasy team owner of the season).
app.services.discord_roles derives who earns each one and pushes the
difference to the guild. A role no rule of the season names is left alone.
"""

from typing import Annotated

from sqlalchemy import Index
from sqlmodel import Field, SQLModel

from app.models.base import DBModel
from app.models.enums import RoleKind
from app.models.types import NumToStr


class DiscordRoleBindingBase(SQLModel):
    kind: RoleKind
    season_id: int = Field(index=True, foreign_key="event.id", ondelete="CASCADE")
    # Set on a team rule only
    team_id: int | None = Field(
        default=None, index=True, foreign_key="teams.id", ondelete="CASCADE"
    )
    discord_role: str = Field(max_length=50)


class DiscordRoleBinding(DiscordRoleBindingBase, DBModel, table=True):
    __tablename__ = "discord_role_binding"
    # Within a season one role belongs to one rule
    __table_args__ = (
        Index(
            "uq_discord_role_binding_season_id_discord_role",
            "season_id",
            "discord_role",
            unique=True,
        ),
    )

    id: int | None = Field(default=None, primary_key=True)


class DiscordRoleBindingCreate(DiscordRoleBindingBase):
    # The xlsx import sends numeric cells, and a role id is a snowflake
    discord_role: Annotated[str, NumToStr] = Field(max_length=50)


class DiscordRoleBindingUpdate(SQLModel):
    """A rule keeps its season, kind and team; only its role changes."""

    discord_role: Annotated[str, NumToStr] = Field(max_length=50)


class DiscordRoleBindingPublic(DiscordRoleBindingBase):
    id: int


class GuildRole(SQLModel):
    """One role of the guild, as the role picker lists it."""

    id: str
    name: str
    color: str | None = None
    position: int
    members: int
    manageable: bool


class RoleAccount(SQLModel):
    """One person in a rule's preview."""

    # None for a guild member the app has no account for
    user_id: int | None = None
    discord_id: str = ""
    name: str
    # Set on a skipped person: no_discord (no Discord account linked) or not_in_server
    reason: str | None = None


class SeasonRule(SQLModel):
    """One rule a season can have, bound to a role or not, and what a sync of
    it would change now."""

    kind: RoleKind
    team_id: int | None = None
    label: str
    binding_id: int | None = None
    discord_role: str | None = None
    # Earns the role and lacks it; for a rule with no role, everyone who would get it
    add: list[RoleAccount] = []
    # Holds the role and does not earn it
    remove: list[RoleAccount] = []
    # Earns the role and cannot be reached in the guild
    skipped: list[RoleAccount] = []
    # Earns the role and holds it already
    keep: list[RoleAccount] = []


class SeasonRoles(SQLModel):
    """Every rule of one season, and the season automatic sync follows."""

    season_id: int
    auto_season_id: int | None = None
    # False without a bot token: the lists then show only who earns each role
    connected: bool
    rules: list[SeasonRule]


class SeasonRoleSyncWrite(SQLModel):
    """The season to sync; without binding_ids every rule of it that has a role."""

    season_id: int
    binding_ids: list[int] | None = None


class RoleChange(SQLModel):
    """One role write the sync made, or that Discord refused."""

    user_id: int | None = None
    discord_id: str
    name: str
    discord_role: str
    grant: bool


class RoleSyncResult(SQLModel):
    applied: int = 0
    refused: list[RoleChange] = []
