"""Telegram bot reply and inline keyboards."""

from __future__ import annotations

from typing import Optional

from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
)

BTN_REGISTER = "Register"
BTN_VIEW_LOTTERY = "View Lottery"
BTN_GET_TICKET = "Get Free Test Ticket"
BTN_MY_TICKETS = "My Tickets"
BTN_HELP = "Help"
BTN_BACK_TO_MENU = "Back to Menu"

GRID_COLUMNS = 5
GRID_PAGE_SIZE = 25


def main_menu_keyboard() -> ReplyKeyboardMarkup:
    """Persistent main menu keyboard with core user actions."""
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(BTN_REGISTER), KeyboardButton(BTN_VIEW_LOTTERY)],
            [KeyboardButton(BTN_GET_TICKET), KeyboardButton(BTN_MY_TICKETS)],
            [KeyboardButton(BTN_HELP)],
        ],
        resize_keyboard=True,
        is_persistent=True,
    )


def phone_share_keyboard() -> ReplyKeyboardMarkup:
    """One-time contact sharing keyboard requesting verified Telegram phone line."""
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton("Share My Phone Number", request_contact=True)],
            [KeyboardButton(BTN_BACK_TO_MENU)],
        ],
        resize_keyboard=True,
        one_time_keyboard=True,
    )


def lottery_inline_keyboard(
    lottery_id: int, *, is_open: bool, page: int = 0
) -> InlineKeyboardMarkup:
    """Inline action buttons displayed below a closed/drawn lottery message."""
    buttons = []
    if is_open:
        buttons.append(
            InlineKeyboardButton(
                "Get Free Test Ticket", callback_data=f"ticket:{lottery_id}"
            )
        )
    buttons.append(
        InlineKeyboardButton(
            "Refresh Status", callback_data=f"status:{lottery_id}:{page}"
        )
    )
    return InlineKeyboardMarkup([buttons])


def number_grid_inline_keyboard(
    lottery_id: int,
    capacity: int,
    taken_numbers: set[int],
    *,
    reserved_numbers: Optional[set[int]] = None,
    selected_numbers: Optional[set[int]] = None,
    multi_select: bool = False,
    page: int = 0,
    page_size: int = GRID_PAGE_SIZE,
    columns: int = GRID_COLUMNS,
) -> InlineKeyboardMarkup:
    """Build a 5-column interactive grid (green=available, yellow=reserved, red=acquired)."""
    reserved = reserved_numbers or set()
    selected = selected_numbers or set()
    total_pages = max(1, (capacity + page_size - 1) // page_size)
    safe_page = max(0, min(page, total_pages - 1))
    start_num = safe_page * page_size + 1
    end_num = min(capacity, (safe_page + 1) * page_size)

    rows: list[list[InlineKeyboardButton]] = []
    current_row: list[InlineKeyboardButton] = []

    for num in range(start_num, end_num + 1):
        if num in taken_numbers:
            label = f"🔴 {num}"
            cb_data = f"taken:{lottery_id}:{num}:{safe_page}"
        elif num in reserved:
            label = f"🟡 {num}"
            cb_data = f"reserved:{lottery_id}:{num}:{safe_page}"
        elif multi_select and num in selected:
            label = f"☑️ {num}"
            cb_data = f"toggle:{lottery_id}:{num}:{safe_page}"
        else:
            label = f"🟢 {num}"
            action = "toggle" if multi_select else "pick"
            cb_data = f"{action}:{lottery_id}:{num}:{safe_page}"
        current_row.append(InlineKeyboardButton(label, callback_data=cb_data))
        if len(current_row) == columns:
            rows.append(current_row)
            current_row = []

    if current_row:
        rows.append(current_row)

    if total_pages > 1:
        nav_action = "multipage" if multi_select else "page"
        nav_row: list[InlineKeyboardButton] = []
        if safe_page > 0:
            nav_row.append(
                InlineKeyboardButton(
                    "◀️ Prev", callback_data=f"{nav_action}:{lottery_id}:{safe_page - 1}"
                )
            )
        nav_row.append(
            InlineKeyboardButton(
                f"Page {safe_page + 1}/{total_pages}",
                callback_data=f"{'multi' if multi_select else 'status'}:{lottery_id}:{safe_page}",
            )
        )
        if safe_page + 1 < total_pages:
            nav_row.append(
                InlineKeyboardButton(
                    "Next ▶️", callback_data=f"{nav_action}:{lottery_id}:{safe_page + 1}"
                )
            )
        rows.append(nav_row)

    if multi_select:
        if selected:
            rows.append(
                [
                    InlineKeyboardButton(
                        f"✅ Create Order ({len(selected)} selected)",
                        callback_data=f"create_order:{lottery_id}:{safe_page}",
                    )
                ]
            )
        rows.append(
            [
                InlineKeyboardButton(
                    "🧹 Clear", callback_data=f"clear_cart:{lottery_id}:{safe_page}"
                ),
                InlineKeyboardButton(
                    "⬅️ Single-Pick Mode",
                    callback_data=f"status:{lottery_id}:{safe_page}",
                ),
            ]
        )
    else:
        rows.append(
            [
                InlineKeyboardButton(
                    "🔄 Refresh Board", callback_data=f"status:{lottery_id}:{safe_page}"
                ),
                InlineKeyboardButton(
                    "🛒 Multi-Select", callback_data=f"multi:{lottery_id}:{safe_page}"
                ),
            ]
        )
    return InlineKeyboardMarkup(rows)


def order_action_keyboard(order_id: int) -> InlineKeyboardMarkup:
    """Inline buttons to confirm or cancel a pending reservation order."""
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "✅ Confirm Free Order", callback_data=f"confirm_order:{order_id}"
                ),
                InlineKeyboardButton(
                    "❌ Cancel Order", callback_data=f"cancel_order:{order_id}"
                ),
            ]
        ]
    )


def payment_cancel_keyboard(payment_request_id: int) -> InlineKeyboardMarkup:
    """Inline button to cancel an unsubmitted payment selection."""
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "❌ Cancel Selection",
                    callback_data=f"pay_cancel:{payment_request_id}",
                )
            ]
        ]
    )


def admin_payment_review_keyboard(payment_request_id: int) -> InlineKeyboardMarkup:
    """Inline Approve / Reject buttons sent to admins with payment screenshots."""
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "✅ Approve", callback_data=f"pay_approve:{payment_request_id}"
                ),
                InlineKeyboardButton(
                    "❌ Reject", callback_data=f"pay_reject:{payment_request_id}"
                ),
            ]
        ]
    )
