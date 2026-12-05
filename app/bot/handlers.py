"""Telegram bot command, menu, grid, phone verification, order, payment review, and admin handlers."""

from __future__ import annotations

import logging
from typing import Optional

from sqlalchemy.orm import Session, sessionmaker
from telegram import InlineKeyboardMarkup, Update
from telegram.error import TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from app.bot.keyboards import (
    BTN_BACK_TO_MENU,
    BTN_GET_TICKET,
    BTN_HELP,
    BTN_MY_TICKETS,
    BTN_REGISTER,
    BTN_VIEW_LOTTERY,
    admin_payment_review_keyboard,
    lottery_inline_keyboard,
    main_menu_keyboard,
    number_grid_inline_keyboard,
    order_action_keyboard,
    payment_cancel_keyboard,
    phone_share_keyboard,
)
from app.config import Settings
from app.database.connection import session_scope
from app.database.models import Draw, Lottery, LotteryOrder, User
from app.services.draw import mark_draw_announced, trigger_manual_draw
from app.services.exceptions import (
    AuthorizationError,
    CapacityExhaustedError,
    DomainError,
    DrawAlreadyCompletedError,
    LotteryStateError,
    NotFoundError,
    PendingPaymentExistsError,
    RegistrationRequiredError,
    TicketAlreadyTakenError,
    TicketLimitReachedError,
    ValidationError,
)
from app.services.lottery import (
    build_lottery_status_dict,
    close_lottery,
    create_lottery,
    get_active_lottery,
    get_latest_lottery,
    get_lottery,
    list_lotteries,
    list_lottery_audit_events,
    open_lottery,
    require_admin,
)
from app.services.orders import (
    cancel_reservation_order,
    confirm_reservation_order,
    create_reservation_order,
    ensure_utc,
    get_reserved_ticket_numbers,
    parse_order_numbers,
)
from app.services.payments import (
    approve_payment_request,
    cancel_payment_request,
    create_payment_request,
    get_user_active_payment_requests,
    list_pending_approval_requests,
    reject_payment_request,
    submit_payment_screenshot,
)
from app.services.registration import (
    format_winner_public_display,
    get_user_profile,
    mask_phone_number,
    register_or_update_user,
    update_user_phone,
)
from app.services.tickets import (
    get_participant_telegram_ids,
    get_taken_ticket_numbers,
    get_user_tickets,
)

logger = logging.getLogger(__name__)

NON_MONETARY_NOTICE = (
    "Prototype Notice: Real-money automated payment processing is disabled "
    "(`REAL_MONEY_ENABLED=false`)."
)


def _get_deps(context: ContextTypes.DEFAULT_TYPE) -> tuple[Settings, sessionmaker[Session]]:
    settings: Settings = context.application.bot_data["settings"]
    session_factory: sessionmaker[Session] = context.application.bot_data["session_factory"]
    return settings, session_factory


def _get_user_cart(context: ContextTypes.DEFAULT_TYPE, lottery_id: int) -> set[int]:
    user_data = getattr(context, "user_data", None)
    if user_data is None:
        return set()
    carts: dict[int, set[int]] = user_data.setdefault("carts", {})
    return carts.setdefault(lottery_id, set())


def _format_ticket_number(number: int) -> str:
    return f"#{number:03d}"


def _format_lottery_message(
    status_data: dict,
    *,
    include_grid_legend: bool = False,
    multi_select: bool = False,
    selected_numbers: Optional[set[int]] = None,
) -> str:
    draw_mode_label = (
        "AUTO on full"
        if status_data.get("auto_draw_on_full", True)
        else "MANUAL (Admin /admin_draw)"
    )
    lines = [
        f"Lottery #{status_data['id']}: {status_data['title']}",
        f"Status: {status_data['status'].upper()}",
        f"Prize: {status_data['prize_description']}",
        f"Capacity: {status_data['tickets_assigned']} / {status_data['capacity']} assigned"
        + (
            f" ({status_data.get('reserved_tickets', 0)} reserved)"
            if status_data.get("reserved_tickets", 0) > 0
            else ""
        ),
        f"Remaining Available: {status_data['remaining_tickets']}",
        f"Draw Mode: {draw_mode_label}",
    ]
    limit = status_data.get("max_tickets_per_user")
    lines.append(
        f"Per-User Ticket Limit: {limit if limit is not None else 'Unlimited (up to capacity)'}"
    )

    if include_grid_legend and status_data["status"] == "open":
        if multi_select:
            picked_list = (
                ", ".join(_format_ticket_number(n) for n in sorted(selected_numbers))
                if selected_numbers
                else "(none yet)"
            )
            lines.extend(
                [
                    "",
                    "Multi-Select Order Mode:",
                    f"Selected: {picked_list}",
                    "Tap 🟢 numbers to select/unselect (☑️), then tap 'Create Order'.",
                ]
            )
        else:
            lines.extend(
                [
                    "",
                    "Pick any available number below (or tap 'Multi-Select'):",
                    "🟢 = Available | 🟡 = Reserved (10m) | 🔴 = Acquired",
                ]
            )

    draw = status_data.get("draw")
    if draw:
        lines.extend(
            [
                "",
                "--- Draw Result ---",
                f"Winning Ticket: {_format_ticket_number(draw['winning_ticket_number'])}",
                f"Winner: {draw['winner_display']}",
                f"Eligible Entries: {draw['eligible_ticket_count']}",
                f"Algorithm: {draw['algorithm_version']}",
                f"Entries SHA-256: {draw['entries_sha256']}",
            ]
        )

    return "\n".join(lines)


def _build_board_view(
    session: Session,
    lottery: Lottery,
    *,
    page: int = 0,
    multi_select: bool = False,
    selected_numbers: Optional[set[int]] = None,
) -> tuple[str, InlineKeyboardMarkup]:
    status_data = build_lottery_status_dict(session, lottery)
    if lottery.status == "open":
        taken = get_taken_ticket_numbers(session, lottery.id)
        reserved = get_reserved_ticket_numbers(session, lottery.id)
        selected = (selected_numbers or set()) - taken - reserved
        markup = number_grid_inline_keyboard(
            lottery.id,
            lottery.capacity,
            taken,
            reserved_numbers=reserved,
            selected_numbers=selected,
            multi_select=multi_select,
            page=page,
        )
        text = _format_lottery_message(
            status_data,
            include_grid_legend=True,
            multi_select=multi_select,
            selected_numbers=selected,
        )
    else:
        markup = lottery_inline_keyboard(lottery.id, is_open=False, page=page)
        text = _format_lottery_message(status_data, include_grid_legend=False)
    return text, markup


def _format_payment_instructions(lottery: Lottery, ticket_number: int) -> str:
    return "\n".join(
        [
            f"Number Selected: {_format_ticket_number(ticket_number)}",
            f"Lottery #{lottery.id}: {lottery.title}",
            "",
            "Payment Methods:",
            "CBE:10000000000",
            "TELEBIRR :0912705422",
            "",
            "Please send the screenshot of your payment in this chat for admin verification.",
            "Your number stays green until admin approves.",
        ]
    )


def _format_order_card(order: LotteryOrder, lottery: Lottery, expiry_minutes: int) -> str:
    numbers = parse_order_numbers(order)
    num_list = ", ".join(_format_ticket_number(n) for n in numbers)
    exp_str = ensure_utc(order.expires_at).strftime("%Y-%m-%d %H:%M UTC")
    return "\n".join(
        [
            f"Reservation Order: {order.order_code}",
            f"Lottery #{lottery.id}: {lottery.title}",
            f"Selected Numbers ({order.ticket_count}): {num_list}",
            "Prototype Cost: 0 (Free Non-Monetary Reservation)",
            f"Hold Expires: {exp_str} ({expiry_minutes} min window)",
            "",
            "Tap 'Confirm Free Order' to claim these tickets, or 'Cancel Order' to release them.",
            "",
            NON_MONETARY_NOTICE,
        ]
    )


def _format_announcement_message(
    lottery: Lottery, draw: Draw, winner_display: str
) -> str:
    return "\n".join(
        [
            "LOTTERY DRAW COMPLETED!",
            f"Lottery #{lottery.id}: {lottery.title}",
            f"Prize: {lottery.prize_description}",
            f"Winning Ticket: {_format_ticket_number(draw.winning_ticket_number)}",
            f"Winner: {winner_display}",
            f"Total Eligible Entries: {draw.eligible_ticket_count}",
            f"Algorithm: {draw.algorithm_version}",
            f"Verification SHA-256: {draw.entries_sha256}",
        ]
    )


async def announce_draw_results(
    context: ContextTypes.DEFAULT_TYPE,
    *,
    lottery_id: int,
    origin_chat_id: Optional[int] = None,
) -> None:
    """Announce a completed draw in the triggering chat, participant DMs, and configured channel."""
    settings, session_factory = _get_deps(context)

    with session_scope(session_factory) as session:
        lottery = get_lottery(session, lottery_id)
        status_data = build_lottery_status_dict(session, lottery)
        draw_summary = status_data.get("draw")
        if not draw_summary or lottery.draw is None:
            return
        draw = lottery.draw
        winner = session.get(User, draw.winner_user_id)
        winner_display = (
            format_winner_public_display(winner)
            if winner is not None
            else draw_summary["winner_display"]
        )
        announcement_text = _format_announcement_message(lottery, draw, winner_display)
        participant_ids = get_participant_telegram_ids(session, lottery_id)
        draw_id = draw.id

    if origin_chat_id is not None:
        try:
            await context.bot.send_message(chat_id=origin_chat_id, text=announcement_text)
        except TelegramError:
            logger.warning(
                "Failed to send draw announcement to origin chat",
                extra={"structured": {"lottery_id": lottery_id, "chat_id": origin_chat_id}},
            )

    if settings.TELEGRAM_ANNOUNCEMENT_CHANNEL_ID:
        try:
            await context.bot.send_message(
                chat_id=settings.TELEGRAM_ANNOUNCEMENT_CHANNEL_ID,
                text=announcement_text,
            )
        except TelegramError:
            logger.warning(
                "Failed to post draw announcement to configured channel",
                extra={"structured": {"lottery_id": lottery_id}},
            )

    for participant_tg_id in participant_ids:
        if origin_chat_id is not None and participant_tg_id == origin_chat_id:
            continue
        try:
            await context.bot.send_message(
                chat_id=participant_tg_id, text=announcement_text
            )
        except TelegramError:
            logger.info(
                "Could not DM draw announcement to participant",
                extra={"structured": {"lottery_id": lottery_id}},
            )

    with session_scope(session_factory) as session:
        mark_draw_announced(session, draw_id)


async def _notify_post_closure(
    context: ContextTypes.DEFAULT_TYPE,
    *,
    lottery_id: int,
    auto_closed: bool,
    draw_completed: bool,
    origin_chat_id: Optional[int],
) -> None:
    if not auto_closed:
        return
    if draw_completed:
        await announce_draw_results(
            context, lottery_id=lottery_id, origin_chat_id=origin_chat_id
        )
    elif origin_chat_id is not None:
        try:
            await context.bot.send_message(
                chat_id=origin_chat_id,
                text=(
                    f"Lottery #{lottery_id} is now FULL and CLOSED!\n"
                    "Draw Mode is MANUAL: waiting for an admin to run /admin_draw."
                ),
            )
        except TelegramError:
            pass


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /start: register user if needed, show menu, and display 1-25 number grid."""
    if not update.effective_message:
        return
    _, session_factory = _get_deps(context)

    with session_scope(session_factory) as session:
        if update.effective_user:
            tg_user = update.effective_user
            register_or_update_user(
                session,
                telegram_user_id=tg_user.id,
                username=tg_user.username,
                first_name=tg_user.first_name,
                last_name=tg_user.last_name,
            )
        lottery = get_active_lottery(session) or get_latest_lottery(session)
        board_view = _build_board_view(session, lottery, page=0) if lottery else None

    welcome = "\n".join(
        [
            "Welcome to the Telegram Lottery Bot!",
            "",
            "1. Pick an available green number from the board below (or use Multi-Select).",
            "2. Optional: link your phone line with /phone.",
        ]
    )
    await update.effective_message.reply_text(
        welcome, reply_markup=main_menu_keyboard()
    )

    if board_view is not None:
        board_text, board_markup = board_view
        await update.effective_message.reply_text(board_text, reply_markup=board_markup)


async def register_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /register and Register button using verified Telegram user ID."""
    if not update.effective_user or not update.effective_message:
        return
    _, session_factory = _get_deps(context)
    tg_user = update.effective_user

    with session_scope(session_factory) as session:
        user, created = register_or_update_user(
            session,
            telegram_user_id=tg_user.id,
            username=tg_user.username,
            first_name=tg_user.first_name,
            last_name=tg_user.last_name,
        )
        registered_at = user.registered_at.strftime("%Y-%m-%d %H:%M UTC")
        has_phone = bool(user.phone_number)

    if created:
        msg = (
            f"Registration complete! Your Telegram account is now registered.\n"
            f"Registered at: {registered_at}\n"
            f"You can share your phone line below (/phone) or pick a green number on the board."
        )
    else:
        msg = (
            f"Registration refreshed! You were registered on {registered_at}.\n"
            f"Tap 'View Lottery' to pick an available green number."
        )
    markup = main_menu_keyboard() if has_phone else phone_share_keyboard()
    await update.effective_message.reply_text(msg, reply_markup=markup)


async def phone_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /phone: prompt the user to share their own verified Telegram contact."""
    if not update.effective_message:
        return
    await update.effective_message.reply_text(
        "Tap 'Share My Phone Number' below to verify and link your phone line to your profile:",
        reply_markup=phone_share_keyboard(),
    )


async def contact_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle shared Telegram contact and verify ownership against effective_user.id."""
    if not update.effective_user or not update.effective_message or not update.effective_message.contact:
        return
    _, session_factory = _get_deps(context)
    tg_user = update.effective_user
    contact = update.effective_message.contact

    try:
        with session_scope(session_factory) as session:
            user = update_user_phone(
                session,
                telegram_user_id=tg_user.id,
                raw_phone=contact.phone_number,
                contact_user_id=contact.user_id,
                username=tg_user.username,
                first_name=tg_user.first_name,
                last_name=tg_user.last_name,
            )
            masked = mask_phone_number(user.phone_number)
    except (AuthorizationError, ValidationError) as exc:
        await update.effective_message.reply_text(
            str(exc), reply_markup=main_menu_keyboard()
        )
        return

    await update.effective_message.reply_text(
        f"Phone line verified and saved: {masked}\nYou can now select numbers on the board!",
        reply_markup=main_menu_keyboard(),
    )


async def profile_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /profile: display the caller's verified registration profile."""
    if not update.effective_user or not update.effective_message:
        return
    settings, session_factory = _get_deps(context)
    tg_user = update.effective_user

    with session_scope(session_factory) as session:
        profile = get_user_profile(session, tg_user.id)

    if profile is None:
        await update.effective_message.reply_text(
            "You are not registered yet. Tap 'Register' or run /register first.",
            reply_markup=main_menu_keyboard(),
        )
        return

    username_label = f"@{profile.user.username}" if profile.user.username else "(none)"
    is_admin = settings.is_admin_telegram_id(tg_user.id)
    lines = [
        "Your Profile",
        f"Status: {'Active' if profile.user.is_active else 'Inactive'}",
        f"Public Handle: {username_label}",
        f"Phone Line: {mask_phone_number(profile.user.phone_number)}",
        f"Public Winner Alias: {format_winner_public_display(profile.user)}",
        f"Registered At: {profile.user.registered_at.strftime('%Y-%m-%d %H:%M UTC')}",
        f"Confirmed Tickets: {profile.active_tickets}",
        f"Role: {'Admin' if is_admin else 'Participant'}",
    ]
    await update.effective_message.reply_text(
        "\n".join(lines), reply_markup=main_menu_keyboard()
    )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /help and Help button."""
    if not update.effective_message:
        return
    settings, _ = _get_deps(context)
    tg_id = update.effective_user.id if update.effective_user else None

    lines = [
        "Telegram Lottery Bot - Help",
        "",
        "How it works:",
        "- Register with /register and link your phone line with /phone.",
        "- View the number table with /lottery or 'View Lottery' (🟢 available, 🟡 reserved, 🔴 acquired).",
        "- Tap a green number to start a selection, or use 'Multi-Select' for a 10-minute reservation order.",
        "- Check your confirmed tickets and pending selections with /mytickets.",
        "- Draws run automatically when full (auto mode) or manually by an admin (manual mode).",
    ]
    if settings.is_admin_telegram_id(tg_id):
        lines.extend(["", "Admin detected: run /admin_help for admin commands."])

    await update.effective_message.reply_text(
        "\n".join(lines), reply_markup=main_menu_keyboard()
    )


async def view_lottery_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /lottery, View Lottery button, and Pick a Number menu button."""
    if not update.effective_message:
        return
    _, session_factory = _get_deps(context)

    with session_scope(session_factory) as session:
        lottery = get_latest_lottery(session)
        if lottery is None:
            await update.effective_message.reply_text(
                "No lotteries exist yet.",
                reply_markup=main_menu_keyboard(),
            )
            return
        board_text, board_markup = _build_board_view(session, lottery, page=0)

    await update.effective_message.reply_text(board_text, reply_markup=board_markup)


async def _handle_number_selection(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    requested_number: int,
    lottery_id: Optional[int] = None,
    from_callback: bool = False,
    callback_page: int = 0,
) -> None:
    """Create a pending number selection and send payment instructions + cancel button."""
    if not update.effective_user:
        return
    _, session_factory = _get_deps(context)
    query = update.callback_query if from_callback else None
    tg_user = update.effective_user

    try:
        with session_scope(session_factory) as session:
            register_or_update_user(
                session,
                telegram_user_id=tg_user.id,
                username=tg_user.username,
                first_name=tg_user.first_name,
                last_name=tg_user.last_name,
            )
            payment_req, lottery = create_payment_request(
                session,
                telegram_user_id=tg_user.id,
                requested_number=requested_number,
                lottery_id=lottery_id,
            )
            msg = _format_payment_instructions(lottery, payment_req.ticket_number)
            req_id = payment_req.id
    except (
        RegistrationRequiredError,
        PendingPaymentExistsError,
        TicketAlreadyTakenError,
        TicketLimitReachedError,
        CapacityExhaustedError,
        LotteryStateError,
        ValidationError,
        NotFoundError,
    ) as exc:
        if query is not None:
            await query.answer(str(exc), show_alert=True)
            if isinstance(
                exc, (TicketAlreadyTakenError, CapacityExhaustedError, LotteryStateError)
            ) and lottery_id is not None:
                try:
                    with session_scope(session_factory) as session:
                        lottery = get_lottery(session, lottery_id)
                        refreshed_text, refreshed_markup = _build_board_view(
                            session, lottery, page=callback_page
                        )
                    await query.edit_message_text(
                        text=refreshed_text, reply_markup=refreshed_markup
                    )
                except (NotFoundError, TelegramError):
                    pass
        elif update.effective_message:
            await update.effective_message.reply_text(
                str(exc), reply_markup=main_menu_keyboard()
            )
        return

    if query is not None:
        await query.answer(f"Number #{requested_number} selected!")
    if update.effective_message:
        await update.effective_message.reply_text(
            msg, reply_markup=payment_cancel_keyboard(req_id)
        )


async def get_ticket_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /ticket [number] or Pick a Number."""
    if not context.args:
        await view_lottery_command(update, context)
        return

    raw_num = context.args[0].lstrip("#")
    if not raw_num.isdigit():
        if update.effective_message:
            await update.effective_message.reply_text(
                "Usage: /ticket <number> (example: /ticket 7)",
                reply_markup=main_menu_keyboard(),
            )
        return

    await _handle_number_selection(
        update, context, requested_number=int(raw_num), lottery_id=None
    )


async def payment_screenshot_handler(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Receive user payment screenshot and forward it to all admins for approval."""
    if not update.effective_user or not update.effective_message:
        return
    settings, session_factory = _get_deps(context)
    msg = update.effective_message
    tg_user = update.effective_user

    if msg.photo:
        file_id = msg.photo[-1].file_id
        file_type = "photo"
    elif msg.document:
        file_id = msg.document.file_id
        file_type = "document"
    else:
        return

    try:
        with session_scope(session_factory) as session:
            payment_req, lottery, user = submit_payment_screenshot(
                session,
                telegram_user_id=tg_user.id,
                file_id=file_id,
                file_type=file_type,
                caption=msg.caption,
            )
            req_id = payment_req.id
            ticket_num = payment_req.ticket_number
            lottery_id = lottery.id
            lottery_title = lottery.title
            user_label = (
                f"@{user.username}" if user.username else f"TG ID {user.telegram_user_id}"
            )
    except (
        RegistrationRequiredError,
        PendingPaymentExistsError,
        LotteryStateError,
        ValidationError,
        NotFoundError,
    ) as exc:
        await msg.reply_text(str(exc), reply_markup=main_menu_keyboard())
        return

    admin_caption = "\n".join(
        [
            f"Payment Review #{req_id}",
            f"Lottery #{lottery_id}: {lottery_title}",
            f"Selected Number: {_format_ticket_number(ticket_num)}",
            f"Participant: {user_label} (ID: {tg_user.id})",
        ]
    )
    if msg.caption:
        admin_caption += f"\nNote: {msg.caption}"

    review_markup = admin_payment_review_keyboard(req_id)
    for admin_id in settings.ADMIN_IDS:
        try:
            if file_type == "photo":
                await context.bot.send_photo(
                    chat_id=admin_id,
                    photo=file_id,
                    caption=admin_caption,
                    reply_markup=review_markup,
                )
            else:
                await context.bot.send_document(
                    chat_id=admin_id,
                    document=file_id,
                    caption=admin_caption,
                    reply_markup=review_markup,
                )
        except TelegramError:
            logger.warning(
                "Failed to forward payment screenshot to admin",
                extra={"structured": {"admin_id": admin_id, "payment_request_id": req_id}},
            )

    await msg.reply_text(
        f"Your payment screenshot for {_format_ticket_number(ticket_num)} has been forwarded to the admin for approval.",
        reply_markup=main_menu_keyboard(),
    )


async def my_tickets_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /mytickets and My Tickets button."""
    if not update.effective_user or not update.effective_message:
        return
    _, session_factory = _get_deps(context)

    with session_scope(session_factory) as session:
        profile = get_user_profile(session, update.effective_user.id)
        if profile is None:
            await update.effective_message.reply_text(
                "You are not registered yet. Tap 'Register' or run /register first.",
                reply_markup=main_menu_keyboard(),
            )
            return

        ticket_rows = get_user_tickets(session, update.effective_user.id)
        pending_reqs = get_user_active_payment_requests(session, update.effective_user.id)

        if not ticket_rows and not pending_reqs:
            await update.effective_message.reply_text(
                "You have no confirmed tickets or pending selections yet.",
                reply_markup=main_menu_keyboard(),
            )
            return

        lines: list[str] = []
        if ticket_rows:
            lines.append("Your Confirmed Tickets:")
            for ticket, lottery in ticket_rows[:25]:
                won_badge = ""
                if lottery.draw and lottery.draw.winning_ticket_id == ticket.id:
                    won_badge = " [WINNER]"
                lines.append(
                    f"- Lottery #{lottery.id} ({lottery.title}) | "
                    f"Ticket {_format_ticket_number(ticket.ticket_number)} | "
                    f"Status: {lottery.status.upper()}{won_badge}"
                )
        if pending_reqs:
            if lines:
                lines.append("")
            lines.append("Pending Selections:")
            for req, lottery in pending_reqs:
                lines.append(
                    f"- Request #{req.id} | Lottery #{lottery.id} | "
                    f"Number {_format_ticket_number(req.ticket_number)} | {req.status}"
                )

    await update.effective_message.reply_text(
        "\n".join(lines), reply_markup=main_menu_keyboard()
    )


async def _render_board_edit(
    query,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    lottery_id: int,
    page: int,
    multi_select: bool,
) -> None:
    _, session_factory = _get_deps(context)
    cart = _get_user_cart(context, lottery_id) if multi_select else set()
    try:
        with session_scope(session_factory) as session:
            lottery = get_lottery(session, lottery_id)
            board_text, board_markup = _build_board_view(
                session,
                lottery,
                page=page,
                multi_select=multi_select,
                selected_numbers=cart,
            )
    except NotFoundError as exc:
        if query.message:
            await query.message.reply_text(str(exc))
        return

    try:
        await query.edit_message_text(text=board_text, reply_markup=board_markup)
    except TelegramError:
        pass


async def _handle_create_order_callback(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    lottery_id: int,
    page: int,
) -> None:
    query = update.callback_query
    if not query or not update.effective_user:
        return
    settings, session_factory = _get_deps(context)
    cart = _get_user_cart(context, lottery_id)
    if not cart:
        await query.answer("Select at least one green number first.", show_alert=True)
        return

    selected = sorted(cart)
    try:
        with session_scope(session_factory) as session:
            order = create_reservation_order(
                session,
                settings,
                telegram_user_id=update.effective_user.id,
                lottery_id=lottery_id,
                requested_numbers=selected,
            )
            lottery = get_lottery(session, lottery_id)
            order_text = _format_order_card(
                order, lottery, settings.ORDER_EXPIRY_MINUTES
            )
            order_id = order.id
        cart.clear()
    except DomainError as exc:
        await query.answer(str(exc), show_alert=True)
        await _render_board_edit(
            query, context, lottery_id=lottery_id, page=page, multi_select=True
        )
        return

    await query.answer(f"Order {order.order_code} created (10 min hold)!")
    await _render_board_edit(
        query, context, lottery_id=lottery_id, page=page, multi_select=False
    )
    if update.effective_message:
        await update.effective_message.reply_text(
            order_text, reply_markup=order_action_keyboard(order_id)
        )


async def _handle_confirm_order_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE, *, order_id: int
) -> None:
    query = update.callback_query
    if not query or not update.effective_user:
        return
    _, session_factory = _get_deps(context)
    chat_id = update.effective_chat.id if update.effective_chat else None

    try:
        with session_scope(session_factory) as session:
            res = confirm_reservation_order(
                session,
                telegram_user_id=update.effective_user.id,
                order_id=order_id,
            )
            issued_str = ", ".join(
                _format_ticket_number(t.ticket_number) for t in res.tickets
            )
            msg = "\n".join(
                [
                    f"Order {res.order.order_code} Confirmed!",
                    f"Lottery #{res.lottery.id}: {res.lottery.title}",
                    f"Your Issued Tickets: {issued_str}",
                    f"Board Progress: {res.lottery.tickets_assigned} / {res.lottery.capacity}",
                    "",
                    NON_MONETARY_NOTICE,
                ]
            )
            lottery_id = res.lottery.id
            auto_closed = res.auto_closed
            draw_completed = res.draw is not None
    except DomainError as exc:
        await query.answer(str(exc), show_alert=True)
        return

    await query.answer("Order confirmed!")
    try:
        await query.edit_message_text(text=msg)
    except TelegramError:
        if update.effective_message:
            await update.effective_message.reply_text(msg)

    await _notify_post_closure(
        context,
        lottery_id=lottery_id,
        auto_closed=auto_closed,
        draw_completed=draw_completed,
        origin_chat_id=chat_id,
    )


async def _handle_cancel_order_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE, *, order_id: int
) -> None:
    query = update.callback_query
    if not query or not update.effective_user:
        return
    _, session_factory = _get_deps(context)

    try:
        with session_scope(session_factory) as session:
            order = cancel_reservation_order(
                session,
                telegram_user_id=update.effective_user.id,
                order_id=order_id,
            )
            msg = (
                f"Order {order.order_code} has been cancelled.\n"
                "Its reserved numbers are now available (🟢) again."
            )
    except DomainError as exc:
        await query.answer(str(exc), show_alert=True)
        return

    await query.answer("Order cancelled.")
    try:
        await query.edit_message_text(text=msg)
    except TelegramError:
        if update.effective_message:
            await update.effective_message.reply_text(msg)


async def _handle_payment_review_callback(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    action: str,
    payment_request_id: int,
) -> None:
    query = update.callback_query
    if not query or not update.effective_user:
        return
    settings, session_factory = _get_deps(context)
    admin_tg_id = update.effective_user.id

    if action == "pay_approve":
        try:
            with session_scope(session_factory) as session:
                req, issuance, user = approve_payment_request(
                    session,
                    settings,
                    actor_telegram_id=admin_tg_id,
                    payment_request_id=payment_request_id,
                )
                lottery_id = issuance.lottery.id
                lottery_title = issuance.lottery.title
                ticket_num = issuance.ticket.ticket_number
                target_user_tg_id = user.telegram_user_id
                auto_closed = issuance.auto_closed
                draw_completed = issuance.draw is not None
        except DomainError as exc:
            await query.answer(str(exc), show_alert=True)
            return

        await query.answer(f"Approved ticket #{ticket_num}!")
        try:
            await query.edit_message_caption(
                caption=(
                    f"APPROVED - Request #{payment_request_id}\n"
                    f"Lottery #{lottery_id}: {lottery_title}\n"
                    f"Issued Ticket: {_format_ticket_number(ticket_num)}"
                )
            )
        except TelegramError:
            pass

        try:
            await context.bot.send_message(
                chat_id=target_user_tg_id,
                text=(
                    f"Payment approved!\n"
                    f"Lottery #{lottery_id}: {lottery_title}\n"
                    f"Your Confirmed Ticket Number: {_format_ticket_number(ticket_num)}"
                ),
            )
        except TelegramError:
            pass

        await _notify_post_closure(
            context,
            lottery_id=lottery_id,
            auto_closed=auto_closed,
            draw_completed=draw_completed,
            origin_chat_id=update.effective_chat.id if update.effective_chat else None,
        )
        return

    if action == "pay_reject":
        try:
            with session_scope(session_factory) as session:
                req, lottery, user = reject_payment_request(
                    session,
                    settings,
                    actor_telegram_id=admin_tg_id,
                    payment_request_id=payment_request_id,
                    reason="Rejected by admin",
                )
                lottery_id = lottery.id
                lottery_title = lottery.title
                ticket_num = req.ticket_number
                target_user_tg_id = user.telegram_user_id
        except DomainError as exc:
            await query.answer(str(exc), show_alert=True)
            return

        await query.answer("Payment request rejected.")
        try:
            await query.edit_message_caption(
                caption=(
                    f"REJECTED - Request #{payment_request_id}\n"
                    f"Lottery #{lottery_id}: {lottery_title}\n"
                    f"Number {_format_ticket_number(ticket_num)} remains available."
                )
            )
        except TelegramError:
            pass

        try:
            await context.bot.send_message(
                chat_id=target_user_tg_id,
                text=(
                    f"Your payment screenshot for Lottery #{lottery_id} "
                    f"({_format_ticket_number(ticket_num)}) was rejected. "
                    "You can pick another available green number from the board."
                ),
            )
        except TelegramError:
            pass
        return

    if action == "pay_cancel":
        try:
            with session_scope(session_factory) as session:
                req = cancel_payment_request(
                    session,
                    telegram_user_id=update.effective_user.id,
                    payment_request_id=payment_request_id,
                )
                ticket_num = req.ticket_number
        except DomainError as exc:
            await query.answer(str(exc), show_alert=True)
            return

        await query.answer("Selection cancelled.")
        try:
            await query.edit_message_text(
                text=f"Selection for {_format_ticket_number(ticket_num)} was cancelled."
            )
        except TelegramError:
            pass


async def callback_query_handler(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Handle inline callbacks for picking, multi-select orders, payment reviews, and refresh."""
    query = update.callback_query
    if not query or not query.data:
        return

    parts = query.data.split(":")
    action = parts[0]

    if action == "pick" and len(parts) >= 3 and parts[1].isdigit() and parts[2].isdigit():
        page = int(parts[3]) if len(parts) >= 4 and parts[3].isdigit() else 0
        await _handle_number_selection(
            update,
            context,
            requested_number=int(parts[2]),
            lottery_id=int(parts[1]),
            from_callback=True,
            callback_page=page,
        )
        return

    if action == "taken" and len(parts) >= 3 and parts[2].isdigit():
        await query.answer(
            f"Number #{int(parts[2])} is already acquired. Please pick an available green number.",
            show_alert=True,
        )
        return

    if action == "reserved" and len(parts) >= 3 and parts[2].isdigit():
        await query.answer(
            f"Number #{int(parts[2])} is temporarily reserved in a pending order (10-min hold).",
            show_alert=True,
        )
        return

    if action in ("pay_approve", "pay_reject", "pay_cancel") and len(parts) >= 2 and parts[1].isdigit():
        await _handle_payment_review_callback(
            update, context, action=action, payment_request_id=int(parts[1])
        )
        return

    if action == "toggle" and len(parts) >= 3 and parts[1].isdigit() and parts[2].isdigit():
        lottery_id = int(parts[1])
        num = int(parts[2])
        page = int(parts[3]) if len(parts) >= 4 and parts[3].isdigit() else 0
        cart = _get_user_cart(context, lottery_id)
        if num in cart:
            cart.remove(num)
            await query.answer(f"Removed #{num}")
        else:
            cart.add(num)
            await query.answer(f"Selected #{num}")
        await _render_board_edit(
            query, context, lottery_id=lottery_id, page=page, multi_select=True
        )
        return

    if action in ("multi", "multipage") and len(parts) >= 2 and parts[1].isdigit():
        await query.answer()
        lottery_id = int(parts[1])
        page = int(parts[2]) if len(parts) >= 3 and parts[2].isdigit() else 0
        await _render_board_edit(
            query, context, lottery_id=lottery_id, page=page, multi_select=True
        )
        return

    if action == "clear_cart" and len(parts) >= 2 and parts[1].isdigit():
        lottery_id = int(parts[1])
        page = int(parts[2]) if len(parts) >= 3 and parts[2].isdigit() else 0
        _get_user_cart(context, lottery_id).clear()
        await query.answer("Selection cleared")
        await _render_board_edit(
            query, context, lottery_id=lottery_id, page=page, multi_select=True
        )
        return

    if action == "create_order" and len(parts) >= 2 and parts[1].isdigit():
        page = int(parts[2]) if len(parts) >= 3 and parts[2].isdigit() else 0
        await _handle_create_order_callback(
            update, context, lottery_id=int(parts[1]), page=page
        )
        return

    if action == "confirm_order" and len(parts) >= 2 and parts[1].isdigit():
        await _handle_confirm_order_callback(update, context, order_id=int(parts[1]))
        return

    if action == "cancel_order" and len(parts) >= 2 and parts[1].isdigit():
        await _handle_cancel_order_callback(update, context, order_id=int(parts[1]))
        return

    if action in ("status", "page") and len(parts) >= 2 and parts[1].isdigit():
        await query.answer()
        lottery_id = int(parts[1])
        page = int(parts[2]) if len(parts) >= 3 and parts[2].isdigit() else 0
        await _render_board_edit(
            query, context, lottery_id=lottery_id, page=page, multi_select=False
        )
        return

    await query.answer()


async def menu_text_router(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Route main menu reply-keyboard button presses."""
    if not update.effective_message or not update.effective_message.text:
        return
    text = update.effective_message.text.strip()
    if text == BTN_REGISTER:
        await register_command(update, context)
    elif text in (BTN_VIEW_LOTTERY, BTN_GET_TICKET, "Pick a Number"):
        await view_lottery_command(update, context)
    elif text == BTN_MY_TICKETS:
        await my_tickets_command(update, context)
    elif text == BTN_HELP:
        await help_command(update, context)
    elif text == BTN_BACK_TO_MENU:
        await update.effective_message.reply_text(
            "Main menu restored.", reply_markup=main_menu_keyboard()
        )
    else:
        await update.effective_message.reply_text(
            "Please choose an option from the menu or type /help.",
            reply_markup=main_menu_keyboard(),
        )


def _parse_single_int_arg(args: list[str], usage: str) -> int:
    if len(args) != 1 or not args[0].isdigit():
        raise ValidationError(f"Usage: {usage}")
    return int(args[0])


async def admin_help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /admin_help (admin-only)."""
    if not update.effective_user or not update.effective_message:
        return
    settings, session_factory = _get_deps(context)
    try:
        with session_scope(session_factory) as session:
            require_admin(
                settings,
                update.effective_user.id,
                session=session,
                action="admin_help",
            )
    except AuthorizationError as exc:
        await update.effective_message.reply_text(str(exc))
        return

    help_text = "\n".join(
        [
            "Admin Commands (ADMIN_IDS verified):",
            "/admin_list - List recent lotteries",
            "/admin_payments - List screenshots waiting for approval",
            "/admin_create <capacity> | <title> | <prize> [| <max_per_user>] [| auto|manual]",
            "/admin_open <lottery_id> - Open a draft lottery",
            "/admin_close <lottery_id> - Close an open lottery",
            "/admin_draw <lottery_id> - Draw a closed, undrawn lottery",
            "/admin_inspect <lottery_id> - View lottery details & audit log",
        ]
    )
    await update.effective_message.reply_text(help_text)


async def admin_payments_command(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Handle /admin_payments: list screenshots awaiting admin approval."""
    if not update.effective_user or not update.effective_message:
        return
    settings, session_factory = _get_deps(context)
    try:
        with session_scope(session_factory) as session:
            require_admin(
                settings,
                update.effective_user.id,
                session=session,
                action="admin_payments",
            )
            pending = list_pending_approval_requests(session)
            if not pending:
                await update.effective_message.reply_text(
                    "No payment screenshots are currently pending approval."
                )
                return
            lines = ["Pending Payment Screenshots:"]
            for req, lottery, user in pending:
                who = f"@{user.username}" if user.username else f"TG {user.telegram_user_id}"
                lines.append(
                    f"- Request #{req.id} | Lottery #{lottery.id} | "
                    f"Number {_format_ticket_number(req.ticket_number)} | {who}"
                )
    except AuthorizationError as exc:
        await update.effective_message.reply_text(str(exc))
        return

    await update.effective_message.reply_text("\n".join(lines))


async def admin_list_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /admin_list (admin-only)."""
    if not update.effective_user or not update.effective_message:
        return
    settings, session_factory = _get_deps(context)
    try:
        with session_scope(session_factory) as session:
            require_admin(
                settings,
                update.effective_user.id,
                session=session,
                action="admin_list",
            )
            lotteries = list_lotteries(session, limit=15)
            if not lotteries:
                await update.effective_message.reply_text("No lotteries found.")
                return
            lines = ["Lotteries:"]
            for lot in lotteries:
                mode = "AUTO" if lot.auto_draw_on_full else "MANUAL"
                lines.append(
                    f"#{lot.id} | {lot.status.upper()} | {lot.tickets_assigned}/{lot.capacity} | {mode} | {lot.title}"
                )
    except AuthorizationError as exc:
        await update.effective_message.reply_text(str(exc))
        return

    await update.effective_message.reply_text("\n".join(lines))


async def admin_create_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /admin_create <capacity> | <title> | <prize> [| <max_per_user>] [| auto|manual]."""
    if not update.effective_user or not update.effective_message:
        return
    settings, session_factory = _get_deps(context)
    raw_args = " ".join(context.args).strip()

    try:
        with session_scope(session_factory) as session:
            require_admin(
                settings,
                update.effective_user.id,
                session=session,
                action="admin_create",
            )
            parts = [p.strip() for p in raw_args.split("|")]
            if len(parts) < 3 or len(parts) > 5:
                raise ValidationError(
                    "Usage: /admin_create <capacity> | <title> | <prize> [| <max_per_user>] [| auto|manual]\n"
                    "Example: /admin_create 25 | Board Demo | Prototype Badge | 3 | manual"
                )
            try:
                capacity = int(parts[0])
            except ValueError as exc:
                raise ValidationError("Capacity must be a positive integer.") from exc
            title = parts[1]
            prize = parts[2]
            max_per_user = settings.DEFAULT_MAX_TICKETS_PER_USER
            if len(parts) >= 4:
                if parts[3].lower() in ("none", "unlimited", "0"):
                    max_per_user = None
                else:
                    try:
                        max_per_user = int(parts[3])
                    except ValueError as exc:
                        raise ValidationError(
                            "max_per_user must be a positive integer or 'none'."
                        ) from exc

            auto_draw_on_full = True
            if len(parts) == 5:
                mode_arg = parts[4].lower()
                if mode_arg in ("manual", "false"):
                    auto_draw_on_full = False
                elif mode_arg in ("auto", "true"):
                    auto_draw_on_full = True
                else:
                    raise ValidationError("Draw mode must be 'auto' or 'manual'.")

            lottery = create_lottery(
                session,
                settings,
                actor_telegram_id=update.effective_user.id,
                title=title,
                prize_description=prize,
                capacity=capacity,
                max_tickets_per_user=max_per_user,
                auto_draw_on_full=auto_draw_on_full,
                auto_open=False,
                actor_type="admin",
            )
            msg = (
                f"Created draft Lottery #{lottery.id}: {lottery.title}\n"
                f"Capacity: {lottery.capacity} | Per-user limit: {lottery.max_tickets_per_user} | "
                f"Draw mode: {'AUTO' if lottery.auto_draw_on_full else 'MANUAL'}\n"
                f"Run /admin_open {lottery.id} to open entries."
            )
    except DomainError as exc:
        await update.effective_message.reply_text(str(exc))
        return

    await update.effective_message.reply_text(msg)


async def admin_open_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /admin_open <lottery_id>."""
    if not update.effective_user or not update.effective_message:
        return
    settings, session_factory = _get_deps(context)
    try:
        lottery_id = _parse_single_int_arg(context.args, "/admin_open <lottery_id>")
        with session_scope(session_factory) as session:
            lottery = open_lottery(
                session,
                settings,
                actor_telegram_id=update.effective_user.id,
                lottery_id=lottery_id,
                actor_type="admin",
            )
            msg = f"Lottery #{lottery.id} ({lottery.title}) is now OPEN."
    except DomainError as exc:
        await update.effective_message.reply_text(str(exc))
        return
    await update.effective_message.reply_text(msg)


async def admin_close_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /admin_close <lottery_id>."""
    if not update.effective_user or not update.effective_message:
        return
    settings, session_factory = _get_deps(context)
    try:
        lottery_id = _parse_single_int_arg(context.args, "/admin_close <lottery_id>")
        with session_scope(session_factory) as session:
            lottery = close_lottery(
                session,
                settings,
                actor_telegram_id=update.effective_user.id,
                lottery_id=lottery_id,
                actor_type="admin",
            )
            msg = (
                f"Lottery #{lottery.id} ({lottery.title}) is now CLOSED "
                f"with {lottery.tickets_assigned}/{lottery.capacity} tickets."
            )
    except DomainError as exc:
        await update.effective_message.reply_text(str(exc))
        return
    await update.effective_message.reply_text(msg)


async def admin_draw_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /admin_draw <lottery_id> for a closed, undrawn lottery."""
    if not update.effective_user or not update.effective_message:
        return
    settings, session_factory = _get_deps(context)
    chat_id = update.effective_chat.id if update.effective_chat else None

    try:
        lottery_id = _parse_single_int_arg(context.args, "/admin_draw <lottery_id>")
        with session_scope(session_factory) as session:
            trigger_manual_draw(
                session,
                settings,
                actor_telegram_id=update.effective_user.id,
                lottery_id=lottery_id,
                actor_type="admin",
            )
    except (DomainError, DrawAlreadyCompletedError) as exc:
        await update.effective_message.reply_text(str(exc))
        return

    await announce_draw_results(context, lottery_id=lottery_id, origin_chat_id=chat_id)


async def admin_inspect_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /admin_inspect <lottery_id>."""
    if not update.effective_user or not update.effective_message:
        return
    settings, session_factory = _get_deps(context)
    try:
        lottery_id = _parse_single_int_arg(context.args, "/admin_inspect <lottery_id>")
        with session_scope(session_factory) as session:
            require_admin(
                settings,
                update.effective_user.id,
                session=session,
                lottery_id=lottery_id,
                action="admin_inspect",
            )
            lottery = get_lottery(session, lottery_id)
            status_data = build_lottery_status_dict(session, lottery)
            events = list_lottery_audit_events(session, lottery_id, limit=10)
            lines = [_format_lottery_message(status_data), "", "--- Recent Audit Events ---"]
            for ev in events:
                lines.append(
                    f"- [{ev.created_at.strftime('%Y-%m-%d %H:%M:%S')}] {ev.event_type} ({ev.actor_type})"
                )
    except DomainError as exc:
        await update.effective_message.reply_text(str(exc))
        return

    await update.effective_message.reply_text("\n".join(lines))


async def telegram_error_handler(
    update: object, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Catch unhandled Telegram handler errors without leaking credentials."""
    logger.exception("Unhandled exception in Telegram update handler", exc_info=context.error)
    if isinstance(update, Update) and update.effective_message:
        try:
            await update.effective_message.reply_text(
                "An unexpected error occurred while processing your request. Please try again."
            )
        except TelegramError:
            pass


def build_telegram_application(
    settings: Settings,
    session_factory: sessionmaker[Session],
) -> Application:
    """Construct and configure the python-telegram-bot Application."""
    if not settings.TELEGRAM_BOT_TOKEN:
        raise ValueError("TELEGRAM_BOT_TOKEN must be set to build the Telegram bot.")

    application = Application.builder().token(settings.TELEGRAM_BOT_TOKEN).build()
    application.bot_data["settings"] = settings
    application.bot_data["session_factory"] = session_factory

    application.add_handler(CommandHandler("start", start_command))
    application.add_handler(CommandHandler("register", register_command))
    application.add_handler(CommandHandler("phone", phone_command))
    application.add_handler(CommandHandler("profile", profile_command))
    application.add_handler(CommandHandler("help", help_command))
    application.add_handler(CommandHandler("lottery", view_lottery_command))
    application.add_handler(CommandHandler("ticket", get_ticket_command))
    application.add_handler(CommandHandler("mytickets", my_tickets_command))

    application.add_handler(CommandHandler("admin_help", admin_help_command))
    application.add_handler(CommandHandler("admin_payments", admin_payments_command))
    application.add_handler(CommandHandler("admin_list", admin_list_command))
    application.add_handler(CommandHandler("admin_create", admin_create_command))
    application.add_handler(CommandHandler("admin_open", admin_open_command))
    application.add_handler(CommandHandler("admin_close", admin_close_command))
    application.add_handler(CommandHandler("admin_draw", admin_draw_command))
    application.add_handler(CommandHandler("admin_inspect", admin_inspect_command))

    application.add_handler(CallbackQueryHandler(callback_query_handler))
    application.add_handler(MessageHandler(filters.CONTACT, contact_handler))
    application.add_handler(
        MessageHandler(
            filters.PHOTO | filters.Document.IMAGE, payment_screenshot_handler
        )
    )
    application.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, menu_text_router)
    )
    application.add_error_handler(telegram_error_handler)
    return application
