"""User registration, verified phone capture, and profile services."""

from __future__ import annotations

import hashlib
import logging
import re
from dataclasses import dataclass
from typing import Optional

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.database.connection import write_transaction
from app.database.models import Ticket, User
from app.services.exceptions import AuthorizationError, ValidationError, record_audit_event

logger = logging.getLogger(__name__)

_PHONE_CLEAN_RE = re.compile(r"[^\d+]")


@dataclass(frozen=True)
class UserProfileSummary:
    """Read-only summary of a registered user's account and participation."""

    user: User
    total_tickets: int
    active_tickets: int


def normalize_phone_number(raw_phone: str) -> str:
    """Normalize a shared Telegram phone number into E.164 format."""
    cleaned = _PHONE_CLEAN_RE.sub("", raw_phone.strip())
    if cleaned.startswith("00"):
        cleaned = "+" + cleaned[2:]
    if cleaned.startswith("0") and len(cleaned) == 10 and cleaned[1] in ("7", "9"):
        cleaned = "+251" + cleaned[1:]
    elif cleaned.startswith("251") and not cleaned.startswith("+"):
        cleaned = "+" + cleaned
    elif not cleaned.startswith("+") and cleaned.isdigit() and len(cleaned) >= 9:
        cleaned = "+" + cleaned

    digits_only = cleaned.lstrip("+")
    if not cleaned.startswith("+") or not digits_only.isdigit() or not (8 <= len(digits_only) <= 15):
        raise ValidationError("Invalid phone number format.")
    return cleaned


def mask_phone_number(phone: Optional[str]) -> str:
    """Mask middle digits of a phone number for safe user/profile display."""
    if not phone:
        return "(not shared)"
    if len(phone) <= 6:
        return "***"
    return f"{phone[:6]}****{phone[-2:]}"


def register_or_update_user(
    session: Session,
    *,
    telegram_user_id: int,
    username: Optional[str] = None,
    first_name: Optional[str] = None,
    last_name: Optional[str] = None,
) -> tuple[User, bool]:
    """Register a user by verified Telegram user ID, or refresh profile metadata.

    Returns (user, created) where created is True only on initial registration.
    """
    if not isinstance(telegram_user_id, int) or telegram_user_id <= 0:
        raise ValidationError("Invalid Telegram user ID.")

    clean_username = username.strip()[:64] if username else None
    clean_first = first_name.strip()[:128] if first_name else None
    clean_last = last_name.strip()[:128] if last_name else None

    with write_transaction(session):
        existing = session.scalar(
            select(User).where(User.telegram_user_id == telegram_user_id)
        )
        if existing is not None:
            existing.username = clean_username
            existing.first_name = clean_first
            existing.last_name = clean_last
            session.flush()
            return existing, False

        user = User(
            telegram_user_id=telegram_user_id,
            username=clean_username,
            first_name=clean_first,
            last_name=clean_last,
            is_active=True,
        )
        session.add(user)
        try:
            session.flush()
        except IntegrityError:
            session.rollback()
            existing = session.scalar(
                select(User).where(User.telegram_user_id == telegram_user_id)
            )
            if existing is None:
                raise
            return existing, False

        record_audit_event(
            session,
            "user_registered",
            actor_telegram_id=telegram_user_id,
            actor_type="user",
            details={"user_id": user.id, "has_username": bool(clean_username)},
        )
        logger.info(
            "User registered",
            extra={"structured": {"user_id": user.id}},
        )
        return user, True


def update_user_phone(
    session: Session,
    *,
    telegram_user_id: int,
    raw_phone: str,
    contact_user_id: Optional[int] = None,
    username: Optional[str] = None,
    first_name: Optional[str] = None,
    last_name: Optional[str] = None,
) -> User:
    """Verify contact ownership and store normalized phone number for a Telegram user."""
    if contact_user_id is not None and contact_user_id != telegram_user_id:
        raise AuthorizationError(
            "Please share your own Telegram contact card, not someone else's."
        )

    normalized_phone = normalize_phone_number(raw_phone)

    with write_transaction(session):
        user = session.scalar(
            select(User).where(User.telegram_user_id == telegram_user_id)
        )
        if user is None:
            user = User(
                telegram_user_id=telegram_user_id,
                username=username.strip()[:64] if username else None,
                first_name=first_name.strip()[:128] if first_name else None,
                last_name=last_name.strip()[:128] if last_name else None,
                phone_number=normalized_phone,
                is_active=True,
            )
            session.add(user)
            session.flush()
        else:
            user.phone_number = normalized_phone
            session.flush()

        record_audit_event(
            session,
            "user_phone_verified",
            actor_telegram_id=telegram_user_id,
            actor_type="user",
            details={"user_id": user.id, "phone_masked": mask_phone_number(normalized_phone)},
        )
        return user


def get_user_by_telegram_id(
    session: Session, telegram_user_id: int
) -> Optional[User]:
    """Look up a registered user strictly by numeric Telegram user ID."""
    return session.scalar(
        select(User).where(User.telegram_user_id == telegram_user_id)
    )


def get_user_profile(
    session: Session, telegram_user_id: int
) -> Optional[UserProfileSummary]:
    """Return profile and ticket counts for a registered user, or None."""
    user = get_user_by_telegram_id(session, telegram_user_id)
    if user is None:
        return None

    total_tickets = (
        session.scalar(
            select(func.count(Ticket.id)).where(Ticket.user_id == user.id)
        )
        or 0
    )
    active_tickets = (
        session.scalar(
            select(func.count(Ticket.id)).where(
                Ticket.user_id == user.id, Ticket.status == "active"
            )
        )
        or 0
    )
    return UserProfileSummary(
        user=user,
        total_tickets=int(total_tickets),
        active_tickets=int(active_tickets),
    )


def format_winner_public_display(user: User) -> str:
    """Format a winner label using public username or anonymized ID without private data."""
    if user.username:
        return f"@{user.username}"
    anon_digest = hashlib.sha256(
        f"anon-participant:{user.id}:{user.telegram_user_id}".encode("utf-8")
    ).hexdigest()[:8].upper()
    return f"Participant #{anon_digest}"
