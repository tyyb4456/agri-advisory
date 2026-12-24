"""phase 8: farmers.token_version, for the farmer login

Revision ID: 8d4fa06b2e53
Revises: 7c3e9a5f1d42
Create Date: 2026-12-24
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "8d4fa06b2e53"
down_revision: Union[str, Sequence[str], None] = "7c3e9a5f1d42"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("farmers") as batch:
        batch.add_column(
            sa.Column("token_version", sa.Integer(), nullable=False, server_default="0")
        )


def downgrade() -> None:
    with op.batch_alter_table("farmers") as batch:
        batch.drop_column("token_version")
