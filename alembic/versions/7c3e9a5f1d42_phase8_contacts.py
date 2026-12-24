"""phase 8: contacts, the privacy notice and the choice of weekly reports

Revision ID: 7c3e9a5f1d42
Revises: 6b2d8f4e0c31
Create Date: 2026-12-24

The table starts empty, so nobody gets a weekly report until they ask for it. The
downgrade forgets who asked.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "7c3e9a5f1d42"
down_revision: Union[str, Sequence[str], None] = "6b2d8f4e0c31"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "contacts",
        sa.Column("phone", sa.String(20), nullable=False),
        sa.Column("notice_version", sa.Integer(), server_default="0", nullable=False),
        sa.Column("notice_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("weekly_report", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("weekly_report_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("phone", name=op.f("contacts_pkey")),
    )


def downgrade() -> None:
    op.drop_table("contacts")
