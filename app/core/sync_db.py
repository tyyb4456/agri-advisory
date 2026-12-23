# app/core/sync_db.py
"""
The one synchronous database engine, for Celery tasks, the agent and commands.

Use it as ``sync_db.engine`` at call time (not ``from ... import engine``), so
tests can replace it in one place.
"""

from sqlalchemy import create_engine

from app.core.config import settings

engine = create_engine(
    settings.DATABASE_URL.replace("postgresql+asyncpg", "postgresql+psycopg2"),
    pool_pre_ping=True,
    **settings.engine_options,
)
