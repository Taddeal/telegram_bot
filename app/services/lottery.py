"""Lottery management, admin authorization, and status reporting services."""

from __future__ import annotations

import logging
from typing import Any, Optional

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import Settings
from app.database.connection import write_transaction
from app.database.models import AuditEvent, Draw, Lottery, User, utcnow
from app.services.orders import get_reserved_ticket_numbers
from app.services.exceptions import (
    AuthorizationError,
    DrawAlreadyCompletedError,
    LotteryStateError,
    NotFoundError,
    ValidationError,
    record_audit_event,
)
from app.services.registration import format_winner_public_display

logger = logging.getLogger(__name__)


def require_admin(
    settings: Settings,
    actor_telegram_id: Optional[int],
    *,
    session: Optional[Session] = None,
    lottery_id: Optional[int] = None,
    action: str = "admin_action",
) -> None:
    """Enforce admin authorization strictly via numeric ADMIN_IDS."""
    if settings.is_admin_telegram_id(actor_telegram_id):
        return

    if session is not None:
        record_audit_event(
            session,
            "unauthorized_admin_attempt",
            actor_telegram_id=actor_telegram_id,
            actor_type="user",
            lottery_id=lottery_id,
            details={"action": action},
        )
        session.commit()
    logger.warning(
        "Unauthorized admin action blocked",
        extra={"structured": {"action": action, "actor_telegram_id": actor_telegram_id}},
    )
    raise AuthorizationError("You are not authorized to perform admin actions.")


def create_lottery(
    session: Session,
    settings: Settings,
    *,
    actor_telegram_id: Optional[int],
    title: str,
    prize_description: str,
    capacity: Optional[int] = None,
    max_tickets_per_user: Optional[int] = 1,
    auto_draw_on_full: bool = True,
    auto_open: bool = False,
    actor_type: str = "admin",
) -> Lottery:
    """Create a new non-monetary prototype lottery."""
    if actor_type == "admin":
        require_admin(settings, actor_telegram_id, session=session, action="create_lottery")

    clean_title = title.strip()
    clean_prize = prize_description.strip()
    if not clean_title or len(clean_title) > 200:
        raise ValidationError("Lottery title must be between 1 and 200 characters.")
    if not clean_prize:
        raise ValidationError("Prize description is required.")

    effective_capacity = (
        settings.DEFAULT_LOTTERY_CAPACITY if capacity is None else int(capacity)
    )
    if effective_capacity < 1 or effective_capacity > 1_000_000:
        raise ValidationError("Lottery capacity must be between 1 and 1,000,000.")

    if max_tickets_per_user is not None:
        max_tickets_per_user = int(max_tickets_per_user)
        if max_tickets_per_user < 1:
            raise ValidationError("Per-user ticket limit must be at least 1.")

    now = utcnow()
    with write_transaction(session):
        lottery = Lottery(
            title=clean_title,
            prize_description=clean_prize,
            capacity=effective_capacity,
            tickets_assigned=0,
            max_tickets_per_user=max_tickets_per_user,
            auto_draw_on_full=bool(auto_draw_on_full),
            status="open" if auto_open else "draft",
            created_by_telegram_id=actor_telegram_id,
            opened_at=now if auto_open else None,
        )
        session.add(lottery)
        session.flush()

        record_audit_event(
            session,
            "lottery_created",
            actor_telegram_id=actor_telegram_id,
            actor_type=actor_type,
            lottery_id=lottery.id,
            details={
                "capacity": lottery.capacity,
                "max_tickets_per_user": lottery.max_tickets_per_user,
                "auto_draw_on_full": lottery.auto_draw_on_full,
                "status": lottery.status,
            },
        )
        return lottery


def open_lottery(
    session: Session,
    settings: Settings,
    *,
    actor_telegram_id: Optional[int],
    lottery_id: int,
    actor_type: str = "admin",
) -> Lottery:
    """Transition a draft lottery to open status."""
    if actor_type == "admin":
        require_admin(
            settings,
            actor_telegram_id,
            session=session,
            lottery_id=lottery_id,
            action="open_lottery",
        )

    with write_transaction(session):
        lottery = session.scalar(
            select(Lottery).where(Lottery.id == lottery_id).with_for_update()
        )
        if lottery is None:
            raise NotFoundError(f"Lottery #{lottery_id} not found.")
        if lottery.status == "drawn":
            raise DrawAlreadyCompletedError(
                f"Lottery #{lottery.id} is already drawn and cannot be reopened."
            )
        if lottery.status != "draft":
            raise LotteryStateError(
                f"Only draft lotteries can be opened (current status: '{lottery.status}')."
            )

        lottery.status = "open"
        lottery.opened_at = utcnow()
        session.flush()

        record_audit_event(
            session,
            "lottery_opened",
            actor_telegram_id=actor_telegram_id,
            actor_type=actor_type,
            lottery_id=lottery.id,
        )
        return lottery


def close_lottery(
    session: Session,
    settings: Settings,
    *,
    actor_telegram_id: Optional[int],
    lottery_id: int,
    actor_type: str = "admin",
) -> Lottery:
    """Close an open lottery so no further tickets can be issued."""
    if actor_type == "admin":
        require_admin(
            settings,
            actor_telegram_id,
            session=session,
            lottery_id=lottery_id,
            action="close_lottery",
        )

    with write_transaction(session):
        lottery = session.scalar(
            select(Lottery).where(Lottery.id == lottery_id).with_for_update()
        )
        if lottery is None:
            raise NotFoundError(f"Lottery #{lottery_id} not found.")
        if lottery.status == "drawn":
            raise DrawAlreadyCompletedError(
                f"Lottery #{lottery.id} has already been drawn."
            )
        if lottery.status != "open":
            raise LotteryStateError(
                f"Only open lotteries can be closed (current status: '{lottery.status}')."
            )

        lottery.status = "closed"
        lottery.closed_at = utcnow()
        session.flush()

        record_audit_event(
            session,
            "lottery_closed",
            actor_telegram_id=actor_telegram_id,
            actor_type=actor_type,
            lottery_id=lottery.id,
            details={"tickets_assigned": lottery.tickets_assigned},
        )
        return lottery


def get_lottery(session: Session, lottery_id: int) -> Lottery:
    """Fetch a lottery by ID or raise NotFoundError."""
    lottery = session.get(Lottery, lottery_id)
    if lottery is None:
        raise NotFoundError(f"Lottery #{lottery_id} not found.")
    return lottery


def get_active_lottery(session: Session) -> Optional[Lottery]:
    """Return the newest open lottery, if any."""
    return session.scalar(
        select(Lottery).where(Lottery.status == "open").order_by(Lottery.id.desc())
    )


def get_latest_lottery(session: Session) -> Optional[Lottery]:
    """Return the newest open lottery, or the most recently created lottery."""
    active = get_active_lottery(session)
    if active is not None:
        return active
    return session.scalar(select(Lottery).order_by(Lottery.id.desc()))


def list_lotteries(session: Session, limit: int = 20) -> list[Lottery]:
    """List lotteries newest first."""
    return list(
        session.scalars(select(Lottery).order_by(Lottery.id.desc()).limit(limit))
    )


def ensure_demo_lottery(session: Session, settings: Settings) -> Optional[Lottery]:
    """Seed an initial open demo lottery when the database has zero lotteries."""
    if not settings.SEED_DEMO_LOTTERY:
        return None

    with write_transaction(session):
        count = session.scalar(select(func.count(Lottery.id))) or 0
        if count > 0:
            return None

        now = utcnow()
        demo = Lottery(
            title="Prototype Demo Lottery #1",
            prize_description="Simulated Prototype Prize (Non-Monetary Demo Only - No Cash Value)",
            capacity=settings.DEFAULT_LOTTERY_CAPACITY,
            tickets_assigned=0,
            max_tickets_per_user=settings.DEFAULT_MAX_TICKETS_PER_USER,
            status="open",
            created_by_telegram_id=None,
            opened_at=now,
        )
        session.add(demo)
        session.flush()

        record_audit_event(
            session,
            "demo_lottery_seeded",
            actor_type="system",
            lottery_id=demo.id,
            details={
                "capacity": demo.capacity,
                "max_tickets_per_user": demo.max_tickets_per_user,
            },
        )
        logger.info("Seeded initial demo lottery", extra={"structured": {"lottery_id": demo.id}})
        return demo


def build_lottery_status_dict(session: Session, lottery: Lottery) -> dict[str, Any]:
    """Build a public, privacy-safe status payload for a lottery."""
    reserved = get_reserved_ticket_numbers(session, lottery.id) if lottery.status == "open" else set()
    remaining = max(0, lottery.capacity - lottery.tickets_assigned - len(reserved))
    payload: dict[str, Any] = {
        "id": lottery.id,
        "title": lottery.title,
        "prize_description": lottery.prize_description,
        "capacity": lottery.capacity,
        "tickets_assigned": lottery.tickets_assigned,
        "reserved_tickets": len(reserved),
        "remaining_tickets": remaining,
        "max_tickets_per_user": lottery.max_tickets_per_user,
        "auto_draw_on_full": lottery.auto_draw_on_full,
        "status": lottery.status,
        "real_money_enabled": False,
        "created_at": lottery.created_at,
        "opened_at": lottery.opened_at,
        "closed_at": lottery.closed_at,
        "drawn_at": lottery.drawn_at,
        "draw": None,
    }

    draw = session.scalar(select(Draw).where(Draw.lottery_id == lottery.id))
    if draw is not None:
        winner = session.get(User, draw.winner_user_id)
        winner_display = (
            format_winner_public_display(winner)
            if winner is not None
            else "Participant #UNKNOWN"
        )
        payload["draw"] = {
            "draw_id": draw.id,
            "winning_ticket_number": draw.winning_ticket_number,
            "winner_display": winner_display,
            "eligible_ticket_count": draw.eligible_ticket_count,
            "entries_sha256": draw.entries_sha256,
            "algorithm_version": draw.algorithm_version,
            "drawn_at": draw.drawn_at,
        }
    return payload


def list_lottery_audit_events(
    session: Session, lottery_id: int, limit: int = 100
) -> list[AuditEvent]:
    """Return audit events associated with a lottery."""
    return list(
        session.scalars(
            select(AuditEvent)
            .where(AuditEvent.lottery_id == lottery_id)
            .order_by(AuditEvent.id.desc())
            .limit(limit)
        )
    )
