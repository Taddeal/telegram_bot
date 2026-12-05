"""Tests for lottery management, ticket issuance, limits, and admin authorization."""

from __future__ import annotations

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings
from app.database.models import AuditEvent, Lottery, User
from app.services.exceptions import (
    AuthorizationError,
    LotteryStateError,
    TicketAlreadyTakenError,
    TicketLimitReachedError,
    ValidationError,
)
from app.services.lottery import (
    close_lottery,
    create_lottery,
    ensure_demo_lottery,
    open_lottery,
)
from app.services.registration import register_or_update_user
from app.services.tickets import issue_free_ticket


def test_seed_demo_lottery_is_idempotent(
    db_session: Session, test_settings: Settings
) -> None:
    first = ensure_demo_lottery(db_session, test_settings)
    db_session.commit()
    assert first is not None
    assert first.capacity == 100
    assert first.status == "open"

    second = ensure_demo_lottery(db_session, test_settings)
    db_session.commit()
    assert second is None

    all_lotteries = list(db_session.scalars(select(Lottery)))
    assert len(all_lotteries) == 1


def test_unauthorized_admin_actions_are_blocked_and_audited(
    db_session: Session, test_settings: Settings
) -> None:
    # Even if a regular user sets username="admin", numeric ID must be checked.
    register_or_update_user(
        db_session, telegram_user_id=9001, username="admin", first_name="Fake"
    )
    db_session.commit()

    with pytest.raises(AuthorizationError):
        create_lottery(
            db_session,
            test_settings,
            actor_telegram_id=9001,
            title="Unauthorized",
            prize_description="None",
            capacity=10,
        )

    lottery = create_lottery(
        db_session,
        test_settings,
        actor_telegram_id=1001,
        title="Valid Draft",
        prize_description="Demo Prize",
        capacity=10,
    )
    db_session.commit()

    with pytest.raises(AuthorizationError):
        open_lottery(db_session, test_settings, actor_telegram_id=9001, lottery_id=lottery.id)

    with pytest.raises(AuthorizationError):
        close_lottery(db_session, test_settings, actor_telegram_id=9001, lottery_id=lottery.id)

    unauthorized_events = list(
        db_session.scalars(
            select(AuditEvent).where(AuditEvent.event_type == "unauthorized_admin_attempt")
        )
    )
    assert len(unauthorized_events) == 3


def test_sequential_tickets_and_per_user_limit(
    db_session: Session, test_settings: Settings
) -> None:
    lottery = create_lottery(
        db_session,
        test_settings,
        actor_telegram_id=1001,
        title="Limit Lottery",
        prize_description="Test Trophy",
        capacity=5,
        max_tickets_per_user=2,
        auto_open=False,
    )
    register_or_update_user(db_session, telegram_user_id=3001, username="u1")
    register_or_update_user(db_session, telegram_user_id=3002, username="u2")
    db_session.commit()

    # Draft lottery cannot issue tickets.
    with pytest.raises(LotteryStateError):
        issue_free_ticket(db_session, telegram_user_id=3001, lottery_id=lottery.id)

    open_lottery(db_session, test_settings, actor_telegram_id=1001, lottery_id=lottery.id)
    db_session.commit()

    res1 = issue_free_ticket(db_session, telegram_user_id=3001, lottery_id=lottery.id)
    db_session.commit()
    res2 = issue_free_ticket(db_session, telegram_user_id=3001, lottery_id=lottery.id)
    db_session.commit()
    assert res1.ticket.ticket_number == 1
    assert res2.ticket.ticket_number == 2

    # 3rd ticket for same user exceeds max_tickets_per_user=2.
    with pytest.raises(TicketLimitReachedError):
        issue_free_ticket(db_session, telegram_user_id=3001, lottery_id=lottery.id)

    # Another user gets sequential ticket #3.
    res3 = issue_free_ticket(db_session, telegram_user_id=3002, lottery_id=lottery.id)
    db_session.commit()
    assert res3.ticket.ticket_number == 3


def test_user_picked_number_and_collision_handling(
    db_session: Session, test_settings: Settings
) -> None:
    lottery = create_lottery(
        db_session,
        test_settings,
        actor_telegram_id=1001,
        title="25-Number Board",
        prize_description="Demo Badge",
        capacity=25,
        max_tickets_per_user=2,
        auto_open=True,
    )
    register_or_update_user(db_session, telegram_user_id=3101, username="picker1")
    register_or_update_user(db_session, telegram_user_id=3102, username="picker2")
    db_session.commit()

    # Out-of-range number is rejected.
    with pytest.raises(ValidationError):
        issue_free_ticket(
            db_session,
            telegram_user_id=3101,
            lottery_id=lottery.id,
            requested_number=26,
        )

    # User 1 picks #17 and #1.
    r1 = issue_free_ticket(
        db_session,
        telegram_user_id=3101,
        lottery_id=lottery.id,
        requested_number=17,
    )
    db_session.commit()
    assert r1.ticket.ticket_number == 17

    # User 2 cannot claim already-acquired #17.
    with pytest.raises(TicketAlreadyTakenError):
        issue_free_ticket(
            db_session,
            telegram_user_id=3102,
            lottery_id=lottery.id,
            requested_number=17,
        )

    # Auto-pick skips taken #17 and assigns #1 first, then #2.
    r2 = issue_free_ticket(db_session, telegram_user_id=3102, lottery_id=lottery.id)
    db_session.commit()
    assert r2.ticket.ticket_number == 1

    r3 = issue_free_ticket(db_session, telegram_user_id=3101, lottery_id=lottery.id)
    db_session.commit()
    assert r3.ticket.ticket_number == 2
