"""
Менеджер состояний для интерактивных команд
"""
from typing import Dict, Any, Optional, List, Tuple
from datetime import datetime, timedelta
import asyncio

from aiogram import Bot
from loguru import logger

from bot.utils.message_queue import MessageQueue, MessagePriority


class InteractiveStateManager:
    """Менеджер временных состояний для многошаговых команд"""

    def __init__(self, ttl_seconds: int = 60):
        """
        Args:
            ttl_seconds: Время жизни состояния в секундах
        """
        self.ttl = ttl_seconds
        self.states: Dict[str, Dict[str, Any]] = {}
        self._cleanup_task = None
        self.tracked_messages: Dict[str, List[Tuple[int, int]]] = {}
        self.bot: Bot | None = None
        self.message_queue: MessageQueue | None = None
        self.message_owners: Dict[Tuple[int, int], int] = {}

    async def start_cleanup_task(self):
        """Запустить задачу очистки состояний"""
        if self._cleanup_task is None:
            self._cleanup_task = asyncio.create_task(self._cleanup_loop())

    def configure(self, bot: Bot, message_queue: MessageQueue):
        """Инициализировать зависимости для удаления сообщений"""
        self.bot = bot
        self.message_queue = message_queue

    def _get_key(self, chat_id: int, user_id: int) -> str:
        """Получить ключ для состояния"""
        return f"{chat_id}:{user_id}"

    def track_message(
        self,
        chat_id: int,
        user_id: int,
        message,
        *,
        owner_id: int | None = None,
    ) -> None:
        """Привязать сообщение к состоянию для последующей очистки."""
        key = self._get_key(chat_id, user_id)
        self.tracked_messages.setdefault(key, [])
        try:
            self.tracked_messages[key].append((message.chat.id, message.message_id))
        except Exception as e:
            logger.debug(f"Failed to track message for state {key}: {e}")

        # Сохраняем владельца клавиатуры, если она есть
        self._register_message_owner(message, owner_id or user_id)

    def register_message_owner(self, message, owner_id: int) -> None:
        """Сохранить владельца inline-клавиатуры для сообщения."""
        self._register_message_owner(message, owner_id)

    def set_message_owner(self, chat_id: int, message_id: int, owner_id: int) -> None:
        """Сохранить ID пользователя, который инициировал работу с клавиатурой."""
        self.message_owners[(chat_id, message_id)] = owner_id

    def get_message_owner(self, chat_id: int, message_id: int) -> int | None:
        """Получить ID пользователя, которому принадлежит интерактивное сообщение."""
        return self.message_owners.get((chat_id, message_id))

    def clear_message_owner(self, chat_id: int, message_id: int) -> None:
        self.message_owners.pop((chat_id, message_id), None)

    def clear_message_owner_for(self, message) -> None:
        """Удалить запись о владельце, если сообщение больше не интерактивно."""
        try:
            self.clear_message_owner(message.chat.id, message.message_id)
        except Exception:
            pass

    def _register_message_owner(self, message, owner_id: int | None) -> None:
        if owner_id is None:
            return

        try:
            markup = getattr(message, "reply_markup", None)
            if not markup:
                return

            inline_keyboard = getattr(markup, "inline_keyboard", None)
            if not inline_keyboard:
                return

            self.set_message_owner(message.chat.id, message.message_id, owner_id)
        except Exception as e:
            logger.debug(f"Failed to register message owner: {e}")

    def set_state(
        self,
        chat_id: int,
        user_id: int,
        state: Dict[str, Any]
    ):
        """
        Установить состояние

        Args:
            chat_id: ID чата
            user_id: ID пользователя
            state: Данные состояния
        """
        key = self._get_key(chat_id, user_id)
        self._cleanup_tracked_messages(key)
        self.tracked_messages[key] = []
        state['expires_at'] = datetime.now() + timedelta(seconds=self.ttl)
        self.states[key] = state

    def get_state(
        self,
        chat_id: int,
        user_id: int
    ) -> Optional[Dict[str, Any]]:
        """
        Получить состояние

        Args:
            chat_id: ID чата
            user_id: ID пользователя

        Returns:
            Данные состояния или None
        """
        key = self._get_key(chat_id, user_id)
        state = self.states.get(key)

        if state:
            # Проверяем срок действия
            if datetime.now() < state.get('expires_at', datetime.now()):
                return state
            else:
                # Удаляем устаревшее состояние
                del self.states[key]
                self._cleanup_tracked_messages(key)
                self.tracked_messages.pop(key, None)

        return None

    def update_state(
        self,
        chat_id: int,
        user_id: int,
        new_data: Dict[str, Any]
    ):
        """
        Обновить состояние

        Args:
            chat_id: ID чата
            user_id: ID пользователя
            new_data: Новые данные для обновления
        """
        key = self._get_key(chat_id, user_id)
        state = self.states.get(key)

        if state:
            state.update(new_data)
            state['expires_at'] = datetime.now() + timedelta(seconds=self.ttl)
            self.states[key] = state
            self._cleanup_tracked_messages(key)
            self.tracked_messages[key] = []

    def delete_state(
        self,
        chat_id: int,
        user_id: int
    ):
        """
        Удалить состояние

        Args:
            chat_id: ID чата
            user_id: ID пользователя
        """
        key = self._get_key(chat_id, user_id)
        if key in self.states:
            del self.states[key]
        self._cleanup_tracked_messages(key)
        self.tracked_messages.pop(key, None)

    async def cleanup_expired(self):
        """Очистить устаревшие состояния"""
        now = datetime.now()
        expired_keys = [
            key for key, state in list(self.states.items())
            if state.get('expires_at', now) < now
        ]

        for key in expired_keys:
            del self.states[key]
            self._cleanup_tracked_messages(key)
            self.tracked_messages.pop(key, None)

    async def _cleanup_loop(self):
        """Периодическая очистка устаревших состояний"""
        while True:
            await asyncio.sleep(30)  # Каждые 30 секунд
            await self.cleanup_expired()

    def _cleanup_tracked_messages(self, key: str):
        messages = self.tracked_messages.get(key, [])
        if not messages:
            return

        if not self.bot or not self.message_queue:
            self.tracked_messages[key] = []
            return

        for chat_id, message_id in messages:
            asyncio.create_task(
                self.message_queue.enqueue(
                    self.bot.delete_message,
                    chat_id,
                    message_id,
                    priority=MessagePriority.LOW,
                    max_retries=1
                )
            )
            self.clear_message_owner(chat_id, message_id)
        self.tracked_messages[key] = []


# Глобальный экземпляр
state_manager = InteractiveStateManager()
