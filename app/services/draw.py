"""Cryptographically secure, exactly-once lottery draw service."""

from __future__ import annotations

import hashlib
import json
import logging
import secrets
from typing import Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings
from app.database.connection import write_transaction
from app.database.models import Draw, Lottery, Ticket, utcnow
from app.services.exceptions import (
    AuthorizationError,
    DrawAlreadyCompletedError,
    LotteryStateError,
    NotFoundError,
    record_audit_event,
)

logger = logging.getLogger(__name__)

DRAW_ALGORITHM_VERSION = "secrets.choice-v1-sha256-canonical-json"


def build_canonical_entries(tickets: list[Ticket]) -> tuple[list[dict[str, int]], str, str]:
    """Create canonical sorted entry list, JSON representation, and SHA-256 hash."""
    sorted_tickets = sorted(tickets, key=lambda t: (t.id, t.ticket_number))
    entries = [
        {
            "ticket_id": int(t.id),
            "ticket_number": int(t.ticket_number),
            "user_id": int(t.user_id),
        }
        for t in sorted_tickets
    ]
    canonical_json = json.dumps(entries, sort_keys=True, separators=(",", ":"))
    entries_sha256 = hashlib.sha256(canonical_json.encode("utf-8")).hexdigest()
    return entries, canonical_json, entries_sha256


def execute_draw_locked(
    session: Session,
    lottery: Lottery,
    *,
    actor_telegram_id: Optional[int] = None,
    actor_type: str = "system",
) -> Draw:
    """Execute an immutable, exactly-once draw on a locked Lottery row.

    Caller must hold a transaction and row lock on `lottery`.
    """
    existing_draw = session.scalar(
        select(Draw).where(Draw.lottery_id == lottery.id)
    )
    if existing_draw is not None or lottery.status == "drawn":
        raise DrawAlreadyCompletedError(
            f"Lottery #{lottery.id} has already been drawn."
        )

    if lottery.status not in ("open", "closed"):
        raise LotteryStateError(
            f"Cannot draw lottery #{lottery.id} in status '{lottery.status}'."
        )

    eligible_tickets = list(
        session.scalars(
            select(Ticket)
            .where(Ticket.lottery_id == lottery.id, Ticket.status == "active")
            .order_by(Ticket.id.asc())
        )
    )
    if not eligible_tickets:
        raise LotteryStateError(
            f"Cannot conduct a draw for lottery #{lottery.id} with zero eligible tickets."
        )

    now = utcnow()
    if lottery.status == "open":
        lottery.status = "closed"
        lottery.closed_at = now

    entries, canonical_json, entries_sha256 = build_canonical_entries(eligible_tickets)
    winning_entry = secrets.choice(entries)

    draw = Draw(
        lottery_id=lottery.id,
        winning_ticket_id=winning_entry["ticket_id"],
        winning_ticket_number=winning_entry["ticket_number"],
        winner_user_id=winning_entry["user_id"],
        eligible_ticket_count=len(entries),
        frozen_entries_json=canonical_json,
        entries_sha256=entries_sha256,
        algorithm_version=DRAW_ALGORITHM_VERSION,
        announcement_sent=False,
        drawn_at=now,
    )
    session.add(draw)

    lottery.status = "drawn"
    lottery.drawn_at = now
    session.flush()

    record_audit_event(
        session,
        "draw_completed",
        actor_telegram_id=actor_telegram_id,
        actor_type=actor_type,
        lottery_id=lottery.id,
        details={
            "draw_id": draw.id,
            "winning_ticket_id": draw.winning_ticket_id,
            "winning_ticket_number": draw.winning_ticket_number,
            "eligible_ticket_count": draw.eligible_ticket_count,
            "entries_sha256": draw.entries_sha256,
            "algorithm_version": draw.algorithm_version,
        },
    )
    logger.info(
        "Lottery draw completed",
        extra={
            "structured": {
                "lottery_id": lottery.id,
                "draw_id": draw.id,
                "winning_ticket_number": draw.winning_ticket_number,
                "entries_sha256": draw.entries_sha256,
            }
        },
    )
    return draw


def trigger_manual_draw(
    session: Session,
    settings: Settings,
    *,
    actor_telegram_id: Optional[int],
    lottery_id: int,
    actor_type: str = "admin",
) -> Draw:
    """Admin-triggered draw for a closed, undrawn lottery with at least one entry."""
    if actor_type == "admin" and not settings.is_admin_telegram_id(actor_telegram_id):
        record_audit_event(
            session,
            "unauthorized_admin_attempt",
            actor_telegram_id=actor_telegram_id,
            actor_type="user",
            lottery_id=lottery_id,
            details={"action": "trigger_manual_draw"},
        )
        session.commit()
        raise AuthorizationError("Admin permission required to trigger a draw.")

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
        if lottery.status != "closed":
            raise LotteryStateError(
                f"Lottery #{lottery.id} must be closed before manual draw (current: '{lottery.status}')."
            )
        return execute_draw_locked(
            session,
            lottery,
            actor_telegram_id=actor_telegram_id,
            actor_type=actor_type,
        )


def get_draw_by_lottery_id(session: Session, lottery_id: int) -> Optional[Draw]:
    """Fetch the draw record for a lottery, if it exists."""
    return session.scalar(select(Draw).where(Draw.lottery_id == lottery_id))


def mark_draw_announced(session: Session, draw_id: int) -> None:
    """Record that a completed draw's announcement was delivered."""
    with write_transaction(session):
        draw = session.get(Draw, draw_id)
        if draw is not None and not draw.announcement_sent:
            draw.announcement_sent = True
            draw.announcement_sent_at = utcnow()
            session.flush()


def close_and_maybe_draw_if_full(
    session: Session,
    lottery: Lottery,
    *,
    actor_telegram_id: Optional[int] = None,
) -> tuple[bool, Optional[Draw]]:
    """Close an open lottery when full and trigger draw if auto_draw_on_full is True."""
    if lottery.tickets_assigned < lottery.capacity:
        return False, None

    now = utcnow()
    lottery.status = "closed"
    lottery.closed_at = now
    session.flush()

    record_audit_event(
        session,
        "lottery_auto_closed",
        actor_telegram_id=actor_telegram_id,
        actor_type="system",
        lottery_id=lottery.id,
        details={
            "capacity": lottery.capacity,
            "auto_draw_on_full": lottery.auto_draw_on_full,
        },
    )

    if not lottery.auto_draw_on_full:
        return True, None

    draw = execute_draw_locked(
        session,
        lottery,
        actor_telegram_id=actor_telegram_id,
        actor_type="system",
    )
    return True, draw
