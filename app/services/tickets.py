"""Concurrency-safe free ticket issuance (user-picked or auto-assigned) and auto-close."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Optional

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.database.connection import write_transaction
from app.database.models import Draw, Lottery, Ticket, User
from app.services.draw import close_and_maybe_draw_if_full
from app.services.exceptions import (
    CapacityExhaustedError,
    LotteryStateError,
    NotFoundError,
    RegistrationRequiredError,
    TicketAlreadyTakenError,
    TicketLimitReachedError,
    ValidationError,
    record_audit_event,
)
from app.services.orders import get_reserved_ticket_numbers, get_user_reserved_count

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class TicketIssuanceResult:
    """Outcome of issuing a free prototype ticket."""

    ticket: Ticket
    lottery: Lottery
    draw: Optional[Draw]
    auto_closed: bool


def get_taken_ticket_numbers(session: Session, lottery_id: int) -> set[int]:
    """Return all ticket numbers already confirmed in the given lottery."""
    rows = session.scalars(
        select(Ticket.ticket_number).where(Ticket.lottery_id == lottery_id)
    )
    return {int(num) for num in rows}


def issue_ticket_in_transaction(
    session: Session,
    *,
    user: User,
    lottery: Lottery,
    requested_number: Optional[int] = None,
    selection_mode: str = "auto",
    actor_telegram_id: Optional[int] = None,
    actor_type: str = "user",
) -> TicketIssuanceResult:
    """Issue a ticket inside an active locked transaction (`lottery` already locked)."""
    if lottery.status != "open":
        raise LotteryStateError(
            f"Lottery #{lottery.id} is not open for entries (status: '{lottery.status}')."
        )

    if lottery.tickets_assigned >= lottery.capacity:
        raise CapacityExhaustedError(
            f"Lottery #{lottery.id} has already reached full capacity ({lottery.capacity})."
        )

    taken_numbers = get_taken_ticket_numbers(session, lottery.id)
    reserved_numbers = get_reserved_ticket_numbers(session, lottery.id)
    unavailable = taken_numbers | reserved_numbers

    if lottery.max_tickets_per_user is not None:
        user_ticket_count = (
            session.scalar(
                select(func.count(Ticket.id)).where(
                    Ticket.lottery_id == lottery.id,
                    Ticket.user_id == user.id,
                    Ticket.status == "active",
                )
            )
            or 0
        )
        user_reserved = get_user_reserved_count(session, lottery.id, user.id)
        if user_ticket_count + user_reserved >= lottery.max_tickets_per_user:
            raise TicketLimitReachedError(
                f"You have reached the prototype limit of {lottery.max_tickets_per_user} "
                f"ticket(s) for Lottery #{lottery.id}."
            )

    if requested_number is not None:
        if requested_number < 1 or requested_number > lottery.capacity:
            raise ValidationError(
                f"Ticket number must be between 1 and {lottery.capacity}."
            )
        if requested_number in taken_numbers:
            raise TicketAlreadyTakenError(
                f"Number #{requested_number} is already acquired. Please pick an available green number."
            )
        if requested_number in reserved_numbers:
            raise TicketAlreadyTakenError(
                f"Number #{requested_number} is currently reserved in a pending order. Please pick a green number."
            )
        chosen_number = int(requested_number)
    else:
        chosen_number = next(
            (n for n in range(1, lottery.capacity + 1) if n not in unavailable),
            0,
        )
        if chosen_number == 0:
            raise CapacityExhaustedError(
                f"Lottery #{lottery.id} has no unreserved available numbers right now."
            )

    if lottery.tickets_assigned + len(reserved_numbers) + 1 > lottery.capacity:
        raise CapacityExhaustedError(
            f"Remaining slots in Lottery #{lottery.id} are currently reserved."
        )

    update_result = session.execute(
        update(Lottery)
        .where(
            Lottery.id == lottery.id,
            Lottery.status == "open",
            Lottery.tickets_assigned < Lottery.capacity,
        )
        .values(tickets_assigned=Lottery.tickets_assigned + 1)
    )
    if update_result.rowcount != 1:
        raise CapacityExhaustedError(
            f"Lottery #{lottery.id} is full or no longer open."
        )

    session.refresh(lottery)

    ticket = Ticket(
        lottery_id=lottery.id,
        user_id=user.id,
        ticket_number=chosen_number,
        status="active",
    )
    session.add(ticket)
    try:
        session.flush()
    except IntegrityError as exc:
        raise TicketAlreadyTakenError(
            f"Number #{chosen_number} is already acquired. Please pick an available green number."
        ) from exc

    effective_actor_id = (
        actor_telegram_id if actor_telegram_id is not None else user.telegram_user_id
    )
    record_audit_event(
        session,
        "ticket_issued",
        actor_telegram_id=effective_actor_id,
        actor_type=actor_type,
        lottery_id=lottery.id,
        details={
            "ticket_id": ticket.id,
            "ticket_number": ticket.ticket_number,
            "user_id": user.id,
            "selection_mode": selection_mode,
        },
    )

    auto_closed, draw = close_and_maybe_draw_if_full(
        session, lottery, actor_telegram_id=effective_actor_id
    )

    logger.info(
        "Ticket issued",
        extra={
            "structured": {
                "lottery_id": lottery.id,
                "ticket_number": ticket.ticket_number,
                "auto_closed": auto_closed,
            }
        },
    )
    return TicketIssuanceResult(
        ticket=ticket,
        lottery=lottery,
        draw=draw,
        auto_closed=auto_closed,
    )


def issue_free_ticket(
    session: Session,
    *,
    telegram_user_id: int,
    lottery_id: Optional[int] = None,
    requested_number: Optional[int] = None,
) -> TicketIssuanceResult:
    """Issue a unique free ticket inside an atomic transaction."""
    with write_transaction(session):
        user = session.scalar(
            select(User).where(User.telegram_user_id == telegram_user_id)
        )
        if user is None or not user.is_active:
            raise RegistrationRequiredError(
                "You must register first using /register before requesting a free ticket."
            )

        if lottery_id is not None:
            lottery = session.scalar(
                select(Lottery).where(Lottery.id == lottery_id).with_for_update()
            )
            if lottery is None:
                raise NotFoundError(f"Lottery #{lottery_id} not found.")
        else:
            lottery = session.scalar(
                select(Lottery)
                .where(Lottery.status == "open")
                .order_by(Lottery.id.desc())
                .with_for_update()
            )
            if lottery is None:
                raise NotFoundError("There is currently no open lottery.")

        return issue_ticket_in_transaction(
            session,
            user=user,
            lottery=lottery,
            requested_number=requested_number,
            selection_mode="picked" if requested_number is not None else "auto",
            actor_telegram_id=telegram_user_id,
            actor_type="user",
        )


def get_user_tickets(
    session: Session,
    telegram_user_id: int,
    *,
    lottery_id: Optional[int] = None,
) -> list[tuple[Ticket, Lottery]]:
    """Return tickets (with their lottery) belonging to the given Telegram user."""
    user = session.scalar(
        select(User).where(User.telegram_user_id == telegram_user_id)
    )
    if user is None:
        return []

    stmt = (
        select(Ticket, Lottery)
        .join(Lottery, Ticket.lottery_id == Lottery.id)
        .where(Ticket.user_id == user.id)
        .order_by(Ticket.issued_at.desc(), Ticket.id.desc())
    )
    if lottery_id is not None:
        stmt = stmt.where(Ticket.lottery_id == lottery_id)

    return list(session.execute(stmt).all())


def get_participant_telegram_ids(session: Session, lottery_id: int) -> list[int]:
    """Return distinct Telegram user IDs of active ticket holders in a lottery."""
    rows = session.scalars(
        select(User.telegram_user_id)
        .join(Ticket, Ticket.user_id == User.id)
        .where(Ticket.lottery_id == lottery_id, Ticket.status == "active")
        .distinct()
    )
    return [int(uid) for uid in rows]
