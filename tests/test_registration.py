"""Tests for registration, profile lookup, privacy formatting, and safety guards."""

from __future__ import annotations

import pytest
from pydantic import ValidationError as PydanticValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings
from app.database.models import AuditEvent, User
from app.services.exceptions import RegistrationRequiredError
from app.services.lottery import create_lottery
from app.services.registration import (
    format_winner_public_display,
    get_user_profile,
    register_or_update_user,
)
from app.services.tickets import issue_free_ticket


def test_real_money_cannot_be_enabled() -> None:
    with pytest.raises(PydanticValidationError):
        Settings(REAL_MONEY_ENABLED=True, DATABASE_URL="sqlite:///:memory:")


def test_register_and_update_user_by_telegram_id(db_session: Session) -> None:
    user, created = register_or_update_user(
        db_session,
        telegram_user_id=555000111,
        username="alice_eth",
        first_name="Alice",
        last_name="Test",
    )
    db_session.commit()

    assert created is True
    assert user.telegram_user_id == 555000111
    assert user.username == "alice_eth"

    # Re-registering updates metadata without creating a duplicate row.
    updated_user, created_again = register_or_update_user(
        db_session,
        telegram_user_id=555000111,
        username="alice_new",
        first_name="Alice",
        last_name="Updated",
    )
    db_session.commit()

    assert created_again is False
    assert updated_user.id == user.id
    assert updated_user.username == "alice_new"

    events = list(
        db_session.scalars(
            select(AuditEvent).where(AuditEvent.event_type == "user_registered")
        )
    )
    assert len(events) == 1


def test_unregistered_user_cannot_get_ticket(
    db_session: Session, test_settings: Settings
) -> None:
    create_lottery(
        db_session,
        test_settings,
        actor_telegram_id=1001,
        title="Test Lottery",
        prize_description="Demo Badge",
        capacity=5,
        auto_open=True,
    )
    db_session.commit()

    with pytest.raises(RegistrationRequiredError):
        issue_free_ticket(db_session, telegram_user_id=999888777)


def test_profile_and_winner_privacy_formatting(
    db_session: Session, test_settings: Settings
) -> None:
    user_with_name, _ = register_or_update_user(
        db_session,
        telegram_user_id=2001,
        username="public_user",
        first_name="PrivateFirst",
        last_name="PrivateLast",
    )
    user_without_name, _ = register_or_update_user(
        db_session,
        telegram_user_id=2002,
        username=None,
        first_name="SecretName",
        last_name="SecretLast",
    )
    lottery = create_lottery(
        db_session,
        test_settings,
        actor_telegram_id=1001,
        title="Profile Test",
        prize_description="Sticker",
        capacity=10,
        auto_open=True,
    )
    db_session.commit()

    issue_free_ticket(db_session, telegram_user_id=2001, lottery_id=lottery.id)
    db_session.commit()

    profile = get_user_profile(db_session, 2001)
    assert profile is not None
    assert profile.total_tickets == 1
    assert profile.active_tickets == 1

    assert format_winner_public_display(user_with_name) == "@public_user"

    anon_display = format_winner_public_display(user_without_name)
    assert anon_display.startswith("Participant #")
    assert "SecretName" not in anon_display
    assert "2002" not in anon_display
