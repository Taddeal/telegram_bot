"""Async unit tests for Telegram bot 1-25 grid, payment screenshot flow, and admin handlers."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.orm import Session, sessionmaker

from app.bot.handlers import (
    BTN_GET_TICKET,
    BTN_REGISTER,
    admin_create_command,
    admin_open_command,
    admin_payments_command,
    callback_query_handler,
    contact_handler,
    get_ticket_command,
    menu_text_router,
    my_tickets_command,
    payment_screenshot_handler,
    profile_command,
    register_command,
    start_command,
)
from app.bot.keyboards import number_grid_inline_keyboard
from app.config import Settings
from app.services.lottery import create_lottery


def _make_update(
    *,
    user_id: int,
    username: str | None = None,
    first_name: str = "User",
    text: str = "",
    photo: list[SimpleNamespace] | None = None,
    document: SimpleNamespace | None = None,
    caption: str | None = None,
) -> SimpleNamespace:
    message = SimpleNamespace(
        reply_text=AsyncMock(),
        text=text,
        photo=photo,
        document=document,
        caption=caption,
    )
    user = SimpleNamespace(
        id=user_id,
        username=username,
        first_name=first_name,
        last_name=None,
    )
    chat = SimpleNamespace(id=user_id)
    return SimpleNamespace(
        effective_user=user,
        effective_message=message,
        effective_chat=chat,
    )


def _make_context(
    settings: Settings,
    session_factory: sessionmaker[Session],
    args: list[str] | None = None,
) -> SimpleNamespace:
    bot = SimpleNamespace(
        send_message=AsyncMock(),
        send_photo=AsyncMock(),
        send_document=AsyncMock(),
    )
    app = SimpleNamespace(
        bot_data={"settings": settings, "session_factory": session_factory}
    )
    return SimpleNamespace(
        application=app,
        bot=bot,
        args=args or [],
        user_data={},
    )


@pytest.mark.asyncio
async def test_bot_1_to_25_pick_payment_screenshot_approval_and_draw_flow(
    test_settings: Settings,
    db_session_factory: sessionmaker[Session],
) -> None:
    session = db_session_factory()
    try:
        lottery = create_lottery(
            session,
            test_settings,
            actor_telegram_id=1001,
            title="25 Grid Lottery",
            prize_description="Prize Pack",
            capacity=2,
            max_tickets_per_user=1,
            auto_open=True,
        )
        session.commit()
        lottery_id = lottery.id
    finally:
        session.close()

    # /start shows menu + board
    u1_start = _make_update(user_id=8001, username="player1", text="/start")
    await start_command(u1_start, _make_context(test_settings, db_session_factory))
    assert u1_start.effective_message.reply_text.call_count == 2
    board_markup = u1_start.effective_message.reply_text.call_args_list[1].kwargs["reply_markup"]
    assert board_markup.inline_keyboard[0][0].text == "🟢 1"
    assert board_markup.inline_keyboard[0][1].text == "🟢 2"

    # Picking #1 sends number + CBE + TELEBIRR + screenshot request, does NOT acquire #1 yet
    cb_message1 = SimpleNamespace(reply_text=AsyncMock())
    cb_query1 = SimpleNamespace(
        data=f"pick:{lottery_id}:1:0",
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
        message=cb_message1,
    )
    cb_update1 = SimpleNamespace(
        effective_user=SimpleNamespace(
            id=8001, username="player1", first_name="Player", last_name=None
        ),
        effective_message=cb_message1,
        effective_chat=SimpleNamespace(id=8001),
        callback_query=cb_query1,
    )
    await callback_query_handler(
        cb_update1, _make_context(test_settings, db_session_factory)
    )
    pick_reply1 = cb_message1.reply_text.call_args[0][0]
    assert "#001" in pick_reply1
    assert "CBE:10000000000" in pick_reply1
    assert "TELEBIRR :0912705422" in pick_reply1
    assert "screenshot" in pick_reply1.lower()
    assert cb_query1.edit_message_text.call_count == 0

    # Picking a second number in the same round is blocked (1 number per round)
    cb_query1_second = SimpleNamespace(
        data=f"pick:{lottery_id}:2:0",
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
        message=cb_message1,
    )
    cb_update1_second = SimpleNamespace(
        effective_user=cb_update1.effective_user,
        effective_message=cb_message1,
        effective_chat=cb_update1.effective_chat,
        callback_query=cb_query1_second,
    )
    await callback_query_handler(
        cb_update1_second, _make_context(test_settings, db_session_factory)
    )
    assert cb_query1_second.answer.call_args.kwargs["show_alert"] is True
    assert "already selected" in cb_query1_second.answer.call_args[0][0].lower()

    # Before admin approval, /start still shows #1 as green
    u2_start = _make_update(user_id=8002, username=None, first_name="HiddenName", text="/start")
    await start_command(u2_start, _make_context(test_settings, db_session_factory))
    u2_board = u2_start.effective_message.reply_text.call_args_list[1].kwargs["reply_markup"]
    assert u2_board.inline_keyboard[0][0].text == "🟢 1"

    # User 1 sends payment screenshot photo -> forwarded to ADMIN_IDS (1001, 1002)
    u1_photo = _make_update(
        user_id=8001,
        username="player1",
        photo=[SimpleNamespace(file_id="photo_file_1")],
        caption="Paid via Telebirr",
    )
    ctx_photo1 = _make_context(test_settings, db_session_factory)
    await payment_screenshot_handler(u1_photo, ctx_photo1)
    assert "forwarded to the admin" in u1_photo.effective_message.reply_text.call_args[0][0].lower()
    assert ctx_photo1.bot.send_photo.call_count == 2
    forwarded_targets = [c.kwargs["chat_id"] for c in ctx_photo1.bot.send_photo.call_args_list]
    assert forwarded_targets == [1001, 1002]
    approve_cb_data1 = ctx_photo1.bot.send_photo.call_args_list[0].kwargs["reply_markup"].inline_keyboard[0][0].callback_data
    assert approve_cb_data1.startswith("pay_approve:")

    # Admin lists pending payments
    admin_list_pending = _make_update(user_id=1001, username="boss", text="/admin_payments")
    await admin_payments_command(
        admin_list_pending, _make_context(test_settings, db_session_factory)
    )
    assert "#001" in admin_list_pending.effective_message.reply_text.call_args[0][0]

    # Non-admin cannot approve payment
    non_admin_approve_q = SimpleNamespace(
        data=approve_cb_data1,
        answer=AsyncMock(),
        edit_message_caption=AsyncMock(),
        message=SimpleNamespace(reply_text=AsyncMock()),
    )
    await callback_query_handler(
        SimpleNamespace(
            effective_user=SimpleNamespace(id=9999, username="hacker", first_name="H", last_name=None),
            effective_message=non_admin_approve_q.message,
            effective_chat=SimpleNamespace(id=9999),
            callback_query=non_admin_approve_q,
        ),
        _make_context(test_settings, db_session_factory),
    )
    assert non_admin_approve_q.answer.call_args.kwargs["show_alert"] is True
    assert "not authorized" in non_admin_approve_q.answer.call_args[0][0].lower()

    # Admin 1001 approves User 1's screenshot -> #1 is confirmed & User 1 notified
    admin_approve_q1 = SimpleNamespace(
        data=approve_cb_data1,
        answer=AsyncMock(),
        edit_message_caption=AsyncMock(),
        message=SimpleNamespace(reply_text=AsyncMock()),
    )
    ctx_approve1 = _make_context(test_settings, db_session_factory)
    await callback_query_handler(
        SimpleNamespace(
            effective_user=SimpleNamespace(id=1001, username="boss", first_name="Admin", last_name=None),
            effective_message=admin_approve_q1.message,
            effective_chat=SimpleNamespace(id=1001),
            callback_query=admin_approve_q1,
        ),
        ctx_approve1,
    )
    assert "approved" in admin_approve_q1.answer.call_args[0][0].lower()
    assert "APPROVED" in admin_approve_q1.edit_message_caption.call_args.kwargs["caption"]
    assert any(
        c.kwargs["chat_id"] == 8001 and "#001" in c.kwargs["text"]
        for c in ctx_approve1.bot.send_message.call_args_list
    )

    # Now /start shows #1 in RED and #2 in GREEN
    u2_start_after = _make_update(user_id=8002, username=None, first_name="HiddenName", text="/start")
    await start_command(u2_start_after, _make_context(test_settings, db_session_factory))
    board_after = u2_start_after.effective_message.reply_text.call_args_list[1].kwargs["reply_markup"]
    assert board_after.inline_keyboard[0][0].text == "🔴 1"
    assert board_after.inline_keyboard[0][1].text == "🟢 2"

    # User 2 picks #2 via /ticket 2, sends document screenshot, admin approves -> triggers auto-draw!
    u2_ticket_cmd = _make_update(user_id=8002, username=None, first_name="HiddenName", text="/ticket 2")
    await get_ticket_command(
        u2_ticket_cmd, _make_context(test_settings, db_session_factory, args=["2"])
    )
    assert "#002" in u2_ticket_cmd.effective_message.reply_text.call_args[0][0]
    assert "CBE:10000000000" in u2_ticket_cmd.effective_message.reply_text.call_args[0][0]

    u2_doc = _make_update(
        user_id=8002,
        username=None,
        first_name="HiddenName",
        document=SimpleNamespace(file_id="doc_img_2"),
    )
    ctx_doc2 = _make_context(test_settings, db_session_factory)
    await payment_screenshot_handler(u2_doc, ctx_doc2)
    assert ctx_doc2.bot.send_document.call_count == 2
    approve_cb_data2 = ctx_doc2.bot.send_document.call_args_list[0].kwargs["reply_markup"].inline_keyboard[0][0].callback_data

    admin_approve_q2 = SimpleNamespace(
        data=approve_cb_data2,
        answer=AsyncMock(),
        edit_message_caption=AsyncMock(),
        message=SimpleNamespace(reply_text=AsyncMock()),
    )
    ctx_approve2 = _make_context(test_settings, db_session_factory)
    await callback_query_handler(
        SimpleNamespace(
            effective_user=SimpleNamespace(id=1001, username="boss", first_name="Admin", last_name=None),
            effective_message=admin_approve_q2.message,
            effective_chat=SimpleNamespace(id=1001),
            callback_query=admin_approve_q2,
        ),
        ctx_approve2,
    )
    sent_calls = ctx_approve2.bot.send_message.call_args_list
    chat_targets = [c.kwargs["chat_id"] for c in sent_calls]
    assert 8002 in chat_targets
    assert "@test_lottery_channel" in chat_targets
    assert 8001 in chat_targets

    # Ensure private first_name or numeric ID of user 2 is never leaked in channel announcement
    channel_msgs = [
        c.kwargs["text"] for c in sent_calls if c.kwargs["chat_id"] == "@test_lottery_channel"
    ]
    assert len(channel_msgs) == 1
    assert "HiddenName" not in channel_msgs[0]
    assert "8002" not in channel_msgs[0]
    assert f"Lottery #{lottery_id}" in channel_msgs[0]

    # /profile & /mytickets work
    u1_prof = _make_update(user_id=8001, username="player1", text="/profile")
    await profile_command(u1_prof, _make_context(test_settings, db_session_factory))
    assert "Confirmed Tickets: 1" in u1_prof.effective_message.reply_text.call_args[0][0]

    u1_mytickets = _make_update(user_id=8001, username="player1", text="/mytickets")
    await my_tickets_command(u1_mytickets, _make_context(test_settings, db_session_factory))
    assert "#001" in u1_mytickets.effective_message.reply_text.call_args[0][0]


@pytest.mark.asyncio
async def test_bot_admin_commands_authorization(
    test_settings: Settings,
    db_session_factory: sessionmaker[Session],
) -> None:
    non_admin = _make_update(user_id=9999, username="admin")
    await admin_create_command(
        non_admin,
        _make_context(
            test_settings,
            db_session_factory,
            args=["10", "|", "Hack", "|", "Prize"],
        ),
    )
    assert "not authorized" in non_admin.effective_message.reply_text.call_args[0][0].lower()

    real_admin = _make_update(user_id=1001, username="boss")
    await admin_create_command(
        real_admin,
        _make_context(
            test_settings,
            db_session_factory,
            args=["25", "|", "Admin", "Draw", "|", "Sticker", "Pack", "|", "1"],
        ),
    )
    create_reply = real_admin.effective_message.reply_text.call_args[0][0]
    assert "Created draft Lottery #1" in create_reply

    await admin_open_command(
        real_admin,
        _make_context(test_settings, db_session_factory, args=["1"]),
    )
    assert "is now OPEN" in real_admin.effective_message.reply_text.call_args[0][0]


@pytest.mark.asyncio
async def test_bot_start_shows_1_to_25_green_red_grid_and_rejection_keeps_green(
    test_settings: Settings,
    db_session_factory: sessionmaker[Session],
) -> None:
    session = db_session_factory()
    try:
        lottery = create_lottery(
            session,
            test_settings,
            actor_telegram_id=1001,
            title="25 Grid Lottery",
            prize_description="Prize",
            capacity=25,
            max_tickets_per_user=1,
            auto_open=True,
        )
        session.commit()
        lottery_id = lottery.id
    finally:
        session.close()

    # Check 5x5 keyboard structure directly (5 rows of 5 + 1 refresh row = 6 rows)
    markup = number_grid_inline_keyboard(lottery_id, 25, {3, 12})
    assert len(markup.inline_keyboard) == 6
    assert markup.inline_keyboard[0][0].text == "🟢 1"
    assert markup.inline_keyboard[0][2].text == "🔴 3"
    assert markup.inline_keyboard[2][1].text == "🔴 12"
    assert markup.inline_keyboard[4][4].text == "🟢 25"

    # /start sends main menu + 1..25 board
    u_start = _make_update(user_id=9101, username="grid_user", text="/start")
    await start_command(u_start, _make_context(test_settings, db_session_factory))
    assert u_start.effective_message.reply_text.call_count == 2
    board_call = u_start.effective_message.reply_text.call_args_list[1]
    board_markup = board_call.kwargs["reply_markup"]
    assert len(board_markup.inline_keyboard) == 6
    assert board_markup.inline_keyboard[0][0].text == "🟢 1"
    assert board_markup.inline_keyboard[4][4].text == "🟢 25"

    # Menu "Register" and "Pick a Number" buttons work
    u_reg = _make_update(user_id=9101, username="grid_user", text=BTN_REGISTER)
    await menu_text_router(u_reg, _make_context(test_settings, db_session_factory))
    assert "registration" in u_reg.effective_message.reply_text.call_args[0][0].lower()

    u_btn_pick = _make_update(user_id=9101, username="grid_user", text=BTN_GET_TICKET)
    await menu_text_router(u_btn_pick, _make_context(test_settings, db_session_factory))
    assert u_btn_pick.effective_message.reply_text.call_args.kwargs["reply_markup"].inline_keyboard[4][4].text == "🟢 25"

    # User picks #12 -> gets payment methods & cancel button
    cb_message = SimpleNamespace(reply_text=AsyncMock())
    cb_query = SimpleNamespace(
        data=f"pick:{lottery_id}:12:0",
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
        message=cb_message,
    )
    cb_update = SimpleNamespace(
        effective_user=SimpleNamespace(
            id=9101, username="grid_user", first_name="Grid", last_name=None
        ),
        effective_message=cb_message,
        effective_chat=SimpleNamespace(id=9101),
        callback_query=cb_query,
    )
    await callback_query_handler(
        cb_update, _make_context(test_settings, db_session_factory)
    )
    confirm_text = cb_message.reply_text.call_args[0][0]
    assert "#012" in confirm_text
    assert "CBE:10000000000" in confirm_text
    assert "TELEBIRR :0912705422" in confirm_text
    cancel_data = cb_message.reply_text.call_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data
    assert cancel_data.startswith("pay_cancel:")

    # User sends screenshot -> Admin rejects -> #12 remains green and user can pick again
    u_photo = _make_update(
        user_id=9101,
        username="grid_user",
        photo=[SimpleNamespace(file_id="bad_receipt")],
    )
    ctx_photo = _make_context(test_settings, db_session_factory)
    await payment_screenshot_handler(u_photo, ctx_photo)
    reject_cb_data = ctx_photo.bot.send_photo.call_args_list[0].kwargs["reply_markup"].inline_keyboard[0][1].callback_data
    assert reject_cb_data.startswith("pay_reject:")

    reject_q = SimpleNamespace(
        data=reject_cb_data,
        answer=AsyncMock(),
        edit_message_caption=AsyncMock(),
        message=cb_message,
    )
    ctx_reject = _make_context(test_settings, db_session_factory)
    await callback_query_handler(
        SimpleNamespace(
            effective_user=SimpleNamespace(id=1001, username="boss", first_name="Admin", last_name=None),
            effective_message=cb_message,
            effective_chat=SimpleNamespace(id=1001),
            callback_query=reject_q,
        ),
        ctx_reject,
    )
    assert "rejected" in reject_q.answer.call_args[0][0].lower()
    assert any(
        c.kwargs["chat_id"] == 9101 and "rejected" in c.kwargs["text"].lower()
        for c in ctx_reject.bot.send_message.call_args_list
    )

    # #12 is still green on /start and user 9101 can pick again
    u_start2 = _make_update(user_id=9101, username="grid_user", text="/start")
    await start_command(u_start2, _make_context(test_settings, db_session_factory))
    board2 = u_start2.effective_message.reply_text.call_args_list[1].kwargs["reply_markup"]
    assert board2.inline_keyboard[2][1].text == "🟢 12"


@pytest.mark.asyncio
async def test_bot_contact_share_and_multi_select_order_flow(
    test_settings: Settings,
    db_session_factory: sessionmaker[Session],
) -> None:
    session = db_session_factory()
    try:
        lottery = create_lottery(
            session,
            test_settings,
            actor_telegram_id=1001,
            title="Multi Order Grid",
            prize_description="Simulated Badge",
            capacity=25,
            max_tickets_per_user=3,
            auto_draw_on_full=False,
            auto_open=True,
        )
        session.commit()
        lottery_id = lottery.id
    finally:
        session.close()

    ctx = _make_context(test_settings, db_session_factory)
    user = SimpleNamespace(id=9501, username="multi_u", first_name="Multi", last_name=None)
    chat = SimpleNamespace(id=9501)

    contact_msg = SimpleNamespace(
        reply_text=AsyncMock(),
        contact=SimpleNamespace(phone_number="0912705422", user_id=9501),
    )
    await contact_handler(
        SimpleNamespace(
            effective_user=user,
            effective_message=contact_msg,
            effective_chat=chat,
        ),
        ctx,
    )
    assert "phone line verified" in contact_msg.reply_text.call_args[0][0].lower()

    msg = SimpleNamespace(reply_text=AsyncMock())
    for num in (4, 15):
        q = SimpleNamespace(
            data=f"toggle:{lottery_id}:{num}:0",
            answer=AsyncMock(),
            edit_message_text=AsyncMock(),
            message=msg,
        )
        await callback_query_handler(
            SimpleNamespace(
                effective_user=user,
                effective_message=msg,
                effective_chat=chat,
                callback_query=q,
            ),
            ctx,
        )

    create_q = SimpleNamespace(
        data=f"create_order:{lottery_id}:0",
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
        message=msg,
    )
    await callback_query_handler(
        SimpleNamespace(
            effective_user=user,
            effective_message=msg,
            effective_chat=chat,
            callback_query=create_q,
        ),
        ctx,
    )
    order_card_text = msg.reply_text.call_args[0][0]
    assert "#004, #015" in order_card_text
    assert "10 min" in order_card_text.lower()
    order_markup = msg.reply_text.call_args.kwargs["reply_markup"]
    confirm_cb = order_markup.inline_keyboard[0][0].callback_data
    assert confirm_cb.startswith("confirm_order:")

    confirm_q = SimpleNamespace(
        data=confirm_cb,
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
        message=msg,
    )
    await callback_query_handler(
        SimpleNamespace(
            effective_user=user,
            effective_message=msg,
            effective_chat=chat,
            callback_query=confirm_q,
        ),
        ctx,
    )
    confirmed_text = confirm_q.edit_message_text.call_args.kwargs["text"]
    assert "confirmed" in confirmed_text.lower()
    assert "#004, #015" in confirmed_text
