"""Database engine, session management, and schema initialization."""

from __future__ import annotations

import logging
import threading
from collections.abc import Generator
from contextlib import contextmanager
from typing import Optional

from sqlalchemy import Engine, create_engine, event, inspect, text
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.config import Settings, get_settings
from app.database.models import Base

logger = logging.getLogger(__name__)

# Serializes write transactions on SQLite so concurrent test threads mimic PostgreSQL row locks.
_sqlite_write_lock = threading.RLock()

_engine: Optional[Engine] = None
_session_factory: Optional[sessionmaker[Session]] = None
_cached_url: Optional[str] = None


def is_sqlite_url(database_url: str) -> bool:
    """Return True if the configured URL targets SQLite."""
    return database_url.startswith("sqlite")


def is_sqlite_session(session: Session) -> bool:
    """Return True if the active SQLAlchemy session is bound to SQLite."""
    bind = session.get_bind()
    return bind.dialect.name == "sqlite"


def create_db_engine(database_url: str) -> Engine:
    """Create a configured SQLAlchemy 2.x Engine for PostgreSQL or SQLite."""
    connect_args: dict[str, object] = {}
    engine_kwargs: dict[str, object] = {
        "future": True,
        "pool_pre_ping": True,
    }
    if not is_sqlite_url(database_url):
        # Refresh idle connections cleanly for serverless Postgres (e.g., Neon).
        engine_kwargs["pool_recycle"] = 300

    if is_sqlite_url(database_url):
        connect_args["check_same_thread"] = False
        connect_args["timeout"] = 30
        if ":memory:" in database_url:
            engine_kwargs["poolclass"] = StaticPool

    engine = create_engine(
        database_url,
        connect_args=connect_args,
        **engine_kwargs,
    )

    if is_sqlite_url(database_url):
        is_memory = ":memory:" in database_url

        @event.listens_for(engine, "connect")
        def _set_sqlite_pragmas(dbapi_connection, _connection_record) -> None:
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute("PRAGMA busy_timeout=5000")
            if not is_memory:
                cursor.execute("PRAGMA journal_mode=WAL")
            cursor.close()

    return engine


def create_session_factory(engine: Engine) -> sessionmaker[Session]:
    """Create a session factory with expire_on_commit=False for clean service returns."""
    return sessionmaker(
        bind=engine,
        autoflush=False,
        autocommit=False,
        expire_on_commit=False,
    )


def get_engine(settings: Optional[Settings] = None) -> Engine:
    """Get or initialize the global SQLAlchemy engine."""
    global _engine, _session_factory, _cached_url
    cfg = settings or get_settings()
    if _engine is None or _cached_url != cfg.DATABASE_URL:
        _engine = create_db_engine(cfg.DATABASE_URL)
        _session_factory = create_session_factory(_engine)
        _cached_url = cfg.DATABASE_URL
    return _engine


def get_session_factory(settings: Optional[Settings] = None) -> sessionmaker[Session]:
    """Get or initialize the global session factory."""
    global _session_factory
    get_engine(settings)
    assert _session_factory is not None
    return _session_factory


def reset_engine() -> None:
    """Dispose cached engine (useful for tests or reconfiguration)."""
    global _engine, _session_factory, _cached_url
    if _engine is not None:
        _engine.dispose()
    _engine = None
    _session_factory = None
    _cached_url = None


@contextmanager
def session_scope(
    session_factory: Optional[sessionmaker[Session]] = None,
) -> Generator[Session, None, None]:
    """Provide a transactional database session scope."""
    factory = session_factory or get_session_factory()
    session = factory()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


@contextmanager
def write_transaction(session: Session) -> Generator[None, None, None]:
    """Ensure serialized write transactions on SQLite; PostgreSQL uses row locks."""
    if is_sqlite_session(session):
        with _sqlite_write_lock:
            if not session.in_transaction():
                session.execute(text("BEGIN IMMEDIATE"))
            yield
    else:
        yield


def _ensure_additive_columns(engine: Engine) -> None:
    """Add new nullable/defaulted columns safely to existing prototype databases."""
    inspector = inspect(engine)
    existing_tables = set(inspector.get_table_names())
    is_sqlite = engine.dialect.name == "sqlite"

    statements: list[str] = []
    if "users" in existing_tables:
        user_cols = {c["name"] for c in inspector.get_columns("users")}
        if "phone_number" not in user_cols:
            statements.append("ALTER TABLE users ADD COLUMN phone_number VARCHAR(32)")
    if "lotteries" in existing_tables:
        lot_cols = {c["name"] for c in inspector.get_columns("lotteries")}
        if "auto_draw_on_full" not in lot_cols:
            default_true = "1" if is_sqlite else "TRUE"
            statements.append(
                f"ALTER TABLE lotteries ADD COLUMN auto_draw_on_full BOOLEAN NOT NULL DEFAULT {default_true}"
            )
    if "tickets" in existing_tables:
        ticket_cols = {c["name"] for c in inspector.get_columns("tickets")}
        if "order_id" not in ticket_cols:
            col_type = "INTEGER" if is_sqlite else "BIGINT"
            statements.append(f"ALTER TABLE tickets ADD COLUMN order_id {col_type}")

    if statements:
        with engine.begin() as conn:
            for stmt in statements:
                conn.execute(text(stmt))


def init_db(engine: Optional[Engine] = None) -> None:
    """Create all database tables idempotently and apply additive column updates."""
    target_engine = engine or get_engine()
    Base.metadata.create_all(bind=target_engine)
    _ensure_additive_columns(target_engine)
    logger.info("Database schema initialized")


def check_db_health(session: Session) -> bool:
    """Verify database connectivity with a lightweight query."""
    session.execute(text("SELECT 1"))
    return True


def get_db_session() -> Generator[Session, None, None]:
    """FastAPI dependency yielding a database session."""
    factory = get_session_factory()
    session = factory()
    try:
        yield session
    finally:
        session.close()


if __name__ == "__main__":
    cfg = get_settings()
    init_db(get_engine(cfg))
    print("Schema initialization complete.")
