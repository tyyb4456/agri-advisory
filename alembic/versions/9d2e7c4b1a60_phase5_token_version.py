"""phase 5: users.token_version

Revision ID: 9d2e7c4b1a60
Revises: 3b8f6d2a9c41
Create Date: 2026-12-23

A token carries the version it was made with. Raising the number ends every
session of that user at once (M17).
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "9d2e7c4b1a60"
down_revision: Union[str, Sequence[str], None] = "3b8f6d2a9c41"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("users") as batch:
        batch.add_column(
            sa.Column("token_version", sa.Integer(), nullable=False, server_default="0")
        )


def downgrade() -> None:
    with op.batch_alter_table("users") as batch:
        batch.drop_column("token_version")
