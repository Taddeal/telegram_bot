"""Tests for verified phone capture, multi-number 10-min reservation orders, and manual draw mode."""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy.orm import Session

from app.config import Settings
from app.database.models import utcnow
from app.services.draw import trigger_manual_draw
from app.services.exceptions import (
    AuthorizationError,
    LotteryStateError,
    TicketAlreadyTakenError,
    TicketLimitReachedError,
)
from app.services.lottery import create_lottery
from app.services.orders import (
    cancel_reservation_order,
    confirm_reservation_order,
    create_reservation_order,
    expire_stale_orders,
    get_reserved_ticket_numbers,
    parse_order_numbers,
)
from app.services.registration import (
    mask_phone_number,
    normalize_phone_number,
    register_or_update_user,
    update_user_phone,
)
from app.services.tickets import issue_free_ticket


def test_phone_verification_normalization_and_spoof_block(
    db_session: Session,
) -> None:
    assert normalize_phone_number("0912705422") == "+251912705422"
    assert normalize_phone_number("+251 912-705-422") == "+251912705422"

    register_or_update_user(db_session, telegram_user_id=7101, username="phone_user")
    db_session.commit()

    # Spoofing someone else's Telegram contact card must fail.
    with pytest.raises(AuthorizationError):
        update_user_phone(
            db_session,
            telegram_user_id=7101,
            raw_phone="0911111111",
            contact_user_id=9999,
        )

    user = update_user_phone(
        db_session,
        telegram_user_id=7101,
        raw_phone="0912705422",
        contact_user_id=7101,
    )
    db_session.commit()
    assert user.phone_number == "+251912705422"
    assert mask_phone_number(user.phone_number) == "+25191****22"


def test_multi_number_order_hold_cancel_expiry_and_confirm(
    db_session: Session, test_settings: Settings
) -> None:
    lottery = create_lottery(
        db_session,
        test_settings,
        actor_telegram_id=1001,
        title="Multi-Select Order Board",
        prize_description="Simulated Badge",
        capacity=5,
        max_tickets_per_user=3,
        auto_draw_on_full=False,
        auto_open=True,
    )
    register_or_update_user(db_session, telegram_user_id=7201, username="buyer1")
    register_or_update_user(db_session, telegram_user_id=7202, username="buyer2")
    db_session.commit()

    # User 1 reserves [2, 4] in a 10-minute pending order.
    order = create_reservation_order(
        db_session,
        test_settings,
        telegram_user_id=7201,
        lottery_id=lottery.id,
        requested_numbers=[4, 2],
    )
    db_session.commit()
    assert order.status == "pending"
    assert order.total_amount_minor == 0
    assert parse_order_numbers(order) == [2, 4]
    assert get_reserved_ticket_numbers(db_session, lottery.id) == {2, 4}

    # User 2 cannot claim reserved number #2 while pending.
    with pytest.raises(TicketAlreadyTakenError):
        issue_free_ticket(
            db_session, telegram_user_id=7202, lottery_id=lottery.id, requested_number=2
        )

    # Exceeding per-user limit (3) across pending + new order is blocked.
    with pytest.raises(TicketLimitReachedError):
        create_reservation_order(
            db_session,
            test_settings,
            telegram_user_id=7201,
            lottery_id=lottery.id,
            requested_numbers=[1, 3],
        )

    # Cancelling order releases [2, 4] back to available.
    cancelled = cancel_reservation_order(
        db_session, telegram_user_id=7201, order_id=order.id
    )
    db_session.commit()
    assert cancelled.status == "cancelled"
    assert get_reserved_ticket_numbers(db_session, lottery.id) == set()

    # Test 10-minute TTL expiry release.
    expiring_order = create_reservation_order(
        db_session,
        test_settings,
        telegram_user_id=7201,
        lottery_id=lottery.id,
        requested_numbers=[1, 2],
    )
    expiring_order.expires_at = utcnow() - timedelta(seconds=1)
    db_session.commit()

    with pytest.raises(LotteryStateError):
        confirm_reservation_order(
            db_session, telegram_user_id=7201, order_id=expiring_order.id
        )
    db_session.commit()
    assert expire_stale_orders(db_session, lottery.id) == 0

    # User 1 creates a valid 3-number order and confirms, then User 2 takes remaining 2 -> manual draw mode!
    order_u1 = create_reservation_order(
        db_session,
        test_settings,
        telegram_user_id=7201,
        lottery_id=lottery.id,
        requested_numbers=[1, 2, 3],
    )
    db_session.commit()
    res_u1 = confirm_reservation_order(
        db_session, telegram_user_id=7201, order_id=order_u1.id
    )
    db_session.commit()
    assert [t.ticket_number for t in res_u1.tickets] == [1, 2, 3]
    assert res_u1.auto_closed is False

    order_u2 = create_reservation_order(
        db_session,
        test_settings,
        telegram_user_id=7202,
        lottery_id=lottery.id,
        requested_numbers=[4, 5],
    )
    db_session.commit()
    res_u2 = confirm_reservation_order(
        db_session, telegram_user_id=7202, order_id=order_u2.id
    )
    db_session.commit()

    # Capacity=5 reached, auto_draw_on_full=False -> closed, draw NOT yet executed!
    assert res_u2.auto_closed is True
    assert res_u2.draw is None
    assert res_u2.lottery.status == "closed"

    # Admin manually triggers the draw.
    draw = trigger_manual_draw(
        db_session, test_settings, actor_telegram_id=1001, lottery_id=lottery.id
    )
    db_session.commit()
    assert draw.eligible_ticket_count == 5
    assert draw.winning_ticket_number in {1, 2, 3, 4, 5}
