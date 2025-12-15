"""
Хэндлеры для администраторов
"""
from aiogram import Router, F
from aiogram.enums import MessageEntityType, ParseMode
from aiogram.filters import Command
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.utils.text_decorations import markdown_decoration as md
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func
from datetime import datetime, timedelta
from contextlib import suppress

from database.repository import BanRepository, UserRepository, ChatRepository, AdminRepository
from database.models import User, Chat, Holiday
from bot.middleware.auth import check_permission
from config import AdminPermissions
from bot.utils import extract_group_from_text, StateFilter
from bot.services.state_manager import state_manager
from bot.utils.message_queue import MessageQueue, MessagePriority
from loguru import logger
from sqlalchemy import delete

ADMIN_PERMISSION_DESCRIPTIONS = {
    AdminPermissions.BAN_USER: "банить пользователей",
    AdminPermissions.UNBAN_USER: "разбанивать пользователей",
    AdminPermissions.LIST_BANS: "просматривать список банов",
    AdminPermissions.ADD_HOLIDAYS: "добавлять каникулы",
    AdminPermissions.DELETE_HOLIDAYS: "удалять каникулы",
    AdminPermissions.LIST_HOLIDAYS: "просматривать список каникул",
    AdminPermissions.BROADCAST: "рассылать сообщения",
    AdminPermissions.FEEDBACK_READ: "читать фидбек",
    AdminPermissions.FEEDBACK_REPLY: "отвечать на фидбек",
    AdminPermissions.LIST_BLOCKED: "смотреть блокировки",
    AdminPermissions.STAT_COMMAND: "просматривать статистику",
    AdminPermissions.MANAGE_ADMIN_PERMISSIONS: "управлять правами администраторов",
}

router = Router()


async def _send_usage_md(message: Message, usage: str, example: str | None = None):
    escaped_usage = md.quote(usage)
    lines = [f"*{escaped_usage}*"]
    if example:
        lines.append(md.quote(example))
    return await message.answer("\n".join(lines), parse_mode=ParseMode.MARKDOWN_V2)


async def _find_user_by_username(session: AsyncSession, username: str):
    result = await session.execute(
        select(User).where(func.lower(User.username) == username.lower())
    )
    return result.scalar_one_or_none()


async def _resolve_username_from_api(message: Message, username: str):
    """Попробовать получить пользователя через Telegram API, если нет в БД."""
    if not username:
        return None

    query = username if username.startswith('@') else f"@{username}"
    with suppress(Exception):
        chat = await message.bot.get_chat(query)
        if chat and chat.type == "private":
            return chat
    return None


async def _resolve_target_user(message: Message, session: AsyncSession, arg_index: int = 1):
    """Возвращает ID пользователя из ответа, упоминания или аргумента команды."""
    if message.reply_to_message and message.reply_to_message.from_user:
        user = message.reply_to_message.from_user
        return user.id, user.username or user.full_name

    parts = message.text.split()
    target_token = parts[arg_index] if len(parts) > arg_index else None

    if message.entities:
        for entity in message.entities:
            if entity.type == MessageEntityType.TEXT_MENTION and entity.user:
                return entity.user.id, entity.user.username or entity.user.full_name
            if entity.type == MessageEntityType.MENTION:
                mention = message.text[entity.offset:entity.offset + entity.length]
                username = mention.lstrip('@')
                user = await _find_user_by_username(session, username)
                if user:
                    return user.userid, f"@{username}"
                api_user = await _resolve_username_from_api(message, username)
                if api_user:
                    return api_user.id, f"@{username}"

    if target_token:
        if target_token.startswith('@'):
            username = target_token.lstrip('@')
            user = await _find_user_by_username(session, username)
            if user:
                return user.userid, f"@{username}"
            api_user = await _resolve_username_from_api(message, username)
            if api_user:
                return api_user.id, f"@{username}"
            return None, target_token

        try:
            return int(target_token), target_token
        except ValueError:
            return None, target_token

    return None, None


@router.message(Command("ban_user"))
async def cmd_ban_user(
    message: Message,
    session: AsyncSession,
    is_global_admin: bool
):
    """Команда /ban_user - забанить пользователя"""
    # Проверка прав
    if not is_global_admin:
        has_perm = await check_permission(
            AdminPermissions.BAN_USER,
            {'is_global_admin': is_global_admin, 'user_id': message.from_user.id},
            session
        )
        if not has_perm:
            await message.answer("🛡️ У вас нет прав для этой команды")
            return

    parts = message.text.split()
    try:
        duration = int(parts[2]) if len(parts) > 2 else 60
    except ValueError:
        await message.answer("❌ Укажи длительность в минутах цифрами")
        return

    user_id, target_label = await _resolve_target_user(message, session)
    if not user_id:
        if target_label:
            await message.answer(
                f"❌ Пользователь {md.quote(str(target_label))} не найден",
                parse_mode=ParseMode.MARKDOWN_V2,
            )
            return
        await message.answer(
            md.quote(
                "Использование: /ban_user @username|id [минуты]\n"
                "Пример: /ban_user @username 60"
            ),
            parse_mode=ParseMode.MARKDOWN_V2,
        )
        return

    # Баним
    ban_until = int((datetime.now() + timedelta(minutes=duration)).timestamp() * 1000)

    try:
        ban, created, previous_until = await BanRepository.create_or_update(
            session, user_id, ban_until, by_admin=True
        )
        await session.commit()
    except Exception as exc:  # noqa: BLE001
        logger.exception("Failed to ban user %s: %s", user_id, exc)
        await message.answer(
            "❌ Не удалось заблокировать пользователя. Попробуйте позже.",
            parse_mode=ParseMode.MARKDOWN_V2,
        )
        return

    display_name = target_label or user_id
    until_text = datetime.fromtimestamp(ban.ban_until / 1000).strftime('%d.%m.%Y %H:%M')

    if created:
        await message.answer(
            f"✅ Пользователь {md.quote(str(display_name))} забанен до {md.quote(until_text)}",
            parse_mode=ParseMode.MARKDOWN_V2,
        )
    else:
        previous_text = ""
        if previous_until:
            previous_str = datetime.fromtimestamp(previous_until / 1000).strftime('%d.%m.%Y %H:%M')
            previous_text = " " + md.quote(f"(ранее до {previous_str})")

        await message.answer(
            (
                "🔁 Бан для "
                f"{md.quote(str(display_name))} обновлен до {md.quote(until_text)}"
                f"{previous_text}"
            ),
            parse_mode=ParseMode.MARKDOWN_V2,
        )


@router.message(Command("unban_user"))
async def cmd_unban_user(
    message: Message,
    session: AsyncSession,
    is_global_admin: bool
):
    """Команда /unban_user - разбанить пользователя"""
    if not is_global_admin:
        has_perm = await check_permission(
            AdminPermissions.UNBAN_USER,
            {'is_global_admin': is_global_admin, 'user_id': message.from_user.id},
            session
        )
        if not has_perm:
            await message.answer("🛡️ У вас нет прав для этой команды")
            return

    user_id, target_label = await _resolve_target_user(message, session)
    if not user_id:
        if target_label:
            await message.answer(
                f"❌ Пользователь {md.quote(str(target_label))} не найден",
                parse_mode=ParseMode.MARKDOWN_V2,
            )
            return
        await message.answer(
            md.quote("Использование: /unban_user @username|id"),
            parse_mode=ParseMode.MARKDOWN_V2,
        )
        return

    # Разбаниваем
    await BanRepository.delete(session, user_id)
    await session.commit()

    display_name = target_label or user_id
    await message.answer(
        f"✅ Пользователь {md.quote(str(display_name))} разбанен",
        parse_mode=ParseMode.MARKDOWN_V2,
    )


@router.message(Command("list_bans"))
async def cmd_list_bans(
    message: Message,
    session: AsyncSession,
    is_global_admin: bool
):
    """Команда /list_bans - список активных банов"""
    if not is_global_admin:
        has_perm = await check_permission(
            AdminPermissions.LIST_BANS,
            {'is_global_admin': is_global_admin, 'user_id': message.from_user.id},
            session
        )
        if not has_perm:
            await message.answer("🛡️ У вас нет прав для этой команды")
            return

    current_timestamp = int(datetime.now().timestamp() * 1000)
    bans = await BanRepository.get_all_active(session, current_timestamp)

    if not bans:
        await message.answer("Активных банов нет")
        return

    usernames: dict[int, str | None] = {}
    banned_user_ids = [ban.userid for ban in bans]
    if banned_user_ids:
        result = await session.execute(
            select(User.userid, User.username).where(User.userid.in_(banned_user_ids))
        )
        usernames = {row.userid: row.username for row in result}

    lines = ["📋 Активные баны:", ""]
    for ban in bans:
        ban_until = datetime.fromtimestamp(ban.ban_until / 1000)
        username = usernames.get(ban.userid)
        user_label = (
            f"@{username} (ID {ban.userid})" if username else f"ID {ban.userid}"
        )
        lines.append(
            f"• {md.quote(user_label)} до {md.quote(ban_until.strftime('%d.%m.%Y %H:%M'))}"
        )

    await message.answer("\n".join(lines), parse_mode=ParseMode.MARKDOWN_V2)


@router.message(Command("broadcast"))
async def cmd_broadcast(
    message: Message,
    session: AsyncSession,
    is_global_admin: bool
):
    """Команда /broadcast - рассылка сообщений"""
    if not is_global_admin:
        has_perm = await check_permission(
            AdminPermissions.BROADCAST,
            {'is_global_admin': is_global_admin, 'user_id': message.from_user.id},
            session
        )
        if not has_perm:
            await message.answer("🛡️ Эта команда доступна только администраторам")
            return

    prompt_message = await message.answer(
        "📢 Функция рассылки\n\n"
        "Отправь следующее сообщение, которое будет разослано всем пользователям.\n"
        "Используй /cancel или кнопку ниже для отмены.",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="❌ Отмена", callback_data="broadcast:cancel")]
            ]
        )
    )

    state_manager.set_state(message.chat.id, message.from_user.id, {
        'action': 'awaiting_broadcast',
        'prompt_message_id': prompt_message.message_id,
        'prompt_chat_id': prompt_message.chat.id
    })
    state_manager.track_message(message.chat.id, message.from_user.id, prompt_message)


@router.message(Command("cancel"))
async def cmd_cancel(message: Message):
    """Команда /cancel - отмена текущего действия"""
    user_id = message.from_user.id
    chat_id = message.chat.id

    state = state_manager.get_state(chat_id, user_id)
    if not state:
        await message.answer("❌ Нет активных действий для отмены")
        return

    action = state.get('action')

    prompt_message_id = state.get('prompt_message_id')
    prompt_chat_id = state.get('prompt_chat_id', chat_id)

    # Удаляем состояние
    state_manager.delete_state(chat_id, user_id)

    if prompt_message_id:
        with suppress(Exception):
            await message.bot.edit_message_reply_markup(
                chat_id=prompt_chat_id,
                message_id=prompt_message_id,
                reply_markup=None
            )
            state_manager.clear_message_owner(prompt_chat_id, prompt_message_id)
            state_manager.clear_message_owner(prompt_chat_id, prompt_message_id)

    if action == 'awaiting_broadcast':
        await message.answer("✅ Рассылка отменена")
    elif action == 'awaiting_compare_groups':
        await message.answer("✅ Сравнение групп отменено")
    elif action == 'compare_teacher':
        await message.answer("✅ Сравнение с преподавателем отменено")
    elif action in ['awaiting_feedback', 'replying_feedback']:
        await message.answer("✅ Работа с фидбеком отменена")
    else:
        await message.answer("✅ Действие отменено")


@router.message(Command("grant_permission"))
async def cmd_grant_permission(
    message: Message,
    session: AsyncSession,
    is_global_admin: bool
):
    if not is_global_admin:
        await message.answer("🛡️ Только глобальные администраторы могут управлять правами")
        return

    parts = message.text.split(maxsplit=2)
    if len(parts) < 3:
        await _send_usage_md(
            message,
            "Использование: /grant_permission <user_id|@username> <permission>",
        )
        return

    target_id, target_label = await _resolve_target_user(message, session, arg_index=1)
    if not target_id:
        await message.answer(f"❌ Пользователь {target_label or parts[1]} не найден")
        return

    permission = parts[2]
    if permission not in ADMIN_PERMISSION_DESCRIPTIONS:
        await message.answer("❌ Неизвестное право. Доступные: " + ", ".join(ADMIN_PERMISSION_DESCRIPTIONS.keys()))
        return

    await AdminRepository.grant_permission(session, target_id, permission)
    await session.commit()
    await message.answer(
        f"✅ Право '{permission}' ({ADMIN_PERMISSION_DESCRIPTIONS[permission]}) выдано пользователю {target_id}"
    )


@router.message(Command("revoke_permission"))
async def cmd_revoke_permission(
    message: Message,
    session: AsyncSession,
    is_global_admin: bool
):
    if not is_global_admin:
        await message.answer("🛡️ Только глобальные администраторы могут управлять правами")
        return

    parts = message.text.split(maxsplit=2)
    if len(parts) < 3:
        await _send_usage_md(
            message,
            "Использование: /revoke_permission <user_id|@username> <permission>",
        )
        return

    target_id, target_label = await _resolve_target_user(message, session, arg_index=1)
    if not target_id:
        await message.answer(f"❌ Пользователь {target_label or parts[1]} не найден")
        return

    permission = parts[2]
    if permission not in ADMIN_PERMISSION_DESCRIPTIONS:
        await message.answer("❌ Неизвестное право. Доступные: " + ", ".join(ADMIN_PERMISSION_DESCRIPTIONS.keys()))
        return

    await AdminRepository.revoke_permission(session, target_id, permission)
    await session.commit()
    await message.answer(
        f"♻️ Право '{permission}' отозвано у пользователя {target_id}"
    )


@router.message(Command("list_permissions"))
async def cmd_list_permissions(
    message: Message,
    session: AsyncSession,
    is_global_admin: bool
):
    if not is_global_admin:
        await message.answer("🛡️ Только глобальные администраторы могут управлять правами")
        return

    parts = message.text.split(maxsplit=1)
    if len(parts) < 2:
        await _send_usage_md(
            message,
            "Использование: /list_permissions <user_id|@username>",
        )
        return

    target_id, target_label = await _resolve_target_user(message, session, arg_index=1)
    if not target_id:
        await message.answer(f"❌ Пользователь {target_label or parts[1]} не найден")
        return

    perms = await AdminRepository.list_admin_permissions(session, target_id)
    if not perms:
        await message.answer(f"У пользователя {target_id} нет дополнительных прав")
        return

    lines = [f"• {p} — {ADMIN_PERMISSION_DESCRIPTIONS.get(p, 'описание недоступно')}" for p in perms]
    await message.answer("Права пользователя:\n" + "\n".join(lines))


@router.callback_query(F.data == "broadcast:cancel")
async def process_broadcast_cancel(callback: CallbackQuery):
    chat_id = callback.message.chat.id
    user_id = callback.from_user.id
    state = state_manager.get_state(chat_id, user_id)

    callback_response = "Отменено"

    if state and state.get('action') == 'awaiting_broadcast':
        state_manager.delete_state(chat_id, user_id)
        with suppress(Exception):
            await callback.message.edit_reply_markup()
            state_manager.clear_message_owner_for(callback.message)
        await callback.message.answer("✅ Рассылка отменена")
    else:
        callback_response = "Нет активной рассылки"

    with suppress(Exception):
        await callback.answer(callback_response)


@router.message(Command("stat"))
async def cmd_stat(
    message: Message,
    session: AsyncSession,
    is_global_admin: bool
):
    """Команда /stat - статистика бота"""
    if not is_global_admin:
        has_perm = await check_permission(
            AdminPermissions.STAT_COMMAND,
            {'is_global_admin': is_global_admin, 'user_id': message.from_user.id},
            session
        )
        if not has_perm:
            await message.answer("🛡️ У вас нет прав для этой команды")
            return
    # Считаем статистику
    try:
        total_users = await session.scalar(select(func.count(User.userid)))
        total_chats = await session.scalar(select(func.count(Chat.chatid)))
        users_with_group = await session.scalar(
            select(func.count(User.userid)).where(User.group != "")
        )
        text = (
            f"📊 Статистика бота\n\n"
            f"👥 Всего пользователей: {total_users}\n"
            f"💬 Всего чатов: {total_chats}\n"
            f"✅ Пользователей с группой: {users_with_group}\n"
        )
    except Exception as e:
        text = (
            f"📊 Статистика бота\n\n"
            f"❌ Ошибка подключения к базе данных\n"
            f"Детали: {str(e)}\n\n"
            f"Убедитесь, что:\n"
            f"• База данных запущена\n"
            f"• Настройки подключения корректны\n"
            f"• Миграции применены"
        )

    await message.answer(text)


@router.message(Command("add_holidays"))
async def cmd_add_holidays(
    message: Message,
    session: AsyncSession,
    is_global_admin: bool
):
    """Команда /add_holidays - добавить каникулы"""
    if not is_global_admin:
        has_perm = await check_permission(
            AdminPermissions.ADD_HOLIDAYS,
            {'is_global_admin': is_global_admin, 'user_id': message.from_user.id},
            session
        )
        if not has_perm:
            await message.answer("🛡️ У вас нет прав для этой команды")
            return

    # Формат: /add_holidays <group|all> DD.MM.YYYY DD.MM.YYYY <type>
    parts = message.text.split(maxsplit=4)
    if len(parts) < 5:
        await _send_usage_md(
            message,
            "Использование: /add_holidays <group|all> DD.MM.YYYY DD.MM.YYYY <тип>",
            "Пример: /add_holidays 241-362 01.01.2024 10.01.2024 Зимние каникулы",
        )
        return

    group = parts[1]
    start_date = parts[2]
    end_date = parts[3]
    holiday_type = parts[4]

    holiday = Holiday(
        group=group,
        start_date=start_date,
        end_date=end_date,
        type=holiday_type
    )
    session.add(holiday)
    await session.commit()

    await message.answer(
        f"✅ Каникулы добавлены:\n"
        f"Группа: {group}\n"
        f"Период: {start_date} - {end_date}\n"
        f"Тип: {holiday_type}"
    )


@router.message(Command("list_holidays"))
async def cmd_list_holidays(
    message: Message,
    session: AsyncSession,
    is_global_admin: bool
):
    if not is_global_admin:
        has_perm = await check_permission(
            AdminPermissions.LIST_HOLIDAYS,
            {'is_global_admin': is_global_admin, 'user_id': message.from_user.id},
            session
        )
        if not has_perm:
            await message.answer("🛡️ У вас нет прав для этой команды")
            return

    result = await session.execute(select(Holiday).order_by(Holiday.start_date))
    holidays = list(result.scalars().all())
    if not holidays:
        await message.answer("Список каникул пуст")
        return

    lines = [
        f"{holiday.id}. {holiday.group} — {holiday.start_date} → {holiday.end_date} ({holiday.type})"
        for holiday in holidays
    ]
    await message.answer("📅 Список каникул:\n" + "\n".join(lines))


@router.message(Command("del_holidays"))
async def cmd_delete_holidays(
    message: Message,
    session: AsyncSession,
    is_global_admin: bool
):
    if not is_global_admin:
        has_perm = await check_permission(
            AdminPermissions.DELETE_HOLIDAYS,
            {'is_global_admin': is_global_admin, 'user_id': message.from_user.id},
            session
        )
        if not has_perm:
            await message.answer("🛡️ У вас нет прав для этой команды")
            return

    parts = message.text.split()
    if len(parts) < 2:
        await _send_usage_md(message, "Использование: /del_holidays <id>")
        return

    try:
        holiday_id = int(parts[1])
    except ValueError:
        await message.answer("❌ Укажите числовой ID каникул")
        return

    result = await session.execute(delete(Holiday).where(Holiday.id == holiday_id))
    await session.commit()
    if result.rowcount and result.rowcount > 0:
        await message.answer(f"✅ Каникулы с ID {holiday_id} удалены")
    else:
        await message.answer("❌ Каникулы с таким ID не найдены")


@router.message(StateFilter(['awaiting_broadcast']))
async def process_broadcast_message(
    message: Message,
    session: AsyncSession,
    message_queue: MessageQueue
):
    """Обработка сообщения для рассылки"""
    user_id = message.from_user.id
    chat_id = message.chat.id
    
    logger.info(f"Processing broadcast message from user {user_id}")
    
    state = state_manager.get_state(chat_id, user_id)
    if not state:
        logger.warning(f"No state found for user {user_id}")
        return
    
    prompt_message_id = state.get('prompt_message_id')
    prompt_chat_id = state.get('prompt_chat_id', chat_id)

    if prompt_message_id:
        with suppress(Exception):
            await message.bot.edit_message_reply_markup(
                chat_id=prompt_chat_id,
                message_id=prompt_message_id,
                reply_markup=None
            )

    # Удаляем состояние
    state_manager.delete_state(chat_id, user_id)
    
    try:
        # Получаем всех пользователей
        users = await session.execute(select(User).where(User.userid.isnot(None)))
        users = list(users.scalars().all())
        
        # Получаем все чаты
        chats = await session.execute(select(Chat).where(Chat.chatid.isnot(None)))
        chats = list(chats.scalars().all())
        
        total_recipients = len(users) + len(chats)
        logger.info(f"Broadcast: {len(users)} users, {len(chats)} chats, total: {total_recipients}")
        
        if total_recipients == 0:
            await message.answer("❌ Нет получателей для рассылки")
            return
        
        # Отправляем сообщение всем пользователям
        sent_count = 0
        failed_count = 0
        
        # Отправляем пользователям
        for user in users:
            try:
                if message.text:
                    formatted_text = message.html_text or message.text
                    await message_queue.enqueue(
                        message.bot.send_message,
                        user.userid,
                        formatted_text,
                        parse_mode=ParseMode.HTML,
                        priority=MessagePriority.NORMAL
                    )
                elif message.photo:
                    formatted_caption = message.html_text or message.caption
                    await message_queue.enqueue(
                        message.bot.send_photo,
                        user.userid,
                        photo=message.photo[-1].file_id,
                        caption=formatted_caption,
                        parse_mode=ParseMode.HTML,
                        priority=MessagePriority.NORMAL
                    )
                elif message.video:
                    formatted_caption = message.html_text or message.caption
                    await message_queue.enqueue(
                        message.bot.send_video,
                        user.userid,
                        video=message.video.file_id,
                        caption=formatted_caption,
                        parse_mode=ParseMode.HTML,
                        priority=MessagePriority.NORMAL
                    )
                elif message.document:
                    formatted_caption = message.html_text or message.caption
                    await message_queue.enqueue(
                        message.bot.send_document,
                        user.userid,
                        document=message.document.file_id,
                        caption=formatted_caption,
                        parse_mode=ParseMode.HTML,
                        priority=MessagePriority.NORMAL
                    )
                else:
                    # Для других типов медиа отправляем как есть
                    await message_queue.enqueue(
                        message.bot.copy_message,
                        user.userid,
                        chat_id,
                        message.message_id,
                        priority=MessagePriority.NORMAL
                    )
                sent_count += 1
            except Exception as e:
                logger.error(f"Failed to enqueue broadcast to user {user.userid}: {e}")
                failed_count += 1
        
        # Отправляем чатам
        for chat in chats:
            try:
                if message.text:
                    formatted_text = message.html_text or message.text
                    await message_queue.enqueue(
                        message.bot.send_message,
                        chat.chatid,
                        formatted_text,
                        parse_mode=ParseMode.HTML,
                        priority=MessagePriority.NORMAL
                    )
                elif message.photo:
                    formatted_caption = message.html_text or message.caption
                    await message_queue.enqueue(
                        message.bot.send_photo,
                        chat.chatid,
                        photo=message.photo[-1].file_id,
                        caption=formatted_caption,
                        parse_mode=ParseMode.HTML,
                        priority=MessagePriority.NORMAL
                    )
                elif message.video:
                    formatted_caption = message.html_text or message.caption
                    await message_queue.enqueue(
                        message.bot.send_video,
                        chat.chatid,
                        video=message.video.file_id,
                        caption=formatted_caption,
                        parse_mode=ParseMode.HTML,
                        priority=MessagePriority.NORMAL
                    )
                elif message.document:
                    formatted_caption = message.html_text or message.caption
                    await message_queue.enqueue(
                        message.bot.send_document,
                        chat.chatid,
                        document=message.document.file_id,
                        caption=formatted_caption,
                        parse_mode=ParseMode.HTML,
                        priority=MessagePriority.NORMAL
                    )
                else:
                    # Для других типов медиа отправляем как есть
                    await message_queue.enqueue(
                        message.bot.copy_message,
                        chat.chatid,
                        chat_id,
                        message.message_id,
                        priority=MessagePriority.NORMAL
                    )
                sent_count += 1
            except Exception as e:
                logger.error(f"Failed to enqueue broadcast to chat {chat.chatid}: {e}")
                failed_count += 1
        
        # Отправляем отчет администратору
        report = f"📢 Рассылка завершена!\n\n"
        report += f"✅ Успешно отправлено: {sent_count}\n"
        if failed_count > 0:
            report += f"❌ Ошибок: {failed_count}\n"
        report += f"📊 Всего получателей: {total_recipients}"
        
        await message.answer(report)
        
    except Exception as e:
        logger.error(f"Error in broadcast: {e}")
        await message.answer(f"❌ Ошибка при рассылке: {str(e)}")
