"""Мидлварь для защиты callback-кнопок по владельцу сообщения."""
from typing import Any, Awaitable, Callable, Dict

from aiogram import BaseMiddleware
from aiogram.enums import ChatType
from aiogram.types import CallbackQuery

from bot.services.state_manager import state_manager


class CallbackOwnerMiddleware(BaseMiddleware):
    """Ограничивает нажатия inline-кнопок в группах только владельцем сообщения."""

    async def __call__(
        self,
        handler: Callable[[CallbackQuery, Dict[str, Any]], Awaitable[Any]],
        event: CallbackQuery,
        data: Dict[str, Any],
    ) -> Any:
        message = event.message
        if not message:
            return await handler(event, data)

        if message.chat.type not in {ChatType.GROUP, ChatType.SUPERGROUP}:
            return await handler(event, data)

        owner_id = state_manager.get_message_owner(message.chat.id, message.message_id)

        if owner_id is None:
            # Неизвестный владелец — пропускаем обработку, чтобы не ломать старые сообщения
            return await handler(event, data)

        if owner_id != event.from_user.id:
            try:
                await event.answer("Эта кнопка не для тебя", show_alert=True)
            except Exception:
                pass
            return None

        return await handler(event, data)
