"""
Сервис уведомлений
"""
import asyncio
from datetime import datetime, timedelta
from typing import List
from aiogram import Bot
from aiogram.enums import ParseMode
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from aiogram.utils import markdown as md
from sqlalchemy.ext.asyncio import AsyncSession
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from loguru import logger

from database.repository import (
    UserRepository,
    ChatRepository,
    AlertedLessonRepository,
    BanRepository,
)
from bot.services.schedule import schedule_service
from bot.utils.message_queue import MessageQueue, MessagePriority


class NotificationService:
    """Сервис для отправки уведомлений"""

    def __init__(self, bot: Bot, message_queue: MessageQueue):
        self.bot = bot
        self.message_queue = message_queue
        self.schedule_service = schedule_service
        self.scheduler = AsyncIOScheduler()

    def start(self):
        """Запустить планировщик уведомлений"""
        # Ежедневные уведомления - каждую минуту проверяем
        self.scheduler.add_job(
            self.send_daily_notifications,
            CronTrigger(minute='*'),
            id='daily_notifications'
        )

        # Напоминания об онлайн-парах - каждую минуту проверяем
        self.scheduler.add_job(
            self.send_online_notifications,
            CronTrigger(minute='*'),
            id='online_notifications'
        )

        # Очистка кеша и alerted_lessons - каждый день в 00:01
        self.scheduler.add_job(
            self.cleanup_daily,
            CronTrigger(hour=0, minute=1),
            id='cleanup_daily'
        )

        # Удаление старых blocked_users - каждый день в 03:00
        self.scheduler.add_job(
            self.cleanup_blocked_users,
            CronTrigger(hour=3, minute=0),
            id='cleanup_blocked'
        )

        self.scheduler.start()
        logger.info("Notification scheduler started")

    def stop(self):
        """Остановить планировщик"""
        self.scheduler.shutdown()
        logger.info("Notification scheduler stopped")

    async def send_daily_notifications(self):
        """Отправить ежедневные уведомления"""
        from database.session import db_session

        now = datetime.now()

        # По воскресеньям пары не проводятся, поэтому уведомления не отправляем
        if now.weekday() == 6:
            logger.info("Skipping daily notifications on Sunday")
            return

        current_time = now.strftime("%H:%M")
        current_ts = int(now.timestamp() * 1000)

        async for session in db_session.get_session():
            try:
                admin_banned_ids = {
                    ban.userid
                    for ban in await BanRepository.get_all_active_admin(session, current_ts)
                }

                # Получаем пользователей с уведомлениями на это время
                users = await UserRepository.get_all_with_notifications(
                    session,
                    current_time
                )

                for user in users:
                    if user.userid in admin_banned_ids:
                        continue
                    await self._send_daily_schedule(
                        session,
                        user.userid,
                        user.group,
                        subgroup=user.subgroup,
                        use_short_format=user.is_sched_short,
                    )

                # Получаем чаты с уведомлениями
                chats = await ChatRepository.get_all_with_notifications(
                    session,
                    current_time
                )

                for chat in chats:
                    await self._send_daily_schedule(
                        session,
                        chat.chatid,
                        chat.group,
                        use_short_format=chat.is_sched_short,
                    )

                await session.commit()

            except Exception as e:
                logger.error(f"Error in send_daily_notifications: {e}")
                await session.rollback()

    async def _send_daily_schedule(
        self,
        session: AsyncSession,
        chat_id: int,
        group: str,
        subgroup: int | None = None,
        use_short_format: bool = False,
    ):
        """
        Отправить расписание на день

        Args:
            session: Сессия БД
            chat_id: ID чата
            group: Номер группы
        """
        try:
            today = datetime.now()
            response = await self.schedule_service.get_day_response(
                session,
                group,
                today,
                subgroup=subgroup,
                use_short_format=use_short_format,
            )

            # Добавляем в очередь с обычным приоритетом
            await self.message_queue.enqueue(
                self.bot.send_message,
                chat_id,
                response,
                parse_mode=ParseMode.MARKDOWN_V2,
                priority=MessagePriority.NORMAL
            )

        except Exception as e:
            logger.error(f"Error sending daily schedule to {chat_id}: {e}")

    async def schedule_online_lesson_notification(
        self,
        session: AsyncSession,
        chat_id: int,
        group: str,
        lesson_time: str,
        lesson_info: str
    ):
        """
        Запланировать уведомление об онлайн-паре за 5 минут

        Args:
            session: Сессия БД
            chat_id: ID чата
            group: Номер группы
            lesson_time: Время начала пары (HH:MM)
            lesson_info: Информация о паре
        """
        try:
            # Парсим время
            hour, minute = map(int, lesson_time.split(':'))
            lesson_datetime = datetime.now().replace(
                hour=hour,
                minute=minute,
                second=0,
                microsecond=0
            )

            # Время уведомления - за 5 минут
            notification_time = lesson_datetime - timedelta(minutes=5)

            # Если время еще не прошло
            if notification_time > datetime.now():
                delay = (notification_time - datetime.now()).total_seconds()

                # Планируем асинхронно
                asyncio.create_task(
                    self._send_delayed_notification(
                        delay,
                        chat_id,
                        f"🔔 Напоминание!\n\n{lesson_info}\n\n⏰ Начало через 5 минут!"
                    )
                )
        except Exception as e:
            logger.error(f"Error scheduling online lesson notification: {e}")

    async def send_online_notifications(self):
        """Отправить напоминания об онлайн-парах, если время подходит"""
        from database.session import db_session

        now = datetime.now()
        today_str = now.strftime("%Y-%m-%d")
        current_ts = int(now.timestamp() * 1000)

        async for session in db_session.get_session():
            try:
                schedule_cache: dict[tuple[str, int | None], List[dict]] = {}

                admin_banned_ids = {
                    ban.userid
                    for ban in await BanRepository.get_all_active_admin(session, current_ts)
                }

                users = await UserRepository.get_all_with_online_notifications(session)
                chats = await ChatRepository.get_all_with_online_notifications(session)

                subscribers: List[tuple[int, str, int | None, int]] = []

                for user in users:
                    if user.userid in admin_banned_ids:
                        continue
                    subscribers.append((user.userid, user.group, user.subgroup, user.online_notify_minutes))

                for chat in chats:
                    subscribers.append((chat.chatid, chat.group, None, chat.online_notify_minutes))

                for chat_id, group, subgroup, minutes_before in subscribers:
                    cache_key = (group, subgroup)
                    if cache_key not in schedule_cache:
                        schedule_data = await self.schedule_service.fetch_schedule(group)
                        if not schedule_data:
                            continue
                        schedule_cache[cache_key] = self.schedule_service.get_online_lessons_for_date(
                            schedule_data,
                            now,
                            subgroup=subgroup
                        )

                    online_lessons = schedule_cache.get(cache_key, [])

                    for lesson in online_lessons:
                        start_hour, start_minute = map(int, lesson['start_time'].split(':'))
                        start_dt = now.replace(hour=start_hour, minute=start_minute, second=0, microsecond=0)
                        notify_dt = start_dt - timedelta(minutes=minutes_before)

                        if not (notify_dt <= now < start_dt):
                            continue

                        if await AlertedLessonRepository.exists(
                            session,
                            chat_id,
                            today_str,
                            lesson['start_time'],
                            lesson['subject'],
                        ):
                            continue

                        await AlertedLessonRepository.create(
                            session,
                            chat_id,
                            today_str,
                            lesson['start_time'],
                            lesson['subject'],
                        )

                        reply_markup = None
                        if lesson.get('url'):
                            reply_markup = InlineKeyboardMarkup(
                                inline_keyboard=[
                                    [InlineKeyboardButton(text="Перейти", url=lesson['url'])]
                                ]
                            )

                        await self.message_queue.enqueue(
                            self.bot.send_message,
                            chat_id,
                            (
                                f"{md.quote('🔔 Напоминание!')}\n\n"
                                f"{lesson['text']}\n\n"
                                f"{md.quote(f'⏰ Начало через {minutes_before} минут!')}"
                            ),
                            reply_markup=reply_markup,
                            parse_mode=ParseMode.MARKDOWN_V2,
                            priority=MessagePriority.HIGH,
                        )

                await session.commit()
            except Exception as e:
                logger.error(f"Error in send_online_notifications: {e}")
                await session.rollback()

    async def _send_delayed_notification(
        self,
        delay: float,
        chat_id: int,
        text: str
    ):
        """
        Отправить уведомление с задержкой

        Args:
            delay: Задержка в секундах
            chat_id: ID чата
            text: Текст сообщения
        """
        await asyncio.sleep(delay)

        await self.message_queue.enqueue(
            self.bot.send_message,
            chat_id,
            text,
            priority=MessagePriority.HIGH
        )

    async def cleanup_daily(self):
        """Ежедневная очистка"""
        from database.session import db_session
        from database.models import AlertedLesson
        from sqlalchemy import delete

        logger.info("Running daily cleanup...")

        async for session in db_session.get_session():
            try:
                # Очищаем таблицу alerted_lessons
                await session.execute(delete(AlertedLesson))
                await session.commit()

                # Очищаем кэш расписания
                self.schedule_service.cache.clear()

                logger.info("Daily cleanup completed")

            except Exception as e:
                logger.error(f"Error in daily cleanup: {e}")
                await session.rollback()

    async def cleanup_blocked_users(self):
        """Очистка старых заблокированных пользователей"""
        from database.session import db_session
        from database.models import BlockedUser
        from sqlalchemy import delete

        logger.info("Cleaning up old blocked users...")

        async for session in db_session.get_session():
            try:
                # Удаляем пользователей, заблокировавших бота более 7 дней назад
                cutoff_date = datetime.now() - timedelta(days=7)

                await session.execute(
                    delete(BlockedUser).where(BlockedUser.blocked_at < cutoff_date)
                )
                await session.commit()

                logger.info("Blocked users cleanup completed")

            except Exception as e:
                logger.error(f"Error cleaning blocked users: {e}")
                await session.rollback()
