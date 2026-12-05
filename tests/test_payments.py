"""Service-level tests for pending payment requests, cancellations, and admin approval races."""

from __future__ import annotations

import pytest
from sqlalchemy.orm import Session

from app.config import Settings
from app.services.exceptions import (
    AuthorizationError,
    PendingPaymentExistsError,
    TicketAlreadyTakenError,
)
from app.services.lottery import create_lottery
from app.services.payments import (
    approve_payment_request,
    cancel_payment_request,
    create_payment_request,
    reject_payment_request,
    submit_payment_screenshot,
)
from app.services.registration import register_or_update_user


def test_only_first_approved_user_acquires_contested_number(
    db_session: Session, test_settings: Settings
) -> None:
    lottery = create_lottery(
        db_session,
        test_settings,
        actor_telegram_id=1001,
        title="Contested Number Test",
        prize_description="Prize",
        capacity=25,
        max_tickets_per_user=1,
        auto_open=True,
    )
    register_or_update_user(db_session, telegram_user_id=7001, username="u1")
    register_or_update_user(db_session, telegram_user_id=7002, username="u2")
    db_session.commit()

    # Both users pick #12 before either is approved (number stays green until approval).
    req1, _ = create_payment_request(
        db_session, telegram_user_id=7001, lottery_id=lottery.id, requested_number=12
    )
    req2, _ = create_payment_request(
        db_session, telegram_user_id=7002, lottery_id=lottery.id, requested_number=12
    )
    db_session.commit()

    submit_payment_screenshot(
        db_session, telegram_user_id=7001, file_id="f1", file_type="photo"
    )
    submit_payment_screenshot(
        db_session, telegram_user_id=7002, file_id="f2", file_type="photo"
    )
    db_session.commit()

    # Admin approves User 1 -> ticket #12 issued.
    approved_req, issuance, _ = approve_payment_request(
        db_session,
        test_settings,
        actor_telegram_id=1001,
        payment_request_id=req1.id,
    )
    db_session.commit()
    assert approved_req.status == "approved"
    assert issuance.ticket.ticket_number == 12

    # Approving User 2 for the same #12 must fail safely with TicketAlreadyTakenError.
    with pytest.raises(TicketAlreadyTakenError):
        approve_payment_request(
            db_session,
            test_settings,
            actor_telegram_id=1001,
            payment_request_id=req2.id,
        )
    db_session.rollback()

    # Admin can reject User 2's request cleanly so User 2 can pick another green number.
    rejected_req, _, _ = reject_payment_request(
        db_session,
        test_settings,
        actor_telegram_id=1001,
        payment_request_id=req2.id,
        reason="Number already acquired",
    )
    db_session.commit()
    assert rejected_req.status == "rejected"

    req2_retry, _ = create_payment_request(
        db_session, telegram_user_id=7002, lottery_id=lottery.id, requested_number=13
    )
    db_session.commit()
    assert req2_retry.ticket_number == 13


def test_cancel_unsubmitted_selection_allows_repick_and_admin_auth_enforced(
    db_session: Session, test_settings: Settings
) -> None:
    lottery = create_lottery(
        db_session,
        test_settings,
        actor_telegram_id=1001,
        title="Cancel Test",
        prize_description="Prize",
        capacity=25,
        max_tickets_per_user=1,
        auto_open=True,
    )
    register_or_update_user(db_session, telegram_user_id=7101, username="canceller")
    db_session.commit()

    req, _ = create_payment_request(
        db_session, telegram_user_id=7101, lottery_id=lottery.id, requested_number=5
    )
    db_session.commit()

    with pytest.raises(PendingPaymentExistsError):
        create_payment_request(
            db_session, telegram_user_id=7101, lottery_id=lottery.id, requested_number=6
        )

    cancelled = cancel_payment_request(
        db_session, telegram_user_id=7101, payment_request_id=req.id
    )
    db_session.commit()
    assert cancelled.status == "cancelled"

    req_new, _ = create_payment_request(
        db_session, telegram_user_id=7101, lottery_id=lottery.id, requested_number=6
    )
    submit_payment_screenshot(
        db_session, telegram_user_id=7101, file_id="img6", file_type="photo"
    )
    db_session.commit()

    with pytest.raises(AuthorizationError):
        approve_payment_request(
            db_session,
            test_settings,
            actor_telegram_id=7101,
            payment_request_id=req_new.id,
        )
