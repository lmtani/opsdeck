"""Add the shield's baselines: what each door and route of a source let in
when the user last accepted it, and what it lets in now.

Revision ID: 0003
Revises: 0002
"""

import sqlalchemy as sa
from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "shield_baselines",
        sa.Column("id", sa.CHAR(length=32), nullable=False),
        sa.Column("source_id", sa.CHAR(length=32), nullable=False),
        sa.Column("entrance", sa.Text(), nullable=False),
        sa.Column("accepted", sa.Text(), nullable=False),
        sa.Column("accepted_at", sa.String(length=48), server_default="", nullable=False),
        sa.Column("current", sa.Text(), nullable=False),
        sa.Column("noticed_at", sa.String(length=48), server_default="", nullable=False),
        sa.PrimaryKeyConstraint("id"),
        mysql_charset="utf8mb4",
        mysql_engine="InnoDB",
    )


def downgrade() -> None:
    op.drop_table("shield_baselines")
