"""Payment request, screenshot submission, and admin approval services."""

from __future__ import annotations

import logging
from typing import Optional

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import Settings
from app.database.connection import write_transaction
from app.database.models import Lottery, PaymentRequest, Ticket, User, utcnow
from app.services.exceptions import (
    CapacityExhaustedError,
    LotteryStateError,
    NotFoundError,
    PendingPaymentExistsError,
    RegistrationRequiredError,
    TicketAlreadyTakenError,
    TicketLimitReachedError,
    ValidationError,
    record_audit_event,
)
from app.services.lottery import require_admin
from app.services.tickets import (
    TicketIssuanceResult,
    get_taken_ticket_numbers,
    issue_ticket_in_transaction,
)

logger = logging.getLogger(__name__)

ACTIVE_PENDING_STATUSES = ("awaiting_screenshot", "pending_approval")


def _get_target_open_lottery_locked(
    session: Session, lottery_id: Optional[int]
) -> Lottery:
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

    if lottery.status != "open":
        raise LotteryStateError(
            f"Lottery #{lottery.id} is not open for entries (status: '{lottery.status}')."
        )
    if lottery.tickets_assigned >= lottery.capacity:
        raise CapacityExhaustedError(
            f"Lottery #{lottery.id} has already reached full capacity ({lottery.capacity})."
        )
    return lottery


def create_payment_request(
    session: Session,
    *,
    telegram_user_id: int,
    requested_number: int,
    lottery_id: Optional[int] = None,
) -> tuple[PaymentRequest, Lottery]:
    """Create an awaiting_screenshot payment request for a user-picked number.

    Numbers stay green until an admin approves the payment screenshot, and each
    user is limited to one number per round (`max_tickets_per_user`, defaulting to 1).
    """
    with write_transaction(session):
        user = session.scalar(
            select(User).where(User.telegram_user_id == telegram_user_id)
        )
        if user is None or not user.is_active:
            raise RegistrationRequiredError(
                "You must register first using /register before picking a number."
            )

        lottery = _get_target_open_lottery_locked(session, lottery_id)

        if requested_number < 1 or requested_number > lottery.capacity:
            raise ValidationError(
                f"Ticket number must be between 1 and {lottery.capacity}."
            )

        taken_numbers = get_taken_ticket_numbers(session, lottery.id)
        if requested_number in taken_numbers:
            raise TicketAlreadyTakenError(
                f"Number #{requested_number} is already acquired. Please pick an available green number."
            )

        per_user_limit = (
            lottery.max_tickets_per_user
            if lottery.max_tickets_per_user is not None
            else 1
        )

        active_ticket_count = (
            session.scalar(
                select(func.count(Ticket.id)).where(
                    Ticket.lottery_id == lottery.id,
                    Ticket.user_id == user.id,
                    Ticket.status == "active",
                )
            )
            or 0
        )
        if active_ticket_count >= per_user_limit:
            raise TicketLimitReachedError(
                f"You already acquired {active_ticket_count} number(s) in Lottery #{lottery.id} "
                f"(limit: {per_user_limit} per round)."
            )

        active_pending = list(
            session.scalars(
                select(PaymentRequest)
                .where(
                    PaymentRequest.lottery_id == lottery.id,
                    PaymentRequest.user_id == user.id,
                    PaymentRequest.status.in_(ACTIVE_PENDING_STATUSES),
                )
                .order_by(PaymentRequest.id.desc())
            )
        )
        if active_ticket_count + len(active_pending) >= per_user_limit:
            latest = active_pending[0]
            if latest.status == "pending_approval":
                raise PendingPaymentExistsError(
                    f"You already submitted a payment screenshot for number #{latest.ticket_number} "
                    f"in Lottery #{lottery.id}. Please wait for admin approval."
                )
            raise PendingPaymentExistsError(
                f"You already selected number #{latest.ticket_number} in Lottery #{lottery.id}. "
                f"Please send your payment screenshot in this chat, or cancel that selection first."
            )

        payment_request = PaymentRequest(
            lottery_id=lottery.id,
            user_id=user.id,
            ticket_number=int(requested_number),
            status="awaiting_screenshot",
        )
        session.add(payment_request)
        session.flush()

        record_audit_event(
            session,
            "payment_request_created",
            actor_telegram_id=telegram_user_id,
            actor_type="user",
            lottery_id=lottery.id,
            details={
                "payment_request_id": payment_request.id,
                "ticket_number": payment_request.ticket_number,
                "user_id": user.id,
            },
        )
        return payment_request, lottery


def cancel_payment_request(
    session: Session,
    *,
    telegram_user_id: int,
    payment_request_id: int,
) -> PaymentRequest:
    """Cancel an unsubmitted (awaiting_screenshot) selection belonging to the user."""
    with write_transaction(session):
        user = session.scalar(
            select(User).where(User.telegram_user_id == telegram_user_id)
        )
        if user is None:
            raise RegistrationRequiredError("You must register first using /register.")

        payment_request = session.scalar(
            select(PaymentRequest)
            .where(PaymentRequest.id == payment_request_id)
            .with_for_update()
        )
        if payment_request is None or payment_request.user_id != user.id:
            raise NotFoundError("Payment selection not found.")

        if payment_request.status != "awaiting_screenshot":
            raise LotteryStateError(
                f"Selection #{payment_request.ticket_number} cannot be cancelled (status: '{payment_request.status}')."
            )

        payment_request.status = "cancelled"
        session.flush()

        record_audit_event(
            session,
            "payment_request_cancelled",
            actor_telegram_id=telegram_user_id,
            actor_type="user",
            lottery_id=payment_request.lottery_id,
            details={
                "payment_request_id": payment_request.id,
                "ticket_number": payment_request.ticket_number,
            },
        )
        return payment_request


def submit_payment_screenshot(
    session: Session,
    *,
    telegram_user_id: int,
    file_id: str,
    file_type: str,
    caption: Optional[str] = None,
) -> tuple[PaymentRequest, Lottery, User]:
    """Attach a payment screenshot to the user's latest awaiting_screenshot request."""
    if not file_id:
        raise ValidationError("Payment screenshot file is required.")
    if file_type not in ("photo", "document"):
        raise ValidationError("Unsupported screenshot file type.")

    with write_transaction(session):
        user = session.scalar(
            select(User).where(User.telegram_user_id == telegram_user_id)
        )
        if user is None or not user.is_active:
            raise RegistrationRequiredError(
                "Please tap /start and pick a green number from the table first."
            )

        payment_request = session.scalar(
            select(PaymentRequest)
            .where(
                PaymentRequest.user_id == user.id,
                PaymentRequest.status == "awaiting_screenshot",
            )
            .order_by(PaymentRequest.id.desc())
            .with_for_update()
        )
        if payment_request is None:
            pending_review = session.scalar(
                select(PaymentRequest)
                .where(
                    PaymentRequest.user_id == user.id,
                    PaymentRequest.status == "pending_approval",
                )
                .order_by(PaymentRequest.id.desc())
            )
            if pending_review is not None:
                raise PendingPaymentExistsError(
                    f"Your payment screenshot for number #{pending_review.ticket_number} "
                    f"is already submitted and waiting for admin approval."
                )
            raise NotFoundError(
                "You do not have an active number selection. Please tap /start or 'View Lottery' and pick a green number first."
            )

        lottery = session.scalar(
            select(Lottery).where(Lottery.id == payment_request.lottery_id)
        )
        if lottery is None:
            raise NotFoundError("Associated lottery round not found.")
        if lottery.status != "open":
            raise LotteryStateError(
                f"Lottery #{lottery.id} is no longer open (status: '{lottery.status}')."
            )

        payment_request.screenshot_file_id = file_id
        payment_request.screenshot_file_type = file_type
        payment_request.screenshot_caption = caption.strip() if caption else None
        payment_request.status = "pending_approval"
        payment_request.screenshot_submitted_at = utcnow()
        session.flush()

        record_audit_event(
            session,
            "payment_screenshot_submitted",
            actor_telegram_id=telegram_user_id,
            actor_type="user",
            lottery_id=lottery.id,
            details={
                "payment_request_id": payment_request.id,
                "ticket_number": payment_request.ticket_number,
                "file_type": file_type,
            },
        )
        return payment_request, lottery, user


def approve_payment_request(
    session: Session,
    settings: Settings,
    *,
    actor_telegram_id: int,
    payment_request_id: int,
) -> tuple[PaymentRequest, TicketIssuanceResult, User]:
    """Approve a submitted payment screenshot and atomically issue the picked ticket."""
    require_admin(
        settings,
        actor_telegram_id,
        session=session,
        action="approve_payment",
    )

    with write_transaction(session):
        payment_request = session.scalar(
            select(PaymentRequest)
            .where(PaymentRequest.id == payment_request_id)
            .with_for_update()
        )
        if payment_request is None:
            raise NotFoundError(f"Payment request #{payment_request_id} not found.")

        if payment_request.status != "pending_approval":
            raise LotteryStateError(
                f"Payment request #{payment_request.id} is already '{payment_request.status}'."
            )

        lottery = session.scalar(
            select(Lottery)
            .where(Lottery.id == payment_request.lottery_id)
            .with_for_update()
        )
        if lottery is None:
            raise NotFoundError(f"Lottery #{payment_request.lottery_id} not found.")

        user = session.get(User, payment_request.user_id)
        if user is None:
            raise NotFoundError("Associated user not found.")

        issuance = issue_ticket_in_transaction(
            session,
            user=user,
            lottery=lottery,
            requested_number=payment_request.ticket_number,
            selection_mode="payment_approved",
            actor_telegram_id=actor_telegram_id,
            actor_type="admin",
        )

        payment_request.status = "approved"
        payment_request.ticket_id = issuance.ticket.id
        payment_request.reviewed_by_telegram_id = actor_telegram_id
        payment_request.reviewed_at = utcnow()
        session.flush()

        record_audit_event(
            session,
            "payment_approved",
            actor_telegram_id=actor_telegram_id,
            actor_type="admin",
            lottery_id=lottery.id,
            details={
                "payment_request_id": payment_request.id,
                "ticket_id": issuance.ticket.id,
                "ticket_number": issuance.ticket.ticket_number,
                "user_id": user.id,
            },
        )
        return payment_request, issuance, user


def reject_payment_request(
    session: Session,
    settings: Settings,
    *,
    actor_telegram_id: int,
    payment_request_id: int,
    reason: Optional[str] = None,
) -> tuple[PaymentRequest, Lottery, User]:
    """Reject a pending payment screenshot so the number stays available (green)."""
    require_admin(
        settings,
        actor_telegram_id,
        session=session,
        action="reject_payment",
    )

    with write_transaction(session):
        payment_request = session.scalar(
            select(PaymentRequest)
            .where(PaymentRequest.id == payment_request_id)
            .with_for_update()
        )
        if payment_request is None:
            raise NotFoundError(f"Payment request #{payment_request_id} not found.")

        if payment_request.status not in ("pending_approval", "awaiting_screenshot"):
            raise LotteryStateError(
                f"Payment request #{payment_request.id} is already '{payment_request.status}'."
            )

        lottery = session.get(Lottery, payment_request.lottery_id)
        user = session.get(User, payment_request.user_id)
        if lottery is None or user is None:
            raise NotFoundError("Associated lottery or user not found.")

        payment_request.status = "rejected"
        payment_request.reviewed_by_telegram_id = actor_telegram_id
        payment_request.review_note = reason
        payment_request.reviewed_at = utcnow()
        session.flush()

        record_audit_event(
            session,
            "payment_rejected",
            actor_telegram_id=actor_telegram_id,
            actor_type="admin",
            lottery_id=lottery.id,
            details={
                "payment_request_id": payment_request.id,
                "ticket_number": payment_request.ticket_number,
                "user_id": user.id,
                "reason": reason,
            },
        )
        return payment_request, lottery, user


def get_user_active_payment_requests(
    session: Session,
    telegram_user_id: int,
) -> list[tuple[PaymentRequest, Lottery]]:
    """Return active pending payment requests for a Telegram user."""
    user = session.scalar(
        select(User).where(User.telegram_user_id == telegram_user_id)
    )
    if user is None:
        return []

    stmt = (
        select(PaymentRequest, Lottery)
        .join(Lottery, PaymentRequest.lottery_id == Lottery.id)
        .where(
            PaymentRequest.user_id == user.id,
            PaymentRequest.status.in_(ACTIVE_PENDING_STATUSES),
        )
        .order_by(PaymentRequest.id.desc())
    )
    return list(session.execute(stmt).all())


def list_pending_approval_requests(
    session: Session, *, limit: int = 20
) -> list[tuple[PaymentRequest, Lottery, User]]:
    """Return payment requests currently awaiting admin approval."""
    stmt = (
        select(PaymentRequest, Lottery, User)
        .join(Lottery, PaymentRequest.lottery_id == Lottery.id)
        .join(User, PaymentRequest.user_id == User.id)
        .where(PaymentRequest.status == "pending_approval")
        .order_by(PaymentRequest.screenshot_submitted_at.asc(), PaymentRequest.id.asc())
        .limit(limit)
    )
    return list(session.execute(stmt).all())
