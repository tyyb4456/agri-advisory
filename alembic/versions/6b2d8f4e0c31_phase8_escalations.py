"""phase 8: escalations, the cases for extension workers

Revision ID: 6b2d8f4e0c31
Revises: 5a1c7e3d9b20
Create Date: 2026-12-24

The downgrade deletes the table with every case.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "6b2d8f4e0c31"
down_revision: Union[str, Sequence[str], None] = "5a1c7e3d9b20"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "escalations",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("request_key", sa.String(150), nullable=False),
        sa.Column("farmer_phone", sa.String(20), nullable=False),
        sa.Column("reason", sa.String(20), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("handled_by", sa.UUID(), nullable=True),
        sa.Column("handled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("note", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint("id", name=op.f("escalations_pkey")),
        sa.UniqueConstraint("request_key", name=op.f("escalations_request_key_key")),
        sa.ForeignKeyConstraint(
            ["handled_by"], ["users.id"], ondelete="SET NULL",
            name=op.f("escalations_handled_by_fkey"),
        ),
        sa.CheckConstraint(
            "reason IN ('severe', 'unidentified', 'low_confidence', 'blocked_reply', 'delete_data')",
            name=op.f("ck_escalations_reason"),
        ),
        sa.CheckConstraint("status IN ('open', 'done')", name=op.f("ck_escalations_status")),
        sa.CheckConstraint(
            "(status = 'done') = (handled_at IS NOT NULL)", name=op.f("ck_escalations_handled")
        ),
    )
    op.create_index(
        "ix_escalations_status_created_at", "escalations", ["status", "created_at"]
    )
    op.create_index("ix_escalations_farmer_phone", "escalations", ["farmer_phone"])


def downgrade() -> None:
    op.drop_index("ix_escalations_farmer_phone", table_name="escalations")
    op.drop_index("ix_escalations_status_created_at", table_name="escalations")
    op.drop_table("escalations")
