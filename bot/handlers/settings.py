"""Хэндлеры для настроек пользователя"""
import re

from aiogram import Router, F
from aiogram.filters import Command
from aiogram.types import (
    Message,
    CallbackQuery,
    ForceReply,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder
from sqlalchemy.ext.asyncio import AsyncSession

from config import Constants
from database.repository import UserRepository, ChatRepository
from bot.utils import build_settings_keyboard, build_subgroup_keyboard
from bot.utils.state_filters import StateFilter
from bot.services.state_manager import state_manager


router = Router()

def _format_settings_text(
    daily_notify: bool,
    notify_online: bool,
    online_minutes: int,
    notification_time: str | None,
    subgroup: int | None,
    is_sched_short: bool,
    show_subgroup: bool = True,
) -> str:
    text = "Настройки уведомлений\n\n"
    text += f"Ежедневные: {'✔️' if daily_notify else '❌'}\n"
    if daily_notify and notification_time:
        text += f"Время: {notification_time}\n"
    text += f"Онлайн-пары: {'✔️' if notify_online else '❌'}\n"
    if notify_online:
        text += f"Напоминать за: {online_minutes} мин\n"
    text += f"Сокращённое расписание: {'✔️' if is_sched_short else '❌'}\n"
    if show_subgroup and subgroup:
        text += f"Подгруппа: {subgroup}\n"
    return text


def _normalize_time_input(time_str: str) -> str | None:
    try:
        match = next(iter(re.finditer(r"(\d{1,2}):(\d{1,2})", time_str)))
        hours = int(match.group(1))
        minutes = int(match.group(2))
    except (StopIteration, ValueError, AttributeError):
        return None

    if hours < 0 or hours > 23 or minutes < 0 or minutes > 59:
        return None

    return f"{hours:02d}:{minutes:02d}"


async def _get_settings_context(
    session: AsyncSession,
    chat_id: int,
    user_id: int,
    is_group_chat: bool,
):
    if is_group_chat:
        chat = await ChatRepository.get_by_id(session, chat_id)
        if not chat or not chat.group:
            return None

        notification_time = chat.notification_time or Constants.DEFAULT_NOTIFICATION_TIME
        if not chat.notification_time:
            await ChatRepository.update(session, chat_id, notification_time=notification_time)

        return (
            chat.daily_notify_enabled,
            chat.notify_online,
            chat.online_notify_minutes,
            notification_time,
            None,
            chat.is_sched_short,
        )

    user = await UserRepository.get_by_id(session, user_id)
    if not user or not user.group:
        return None

    notification_time = user.notification_time or Constants.DEFAULT_NOTIFICATION_TIME
    if not user.notification_time:
        await UserRepository.update(session, user_id, notification_time=notification_time)

    return (
        user.daily_notify_enabled,
        user.notify_online,
        user.online_notify_minutes,
        notification_time,
        user.subgroup,
        user.is_sched_short,
    )


async def _render_settings(
    message: Message,
    session: AsyncSession,
    keyboard_cleanup_service=None,
    edit: bool = False,
    owner_id: int | None = None,
):
    is_group_chat = message.chat.type in ['group', 'supergroup']
    chat_id = message.chat.id
    user_id = message.from_user.id if is_group_chat else chat_id
    show_subgroup = not is_group_chat

    context = await _get_settings_context(session, chat_id, user_id, is_group_chat)
    if not context:
        await message.answer("Для начала установите группу командой /add")
        return None

    daily_notify, notify_online, online_minutes, notification_time, subgroup, is_sched_short = context
    text = _format_settings_text(
        daily_notify,
        notify_online,
        online_minutes,
        notification_time,
        subgroup,
        is_sched_short,
        show_subgroup,
    )

    keyboard = build_settings_keyboard(
        daily_notify,
        notify_online,
        online_minutes,
        notification_time,
        subgroup,
        is_sched_short,
        show_subgroup,
    )

    if edit:
        await message.edit_text(text, reply_markup=keyboard)
        sent_message = message
    else:
        sent_message = await message.answer(text, reply_markup=keyboard)

    state_manager.register_message_owner(
        sent_message,
        owner_id or message.from_user.id
    )

    if keyboard_cleanup_service:
        await keyboard_cleanup_service.schedule_clear(sent_message.chat.id, sent_message.message_id)

    return sent_message


@router.message(Command("settings"))
async def cmd_settings(message: Message, session: AsyncSession, keyboard_cleanup_service=None):
    """Команда /settings - настройки уведомлений"""
    await _render_settings(message, session, keyboard_cleanup_service, owner_id=message.from_user.id)


@router.callback_query(F.data.startswith("settings:"))
async def process_settings_callback(
    callback: CallbackQuery,
    session: AsyncSession,
    keyboard_cleanup_service=None
):
    """Обработка callback'ов настроек"""
    user_id = callback.from_user.id
    chat_id = callback.message.chat.id
    action = callback.data.split(":")[1]

    is_group_chat = callback.message.chat.type in ['group', 'supergroup']
    show_subgroup = not is_group_chat

    context = await _get_settings_context(session, chat_id, user_id, is_group_chat)
    if not context:
        await callback.answer("Сначала установите группу через /add", show_alert=True)
        return

    daily_notify, notify_online, online_minutes, notification_time, subgroup, is_sched_short = context

    if action == "toggle_daily":
        # Переключить ежедневные уведомления
        if is_group_chat:
            chat = await ChatRepository.get_by_id(session, chat_id)
            new_value = not chat.daily_notify_enabled
            notification_time = chat.notification_time or Constants.DEFAULT_NOTIFICATION_TIME
            await ChatRepository.update(
                session,
                chat_id,
                daily_notify_enabled=new_value,
                notification_time=notification_time if not chat.notification_time else chat.notification_time
            )
            await session.commit()
            daily_notify = new_value
            notify_online = chat.notify_online
            online_minutes = chat.online_notify_minutes
            notification_time = notification_time
            subgroup = None
        else:
            user = await UserRepository.get_by_id(session, user_id)
            new_value = not user.daily_notify_enabled
            notification_time = user.notification_time or Constants.DEFAULT_NOTIFICATION_TIME
            await UserRepository.update(
                session,
                user_id,
                daily_notify_enabled=new_value,
                notification_time=notification_time if not user.notification_time else user.notification_time
            )
            await session.commit()
            daily_notify = new_value
            notify_online = user.notify_online
            online_minutes = user.online_notify_minutes
            notification_time = notification_time
            subgroup = user.subgroup

        await callback.answer(
            f"Ежедневные уведомления {'включены' if new_value else 'выключены'}"
        )
        await callback.message.edit_text(
            _format_settings_text(daily_notify, notify_online, online_minutes, notification_time, subgroup, is_sched_short, show_subgroup),
            reply_markup=build_settings_keyboard(daily_notify, notify_online, online_minutes, notification_time, subgroup, is_sched_short, show_subgroup)
        )
        if keyboard_cleanup_service:
            await keyboard_cleanup_service.schedule_clear(chat_id, callback.message.message_id)

    elif action == "toggle_online":
        # Переключить уведомления об онлайн-парах
        if is_group_chat:
            chat = await ChatRepository.get_by_id(session, chat_id)
            new_value = not chat.notify_online
            await ChatRepository.update(
                session,
                chat_id,
                notify_online=new_value
            )
            await session.commit()
            daily_notify = chat.daily_notify_enabled
            notify_online = new_value
            online_minutes = chat.online_notify_minutes
            notification_time = chat.notification_time
            subgroup = None
        else:
            user = await UserRepository.get_by_id(session, user_id)
            new_value = not user.notify_online
            await UserRepository.update(
                session,
                user_id,
                notify_online=new_value
            )
            await session.commit()
            daily_notify = user.daily_notify_enabled
            notify_online = new_value
            online_minutes = user.online_notify_minutes
            notification_time = user.notification_time
            subgroup = user.subgroup

        await callback.answer(
            f"Уведомления об онлайн-парах {'включены' if new_value else 'выключены'}"
        )
        await callback.message.edit_text(
            _format_settings_text(daily_notify, notify_online, online_minutes, notification_time, subgroup, is_sched_short, show_subgroup),
            reply_markup=build_settings_keyboard(daily_notify, notify_online, online_minutes, notification_time, subgroup, is_sched_short, show_subgroup)
        )
        if keyboard_cleanup_service:
            await keyboard_cleanup_service.schedule_clear(chat_id, callback.message.message_id)

    elif action == "toggle_short":
        # Переключить сокращённый формат расписания
        if is_group_chat:
            chat = await ChatRepository.get_by_id(session, chat_id)
            new_value = not chat.is_sched_short
            await ChatRepository.update(
                session,
                chat_id,
                is_sched_short=new_value,
            )
            await session.commit()

            daily_notify = chat.daily_notify_enabled
            notify_online = chat.notify_online
            online_minutes = chat.online_notify_minutes
            notification_time = chat.notification_time or Constants.DEFAULT_NOTIFICATION_TIME
            subgroup = None
        else:
            user = await UserRepository.get_by_id(session, user_id)
            new_value = not user.is_sched_short
            await UserRepository.update(
                session,
                user_id,
                is_sched_short=new_value,
            )
            await session.commit()

            daily_notify = user.daily_notify_enabled
            notify_online = user.notify_online
            online_minutes = user.online_notify_minutes
            notification_time = user.notification_time or Constants.DEFAULT_NOTIFICATION_TIME
            subgroup = user.subgroup

        is_sched_short = new_value
        await callback.answer(
            "Сокращённое расписание " + ("включено" if new_value else "выключено")
        )
        await callback.message.edit_text(
            _format_settings_text(daily_notify, notify_online, online_minutes, notification_time, subgroup, is_sched_short, show_subgroup),
            reply_markup=build_settings_keyboard(daily_notify, notify_online, online_minutes, notification_time, subgroup, is_sched_short, show_subgroup)
        )
        if keyboard_cleanup_service:
            await keyboard_cleanup_service.schedule_clear(chat_id, callback.message.message_id)

    elif action == "change_online_minutes":
        # Изменить время напоминаний об онлайн-парах
        builder = InlineKeyboardBuilder()
        buttons = [
            ("5 минут", "online_minutes:5"),
            ("10 минут", "online_minutes:10"),
            ("15 минут", "online_minutes:15"),
        ]
        for text, data in buttons:
            builder.button(text=text, callback_data=data)
        builder.button(text="Назад", callback_data="settings:back")
        builder.adjust(1, 1, 1, 1)

        await callback.message.edit_text(
            "Выберите, за сколько минут напоминать об онлайн-паре:",
            reply_markup=builder.as_markup()
        )
        if keyboard_cleanup_service:
            await keyboard_cleanup_service.schedule_clear(chat_id, callback.message.message_id)
        await callback.answer()
        return

    elif action == "change_time":
        # Изменить время уведомлений
        builder = InlineKeyboardBuilder()
        builder.button(text="Отмена", callback_data="state_cancel:changing_notify_time")

        prompt_text = "Укажи время для ежедневных уведомлений в формате ЧЧ:ММ\nНапример: 08:00"

        prompt = await callback.message.answer(
            prompt_text,
            reply_markup=builder.as_markup()
        )

        state_manager.set_state(chat_id, user_id, {
            'action': 'changing_notify_time',
            'prompt_message_id': prompt.message_id,
        })
        if keyboard_cleanup_service:
            await keyboard_cleanup_service.schedule_clear(prompt.chat.id, prompt.message_id)
        state_manager.track_message(chat_id, user_id, prompt)
        await callback.answer("Жду время в формате ЧЧ:ММ")
        return

    elif action == "change_subgroup":
        # Изменить подгруппу
        if is_group_chat:
            await callback.answer("Подгруппы доступны только в личных чатах")
            return

        await callback.message.edit_text(
            "Выбери свою подгруппу:",
            reply_markup=build_subgroup_keyboard()
        )
        if keyboard_cleanup_service:
            await keyboard_cleanup_service.schedule_clear(chat_id, callback.message.message_id)
        await callback.answer()
        return

    elif action == "back":
        await _render_settings(callback.message, session, keyboard_cleanup_service, edit=True)
        await callback.answer()
        return

    elif action == "close":
        # Закрыть настройки
        state_manager.clear_message_owner(callback.message.chat.id, callback.message.message_id)
        await callback.message.delete()
        await callback.answer()
        return

    # Для остальных действий ответ уже отправлен выше
    # и сообщение отредактировано при необходимости


@router.callback_query(F.data.startswith("subgroup:"))
async def process_subgroup_callback(
    callback: CallbackQuery,
    session: AsyncSession,
    keyboard_cleanup_service=None,
):
    """Обработка выбора подгруппы"""
    user_id = callback.from_user.id
    action = callback.data.split(":")[1]

    if action == "back":
        await _render_settings(callback.message, session, keyboard_cleanup_service, edit=True)
        await callback.answer()
        return

    # Устанавливаем подгруппу
    subgroup = int(action) if action != "0" else None

    await UserRepository.update(session, user_id, subgroup=subgroup)
    await session.commit()

    await callback.answer(
        f"Подгруппа {'не выбрана' if not subgroup else subgroup}"
    )

    await _render_settings(callback.message, session, keyboard_cleanup_service, edit=True)


@router.callback_query(F.data.startswith("online_minutes:"))
async def process_online_minutes_callback(
    callback: CallbackQuery,
    session: AsyncSession,
    keyboard_cleanup_service=None,
):
    """Обработка выбора времени напоминания об онлайн-парах"""
    user_id = callback.from_user.id
    chat_id = callback.message.chat.id

    try:
        minutes = int(callback.data.split(":")[1])
    except (IndexError, ValueError):
        await callback.answer("Некорректное значение")
        return

    if callback.message.chat.type in ['group', 'supergroup']:
        await ChatRepository.update(session, chat_id, online_notify_minutes=minutes)
    else:
        await UserRepository.update(session, user_id, online_notify_minutes=minutes)

    await session.commit()

    await callback.answer(f"Напоминания будут за {minutes} минут")
    await _render_settings(callback.message, session, keyboard_cleanup_service, edit=True)


@router.callback_query(F.data.startswith("state_cancel:"))
async def cancel_state(callback: CallbackQuery, session: AsyncSession):
    chat_id = callback.message.chat.id
    user_id = callback.from_user.id if callback.message.chat.type in ['group', 'supergroup'] else chat_id
    action = callback.data.split(":", maxsplit=1)[1] if ":" in callback.data else None

    state = state_manager.get_state(chat_id, user_id)
    if not state or (action and state.get('action') != action):
        await callback.answer("Нет активного действия")
        return

    state_manager.delete_state(chat_id, user_id)
    await callback.answer("Действие отменено")
    await cmd_settings(callback.message, session)


@router.message(StateFilter(['changing_notify_time']))
async def process_notification_time(message: Message, session: AsyncSession):
    """Обработка времени уведомлений"""
    user_id = message.from_user.id
    chat_id = message.chat.id

    state = state_manager.get_state(chat_id, user_id)
    if not state or state.get('action') != 'changing_notify_time':
        return

    normalized_time = _normalize_time_input(message.text)

    if not normalized_time:
        await message.answer("❌ Некорректный формат времени. Используй ЧЧ:ММ")
        return

    # Сохраняем время
    if message.chat.type in ['group', 'supergroup']:
        await ChatRepository.update(session, chat_id, notification_time=normalized_time)
    else:
        await UserRepository.update(session, user_id, notification_time=normalized_time)

    await session.commit()
    
    state_manager.delete_state(chat_id, user_id)
    
    await message.answer(f"✅ Время уведомлений установлено: {normalized_time}")
    
    # Показываем обновленные настройки
    await cmd_settings(message, session)
