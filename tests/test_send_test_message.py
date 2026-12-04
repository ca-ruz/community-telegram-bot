"""Tests for the primary-admin one-recipient test-message workflow."""

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

from bot.handlers import admin


def _state():
    """Build a small roster with one member and one subscriber-only user."""
    return {
        "members": {
            "member-007": {"name": "Chris", "telegram_id": 707},
        },
        "subscribers": {707, 808},
        "telegram_metadata": {
            "users": {"808": {"display_name": "Subscriber 808"}},
        },
    }


def _command_update(text, *, user_id=42, chat_type="private"):
    """Build an admin command update with an async reply stub."""
    return SimpleNamespace(
        effective_user=SimpleNamespace(id=user_id),
        effective_chat=SimpleNamespace(type=chat_type),
        message=SimpleNamespace(text=text, reply_text=AsyncMock()),
    )


def _callback_update(data, *, user_id=42, chat_type="private"):
    """Build a callback update with async Telegram response stubs."""
    query = SimpleNamespace(
        from_user=SimpleNamespace(id=user_id),
        data=data,
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
    )
    return SimpleNamespace(
        effective_user=SimpleNamespace(id=user_id),
        effective_chat=SimpleNamespace(type=chat_type),
        callback_query=query,
    )


def _context():
    """Build command state and a fake Telegram bot."""
    return SimpleNamespace(
        user_data={},
        bot=SimpleNamespace(send_message=AsyncMock()),
    )


def test_recipient_resolution_accepts_member_id_and_known_subscriber():
    """Member IDs and registered subscriber IDs resolve to one private user."""
    state = _state()

    error, member = admin._resolve_sendtest_recipient("member-007", state)
    assert error is None
    assert member == {
        "telegram_id": 707,
        "label": "Chris",
        "member_id": "member-007",
    }

    error, subscriber = admin._resolve_sendtest_recipient("808", state)
    assert error is None
    assert subscriber == {
        "telegram_id": 808,
        "label": "Subscriber 808",
        "member_id": None,
    }


def test_recipient_resolution_rejects_unregistered_or_group_ids():
    """Only known positive user IDs are eligible; group IDs are refused."""
    for target in ("-100123", "999", "unknown"):
        error, recipient = admin._resolve_sendtest_recipient(target, _state())
        assert error
        assert recipient is None


def test_sendtest_requires_primary_admin_and_private_chat():
    """Unauthorized and group-chat requests cannot stage a test message."""
    context = _context()
    unauthorized = _command_update(
        "/sendtest member-007 | Test", user_id=99
    )
    asyncio.run(admin.send_test_message(unauthorized, context, 42, _state()))
    unauthorized.message.reply_text.assert_not_awaited()
    assert admin.SENDTEST_PENDING_KEY not in context.user_data

    group_update = _command_update(
        "/sendtest member-007 | Test", chat_type="group"
    )
    asyncio.run(admin.send_test_message(group_update, context, 42, _state()))
    assert "chat privado" in group_update.message.reply_text.await_args.args[0]
    assert admin.SENDTEST_PENDING_KEY not in context.user_data


def test_sendtest_previews_target_and_waits_for_confirmation():
    """A valid command previews one recipient without sending the message."""
    context = _context()
    update = _command_update("/sendtest member-007 | Prueba de entrega")

    asyncio.run(admin.send_test_message(update, context, 42, _state()))

    preview = update.message.reply_text.await_args
    assert "Chris" in preview.args[0]
    assert "707" in preview.args[0]
    assert "Prueba de entrega" in preview.args[0]
    buttons = preview.kwargs["reply_markup"].inline_keyboard[0]
    assert [button.text for button in buttons] == ["✅ Enviar", "Cancelar"]
    assert context.bot.send_message.await_count == 0
    assert admin.SENDTEST_PENDING_KEY in context.user_data


def test_sendtest_rejects_invalid_payload_and_oversized_message():
    """Malformed commands and oversized text do not create pending sends."""
    context = _context()
    missing_message = _command_update("/sendtest member-007")
    asyncio.run(admin.send_test_message(missing_message, context, 42, _state()))
    assert "Uso:" in missing_message.message.reply_text.await_args.args[0]

    oversized = _command_update(
        "/sendtest member-007 | " + "x" * (admin.SENDTEST_MAX_MESSAGE_LENGTH + 1)
    )
    asyncio.run(admin.send_test_message(oversized, context, 42, _state()))
    assert "no puede superar" in oversized.message.reply_text.await_args.args[0]
    assert admin.SENDTEST_PENDING_KEY not in context.user_data


def test_confirmation_sends_once_and_replay_does_not_resend():
    """Confirmation sends one DM; a replayed button cannot send it again."""
    context = _context()
    command = _command_update("/sendtest member-007 | Prueba privada")
    asyncio.run(admin.send_test_message(command, context, 42, _state()))
    callback_data = command.message.reply_text.await_args.kwargs[
        "reply_markup"
    ].inline_keyboard[0][0].callback_data

    confirmation = _callback_update(callback_data)
    asyncio.run(
        admin.handle_send_test_message_confirmation(confirmation, context, 42)
    )

    context.bot.send_message.assert_awaited_once_with(
        chat_id=707,
        text="Prueba privada",
    )
    assert "aceptó el mensaje" in confirmation.callback_query.edit_message_text.await_args.args[0]
    assert admin.SENDTEST_PENDING_KEY not in context.user_data

    replay = _callback_update(callback_data)
    asyncio.run(admin.handle_send_test_message_confirmation(replay, context, 42))
    context.bot.send_message.assert_awaited_once()
    replay.callback_query.answer.assert_awaited_once()


def test_confirmation_rejects_unauthorized_user_and_supports_cancel():
    """Only the primary admin can confirm, and cancel sends nothing."""
    context = _context()
    command = _command_update("/sendtest member-007 | Do not send")
    asyncio.run(admin.send_test_message(command, context, 42, _state()))
    callback_data = command.message.reply_text.await_args.kwargs[
        "reply_markup"
    ].inline_keyboard[0][0].callback_data

    unauthorized = _callback_update(callback_data, user_id=99)
    asyncio.run(
        admin.handle_send_test_message_confirmation(unauthorized, context, 42)
    )
    assert "permisos" in unauthorized.callback_query.answer.await_args.args[0]
    context.bot.send_message.assert_not_awaited()

    cancel_data = callback_data.replace("sendtest_confirm:", "sendtest_cancel:")
    canceled = _callback_update(cancel_data)
    asyncio.run(admin.handle_send_test_message_confirmation(canceled, context, 42))
    context.bot.send_message.assert_not_awaited()
    assert "No se mandó" in canceled.callback_query.edit_message_text.await_args.args[0]
    assert admin.SENDTEST_PENDING_KEY not in context.user_data


def test_confirmation_in_group_chat_cannot_send():
    """Confirmation callbacks are rejected outside private chats."""
    context = _context()
    command = _command_update("/sendtest member-007 | Private only")
    asyncio.run(admin.send_test_message(command, context, 42, _state()))
    callback_data = command.message.reply_text.await_args.kwargs[
        "reply_markup"
    ].inline_keyboard[0][0].callback_data
    group_callback = _callback_update(callback_data, chat_type="group")

    asyncio.run(
        admin.handle_send_test_message_confirmation(group_callback, context, 42)
    )

    assert "chat privado" in group_callback.callback_query.answer.await_args.args[0]
    context.bot.send_message.assert_not_awaited()


def test_confirmation_expires_without_sending():
    """A preview older than its confirmation window cannot be delivered."""
    context = _context()
    command = _command_update("/sendtest member-007 | Expired preview")
    asyncio.run(admin.send_test_message(command, context, 42, _state()))
    callback_data = command.message.reply_text.await_args.kwargs[
        "reply_markup"
    ].inline_keyboard[0][0].callback_data
    context.user_data[admin.SENDTEST_PENDING_KEY]["created_at"] = (
        datetime.now(timezone.utc).timestamp()
        - admin.SENDTEST_CONFIRMATION_TTL_SECONDS
        - 1
    )

    expired = _callback_update(callback_data)
    asyncio.run(admin.handle_send_test_message_confirmation(expired, context, 42))

    context.bot.send_message.assert_not_awaited()
    assert "No se envió" in expired.callback_query.edit_message_text.await_args.args[0]
    assert admin.SENDTEST_PENDING_KEY not in context.user_data


def test_delivery_failure_is_reported_without_logging_message_body(caplog):
    """Delivery errors are reported and the test text is not logged."""
    context = _context()
    context.bot.send_message.side_effect = RuntimeError("Telegram unavailable")
    command = _command_update("/sendtest member-007 | PRIVATE TEST BODY")
    asyncio.run(admin.send_test_message(command, context, 42, _state()))
    callback_data = command.message.reply_text.await_args.kwargs[
        "reply_markup"
    ].inline_keyboard[0][0].callback_data

    confirmation = _callback_update(callback_data)
    asyncio.run(
        admin.handle_send_test_message_confirmation(confirmation, context, 42)
    )

    assert "No se pudo entregar" in confirmation.callback_query.edit_message_text.await_args.args[0]
    assert "PRIVATE TEST BODY" not in caplog.text
