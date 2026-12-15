"""repositories and app_settings: what the dashboard can change

Two small tables so repositories, models and run limits can be managed from
the dashboard instead of by editing .env and restarting:

- repositories: the repositories added from the dashboard. Together with
  AGENT_REPO_ALLOWLIST they are the ones the agent may work on.
- app_settings: key/value overrides of .env settings (models per role,
  effort, budget). A missing row means "use .env".

Revision ID: d9a2f6e3b815
Revises: c4d1e88a5f27
Create Date: 2026-12-15
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "d9a2f6e3b815"
down_revision: Union[str, Sequence[str], None] = "c4d1e88a5f27"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "repositories",
        sa.Column("slug", sa.String(255), primary_key=True),
        sa.Column("default_branch", sa.String(255), nullable=True),
        sa.Column("private", sa.Integer, nullable=False, server_default="0"),
        sa.Column("webhook_id", sa.BigInteger, nullable=True),
        sa.Column("added_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
    )
    op.create_table(
        "app_settings",
        sa.Column("key", sa.String(64), primary_key=True),
        sa.Column("value", sa.Text, nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
    )


def downgrade() -> None:
    op.drop_table("app_settings")
    op.drop_table("repositories")
