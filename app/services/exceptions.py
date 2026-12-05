"""Domain exceptions and audit logging helpers."""

from __future__ import annotations

import json
from typing import Any, Optional

from sqlalchemy.orm import Session

from app.database.models import AuditEvent


class DomainError(Exception):
    """Base exception for lottery domain errors."""


class ValidationError(DomainError):
    """Raised when caller input fails validation."""


class RegistrationRequiredError(DomainError):
    """Raised when an unregistered or inactive Telegram user requests restricted actions."""


class AuthorizationError(DomainError):
    """Raised when a non-admin user attempts an administrative operation."""


class NotFoundError(DomainError):
    """Raised when a requested resource does not exist."""


class LotteryStateError(DomainError):
    """Raised when an operation is invalid for the current lottery status."""


class CapacityExhaustedError(DomainError):
    """Raised when a lottery has no remaining ticket capacity."""


class TicketLimitReachedError(DomainError):
    """Raised when a user has reached the per-user ticket limit for a lottery."""


class TicketAlreadyTakenError(DomainError):
    """Raised when a user selects a specific ticket number that is already claimed."""


class PendingPaymentExistsError(DomainError):
    """Raised when a user already has an active pending payment request for a round."""


class DrawAlreadyCompletedError(DomainError):
    """Raised when attempting to draw or alter an already-drawn lottery."""


def record_audit_event(
    session: Session,
    event_type: str,
    *,
    actor_telegram_id: Optional[int] = None,
    actor_type: str = "system",
    lottery_id: Optional[int] = None,
    details: Optional[dict[str, Any]] = None,
) -> AuditEvent:
    """Append an immutable audit event to the current database transaction."""
    event = AuditEvent(
        event_type=event_type,
        actor_telegram_id=actor_telegram_id,
        actor_type=actor_type,
        lottery_id=lottery_id,
        details_json=json.dumps(details, sort_keys=True, default=str) if details else None,
    )
    session.add(event)
    return event
