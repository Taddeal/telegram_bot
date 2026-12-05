"""Shared pytest fixtures using isolated temporary databases."""

from __future__ import annotations

from pathlib import Path
from typing import Generator

import pytest
from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.database.connection import (
    create_db_engine,
    create_session_factory,
    init_db,
    reset_engine,
)


@pytest.fixture
def test_settings(tmp_path: Path) -> Settings:
    """Create isolated settings backed by a per-test SQLite file."""
    db_file = tmp_path / "test_lottery.db"
    return Settings(
        APP_ENV="test",
        DATABASE_URL=f"sqlite:///{db_file}",
        TELEGRAM_BOT_TOKEN="123456:TEST_TOKEN_FOR_UNIT_TESTS",
        BOT_MODE="disabled",
        TELEGRAM_ANNOUNCEMENT_CHANNEL_ID="@test_lottery_channel",
        ADMIN_IDS=[1001, 1002],
        ADMIN_API_KEY="test-admin-secret-key",
        DEFAULT_LOTTERY_CAPACITY=100,
        DEFAULT_MAX_TICKETS_PER_USER=1,
        SEED_DEMO_LOTTERY=True,
    )


@pytest.fixture
def db_engine(test_settings: Settings) -> Generator[Engine, None, None]:
    """Create and tear down an isolated SQLAlchemy engine."""
    reset_engine()
    engine = create_db_engine(test_settings.DATABASE_URL)
    init_db(engine)
    try:
        yield engine
    finally:
        engine.dispose()
        reset_engine()


@pytest.fixture
def db_session_factory(db_engine: Engine) -> sessionmaker[Session]:
    """Return a session factory bound to the isolated test engine."""
    return create_session_factory(db_engine)


@pytest.fixture
def db_session(
    db_session_factory: sessionmaker[Session],
) -> Generator[Session, None, None]:
    """Yield a clean SQLAlchemy session for direct service tests."""
    session = db_session_factory()
    try:
        yield session
    finally:
        session.close()
