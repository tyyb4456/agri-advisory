"""phase 4: has_image, times with a time zone, CHECK constraints, index clean-up

Revision ID: 3b8f6d2a9c41
Revises: 7c4e2a9b1f30
Create Date: 2026-12-20

- advisory_requests.has_image, filled in from the photo columns (M16).
- Every time column becomes timestamptz. Stored values were UTC (m5).
- CHECK constraints for coordinates, area, crop, language, channel, message
  kinds and, on Postgres, the E.164 phone format (M9).
- Duplicate indexes are dropped; a farmer's history gets (phone, created_at).
- fields.ndvi_score and ndvi_updated_at are dropped: they only ever held
  invented scores (C4). The downgrade brings them back empty.

If a row breaks a new rule, the upgrade stops on that constraint and changes
nothing. Runs on Postgres and, for the tests, on SQLite (batch mode).
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "3b8f6d2a9c41"
down_revision: Union[str, Sequence[str], None] = "7c4e2a9b1f30"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# Frozen copies: a migration must not change when the app's lists change.
CROPS = ("wheat", "cotton", "rice", "sugarcane", "maize", "other")
E164 = r"^\+[1-9][0-9]{7,14}$"

TIME_COLUMNS = {
    "advisory_requests": ["created_at", "updated_at", "processing_started_at"],
    "detections": ["created_at"],
    "farmers": ["created_at", "updated_at"],
    "fields": ["created_at"],
    "users": ["created_at"],
    "whatsapp_messages": [
        "sent_at", "next_attempt_at", "processing_started_at", "reply_sent_at",
        "created_at", "updated_at",
    ],
}

CHECKS = {
    "fields": {
        "latitude": "latitude BETWEEN -90 AND 90",
        "longitude": "longitude BETWEEN -180 AND 180",
        "location_complete": "(latitude IS NULL) = (longitude IS NULL)",
        "area": "area_ha > 0 AND area_ha <= 10000",
        "crop": "crop_type IN (" + ", ".join(f"'{c}'" for c in CROPS) + ")",
    },
    "whatsapp_messages": {
        "latitude": "latitude BETWEEN -90 AND 90",
        "longitude": "longitude BETWEEN -180 AND 180",
        "kind": "kind IN ('text', 'image', 'location', 'unsupported', 'ignored')",
        "reply_kind": "reply_kind IN ('answer', 'notice', 'apology')",
    },
    "advisory_requests": {"channel": "channel IN ('web', 'whatsapp')"},
    "farmers": {"language": "preferred_language IN ('ur', 'en')"},
}

# Postgres only: SQLite has no regex operator.
PHONE_CHECKS = {
    "farmers": "phone_number",
    "users": "phone_number",
    "whatsapp_messages": "phone",
}


def _is_postgres() -> bool:
    return op.get_bind().dialect.name == "postgresql"


def _set_time_zone(with_zone: bool):
    """Stored values are UTC, so they are read and written as UTC."""
    if not _is_postgres():
        return  # SQLite stores the same text either way
    for table, columns in TIME_COLUMNS.items():
        for column in columns:
            op.alter_column(
                table,
                column,
                type_=sa.DateTime(timezone=with_zone),
                existing_type=sa.DateTime(timezone=not with_zone),
                postgresql_using=f"{column} AT TIME ZONE 'UTC'",
            )


def upgrade() -> None:
    # ── has_image ──────────────────────────────────────────────
    op.add_column(
        "advisory_requests",
        sa.Column("has_image", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.execute(
        "UPDATE advisory_requests "
        "SET has_image = (image_b64 IS NOT NULL OR image_url IS NOT NULL)"
    )

    # ── Times ──────────────────────────────────────────────────
    _set_time_zone(True)

    # ── Indexes and the old score columns ──────────────────────
    op.drop_index("ix_advisory_farmer_phone", table_name="advisory_requests")
    op.drop_index("ix_advisory_status", table_name="advisory_requests")
    op.create_index(
        "ix_advisory_farmer_phone_created_at",
        "advisory_requests",
        ["farmer_phone", "created_at"],
    )
    op.drop_index("ix_fields_farmer_phone", table_name="fields")
    op.drop_index("ix_fields_ndvi_score", table_name="fields")

    with op.batch_alter_table("fields") as batch:
        batch.drop_column("ndvi_score")
        batch.drop_column("ndvi_updated_at")

    # ── CHECK constraints ──────────────────────────────────────
    for table, checks in CHECKS.items():
        with op.batch_alter_table(table) as batch:
            for name, condition in checks.items():
                batch.create_check_constraint(op.f(f"ck_{table}_{name}"), condition)

    if _is_postgres():
        for table, column in PHONE_CHECKS.items():
            op.create_check_constraint(
                op.f(f"ck_{table}_phone_e164"), table, f"{column} ~ '{E164}'"
            )


def downgrade() -> None:
    if _is_postgres():
        for table in PHONE_CHECKS:
            op.drop_constraint(op.f(f"ck_{table}_phone_e164"), table, type_="check")

    for table, checks in CHECKS.items():
        with op.batch_alter_table(table) as batch:
            for name in checks:
                batch.drop_constraint(op.f(f"ck_{table}_{name}"), type_="check")

    with op.batch_alter_table("fields") as batch:
        batch.add_column(sa.Column("ndvi_score", sa.Float(), nullable=True))
        batch.add_column(sa.Column("ndvi_updated_at", sa.DateTime(), nullable=True))
    op.create_index("ix_fields_ndvi_score", "fields", ["ndvi_score"])
    op.create_index("ix_fields_farmer_phone", "fields", ["farmer_phone"])

    op.drop_index("ix_advisory_farmer_phone_created_at", table_name="advisory_requests")
    op.create_index("ix_advisory_status", "advisory_requests", ["status"])
    op.create_index("ix_advisory_farmer_phone", "advisory_requests", ["farmer_phone"])

    _set_time_zone(False)

    with op.batch_alter_table("advisory_requests") as batch:
        batch.drop_column("has_image")
