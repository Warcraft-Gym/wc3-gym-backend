"""Rules per season for the Discord roles

A binding is now one rule of one season: its season role, a team's role or
its fantasy role. A binding that read the current season or every season
moves into the current GNL season, and a season binding keeps its season. A
team binding for a team that does not play its season goes, and so do the
captain, champion and admin bindings: the guild keeps those roles. The scope
and synced columns go, and so does the hidden-role table; one role belongs to
one rule within a season.

Revision ID: a9c4e7f2d816
Revises: f4a9c2e7d138
Create Date: 2026-12-27 14:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "a9c4e7f2d816"
down_revision: str | Sequence[str] | None = "f4a9c2e7d138"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

scope = sa.Enum("current", "season", "all", name="rolescope")

OLD_UNIQUE = "uq_discord_role_binding_discord_role"
NEW_UNIQUE = "uq_discord_role_binding_season_id_discord_role"


def _current_season(bind: sa.Connection) -> int | None:
    """The current GNL season as the app resolves it: the setting, else the newest."""
    value = bind.execute(
        sa.text("SELECT value FROM settings WHERE key = 'current_gnl_season'")
    ).scalar()
    if value and str(value).isdigit():
        return int(value)
    return bind.execute(
        sa.text("SELECT MAX(id) FROM event WHERE kind = 'gnl'")
    ).scalar()


def upgrade() -> None:
    bind = op.get_bind()
    current = _current_season(bind)
    op.execute(
        "DELETE FROM discord_role_binding WHERE kind IN ('admin', 'captain', 'champion')"
    )
    if current is None:
        op.execute("DELETE FROM discord_role_binding WHERE scope <> 'season'")
    else:
        bind.execute(
            sa.text(
                "UPDATE discord_role_binding SET season_id = :season "
                "WHERE scope <> 'season'"
            ),
            {"season": current},
        )
    op.execute("DELETE FROM discord_role_binding WHERE season_id IS NULL")
    op.execute(
        "DELETE FROM discord_role_binding WHERE kind = 'team' AND NOT EXISTS ("
        " SELECT 1 FROM team_season s WHERE s.team_id = discord_role_binding.team_id"
        " AND s.season_id = discord_role_binding.season_id) AND NOT EXISTS ("
        " SELECT 1 FROM user_team_season r WHERE r.team_id = discord_role_binding.team_id"
        " AND r.season_id = discord_role_binding.season_id) AND NOT EXISTS ("
        " SELECT 1 FROM team_season_captain c"
        " WHERE c.team_id = discord_role_binding.team_id"
        " AND c.season_id = discord_role_binding.season_id)"
    )
    # Two bindings that land on one rule keep the older
    op.execute(
        "DELETE FROM discord_role_binding WHERE id IN ("
        " SELECT b.id FROM discord_role_binding b JOIN discord_role_binding a"
        " ON a.season_id = b.season_id AND a.kind = b.kind"
        " AND COALESCE(a.team_id, 0) = COALESCE(b.team_id, 0) AND a.id < b.id)"
    )

    op.drop_index(OLD_UNIQUE, table_name="discord_role_binding")
    with op.batch_alter_table("discord_role_binding") as batch:
        batch.drop_column("scope")
        batch.drop_column("synced")
        batch.alter_column("season_id", existing_type=sa.Integer(), nullable=False)
    op.create_index(
        NEW_UNIQUE, "discord_role_binding", ["season_id", "discord_role"], unique=True
    )
    scope.drop(bind, checkfirst=True)
    op.drop_table("discord_role_hidden")


def downgrade() -> None:
    op.create_table(
        "discord_role_hidden",
        sa.Column(
            "discord_role", sqlmodel.sql.sqltypes.AutoString(length=50), nullable=False
        ),
        sa.PrimaryKeyConstraint("discord_role", name=op.f("pk_discord_role_hidden")),
    )
    bind = op.get_bind()
    scope.create(bind, checkfirst=True)
    op.drop_index(NEW_UNIQUE, table_name="discord_role_binding")
    # One role belonged to one binding across every season; the oldest keeps it
    op.execute(
        "DELETE FROM discord_role_binding WHERE id IN ("
        " SELECT b.id FROM discord_role_binding b JOIN discord_role_binding a"
        " ON a.discord_role = b.discord_role AND a.id < b.id)"
    )
    with op.batch_alter_table("discord_role_binding") as batch:
        batch.alter_column("season_id", existing_type=sa.Integer(), nullable=True)
        batch.add_column(
            sa.Column("scope", scope, nullable=False, server_default="current")
        )
        batch.add_column(
            sa.Column("synced", sa.Boolean(), nullable=False, server_default=sa.false())
        )
    # Every rule named its season and was synced
    op.execute("UPDATE discord_role_binding SET scope = 'season', synced = TRUE")
    op.create_index(OLD_UNIQUE, "discord_role_binding", ["discord_role"], unique=True)
