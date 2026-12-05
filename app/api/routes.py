"""FastAPI routes for health checks, public lottery status, admin ops, and webhook."""

from __future__ import annotations

import json
import logging
import secrets
from datetime import datetime
from typing import Any, Optional, Union

from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.database.connection import check_db_health, get_db_session
from app.database.models import AuditEvent
from app.services.draw import trigger_manual_draw
from app.services.exceptions import (
    AuthorizationError,
    CapacityExhaustedError,
    DomainError,
    DrawAlreadyCompletedError,
    LotteryStateError,
    NotFoundError,
    TicketAlreadyTakenError,
    TicketLimitReachedError,
    ValidationError,
    record_audit_event,
)
from app.services.lottery import (
    build_lottery_status_dict,
    close_lottery,
    create_lottery,
    get_active_lottery,
    get_lottery,
    list_lotteries,
    list_lottery_audit_events,
    open_lottery,
)

logger = logging.getLogger(__name__)

router = APIRouter()


class CreateLotteryRequest(BaseModel):
    """Payload to create a prototype lottery via the admin API."""

    title: str = Field(..., min_length=1, max_length=200)
    prize_description: str = Field(..., min_length=1, max_length=2000)
    capacity: int = Field(default=25, ge=1, le=1_000_000)
    max_tickets_per_user: Optional[int] = Field(default=1, ge=1)
    auto_draw_on_full: bool = True
    auto_open: bool = False


class DrawSummaryResponse(BaseModel):
    draw_id: int
    winning_ticket_number: int
    winner_display: str
    eligible_ticket_count: int
    entries_sha256: str
    algorithm_version: str
    drawn_at: datetime


class LotteryStatusResponse(BaseModel):
    id: int
    title: str
    prize_description: str
    capacity: int
    tickets_assigned: int
    reserved_tickets: int = 0
    remaining_tickets: int
    max_tickets_per_user: Optional[int]
    auto_draw_on_full: bool = True
    status: str
    real_money_enabled: bool
    created_at: datetime
    opened_at: Optional[datetime]
    closed_at: Optional[datetime]
    drawn_at: Optional[datetime]
    draw: Optional[DrawSummaryResponse] = None


def _verify_shared_secret(
    provided: Optional[str],
    expected: Optional[str],
    *,
    header_name: str,
    env_name: str,
) -> None:
    """Validate an incoming secret header with constant-time comparison, failing closed."""
    if not expected:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Endpoint is disabled because {env_name} is not configured.",
        )
    if not provided or not secrets.compare_digest(provided, expected):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Invalid or missing {header_name} header.",
        )


def verify_admin_api_key(
    x_admin_api_key: Optional[str] = Header(default=None, alias="X-Admin-API-Key"),
    settings: Settings = Depends(get_settings),
) -> None:
    """Require a valid X-Admin-API-Key header for administrative API endpoints."""
    _verify_shared_secret(
        x_admin_api_key,
        settings.ADMIN_API_KEY,
        header_name="X-Admin-API-Key",
        env_name="ADMIN_API_KEY",
    )


def _raise_http_from_domain_error(exc: DomainError) -> None:
    if isinstance(exc, NotFoundError):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    if isinstance(exc, AuthorizationError):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    if isinstance(exc, ValidationError):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
        )
    if isinstance(
        exc,
        (
            LotteryStateError,
            CapacityExhaustedError,
            TicketLimitReachedError,
            TicketAlreadyTakenError,
            DrawAlreadyCompletedError,
        ),
    ):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@router.get("/health")
def health_check(
    db: Session = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    """Check service and database health."""
    try:
        check_db_health(db)
    except Exception:
        logger.exception("Health check database query failed")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "status": "degraded",
                "database": "unavailable",
                "real_money_enabled": False,
            },
        )
    return {
        "status": "ok",
        "app": settings.APP_NAME,
        "environment": settings.APP_ENV,
        "database": "connected",
        "bot_mode": settings.BOT_MODE,
        "real_money_enabled": False,
    }


@router.get("/lotteries", response_model=list[LotteryStatusResponse])
def list_lotteries_endpoint(
    limit: int = 20,
    db: Session = Depends(get_db_session),
) -> list[dict[str, Any]]:
    """Return recent prototype lotteries and their public status."""
    safe_limit = max(1, min(limit, 100))
    lotteries = list_lotteries(db, limit=safe_limit)
    return [build_lottery_status_dict(db, lottery) for lottery in lotteries]


@router.get("/lotteries/active", response_model=LotteryStatusResponse)
def get_active_lottery_endpoint(
    db: Session = Depends(get_db_session),
) -> dict[str, Any]:
    """Return the currently open prototype lottery, if any."""
    lottery = get_active_lottery(db)
    if lottery is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No open lottery found.",
        )
    return build_lottery_status_dict(db, lottery)


@router.get("/lotteries/{lottery_id}", response_model=LotteryStatusResponse)
def get_lottery_endpoint(
    lottery_id: int,
    db: Session = Depends(get_db_session),
) -> dict[str, Any]:
    """Return public status and draw summary for a specific lottery."""
    try:
        lottery = get_lottery(db, lottery_id)
    except DomainError as exc:
        _raise_http_from_domain_error(exc)
    return build_lottery_status_dict(db, lottery)


@router.post(
    "/admin/lotteries",
    response_model=LotteryStatusResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(verify_admin_api_key)],
)
def admin_create_lottery_endpoint(
    payload: CreateLotteryRequest,
    db: Session = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    """Create a new prototype lottery (admin API key required)."""
    try:
        lottery = create_lottery(
            db,
            settings,
            actor_telegram_id=None,
            title=payload.title,
            prize_description=payload.prize_description,
            capacity=payload.capacity,
            max_tickets_per_user=payload.max_tickets_per_user,
            auto_draw_on_full=payload.auto_draw_on_full,
            auto_open=payload.auto_open,
            actor_type="api",
        )
        db.commit()
        return build_lottery_status_dict(db, lottery)
    except DomainError as exc:
        db.rollback()
        _raise_http_from_domain_error(exc)


@router.post(
    "/admin/lotteries/{lottery_id}/open",
    response_model=LotteryStatusResponse,
    dependencies=[Depends(verify_admin_api_key)],
)
def admin_open_lottery_endpoint(
    lottery_id: int,
    db: Session = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    """Open a draft lottery for free ticket issuance (admin API key required)."""
    try:
        lottery = open_lottery(
            db,
            settings,
            actor_telegram_id=None,
            lottery_id=lottery_id,
            actor_type="api",
        )
        db.commit()
        return build_lottery_status_dict(db, lottery)
    except DomainError as exc:
        db.rollback()
        _raise_http_from_domain_error(exc)


@router.post(
    "/admin/lotteries/{lottery_id}/close",
    response_model=LotteryStatusResponse,
    dependencies=[Depends(verify_admin_api_key)],
)
def admin_close_lottery_endpoint(
    lottery_id: int,
    db: Session = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    """Close an open lottery (admin API key required)."""
    try:
        lottery = close_lottery(
            db,
            settings,
            actor_telegram_id=None,
            lottery_id=lottery_id,
            actor_type="api",
        )
        db.commit()
        return build_lottery_status_dict(db, lottery)
    except DomainError as exc:
        db.rollback()
        _raise_http_from_domain_error(exc)


@router.post(
    "/admin/lotteries/{lottery_id}/draw",
    response_model=LotteryStatusResponse,
    dependencies=[Depends(verify_admin_api_key)],
)
def admin_draw_lottery_endpoint(
    lottery_id: int,
    db: Session = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    """Trigger an exactly-once draw on a closed, undrawn lottery."""
    try:
        trigger_manual_draw(
            db,
            settings,
            actor_telegram_id=None,
            lottery_id=lottery_id,
            actor_type="api",
        )
        db.commit()
        lottery = get_lottery(db, lottery_id)
        return build_lottery_status_dict(db, lottery)
    except DomainError as exc:
        db.rollback()
        _raise_http_from_domain_error(exc)


@router.get(
    "/admin/lotteries/{lottery_id}/audit",
    dependencies=[Depends(verify_admin_api_key)],
)
def admin_inspect_lottery_audit_endpoint(
    lottery_id: int,
    db: Session = Depends(get_db_session),
) -> dict[str, Any]:
    """Inspect lottery status, draw verification hash, and audit trail."""
    try:
        lottery = get_lottery(db, lottery_id)
    except DomainError as exc:
        _raise_http_from_domain_error(exc)

    status_payload = build_lottery_status_dict(db, lottery)
    events = list_lottery_audit_events(db, lottery_id)
    return {
        "lottery": status_payload,
        "audit_events": [
            {
                "id": ev.id,
                "event_type": ev.event_type,
                "actor_type": ev.actor_type,
                "details": json.loads(ev.details_json) if ev.details_json else None,
                "created_at": ev.created_at,
            }
            for ev in events
        ],
    }


@router.post("/telegram/webhook")
async def telegram_webhook_endpoint(
    request: Request,
    x_telegram_bot_api_secret_token: Optional[str] = Header(
        default=None, alias="X-Telegram-Bot-Api-Secret-Token"
    ),
    settings: Settings = Depends(get_settings),
) -> dict[str, str]:
    """Receive Telegram updates when running in webhook mode."""
    if settings.BOT_MODE != "webhook":
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Webhook endpoint is inactive in current BOT_MODE.",
        )

    if settings.TELEGRAM_WEBHOOK_SECRET:
        if not x_telegram_bot_api_secret_token or not secrets.compare_digest(
            x_telegram_bot_api_secret_token, settings.TELEGRAM_WEBHOOK_SECRET
        ):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Invalid Telegram webhook secret token.",
            )

    ptb_app = getattr(request.app.state, "telegram_app", None)
    if ptb_app is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Telegram bot application is not initialized.",
        )

    from telegram import Update

    payload = await request.json()
    update = Update.de_json(payload, ptb_app.bot)
    await ptb_app.process_update(update)
    return {"status": "ok"}


class SmsForwarderDebugPayload(BaseModel):
    """Diagnostic-only schema matching Android SMS forwarder JSON payloads."""

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    sender: str = Field(..., alias="from", min_length=1, max_length=64)
    text: str = Field(..., min_length=1, max_length=2000)
    sentStamp: Union[int, float, str]
    receivedStamp: Union[int, float, str]
    sim: Optional[str] = Field(default=None, max_length=64)


def verify_sms_debug_secret(
    x_webhook_secret: Optional[str] = Header(default=None, alias="X-Webhook-Secret"),
    settings: Settings = Depends(get_settings),
) -> None:
    """Protect the diagnostic SMS webhook with X-Webhook-Secret."""
    _verify_shared_secret(
        x_webhook_secret,
        settings.SMS_DEBUG_WEBHOOK_SECRET,
        header_name="X-Webhook-Secret",
        env_name="SMS_DEBUG_WEBHOOK_SECRET",
    )


@router.post(
    "/webhooks/sms-debug",
    dependencies=[Depends(verify_sms_debug_secret)],
)
def sms_forwarder_debug_webhook(
    payload: SmsForwarderDebugPayload,
    db: Session = Depends(get_db_session),
) -> dict[str, Any]:
    """Receive and log a diagnostic SMS-forwarder payload without processing payments.

    Strictly non-transactional: does not verify real-money payments or modify orders/tickets.
    """
    sender_clean = payload.sender.strip()
    sender_masked = (
        f"{sender_clean[:4]}***{sender_clean[-2:]}"
        if len(sender_clean) > 6
        else "***"
    )
    details = {
        "sender_masked": sender_masked,
        "text_length": len(payload.text),
        "text_preview": payload.text[:120],
        "sentStamp": payload.sentStamp,
        "receivedStamp": payload.receivedStamp,
        "sim": payload.sim,
        "payment_processing_enabled": False,
        "real_payment_verified": False,
    }
    event = record_audit_event(
        db,
        "sms_debug_received",
        actor_type="webhook_debug",
        details=details,
    )
    db.commit()
    db.refresh(event)
    logger.info(
        "Diagnostic SMS forwarder payload received (non-transactional)",
        extra={
            "structured": {
                "audit_event_id": event.id,
                "sim": payload.sim,
                "text_length": len(payload.text),
            }
        },
    )
    return {
        "status": "received_diagnostic_only",
        "payment_processing_enabled": False,
        "real_payment_verified": False,
        "orders_modified": False,
        "audit_event_id": event.id,
        "received_fields": {
            "from": sender_masked,
            "text_length": len(payload.text),
            "sentStamp": payload.sentStamp,
            "receivedStamp": payload.receivedStamp,
            "sim": payload.sim,
        },
    }


@router.get(
    "/admin/sms-debug-events",
    dependencies=[Depends(verify_admin_api_key)],
)
def admin_list_sms_debug_events(
    limit: int = 20,
    db: Session = Depends(get_db_session),
) -> dict[str, Any]:
    """List recent diagnostic SMS forwarder payloads (admin API key required)."""
    safe_limit = max(1, min(limit, 100))
    events = list(
        db.scalars(
            select(AuditEvent)
            .where(AuditEvent.event_type == "sms_debug_received")
            .order_by(AuditEvent.id.desc())
            .limit(safe_limit)
        )
    )
    return {
        "events": [
            {
                "id": ev.id,
                "details": json.loads(ev.details_json) if ev.details_json else None,
                "created_at": ev.created_at,
            }
            for ev in events
        ]
    }
