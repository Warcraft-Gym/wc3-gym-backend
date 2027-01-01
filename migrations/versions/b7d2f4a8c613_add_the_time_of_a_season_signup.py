"""Add the time of a season signup

The column is nullable and every existing signup keeps none, so the code before
this one and the code after it both write the table during the deploy.

Revision ID: b7d2f4a8c613
Revises: a9c4e7f2d816
Create Date: 2027-01-01 20:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "b7d2f4a8c613"
down_revision: str | Sequence[str] | None = "a9c4e7f2d816"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "user_season_signup",
        sa.Column("signed_up_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("user_season_signup", "signed_up_at")
