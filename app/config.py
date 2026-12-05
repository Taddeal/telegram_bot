"""Application configuration and structured logging setup."""

from __future__ import annotations

import json
import logging
import re
import sys
from functools import lru_cache
from typing import Annotated, Any, Literal, Optional

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


_TOKEN_URL_RE = re.compile(r"(https?://api\.telegram\.org/bot)([^/\s]+)")
_DB_CRED_RE = re.compile(r"([a-zA-Z0-9+_-]+://[^:\s]+:)([^@\s]+)(@)")


class CredentialRedactingFilter(logging.Filter):
    """Logging filter that redacts tokens and database credentials if accidentally formatted."""

    def __init__(self, secrets_to_redact: Optional[list[str]] = None) -> None:
        super().__init__()
        self._secrets = [s for s in (secrets_to_redact or []) if s and len(s) >= 6]

    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        sanitized = _TOKEN_URL_RE.sub(r"\1[REDACTED]", msg)
        sanitized = _DB_CRED_RE.sub(r"\1[REDACTED]\3", sanitized)
        for secret in self._secrets:
            if secret in sanitized:
                sanitized = sanitized.replace(secret, "[REDACTED]")
        if sanitized != msg:
            record.msg = sanitized
            record.args = ()
        return True


class StructuredFormatter(logging.Formatter):
    """Emit structured single-line logs safe for Render and local terminals."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": self.formatTime(record, datefmt="%Y-%m-%dT%H:%M:%S%z"),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        extra_fields = getattr(record, "structured", None)
        if isinstance(extra_fields, dict):
            payload["context"] = extra_fields
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, default=str, ensure_ascii=False)


class Settings(BaseSettings):
    """Typed environment settings loaded from environment variables and optional .env file."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    APP_NAME: str = "Telegram Lottery Bot Prototype"
    APP_ENV: str = "development"
    LOG_LEVEL: str = "INFO"

    # Non-monetary prototype lock: payment flows must remain disabled.
    REAL_MONEY_ENABLED: bool = False

    HOST: str = "0.0.0.0"
    PORT: int = 8000

    DATABASE_URL: str = "sqlite:///./lottery_dev.db"

    TELEGRAM_BOT_TOKEN: Optional[str] = None
    BOT_MODE: Literal["polling", "webhook", "disabled"] = "polling"
    TELEGRAM_ANNOUNCEMENT_CHANNEL_ID: Optional[str] = None
    TELEGRAM_WEBHOOK_URL: Optional[str] = None
    TELEGRAM_WEBHOOK_SECRET: Optional[str] = None
    SMS_DEBUG_WEBHOOK_SECRET: Optional[str] = None

    ADMIN_IDS: Annotated[list[int], NoDecode] = Field(default_factory=list)
    ADMIN_PAYMENT_CHAT_ID: Optional[int] = None
    ADMIN_API_KEY: Optional[str] = None

    CBE_ACCOUNT_NUMBER: str = "10000000000"
    TELEBIRR_NUMBER: str = "0912705422"

    DEFAULT_LOTTERY_CAPACITY: int = 25
    DEFAULT_MAX_TICKETS_PER_USER: Optional[int] = 1
    ORDER_EXPIRY_MINUTES: int = 10
    SEED_DEMO_LOTTERY: bool = True

    @field_validator("REAL_MONEY_ENABLED")
    @classmethod
    def ensure_non_monetary_prototype(cls, value: bool) -> bool:
        if value:
            raise ValueError(
                "REAL_MONEY_ENABLED cannot be enabled in this non-monetary prototype. "
                "Ethiopian licensing and payment-provider approvals are required first."
            )
        return False

    @field_validator("DATABASE_URL")
    @classmethod
    def normalize_database_url(cls, value: str) -> str:
        url = value.strip()
        if url.startswith("postgres://"):
            return "postgresql+psycopg://" + url[len("postgres://") :]
        if url.startswith("postgresql://"):
            return "postgresql+psycopg://" + url[len("postgresql://") :]
        return url

    @field_validator("ADMIN_IDS", mode="before")
    @classmethod
    def parse_admin_ids(cls, value: Any) -> list[int]:
        if value is None or value == "":
            return []
        if isinstance(value, int):
            return [value]
        if isinstance(value, (list, tuple, set)):
            return [int(item) for item in value]
        if isinstance(value, str):
            raw = value.strip()
            if not raw:
                return []
            if raw.startswith("["):
                parsed = json.loads(raw)
                return [int(item) for item in parsed]
            return [int(part.strip()) for part in raw.split(",") if part.strip()]
        raise ValueError("ADMIN_IDS must be a comma-separated string or list of integers")

    @field_validator("DEFAULT_LOTTERY_CAPACITY")
    @classmethod
    def validate_capacity(cls, value: int) -> int:
        if value < 1:
            raise ValueError("DEFAULT_LOTTERY_CAPACITY must be at least 1")
        return value

    @field_validator("ADMIN_PAYMENT_CHAT_ID", mode="before")
    @classmethod
    def parse_optional_admin_chat_id(cls, value: Any) -> Optional[int]:
        if value is None or str(value).strip() == "":
            return None
        return int(value)

    @field_validator("DEFAULT_MAX_TICKETS_PER_USER", mode="before")
    @classmethod
    def parse_optional_ticket_limit(cls, value: Any) -> Optional[int]:
        if value is None or str(value).strip() == "":
            return None
        parsed = int(value)
        if parsed < 1:
            raise ValueError("DEFAULT_MAX_TICKETS_PER_USER must be >= 1 when set")
        return parsed

    def is_admin_telegram_id(self, telegram_user_id: Optional[int]) -> bool:
        """Strictly authorize admins by numeric Telegram user ID from ADMIN_IDS."""
        if telegram_user_id is None:
            return False
        return int(telegram_user_id) in self.ADMIN_IDS

    def get_payment_admin_chat_ids(self) -> list[int]:
        """Return target chat ID(s) where payment screenshots should be forwarded."""
        if self.ADMIN_PAYMENT_CHAT_ID is not None:
            return [int(self.ADMIN_PAYMENT_CHAT_ID)]
        return [int(uid) for uid in self.ADMIN_IDS]


def configure_logging(settings: Settings) -> None:
    """Configure root structured logging with credential redaction."""
    root_logger = logging.getLogger()
    level = getattr(logging, settings.LOG_LEVEL.upper(), logging.INFO)
    root_logger.setLevel(level)

    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(StructuredFormatter())
    secrets_list = [
        settings.TELEGRAM_BOT_TOKEN or "",
        settings.ADMIN_API_KEY or "",
        settings.TELEGRAM_WEBHOOK_SECRET or "",
        settings.SMS_DEBUG_WEBHOOK_SECRET or "",
    ]
    handler.addFilter(CredentialRedactingFilter(secrets_list))

    root_logger.handlers.clear()
    root_logger.addHandler(handler)

    # Prevent httpx/telegram HTTP logs from printing bot token in URLs.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


@lru_cache
def get_settings() -> Settings:
    """Return cached Settings instance."""
    return Settings()
