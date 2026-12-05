"""Tests for auto-closure, SHA-256 frozen draws, exactly-once execution, and concurrency."""

from __future__ import annotations

import hashlib
import json
import os
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.database.connection import create_db_engine, create_session_factory, init_db
from app.database.models import Draw, Lottery, Ticket
from app.services.draw import (
    DRAW_ALGORITHM_VERSION,
    execute_draw_locked,
    trigger_manual_draw,
)
from app.services.exceptions import (
    CapacityExhaustedError,
    DrawAlreadyCompletedError,
    LotteryStateError,
    TicketAlreadyTakenError,
)
from app.services.lottery import create_lottery, open_lottery
from app.services.registration import register_or_update_user
from app.services.tickets import issue_free_ticket


def test_auto_close_and_exactly_once_draw_with_sha256_proof(
    db_session: Session, test_settings: Settings
) -> None:
    lottery = create_lottery(
        db_session,
        test_settings,
        actor_telegram_id=1001,
        title="Auto Draw Lottery",
        prize_description="Prototype Medal",
        capacity=3,
        max_tickets_per_user=1,
        auto_open=True,
    )
    for uid in (4001, 4002, 4003, 4004):
        register_or_update_user(db_session, telegram_user_id=uid, username=f"user{uid}")
    db_session.commit()

    r1 = issue_free_ticket(db_session, telegram_user_id=4001, lottery_id=lottery.id)
    db_session.commit()
    r2 = issue_free_ticket(db_session, telegram_user_id=4002, lottery_id=lottery.id)
    db_session.commit()
    assert r1.auto_closed is False
    assert r2.auto_closed is False

    # 3rd ticket fills capacity=3 -> atomically closes and executes draw.
    r3 = issue_free_ticket(db_session, telegram_user_id=4003, lottery_id=lottery.id)
    db_session.commit()
    assert r3.auto_closed is True
    assert r3.draw is not None
    assert r3.lottery.status == "drawn"
    assert r3.lottery.closed_at is not None
    assert r3.lottery.drawn_at is not None

    # Verify SHA-256 hash matches canonical frozen entry list.
    draw = r3.draw
    assert draw.eligible_ticket_count == 3
    assert draw.algorithm_version == DRAW_ALGORITHM_VERSION
    expected_sha = hashlib.sha256(draw.frozen_entries_json.encode("utf-8")).hexdigest()
    assert draw.entries_sha256 == expected_sha
    frozen_entries = json.loads(draw.frozen_entries_json)
    assert [e["ticket_number"] for e in frozen_entries] == [1, 2, 3]
    assert draw.winning_ticket_id in {e["ticket_id"] for e in frozen_entries}

    # Additional entry after closure is rejected.
    with pytest.raises((LotteryStateError, CapacityExhaustedError)):
        issue_free_ticket(db_session, telegram_user_id=4004, lottery_id=lottery.id)

    # Admin cannot rerun a completed draw or reopen a drawn lottery.
    with pytest.raises(DrawAlreadyCompletedError):
        trigger_manual_draw(
            db_session, test_settings, actor_telegram_id=1001, lottery_id=lottery.id
        )
    with pytest.raises(DrawAlreadyCompletedError):
        open_lottery(
            db_session, test_settings, actor_telegram_id=1001, lottery_id=lottery.id
        )
    with pytest.raises(DrawAlreadyCompletedError):
        refreshed_lottery = db_session.get(Lottery, lottery.id)
        assert refreshed_lottery is not None
        execute_draw_locked(db_session, refreshed_lottery)

    draws = list(db_session.scalars(select(Draw).where(Draw.lottery_id == lottery.id)))
    assert len(draws) == 1


def _run_concurrent_issuance_test(
    session_factory: sessionmaker[Session], settings: Settings
) -> None:
    setup_session = session_factory()
    try:
        lottery = create_lottery(
            setup_session,
            settings,
            actor_telegram_id=1001,
            title="Concurrency Test Lottery",
            prize_description="Concurrency Prize",
            capacity=5,
            max_tickets_per_user=1,
            auto_open=True,
        )
        user_ids = [5000 + i for i in range(15)]
        for uid in user_ids:
            register_or_update_user(
                setup_session, telegram_user_id=uid, username=f"conc_{uid}"
            )
        setup_session.commit()
        lottery_id = lottery.id
    finally:
        setup_session.close()

    def worker(tg_id: int) -> str:
        session = session_factory()
        try:
            res = issue_free_ticket(session, telegram_user_id=tg_id, lottery_id=lottery_id)
            session.commit()
            return f"ok:{res.ticket.ticket_number}:{res.auto_closed}"
        except (LotteryStateError, CapacityExhaustedError):
            session.rollback()
            return "rejected"
        finally:
            session.close()

    with ThreadPoolExecutor(max_workers=10) as pool:
        outcomes = list(pool.map(worker, user_ids))

    successes = [o for o in outcomes if o.startswith("ok:")]
    rejections = [o for o in outcomes if o == "rejected"]

    assert len(successes) == 5
    assert len(rejections) == 10
    assert sum(1 for s in successes if s.endswith(":True")) == 1

    verify_session = session_factory()
    try:
        final_lottery = verify_session.get(Lottery, lottery_id)
        assert final_lottery is not None
        assert final_lottery.tickets_assigned == 5
        assert final_lottery.status == "drawn"

        tickets = list(
            verify_session.scalars(
                select(Ticket)
                .where(Ticket.lottery_id == lottery_id)
                .order_by(Ticket.ticket_number.asc())
            )
        )
        assert [t.ticket_number for t in tickets] == [1, 2, 3, 4, 5]

        draws = list(
            verify_session.scalars(select(Draw).where(Draw.lottery_id == lottery_id))
        )
        assert len(draws) == 1
    finally:
        verify_session.close()


def test_concurrent_ticket_issuance_sqlite(
    db_session_factory: sessionmaker[Session], test_settings: Settings
) -> None:
    _run_concurrent_issuance_test(db_session_factory, test_settings)


def test_concurrent_same_number_pick_only_one_wins(
    db_session_factory: sessionmaker[Session], test_settings: Settings
) -> None:
    setup_session = db_session_factory()
    try:
        lottery = create_lottery(
            setup_session,
            test_settings,
            actor_telegram_id=1001,
            title="Same Number Race",
            prize_description="Demo",
            capacity=25,
            max_tickets_per_user=1,
            auto_open=True,
        )
        user_ids = [6000 + i for i in range(10)]
        for uid in user_ids:
            register_or_update_user(
                setup_session, telegram_user_id=uid, username=f"race_{uid}"
            )
        setup_session.commit()
        lottery_id = lottery.id
    finally:
        setup_session.close()

    def pick_seven(tg_id: int) -> str:
        session = db_session_factory()
        try:
            res = issue_free_ticket(
                session,
                telegram_user_id=tg_id,
                lottery_id=lottery_id,
                requested_number=7,
            )
            session.commit()
            return f"ok:{res.ticket.ticket_number}"
        except TicketAlreadyTakenError:
            session.rollback()
            return "taken"
        finally:
            session.close()

    with ThreadPoolExecutor(max_workers=8) as pool:
        outcomes = list(pool.map(pick_seven, user_ids))

    assert outcomes.count("ok:7") == 1
    assert outcomes.count("taken") == 9


@pytest.mark.skipif(
    not os.getenv("TEST_POSTGRES_URL"),
    reason="TEST_POSTGRES_URL is not configured in this environment",
)
def test_concurrent_ticket_issuance_postgresql() -> None:
    pg_url = os.environ["TEST_POSTGRES_URL"]
    pg_settings = Settings(
        DATABASE_URL=pg_url,
        ADMIN_IDS=[1001],
        BOT_MODE="disabled",
        SEED_DEMO_LOTTERY=False,
    )
    engine = create_db_engine(pg_settings.DATABASE_URL)
    init_db(engine)
    factory = create_session_factory(engine)
    try:
        _run_concurrent_issuance_test(factory, pg_settings)
    finally:
        engine.dispose()
