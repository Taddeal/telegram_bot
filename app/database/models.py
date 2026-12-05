"""SQLAlchemy 2.x ORM models for users, lotteries, orders, tickets, draws, and audit events."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def utcnow() -> datetime:
    """Return timezone-aware UTC timestamp."""
    return datetime.now(timezone.utc)


PK_INT = BigInteger().with_variant(Integer, "sqlite")


class Base(DeclarativeBase):
    """Declarative base for all ORM models."""


class User(Base):
    """Registered Telegram user identified strictly by numeric Telegram user ID."""

    __tablename__ = "users"

    id: Mapped[int] = mapped_column(PK_INT, primary_key=True, autoincrement=True)
    telegram_user_id: Mapped[int] = mapped_column(
        BigInteger, unique=True, nullable=False, index=True
    )
    username: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    first_name: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    last_name: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    phone_number: Mapped[Optional[str]] = mapped_column(
        String(32), nullable=True, index=True
    )
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    registered_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False
    )

    tickets: Mapped[list["Ticket"]] = relationship(back_populates="user")
    orders: Mapped[list["LotteryOrder"]] = relationship(back_populates="user")
    payment_requests: Mapped[list["PaymentRequest"]] = relationship(back_populates="user")


class Lottery(Base):
    """Non-monetary prototype lottery configuration and lifecycle state."""

    __tablename__ = "lotteries"
    __table_args__ = (
        CheckConstraint("capacity > 0", name="ck_lottery_capacity_positive"),
        CheckConstraint("tickets_assigned >= 0", name="ck_lottery_assigned_non_negative"),
        CheckConstraint(
            "tickets_assigned <= capacity", name="ck_lottery_assigned_lte_capacity"
        ),
        CheckConstraint(
            "max_tickets_per_user IS NULL OR max_tickets_per_user > 0",
            name="ck_lottery_max_tickets_per_user_positive",
        ),
        CheckConstraint(
            "status IN ('draft', 'open', 'closed', 'drawn', 'cancelled')",
            name="ck_lottery_status_valid",
        ),
    )

    id: Mapped[int] = mapped_column(PK_INT, primary_key=True, autoincrement=True)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    prize_description: Mapped[str] = mapped_column(Text, nullable=False)
    capacity: Mapped[int] = mapped_column(Integer, nullable=False, default=25)
    tickets_assigned: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    max_tickets_per_user: Mapped[Optional[int]] = mapped_column(
        Integer, nullable=True, default=1
    )
    auto_draw_on_full: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True
    )
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default="draft", index=True
    )
    created_by_telegram_id: Mapped[Optional[int]] = mapped_column(
        BigInteger, nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )
    opened_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    closed_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    drawn_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    tickets: Mapped[list["Ticket"]] = relationship(back_populates="lottery")
    orders: Mapped[list["LotteryOrder"]] = relationship(back_populates="lottery")
    draw: Mapped[Optional["Draw"]] = relationship(
        back_populates="lottery", uselist=False
    )


class LotteryOrder(Base):
    """Multi-number reservation order with TTL expiry and cancel support (non-monetary)."""

    __tablename__ = "lottery_orders"
    __table_args__ = (
        CheckConstraint("ticket_count > 0", name="ck_order_ticket_count_positive"),
        CheckConstraint("unit_amount_minor >= 0", name="ck_order_unit_non_negative"),
        CheckConstraint("total_amount_minor >= 0", name="ck_order_total_non_negative"),
        CheckConstraint(
            "status IN ('pending', 'confirmed', 'cancelled', 'expired')",
            name="ck_order_status_valid",
        ),
        Index("ix_orders_lottery_user_status", "lottery_id", "user_id", "status"),
    )

    id: Mapped[int] = mapped_column(PK_INT, primary_key=True, autoincrement=True)
    order_code: Mapped[str] = mapped_column(
        String(32), unique=True, nullable=False, index=True
    )
    lottery_id: Mapped[int] = mapped_column(
        PK_INT, ForeignKey("lotteries.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    user_id: Mapped[int] = mapped_column(
        PK_INT, ForeignKey("users.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    selected_numbers_json: Mapped[str] = mapped_column(Text, nullable=False)
    ticket_count: Mapped[int] = mapped_column(Integer, nullable=False)
    unit_amount_minor: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    total_amount_minor: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default="pending", index=True
    )
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, index=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )
    confirmed_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    cancelled_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    lottery: Mapped["Lottery"] = relationship(back_populates="orders")
    user: Mapped["User"] = relationship(back_populates="orders")


class Ticket(Base):
    """Free prototype lottery ticket with unique number per lottery."""

    __tablename__ = "tickets"
    __table_args__ = (
        UniqueConstraint(
            "lottery_id", "ticket_number", name="uq_ticket_lottery_number"
        ),
        CheckConstraint("ticket_number > 0", name="ck_ticket_number_positive"),
        CheckConstraint("status IN ('active', 'void')", name="ck_ticket_status_valid"),
        Index("ix_tickets_lottery_user", "lottery_id", "user_id"),
    )

    id: Mapped[int] = mapped_column(PK_INT, primary_key=True, autoincrement=True)
    lottery_id: Mapped[int] = mapped_column(
        PK_INT, ForeignKey("lotteries.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    user_id: Mapped[int] = mapped_column(
        PK_INT, ForeignKey("users.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    order_id: Mapped[Optional[int]] = mapped_column(
        PK_INT,
        ForeignKey("lottery_orders.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    ticket_number: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="active")
    issued_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )

    lottery: Mapped["Lottery"] = relationship(back_populates="tickets")
    user: Mapped["User"] = relationship(back_populates="tickets")


class PaymentRequest(Base):
    """Manual screenshot payment selection tracked until admin approval."""

    __tablename__ = "payment_requests"
    __table_args__ = (
        CheckConstraint("ticket_number > 0", name="ck_payment_req_ticket_number_positive"),
        CheckConstraint(
            "status IN ('awaiting_screenshot', 'pending_approval', 'approved', 'rejected', 'cancelled')",
            name="ck_payment_req_status_valid",
        ),
        Index("ix_payment_requests_lottery_user_status", "lottery_id", "user_id", "status"),
    )

    id: Mapped[int] = mapped_column(PK_INT, primary_key=True, autoincrement=True)
    lottery_id: Mapped[int] = mapped_column(
        PK_INT, ForeignKey("lotteries.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    user_id: Mapped[int] = mapped_column(
        PK_INT, ForeignKey("users.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    ticket_number: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="awaiting_screenshot", index=True
    )
    screenshot_file_id: Mapped[Optional[str]] = mapped_column(String(256), nullable=True)
    screenshot_file_type: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    screenshot_caption: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    screenshot_submitted_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    ticket_id: Mapped[Optional[int]] = mapped_column(
        PK_INT, ForeignKey("tickets.id", ondelete="SET NULL"), nullable=True
    )
    reviewed_by_telegram_id: Mapped[Optional[int]] = mapped_column(
        BigInteger, nullable=True
    )
    review_note: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    reviewed_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )

    user: Mapped["User"] = relationship(back_populates="payment_requests")


class Draw(Base):
    """Immutable record of an exactly-once cryptographically secure lottery draw."""

    __tablename__ = "draws"
    __table_args__ = (
        CheckConstraint(
            "eligible_ticket_count > 0", name="ck_draw_eligible_count_positive"
        ),
    )

    id: Mapped[int] = mapped_column(PK_INT, primary_key=True, autoincrement=True)
    lottery_id: Mapped[int] = mapped_column(
        PK_INT,
        ForeignKey("lotteries.id", ondelete="RESTRICT"),
        unique=True,
        nullable=False,
        index=True,
    )
    winning_ticket_id: Mapped[int] = mapped_column(
        PK_INT,
        ForeignKey("tickets.id", ondelete="RESTRICT"),
        unique=True,
        nullable=False,
    )
    winning_ticket_number: Mapped[int] = mapped_column(Integer, nullable=False)
    winner_user_id: Mapped[int] = mapped_column(
        PK_INT, ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    eligible_ticket_count: Mapped[int] = mapped_column(Integer, nullable=False)
    frozen_entries_json: Mapped[str] = mapped_column(Text, nullable=False)
    entries_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    algorithm_version: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        default="secrets.choice-v1-sha256-canonical-json",
    )
    announcement_sent: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False
    )
    announcement_sent_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    drawn_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )

    lottery: Mapped["Lottery"] = relationship(back_populates="draw")
    winning_ticket: Mapped["Ticket"] = relationship(foreign_keys=[winning_ticket_id])
    winner_user: Mapped["User"] = relationship(foreign_keys=[winner_user_id])


class AuditEvent(Base):
    """Append-only audit trail for registrations, tickets, orders, admin actions, and draws."""

    __tablename__ = "audit_events"

    id: Mapped[int] = mapped_column(PK_INT, primary_key=True, autoincrement=True)
    event_type: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    actor_telegram_id: Mapped[Optional[int]] = mapped_column(
        BigInteger, nullable=True, index=True
    )
    actor_type: Mapped[str] = mapped_column(String(32), nullable=False, default="system")
    lottery_id: Mapped[Optional[int]] = mapped_column(
        PK_INT,
        ForeignKey("lotteries.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    details_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False, index=True
    )
