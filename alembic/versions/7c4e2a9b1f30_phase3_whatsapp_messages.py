"""phase 3: whatsapp_messages queue and processing_started_at

Revision ID: 7c4e2a9b1f30
Revises: d0044155db9a
Create Date: 2026-12-19

Adds the per-message WhatsApp table, which is also each farmer's queue, and
advisory_requests.processing_started_at for the stuck-job cleanup.

Only adds things, so the old code keeps working while this runs.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "7c4e2a9b1f30"
down_revision: Union[str, Sequence[str], None] = "d0044155db9a"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

STATUS = sa.Enum(
    "queued", "processing", "answered", "failed", "ignored",
    name="whatsapp_message_status",
)


def upgrade() -> None:
    op.add_column(
        "advisory_requests",
        sa.Column("processing_started_at", sa.DateTime(), nullable=True),
    )

    op.create_table(
        "whatsapp_messages",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("message_id", sa.String(100), nullable=False, unique=True),
        sa.Column("phone", sa.String(20), nullable=False),
        sa.Column("kind", sa.String(20), nullable=False),
        sa.Column("text", sa.Text()),
        sa.Column("image_url", sa.Text()),
        sa.Column("latitude", sa.Float()),
        sa.Column("longitude", sa.Float()),
        sa.Column("sent_at", sa.DateTime(), nullable=False),
        sa.Column("status", STATUS, nullable=False),
        sa.Column("agent_attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("send_attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("next_attempt_at", sa.DateTime()),
        sa.Column("processing_started_at", sa.DateTime()),
        sa.Column("reply_kind", sa.String(20)),
        sa.Column("reply_text", sa.Text()),
        sa.Column("reply_sent_at", sa.DateTime()),
        sa.Column("reply_wamid", sa.String(100)),
        sa.Column("error", sa.Text()),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )
    op.create_index(
        "ix_whatsapp_messages_phone_status", "whatsapp_messages", ["phone", "status"]
    )
    op.create_index(
        "ix_whatsapp_messages_status_updated_at",
        "whatsapp_messages",
        ["status", "updated_at"],
    )
    op.create_index(
        "ix_whatsapp_messages_reply_wamid", "whatsapp_messages", ["reply_wamid"]
    )

    # WhatsApp advisories left unfinished by the old code have no message row,
    # so nothing would ever finish them. Nobody uses the app yet.
    op.execute(
        "UPDATE advisory_requests SET status = 'failed', image_b64 = NULL "
        "WHERE channel = 'whatsapp' AND status IN ('pending', 'processing')"
    )


def downgrade() -> None:
    op.drop_index("ix_whatsapp_messages_reply_wamid", table_name="whatsapp_messages")
    op.drop_index("ix_whatsapp_messages_status_updated_at", table_name="whatsapp_messages")
    op.drop_index("ix_whatsapp_messages_phone_status", table_name="whatsapp_messages")
    op.drop_table("whatsapp_messages")
    STATUS.drop(op.get_bind(), checkfirst=True)
    op.drop_column("advisory_requests", "processing_started_at")
