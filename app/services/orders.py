"""Multi-number reservation order service with 10-minute TTL expiry and cancel support."""

from __future__ import annotations

import json
import logging
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import Settings
from app.database.connection import write_transaction
from app.database.models import Draw, Lottery, LotteryOrder, Ticket, User, utcnow
from app.services.draw import close_and_maybe_draw_if_full
from app.services.exceptions import (
    AuthorizationError,
    CapacityExhaustedError,
    LotteryStateError,
    NotFoundError,
    RegistrationRequiredError,
    TicketAlreadyTakenError,
    TicketLimitReachedError,
    ValidationError,
    record_audit_event,
)

logger = logging.getLogger(__name__)


def ensure_utc(dt: datetime) -> datetime:
    """Normalize naive SQLite UTC datetimes to timezone-aware UTC."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


@dataclass(frozen=True)
class OrderConfirmationResult:
    """Result of confirming a free prototype multi-number order."""

    order: LotteryOrder
    tickets: list[Ticket]
    lottery: Lottery
    draw: Optional[Draw]
    auto_closed: bool


def parse_order_numbers(order: LotteryOrder) -> list[int]:
    """Decode sorted ticket numbers stored on an order."""
    return [int(n) for n in json.loads(order.selected_numbers_json)]


def expire_stale_orders(
    session: Session, lottery_id: Optional[int] = None
) -> int:
    """Mark any pending orders past expires_at as expired so numbers release back to green."""
    now = utcnow()
    stmt = select(LotteryOrder).where(LotteryOrder.status == "pending")
    if lottery_id is not None:
        stmt = stmt.where(LotteryOrder.lottery_id == lottery_id)

    expired_count = 0
    for order in session.scalars(stmt):
        if ensure_utc(order.expires_at) <= now:
            order.status = "expired"
            expired_count += 1

    if expired_count:
        session.flush()
    return expired_count


def get_reserved_ticket_numbers(
    session: Session,
    lottery_id: int,
    *,
    exclude_order_id: Optional[int] = None,
) -> set[int]:
    """Return all numbers currently held in active non-expired pending orders."""
    expire_stale_orders(session, lottery_id=lottery_id)
    stmt = select(LotteryOrder).where(
        LotteryOrder.lottery_id == lottery_id,
        LotteryOrder.status == "pending",
    )
    if exclude_order_id is not None:
        stmt = stmt.where(LotteryOrder.id != exclude_order_id)

    reserved: set[int] = set()
    for order in session.scalars(stmt):
        reserved.update(parse_order_numbers(order))
    return reserved


def get_user_reserved_count(
    session: Session, lottery_id: int, user_id: int
) -> int:
    """Return total tickets held in active pending orders for a user in a lottery."""
    expire_stale_orders(session, lottery_id=lottery_id)
    total = session.scalar(
        select(func.coalesce(func.sum(LotteryOrder.ticket_count), 0)).where(
            LotteryOrder.lottery_id == lottery_id,
            LotteryOrder.user_id == user_id,
            LotteryOrder.status == "pending",
        )
    )
    return int(total or 0)


def get_user_orders(
    session: Session, telegram_user_id: int, *, lottery_id: Optional[int] = None
) -> list[LotteryOrder]:
    """List recent orders for a Telegram user."""
    user = session.scalar(
        select(User).where(User.telegram_user_id == telegram_user_id)
    )
    if user is None:
        return []
    expire_stale_orders(session, lottery_id=lottery_id)
    stmt = (
        select(LotteryOrder)
        .where(LotteryOrder.user_id == user.id)
        .order_by(LotteryOrder.created_at.desc(), LotteryOrder.id.desc())
    )
    if lottery_id is not None:
        stmt = stmt.where(LotteryOrder.lottery_id == lottery_id)
    return list(session.scalars(stmt))


def create_reservation_order(
    session: Session,
    settings: Settings,
    *,
    telegram_user_id: int,
    lottery_id: int,
    requested_numbers: list[int],
) -> LotteryOrder:
    """Create a pending multi-number reservation order with TTL expiry (non-monetary)."""
    if settings.REAL_MONEY_ENABLED:
        raise ValidationError("Real-money orders are disabled in this prototype.")

    unique_numbers = sorted({int(n) for n in requested_numbers})
    if not unique_numbers:
        raise ValidationError("Select at least one number to create an order.")

    with write_transaction(session):
        user = session.scalar(
            select(User).where(User.telegram_user_id == telegram_user_id)
        )
        if user is None or not user.is_active:
            raise RegistrationRequiredError(
                "You must register first using /register before creating an order."
            )

        lottery = session.scalar(
            select(Lottery).where(Lottery.id == lottery_id).with_for_update()
        )
        if lottery is None:
            raise NotFoundError(f"Lottery #{lottery_id} not found.")
        if lottery.status != "open":
            raise LotteryStateError(
                f"Lottery #{lottery.id} is not open for entries (status: '{lottery.status}')."
            )

        for num in unique_numbers:
            if num < 1 or num > lottery.capacity:
                raise ValidationError(
                    f"Ticket number {num} is out of range (1..{lottery.capacity})."
                )

        taken_numbers = {
            int(n)
            for n in session.scalars(
                select(Ticket.ticket_number).where(Ticket.lottery_id == lottery.id)
            )
        }
        reserved_numbers = get_reserved_ticket_numbers(session, lottery.id)

        unavailable = [n for n in unique_numbers if n in taken_numbers or n in reserved_numbers]
        if unavailable:
            raise TicketAlreadyTakenError(
                f"Number(s) {', '.join(f'#{n}' for n in unavailable)} are already acquired or reserved."
            )

        remaining_unheld = lottery.capacity - lottery.tickets_assigned - len(reserved_numbers)
        if len(unique_numbers) > remaining_unheld:
            raise CapacityExhaustedError(
                f"Only {max(0, remaining_unheld)} unreserved slot(s) remain in Lottery #{lottery.id}."
            )

        if lottery.max_tickets_per_user is not None:
            owned_count = (
                session.scalar(
                    select(func.count(Ticket.id)).where(
                        Ticket.lottery_id == lottery.id,
                        Ticket.user_id == user.id,
                        Ticket.status == "active",
                    )
                )
                or 0
            )
            pending_count = get_user_reserved_count(session, lottery.id, user.id)
            if owned_count + pending_count + len(unique_numbers) > lottery.max_tickets_per_user:
                raise TicketLimitReachedError(
                    f"Selection exceeds your limit of {lottery.max_tickets_per_user} "
                    f"ticket(s) in Lottery #{lottery.id}."
                )

        now = utcnow()
        expires_at = now + timedelta(minutes=settings.ORDER_EXPIRY_MINUTES)
        order_code = f"L{lottery.id}-{secrets.token_hex(3).upper()}"

        order = LotteryOrder(
            order_code=order_code,
            lottery_id=lottery.id,
            user_id=user.id,
            selected_numbers_json=json.dumps(unique_numbers),
            ticket_count=len(unique_numbers),
            unit_amount_minor=0,
            total_amount_minor=0,
            status="pending",
            expires_at=expires_at,
            created_at=now,
        )
        session.add(order)
        session.flush()

        record_audit_event(
            session,
            "order_created",
            actor_telegram_id=telegram_user_id,
            actor_type="user",
            lottery_id=lottery.id,
            details={
                "order_id": order.id,
                "order_code": order.order_code,
                "numbers": unique_numbers,
                "expires_at": expires_at.isoformat(),
            },
        )
        return order


def confirm_reservation_order(
    session: Session,
    *,
    telegram_user_id: int,
    order_id: int,
) -> OrderConfirmationResult:
    """Confirm a pending free prototype order, issuing tickets and updating lottery state."""
    with write_transaction(session):
        user = session.scalar(
            select(User).where(User.telegram_user_id == telegram_user_id)
        )
        if user is None or not user.is_active:
            raise RegistrationRequiredError("You must register first using /register.")

        order = session.scalar(
            select(LotteryOrder)
            .where(LotteryOrder.id == order_id)
            .with_for_update()
        )
        if order is None:
            raise NotFoundError(f"Order #{order_id} not found.")
        if order.user_id != user.id:
            raise AuthorizationError("You can only confirm your own order.")

        if order.status != "pending":
            raise LotteryStateError(
                f"Order {order.order_code} cannot be confirmed (status: '{order.status}')."
            )

        now = utcnow()
        if ensure_utc(order.expires_at) <= now:
            order.status = "expired"
            session.flush()
            raise LotteryStateError(
                f"Order {order.order_code} has expired. Please select numbers again."
            )

        lottery = session.scalar(
            select(Lottery).where(Lottery.id == order.lottery_id).with_for_update()
        )
        if lottery is None or lottery.status != "open":
            raise LotteryStateError("This lottery is no longer open for entries.")

        numbers = parse_order_numbers(order)
        update_result = session.execute(
            update(Lottery)
            .where(
                Lottery.id == lottery.id,
                Lottery.status == "open",
                Lottery.tickets_assigned + len(numbers) <= Lottery.capacity,
            )
            .values(tickets_assigned=Lottery.tickets_assigned + len(numbers))
        )
        if update_result.rowcount != 1:
            raise CapacityExhaustedError(
                f"Lottery #{lottery.id} does not have enough capacity remaining."
            )

        session.refresh(lottery)

        issued_tickets: list[Ticket] = []
        for num in numbers:
            ticket = Ticket(
                lottery_id=lottery.id,
                user_id=user.id,
                order_id=order.id,
                ticket_number=num,
                status="active",
            )
            session.add(ticket)
            issued_tickets.append(ticket)

        try:
            session.flush()
        except IntegrityError as exc:
            raise TicketAlreadyTakenError(
                "One or more numbers in this order were already claimed."
            ) from exc

        order.status = "confirmed"
        order.confirmed_at = now
        session.flush()

        record_audit_event(
            session,
            "order_confirmed",
            actor_telegram_id=telegram_user_id,
            actor_type="user",
            lottery_id=lottery.id,
            details={
                "order_id": order.id,
                "order_code": order.order_code,
                "numbers": numbers,
            },
        )

        auto_closed, draw = close_and_maybe_draw_if_full(
            session, lottery, actor_telegram_id=telegram_user_id
        )
        return OrderConfirmationResult(
            order=order,
            tickets=issued_tickets,
            lottery=lottery,
            draw=draw,
            auto_closed=auto_closed,
        )


def cancel_reservation_order(
    session: Session,
    *,
    telegram_user_id: int,
    order_id: int,
) -> LotteryOrder:
    """Cancel a pending order immediately releasing its reserved numbers back to green."""
    with write_transaction(session):
        user = session.scalar(
            select(User).where(User.telegram_user_id == telegram_user_id)
        )
        if user is None:
            raise RegistrationRequiredError("You must register first using /register.")

        order = session.scalar(
            select(LotteryOrder)
            .where(LotteryOrder.id == order_id)
            .with_for_update()
        )
        if order is None:
            raise NotFoundError(f"Order #{order_id} not found.")
        if order.user_id != user.id:
            raise AuthorizationError("You can only cancel your own order.")

        if order.status != "pending":
            raise LotteryStateError(
                f"Order {order.order_code} is already '{order.status}' and cannot be cancelled."
            )

        now = utcnow()
        order.status = "cancelled"
        order.cancelled_at = now
        session.flush()

        record_audit_event(
            session,
            "order_cancelled",
            actor_telegram_id=telegram_user_id,
            actor_type="user",
            lottery_id=order.lottery_id,
            details={
                "order_id": order.id,
                "order_code": order.order_code,
                "numbers": parse_order_numbers(order),
            },
        )
        return order
