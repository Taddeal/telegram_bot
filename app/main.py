"""Modular monolith entrypoint combining FastAPI backend and Telegram bot."""

from __future__ import annotations

import argparse
import logging
from contextlib import asynccontextmanager
from typing import AsyncGenerator, Optional

import uvicorn
from fastapi import FastAPI
from telegram import Update

from app.api.routes import router as api_router
from app.bot.handlers import build_telegram_application
from app.config import Settings, configure_logging, get_settings
from app.database.connection import (
    get_engine,
    get_session_factory,
    init_db,
    session_scope,
)
from app.services.lottery import ensure_demo_lottery

logger = logging.getLogger(__name__)


def _has_usable_bot_token(token: Optional[str]) -> bool:
    if not token:
        return False
    stripped = token.strip()
    return bool(stripped) and stripped != "your-telegram-bot-token-here"


def bootstrap_database(settings: Settings) -> None:
    """Initialize schema and ensure initial demo lottery exists."""
    engine = get_engine(settings)
    init_db(engine)
    session_factory = get_session_factory(settings)
    with session_scope(session_factory) as session:
        ensure_demo_lottery(session, settings)


def create_app(custom_settings: Optional[Settings] = None) -> FastAPI:
    """Create and configure the FastAPI application with optional Telegram bot lifespan."""
    settings = custom_settings or get_settings()
    configure_logging(settings)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
        bootstrap_database(settings)
        session_factory = get_session_factory(settings)
        ptb_app = None

        if settings.BOT_MODE != "disabled" and _has_usable_bot_token(
            settings.TELEGRAM_BOT_TOKEN
        ):
            ptb_app = build_telegram_application(settings, session_factory)
            app.state.telegram_app = ptb_app
            await ptb_app.initialize()
            await ptb_app.start()

            if settings.BOT_MODE == "polling" and ptb_app.updater is not None:
                await ptb_app.updater.start_polling(allowed_updates=Update.ALL_TYPES)
                logger.info("Telegram bot polling started")
            elif settings.BOT_MODE == "webhook" and settings.TELEGRAM_WEBHOOK_URL:
                webhook_target = settings.TELEGRAM_WEBHOOK_URL.rstrip("/")
                if not webhook_target.endswith("/telegram/webhook"):
                    webhook_target = f"{webhook_target}/telegram/webhook"
                await ptb_app.bot.set_webhook(
                    url=webhook_target,
                    secret_token=settings.TELEGRAM_WEBHOOK_SECRET or None,
                    allowed_updates=Update.ALL_TYPES,
                )
                logger.info("Telegram webhook configured")
        else:
            app.state.telegram_app = None
            logger.info(
                "Telegram bot not started",
                extra={
                    "structured": {
                        "bot_mode": settings.BOT_MODE,
                        "token_configured": _has_usable_bot_token(
                            settings.TELEGRAM_BOT_TOKEN
                        ),
                    }
                },
            )

        try:
            yield
        finally:
            if ptb_app is not None:
                if (
                    settings.BOT_MODE == "polling"
                    and ptb_app.updater is not None
                    and ptb_app.updater.running
                ):
                    await ptb_app.updater.stop()
                await ptb_app.stop()
                await ptb_app.shutdown()
                logger.info("Telegram bot stopped cleanly")

    app = FastAPI(
        title=settings.APP_NAME,
        description=(
            "Non-monetary Telegram lottery prototype. "
            "Real-money payments and cash prizes are strictly disabled."
        ),
        version="0.1.0",
        lifespan=lifespan,
    )
    if custom_settings is not None:
        from app.database.connection import get_db_session

        def _override_settings() -> Settings:
            return settings

        def _override_db_session():
            factory = get_session_factory(settings)
            session = factory()
            try:
                yield session
            finally:
                session.close()

        app.dependency_overrides[get_settings] = _override_settings
        app.dependency_overrides[get_db_session] = _override_db_session

    app.include_router(api_router)
    return app


def run_polling_worker(custom_settings: Optional[Settings] = None) -> None:
    """Run only the Telegram bot in persistent polling mode (for separate worker processes)."""
    settings = custom_settings or get_settings()
    configure_logging(settings)
    if not _has_usable_bot_token(settings.TELEGRAM_BOT_TOKEN):
        raise RuntimeError(
            "TELEGRAM_BOT_TOKEN must be configured to run the Telegram bot worker."
        )
    bootstrap_database(settings)
    session_factory = get_session_factory(settings)
    ptb_app = build_telegram_application(settings, session_factory)
    logger.info("Starting standalone Telegram polling worker")
    ptb_app.run_polling(allowed_updates=Update.ALL_TYPES)


app = create_app()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Run Telegram Lottery Bot Prototype")
    parser.add_argument(
        "--bot-only",
        action="store_true",
        help="Run only the Telegram polling worker without the FastAPI HTTP server.",
    )
    args = parser.parse_args()
    cfg = get_settings()
    if args.bot_only:
        run_polling_worker(cfg)
    else:
        uvicorn.run("app.main:app", host=cfg.HOST, port=cfg.PORT, reload=False)
