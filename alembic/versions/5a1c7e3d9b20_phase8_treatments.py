"""phase 8: treatments, the reviewed doses (starts empty)

Revision ID: 5a1c7e3d9b20
Revises: 4e8b1f6a2d73
Create Date: 2026-12-24

The downgrade deletes the table with every imported and approved row.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = "5a1c7e3d9b20"
down_revision: Union[str, Sequence[str], None] = "4e8b1f6a2d73"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "treatments",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("crop", sa.String(50), nullable=False),
        sa.Column("problem", sa.String(100), nullable=False),
        sa.Column("aliases", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("product", sa.String(150), nullable=False),
        sa.Column("dose_ur", sa.String(300), nullable=False),
        sa.Column("dose_en", sa.String(300), nullable=False),
        sa.Column("waiting_days", sa.Integer(), nullable=False),
        sa.Column("source", sa.String(200), nullable=False),
        sa.Column("source_date", sa.Date(), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("imported_by", sa.UUID(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("reviewer", sa.String(150), nullable=True),
        sa.Column("approved_by", sa.UUID(), nullable=True),
        sa.Column("approved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("retired_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id", name=op.f("treatments_pkey")),
        sa.ForeignKeyConstraint(
            ["imported_by"], ["users.id"], ondelete="SET NULL",
            name=op.f("treatments_imported_by_fkey"),
        ),
        sa.ForeignKeyConstraint(
            ["approved_by"], ["users.id"], ondelete="SET NULL",
            name=op.f("treatments_approved_by_fkey"),
        ),
        sa.CheckConstraint(
            "crop IN ('wheat', 'cotton', 'rice', 'sugarcane', 'maize')",
            name=op.f("ck_treatments_crop"),
        ),
        sa.CheckConstraint(
            "status IN ('draft', 'approved', 'retired')", name=op.f("ck_treatments_status")
        ),
        sa.CheckConstraint("waiting_days >= 0", name=op.f("ck_treatments_waiting_days")),
        sa.CheckConstraint(
            "status <> 'approved' OR (approved_at IS NOT NULL AND reviewer IS NOT NULL)",
            name=op.f("ck_treatments_reviewed"),
        ),
    )
    op.create_index("ix_treatments_crop_status", "treatments", ["crop", "status"])
    op.create_index(
        "ix_treatments_one_approved", "treatments", ["crop", "problem", "product"], unique=True,
        postgresql_where=sa.text("status = 'approved'"),
        sqlite_where=sa.text("status = 'approved'"),
    )


def downgrade() -> None:
    op.drop_index("ix_treatments_one_approved", table_name="treatments")
    op.drop_index("ix_treatments_crop_status", table_name="treatments")
    op.drop_table("treatments")
