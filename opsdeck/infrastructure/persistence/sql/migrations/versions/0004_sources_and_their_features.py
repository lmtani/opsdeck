"""Sources are no longer a detail of the logs: rename `log_sources` to
`sources` and add the features each one is turned off for.

Every existing source keeps feeding every feature (an empty `features_off`).

Revision ID: 0004
Revises: 0003
"""

import sqlalchemy as sa
from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.rename_table("log_sources", "sources")
    with op.batch_alter_table("sources") as batch:
        batch.add_column(sa.Column("features_off", sa.String(length=64), server_default="", nullable=False))


def downgrade() -> None:
    with op.batch_alter_table("sources") as batch:
        batch.drop_column("features_off")
    op.rename_table("sources", "log_sources")
