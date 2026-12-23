"""phase 7: detections hold checked diagnoses, and agent_runs

Revision ID: 4e8b1f6a2d73
Revises: 9d2e7c4b1a60
Create Date: 2026-12-23

No code wrote to detections before this, so the table should be empty. Rows that
are there anyway are kept.

The downgrade deletes detections of people who never registered, because the old
table needs a farmer for each row. It cannot bring back image_url, the photo type
or the treatment plan.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = "4e8b1f6a2d73"
down_revision: Union[str, Sequence[str], None] = "9d2e7c4b1a60"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# SQLite does not name foreign keys, so batch mode needs to know how they are called.
NAMES = {"fk": "%(table_name)s_%(column_0_name)s_fkey"}
FARMER_FK = "detections_farmer_phone_fkey"
JSONB = postgresql.JSONB(astext_type=sa.Text())


def upgrade() -> None:
    op.create_table(
        "agent_runs",
        sa.Column(
            "id", sa.BigInteger().with_variant(sa.Integer(), "sqlite"),
            autoincrement=True, nullable=False,
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("channel", sa.String(20), nullable=False),
        sa.Column("model", sa.String(100), nullable=False),
        sa.Column("has_photo", sa.Boolean(), nullable=False),
        sa.Column("photo_reused", sa.Boolean(), nullable=False),
        sa.Column("calls", sa.Integer(), nullable=False),
        sa.Column("input_tokens", sa.Integer(), nullable=False),
        sa.Column("output_tokens", sa.Integer(), nullable=False),
        sa.Column("photo_ms", sa.Integer(), nullable=True),
        sa.Column("total_ms", sa.Integer(), nullable=False),
        sa.Column("outcome", sa.String(60), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("agent_runs_pkey")),
        sa.CheckConstraint(
            "channel IN ('web', 'whatsapp')", name=op.f("ck_agent_runs_channel")
        ),
    )
    op.create_index("ix_agent_runs_created_at", "agent_runs", ["created_at"])

    op.drop_index("ix_detections_predicted_class", table_name="detections")
    with op.batch_alter_table("detections", naming_convention=NAMES) as batch:
        batch.drop_constraint(FARMER_FK, type_="foreignkey")
        batch.add_column(sa.Column("request_key", sa.String(150), nullable=True))
        batch.add_column(sa.Column("model", sa.String(100), nullable=True))
        batch.alter_column(
            "predicted_class", new_column_name="disease_name",
            existing_type=sa.String(100), existing_nullable=True,
        )
        batch.alter_column(
            "raw_diagnosis", new_column_name="diagnosis",
            existing_type=JSONB, existing_nullable=True,
        )
        # The old number was a guess of the model. Now it is low, medium or high.
        batch.drop_column("confidence")
        batch.drop_column("image_url")
        batch.drop_column("image_media_type")
        batch.drop_column("treatment_plan")

    op.execute("UPDATE detections SET request_key = 'old:' || CAST(id AS VARCHAR(40))")
    op.execute(
        "UPDATE detections SET severity = NULL "
        "WHERE severity NOT IN ('none', 'mild', 'moderate', 'severe')"
    )
    with op.batch_alter_table("detections") as batch:
        batch.add_column(sa.Column("confidence", sa.String(20), nullable=True))
        batch.alter_column("request_key", existing_type=sa.String(150), nullable=False)
        batch.create_unique_constraint(op.f("detections_request_key_key"), ["request_key"])
        batch.create_check_constraint(
            op.f("ck_detections_confidence"), "confidence IN ('low', 'medium', 'high')"
        )
        batch.create_check_constraint(
            op.f("ck_detections_severity"),
            "severity IN ('none', 'mild', 'moderate', 'severe')",
        )
    op.create_index("ix_detections_disease_name", "detections", ["disease_name"])


def downgrade() -> None:
    op.execute(
        "DELETE FROM detections WHERE NOT EXISTS "
        "(SELECT 1 FROM farmers WHERE farmers.phone_number = detections.farmer_phone)"
    )
    op.drop_index("ix_detections_disease_name", table_name="detections")
    with op.batch_alter_table("detections") as batch:
        batch.drop_constraint(op.f("ck_detections_severity"), type_="check")
        batch.drop_constraint(op.f("ck_detections_confidence"), type_="check")
        batch.drop_constraint(op.f("detections_request_key_key"), type_="unique")
        batch.drop_column("confidence")
        batch.drop_column("request_key")
        batch.drop_column("model")

    with op.batch_alter_table("detections") as batch:
        batch.alter_column(
            "disease_name", new_column_name="predicted_class",
            existing_type=sa.String(100), existing_nullable=True,
        )
        batch.alter_column(
            "diagnosis", new_column_name="raw_diagnosis",
            existing_type=JSONB, existing_nullable=True,
        )
        batch.add_column(sa.Column("confidence", sa.Float(), nullable=True))
        batch.add_column(sa.Column("image_url", sa.Text(), nullable=False, server_default=""))
        batch.add_column(
            sa.Column("image_media_type", sa.String(50), nullable=False, server_default="image/jpeg")
        )
        batch.add_column(sa.Column("treatment_plan", JSONB, nullable=True))
        batch.create_foreign_key(
            FARMER_FK, "farmers", ["farmer_phone"], ["phone_number"], ondelete="CASCADE"
        )
    # The defaults were only for the rows that exist.
    with op.batch_alter_table("detections") as batch:
        batch.alter_column("image_url", existing_type=sa.Text(), server_default=None)
        batch.alter_column("image_media_type", existing_type=sa.String(50), server_default=None)
    op.create_index("ix_detections_predicted_class", "detections", ["predicted_class"])

    op.drop_index("ix_agent_runs_created_at", table_name="agent_runs")
    op.drop_table("agent_runs")
