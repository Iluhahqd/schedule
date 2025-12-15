"""
Сервис для работы с расписанием
"""
import re
import json
from typing import Optional, Dict, List, Tuple, Any
from datetime import datetime, timedelta, date, timezone
from urllib.parse import quote
from loguru import logger

from aiogram.utils.text_decorations import markdown_decoration as md

from config import Constants
from database.models import SemesterBoundary, Holiday
from database.repository import GlobalGroupRepository, SemesterBoundaryRepository
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from bot.services.api_client import api_client


class ScheduleCache:
    """Кэш расписаний"""

    def __init__(self):
        self.cache: Dict[str, Tuple[any, datetime]] = {}

    def get(self, key: str) -> Optional[any]:
        """Получить из кэша"""
        if key in self.cache:
            data, expires_at = self.cache[key]
            if datetime.now() < expires_at:
                return data
            else:
                del self.cache[key]
        return None

    def set(self, key: str, data: any, ttl_hours: int = 24):
        """Сохранить в кэш"""
        expires_at = datetime.now() + timedelta(hours=ttl_hours)
        self.cache[key] = (data, expires_at)

    def clear(self):
        """Очистить кэш"""
        self.cache.clear()


class ScheduleService:
    """Сервис для получения и обработки расписания"""

    def __init__(self):
        self.cache = ScheduleCache()
        self.times = Constants.SCHEDULE_TIMES
        self.api = api_client


    @staticmethod
    def _unwrap_schedule_payload(data: Any) -> Any:
            """
            API иногда возвращает обёртку вида:
            { "status": "OK", "response": ... }

            Возвращаем именно response (он может быть dict или list).
            """
            if isinstance(data, dict) and "response" in data:
                resp = data.get("response")
                return resp if resp is not None else {}
            return data if data is not None else {}

    @staticmethod
    def _parse_ddmmyyyy(value: Optional[str]) -> Optional[date]:
        """Преобразовать строку DD.MM.YYYY в date"""
        if not value:
            return None

        try:
            return datetime.strptime(value, "%d.%m.%Y").date()
        except ValueError:
            logger.warning(f"Invalid boundary date format: {value}")
            return None

    @staticmethod
    def _format_ddmmyyyy(value: date) -> str:
        """Сформатировать дату в DD.MM.YYYY"""
        return value.strftime("%d.%m.%Y")

    def _collect_minmax_dates_from_schedule(
            self,
            schedule_data: Optional[Dict]
        ) -> Optional[Tuple[date, date]]:
            """Собрать минимальную и максимальную даты из расписания (regular и session)."""
            if not schedule_data:
                return None

            schedule_data = self._unwrap_schedule_payload(schedule_data)
            if not schedule_data:
                return None

            min_date: Optional[date] = None
            max_date: Optional[date] = None

            for day_data in schedule_data.values():
                if not isinstance(day_data, dict):
                    continue

                for pair_list in day_data.values():
                    if not isinstance(pair_list, list):
                        continue

                    for lesson in pair_list:
                        start_date_str = lesson.get('start_date')
                        end_date_str = lesson.get('end_date')

                        if not start_date_str or not end_date_str:
                            continue

                        try:
                            start_dt = datetime.strptime(start_date_str, "%Y-%m-%d").date()
                            end_dt = datetime.strptime(end_date_str, "%Y-%m-%d").date()
                        except ValueError:
                            continue

                        min_date = start_dt if min_date is None or start_dt < min_date else min_date
                        max_date = end_dt if max_date is None or end_dt > max_date else max_date

            if min_date and max_date:
                return min_date, max_date

            return None

    @staticmethod
    def _extract_first_url(*values: str) -> Optional[str]:
        """Извлечь первую ссылку из переданных значений"""
        for value in values:
            if not value:
                continue

            match = re.search(r"https?://\S+", value)
            if match:
                return match.group(0).rstrip(').,')

        return None

    async def fetch_schedule(self, group: str, is_session: bool = False) -> Optional[Dict]:
            """
            Получить расписание группы

            - regular: response = { monday..sunday }
            - session: response = { "YYYY-MM-DD": {...} }
            """
            cache_key = f"schedule:{group}:{is_session}"
            cached = self.cache.get(cache_key)
            if cached:
                return cached

            endpoint = f"/api/v1/schedules/group/number/{group}"

            params = {}
            if is_session:
                params["session"] = 1

            data = await self.api.get(endpoint, params=params)
            data = self._unwrap_schedule_payload(data)

            if data:
                self.cache.set(cache_key, data)
            else:
                logger.warning(f"Failed to fetch schedule for group {group}")

            return data

    async def fetch_group_by_number(self, group: str) -> Optional[Dict]:
            cache_key = f"group:{group}"
            cached = self.cache.get(cache_key)
            if cached:
                return cached

            endpoint = f"/api/v1/groups/number/{group}"
            data = await self.api.get(endpoint)
            data = self._unwrap_schedule_payload(data)

            if data:
                self.cache.set(cache_key, data, ttl_hours=24)
                return data

            logger.warning(f"Group {group} not found via API")
            return None

    def _unknown_schedule_message(self) -> str:
        text = (
            "⚠️ Расписание на эту дату пока недоступно "
            "(переход между семестрами/после сессии). Попробуй позже."
        )
        return self._escape_markdown(text)

    def _get_boundary_ranges(
        self,
        boundary: Optional[SemesterBoundary]
    ) -> Tuple[Optional[Tuple[date, date]], Optional[Tuple[date, date]]]:
        if not boundary:
            return None, None

        regular_start = self._parse_ddmmyyyy(boundary.regular_first_date)
        regular_end = self._parse_ddmmyyyy(boundary.regular_last_date)
        session_start = self._parse_ddmmyyyy(boundary.session_first_date)
        session_end = self._parse_ddmmyyyy(boundary.session_last_date)

        regular_range = None
        session_range = None

        if regular_start and regular_end:
            regular_range = (regular_start, regular_end)
        if session_start and session_end:
            session_range = (session_start, session_end)

        return regular_range, session_range

    async def refresh_boundaries(
        self,
        session: AsyncSession,
        group: str,
    ) -> Optional[SemesterBoundary]:
        lock_key = f"bound_lock:{group}"
        fail_regular_key = f"bound_fail_regular:{group}"
        fail_session_key = f"bound_fail_session:{group}"

        if self.cache.get(lock_key):
            logger.info("Semester boundary refresh locked for group {}", group)
            return await SemesterBoundaryRepository.get_by_group(session, group)

        boundary = await SemesterBoundaryRepository.get_by_group(session, group)
        now = datetime.now(timezone.utc)
        stale_time = now - timedelta(hours=24)
        needs_refresh = boundary is None or (boundary.updated_at and boundary.updated_at < stale_time)

        if not needs_refresh:
            return boundary

        self.cache.set(lock_key, True, ttl_hours=10 / 60)

        regular_range_before, session_range_before = self._get_boundary_ranges(boundary)

        if self.cache.get(fail_regular_key):
            logger.info("Skip regular boundaries refresh for group {} due to fail cache", group)
        else:
            schedule_data = await self.fetch_schedule(group, False)
            date_range = self._collect_minmax_dates_from_schedule(schedule_data)

            if date_range:
                regular_first, regular_last = [self._format_ddmmyyyy(d) for d in date_range]
                boundary = await SemesterBoundaryRepository.upsert_regular(
                    session,
                    group,
                    regular_first,
                    regular_last,
                    now,
                )
                self.cache.cache.pop(fail_regular_key, None)
                logger.info(
                    "Regular boundaries updated for group {}: {} -> {}",
                    group,
                    regular_range_before,
                    date_range,
                )
                regular_range_before = date_range
            else:
                self.cache.set(fail_regular_key, True, ttl_hours=6)
                logger.info("Regular boundaries refresh failed for group {}, set fail cache", group)

        if self.cache.get(fail_session_key):
            logger.info("Skip session boundaries refresh for group {} due to fail cache", group)
        else:
            session_schedule = await self.fetch_schedule(group, True)
            session_range = self._collect_minmax_dates_from_schedule(session_schedule)

            if session_range:
                session_first, session_last = [self._format_ddmmyyyy(d) for d in session_range]
                boundary = await SemesterBoundaryRepository.upsert_session(
                    session,
                    group,
                    session_first,
                    session_last,
                    now,
                )
                self.cache.cache.pop(fail_session_key, None)
                logger.info(
                    "Session boundaries updated for group {}: {} -> {}",
                    group,
                    session_range_before,
                    session_range,
                )
                session_range_before = session_range
            else:
                self.cache.set(fail_session_key, True, ttl_hours=6)
                logger.info("Session boundaries refresh failed for group {}, set fail cache", group)

        self.cache.set(lock_key, True, ttl_hours=10 / 60)
        return await SemesterBoundaryRepository.get_by_group(session, group)

    async def resolve_schedule_mode_for_date(
        self,
        session: AsyncSession,
        group: str,
        target_dt: datetime,
    ) -> str:
        boundary = await self.refresh_boundaries(session, group)
        target_date = target_dt.date()

        regular_range, session_range = self._get_boundary_ranges(boundary)

        if regular_range and regular_range[0] <= target_date <= regular_range[1]:
            return "regular"

        if session_range and session_range[0] <= target_date <= session_range[1]:
            return "session"

        check_dt = datetime.combine(target_date, datetime.min.time())

        regular_schedule = await self.fetch_schedule(group, False)
        regular_lessons = self.get_schedule_for_date(regular_schedule or {}, check_dt)
        regular_range_detected = self._collect_minmax_dates_from_schedule(regular_schedule)

        if regular_lessons or (regular_range_detected and regular_range_detected[0] <= target_date <= regular_range_detected[1]):
            if regular_range_detected:
                formatted_first, formatted_last = [self._format_ddmmyyyy(d) for d in regular_range_detected]
                prev_range, _ = self._get_boundary_ranges(boundary)
                boundary = await SemesterBoundaryRepository.upsert_regular(
                    session,
                    group,
                    formatted_first,
                    formatted_last,
                    datetime.now(timezone.utc),
                )
                logger.info(
                    "Regular boundaries updated on demand for group {}: {} -> {}",
                    group,
                    prev_range,
                    regular_range_detected,
                )
            logger.info("Mode resolved by schedule content for group {} on {} as regular", group, target_date)
            return "regular"

        session_schedule = await self.fetch_schedule(group, True)
        session_lessons = self.get_schedule_for_date(session_schedule or {}, check_dt)
        session_range_detected = self._collect_minmax_dates_from_schedule(session_schedule)

        if session_lessons or (session_range_detected and session_range_detected[0] <= target_date <= session_range_detected[1]):
            if session_range_detected:
                formatted_first, formatted_last = [self._format_ddmmyyyy(d) for d in session_range_detected]
                _, prev_session_range = self._get_boundary_ranges(boundary)
                boundary = await SemesterBoundaryRepository.upsert_session(
                    session,
                    group,
                    formatted_first,
                    formatted_last,
                    datetime.now(timezone.utc),
                )
                logger.info(
                    "Session boundaries updated on demand for group {}: {} -> {}",
                    group,
                    prev_session_range,
                    session_range_detected,
                )
            logger.info("Mode resolved by schedule content for group {} on {} as session", group, target_date)
            return "session"

        logger.info("Schedule mode unknown for group {} on {}", group, target_date)
        return "unknown"

    async def _resolve_mode_flag(
        self,
        session: AsyncSession,
        group: str,
        target_dt: datetime,
        is_session: Optional[bool],
        memo: Optional[Dict[Tuple[str, date], Optional[bool]]] = None,
    ) -> Optional[bool]:
        if is_session is not None:
            return is_session

        cache_key = None
        if memo is not None:
            cache_key = (group, target_dt.date())
            if cache_key in memo:
                return memo[cache_key]

        mode = await self.resolve_schedule_mode_for_date(session, group, target_dt)
        resolved = None if mode == "unknown" else mode == "session"

        if memo is not None and cache_key:
            memo[cache_key] = resolved

        return resolved

    async def is_valid_group(self, group: str) -> bool:
        """Проверить, существует ли группа в API."""
        return bool(await self.fetch_group_by_number(group))

    async def is_holiday_or_vacation(
        self,
        session: AsyncSession,
        date: datetime,
        group: str
    ) -> Tuple[bool, Optional[str]]:
        """
        Проверить, является ли дата праздником или каникулами

        Args:
            session: Сессия БД
            date: Дата для проверки
            group: Номер группы

        Returns:
            (is_holiday, holiday_type)
        """
        date_str = date.strftime("%d.%m.%Y")

        result = await session.execute(
            select(Holiday).where(
                ((Holiday.group == group) | (Holiday.group == "all")) &
                (Holiday.start_date <= date_str) &
                (Holiday.end_date >= date_str)
            )
        )
        holiday = result.scalar_one_or_none()

        if holiday:
            return True, holiday.type
        return False, None

    def get_schedule_for_date(
            self,
            schedule_data: Dict,
            date: datetime
        ) -> List[Dict]:
            """
            Поддерживает два формата:
            1) regular: ключи monday..sunday
            2) session: ключи 'YYYY-MM-DD'
            """
            if not schedule_data:
                return []

            schedule_data = self._unwrap_schedule_payload(schedule_data)
            if not isinstance(schedule_data, dict) or not schedule_data:
                return []

            weekday_names = {
                0: 'monday',
                1: 'tuesday',
                2: 'wednesday',
                3: 'thursday',
                4: 'friday',
                5: 'saturday',
                6: 'sunday'
            }

            weekday_key = weekday_names.get(date.weekday(), '')
            day_data = None

            # regular (week format)
            if weekday_key in schedule_data:
                day_data = schedule_data.get(weekday_key)
            else:
                # session (date format)
                date_key = date.strftime("%Y-%m-%d")
                day_data = schedule_data.get(date_key)

            if not day_data or not isinstance(day_data, dict):
                return []

            lessons: List[Dict] = []

            for pair_num, pair_list in day_data.items():
                if not isinstance(pair_list, list):
                    continue

                for pair in pair_list:
                    if self._is_lesson_on_date(pair, date):
                        pair_with_num = pair.copy()
                        try:
                            pair_with_num['pair_number'] = int(pair_num)
                        except (TypeError, ValueError):
                            pair_with_num['pair_number'] = 0
                        lessons.append(pair_with_num)

            lessons.sort(key=lambda x: x.get('pair_number', 0))
            return lessons

    def _is_lesson_on_date(self, lesson: Dict, date: datetime) -> bool:
        """
        Проверить, проводится ли занятие в указанную дату

        Args:
            lesson: Данные занятия (Pair согласно API)
            date: Дата

        Returns:
            True если занятие проводится
        """
        # Проверяем поля start_date и end_date согласно спецификации API
        start_date_str = lesson.get('start_date')
        end_date_str = lesson.get('end_date')

        # Если нет ограничений по дате - занятие проводится
        if not start_date_str or not end_date_str:
            return True

        try:
            # Формат даты в API: "2025-02-01"
            start_date = datetime.strptime(start_date_str, "%Y-%m-%d")
            end_date = datetime.strptime(end_date_str, "%Y-%m-%d")

            # Проверяем попадает ли дата в диапазон
            return start_date.date() <= date.date() <= end_date.date()

        except ValueError as e:
            logger.warning(f"Invalid date format in lesson: {e}")
            return True

    def _is_for_subgroup(self, lesson: Dict, subgroup: Optional[int]) -> bool:
        """Проверить, относится ли пара к выбранной подгруппе"""

        if not subgroup:
            return True

        lesson_subgroup = self._extract_subgroup_from_lesson(lesson)

        if lesson_subgroup is None:
            return True

        try:
            lesson_subgroup_value = int(lesson_subgroup)
        except (TypeError, ValueError):
            return True

        return lesson_subgroup_value in (0, subgroup)

    @staticmethod
    def _extract_subgroup_from_text(text: str) -> Optional[int]:
        """Вытащить номер подгруппы из произвольного текста предмета."""

        if not text:
            return None

        match = re.search(r"\b(?:п\/?г|подгр(?:уппа)?|подгруппа)\s*(\d)\b", str(text), re.IGNORECASE)
        if match:
            try:
                return int(match.group(1))
            except ValueError:
                return None

        return None

    def _extract_subgroup_from_lesson(self, lesson: Dict[str, Any]) -> Optional[int]:
        """Определить подгруппу по строке предмета (единственный источник подгруппы)."""
        explicit_keys = (
            'subgroup',
            'subGroup',
            'subgroup_number',
            'subgroupNumber',
            'sub_group',
        )

        for key in explicit_keys:
            if key in lesson and lesson.get(key) is not None:
                try:
                    return int(lesson.get(key))
                except (TypeError, ValueError):
                    pass

        candidates = [
            lesson.get('subject'),
            lesson.get('subject_short') or lesson.get('subjectShort'),
            lesson.get('name'),
            lesson.get('title'),
        ]

        for candidate in candidates:
            subgroup = self._extract_subgroup_from_text(candidate or "")
            if subgroup is not None:
                return subgroup

        return None

    def _escape_markdown(self, text: Any) -> str:
        """Экранировать специальные символы MarkdownV2 вручную."""

        if text is None:
            return ""

        value = str(text)
        escape_chars = "\\_*[]()~`>#+-=|{}.!"

        for ch in escape_chars:
            value = value.replace(ch, f"\\{ch}")

        return value

    def _escape_markdown_url(self, url: str) -> str:
        """Экранировать спецсимволы в URL для Markdown"""
        return url.replace("(", "\\(").replace(")", "\\)")

    def format_lesson(
        self,
        lesson: Dict,
        lesson_number: int = None,
        schedule_type: str = '0',
        subgroup: Optional[int] = None,
        include_links: bool = True,
    ) -> str:
        """
        Форматировать занятие для вывода

        Args:
            lesson: Данные занятия (Pair согласно API)
            lesson_number: Номер пары (если None, берется из lesson['pair_number'])
            schedule_type: Тип расписания (0, 1, 2)
            subgroup: Фильтр по подгруппе

        Returns:
            Отформатированная строка
        """
        if not self._is_for_subgroup(lesson, subgroup):
            return ""

        # Получаем номер пары
        if lesson_number is None:
            lesson_number = lesson.get('pair_number', 1)

        # Получаем время занятия
        time_slot = self.times.get(schedule_type, {}).get(lesson_number, "??:??-??:??")

        # Название предмета (согласно API)
        subject = lesson.get('subject', 'Предмет не указан')

        # Тип занятия (согласно API)
        lesson_type = lesson.get('type', '')

        # Преподаватели (согласно API - массив)
        teachers = lesson.get('teachers', [])

        # Аудитории (согласно API - массив)
        rooms = lesson.get('rooms', [])

        # Локация (согласно API)
        location = lesson.get('location', '')

        # Ссылка (согласно API)
        link = lesson.get('link', '')

        time_slot_safe = self._escape_markdown(time_slot)
        subject_safe = self._escape_markdown(subject)
        lesson_type_safe = self._escape_markdown(lesson_type)

        # Формируем строку
        result = f"🕑 *{time_slot_safe}*\n"
        result += f"📖 *{subject_safe}*"

        # Добавляем тип занятия
        if lesson_type_safe:
            result += rf" \({lesson_type_safe}\)"
        result += "\n"

        # Преподаватели
        if teachers:
            if isinstance(teachers, list):
                teachers_filtered = [str(teacher) for teacher in teachers if str(teacher).strip()]
                teachers_str = ", ".join(teachers_filtered)
            else:
                teachers_str = str(teachers).strip()

            if teachers_str:
                teachers_safe = self._escape_markdown(teachers_str)
                result += f"👨‍🏫 Преподаватель: *{teachers_safe}*\n"

        # Аудитории и локация
        if rooms:
            if isinstance(rooms, list):
                rooms_str = ", ".join(str(room) for room in rooms)
            else:
                rooms_str = str(rooms)

            rooms_safe = self._escape_markdown(rooms_str)
            location_safe = self._escape_markdown(location)

            # Проверяем онлайн по ссылке или названию аудитории
            if link and ('http://' in link or 'https://' in link):
                if include_links:
                    link_label = self._escape_markdown(link)
                    link_target = self._escape_markdown_url(link)
                    result += f"💻 Онлайн: [{link_label}]({link_target})\n"
                else:
                    result += "💻 Онлайн\n"
            else:
                result += f"🏫 *Аудитория*: {rooms_safe}"
                if location_safe:
                    result += rf" \({location_safe}\)"
                result += "\n"
        elif location:
            location_safe = self._escape_markdown(location)
            result += f"🏫 *Аудитория*: {location_safe}\n"

        # Ссылка (если есть и не была использована выше)
        if include_links and link and not (rooms and ('http://' in link or 'https://' in link)):
            link_label = self._escape_markdown(link)
            link_target = self._escape_markdown_url(link)
            result += f"🔗 [{link_label}]({link_target})\n"

        return result

    def format_short_lesson(
        self,
        lesson: Dict,
        lesson_number: int = None,
        schedule_type: str = '0',
        subgroup: Optional[int] = None,
    ) -> str:
        """Сформировать компактное представление занятия"""

        if not self._is_for_subgroup(lesson, subgroup):
            return ""

        if lesson_number is None:
            lesson_number = lesson.get('pair_number', 1)

        time_slot = self.times.get(schedule_type, {}).get(lesson_number, "??:??-??:??")
        subject = lesson.get('subject', 'Предмет не указан')
        lesson_type = lesson.get('type', '')
        subject_short = lesson.get('subject_short') or lesson.get('subjectShort')

        time_slot_safe = self._escape_markdown(time_slot)
        subject_safe = self._escape_markdown(subject)
        subject_line = f"*{subject_safe}*"

        if lesson_type:
            lesson_type_safe = self._escape_markdown(lesson_type)
            subject_line += f" \\({lesson_type_safe}\\)"

        rooms = lesson.get('rooms', [])
        rooms_display: List[str] = []

        if rooms:
            if isinstance(rooms, list):
                rooms_display = [str(room) for room in rooms if str(room).strip()]
            else:
                rooms_display = [str(rooms)]

        if not rooms_display and subject_short:
            rooms_display = [subject_short]

        if rooms_display:
            formatted_rooms = []
            for room in rooms_display:
                room_cleaned = re.sub(r"[_]+", "", str(room)).strip()
                if not room_cleaned:
                    continue
                room_safe = self._escape_markdown(room_cleaned)
                formatted_rooms.append(f"*{room_safe}*")

            if formatted_rooms:
                subject_line += f": {', '.join(formatted_rooms)}"

        return f"{time_slot_safe}\n{subject_line}"

    def _get_online_lesson_info(self, auditories: str) -> Optional[str]:
        """
        Извлечь информацию об онлайн-занятии

        Args:
            auditories: Строка с аудиториями

        Returns:
            Информация об онлайн или None
        """
        if not auditories:
            return None

        keywords = ['online', 'вебинар', 'webinar', 'zoom', 'teams', 'meet']
        auditories_lower = auditories.lower()

        for keyword in keywords:
            if keyword in auditories_lower:
                # Пытаемся извлечь URL
                url_pattern = r'https?://[^\s<>"{}|\\^`\[\]]+'
                urls = re.findall(url_pattern, auditories)

                if urls:
                    return urls[0]
                return "Да"

        return None

    async def get_day_response(
        self,
        session: AsyncSession,
        group: str,
        date: datetime,
        subgroup: Optional[int] = None,
        is_session: Optional[bool] = None,
        use_short_format: bool = False,
    ) -> str:
        """
        Получить текст расписания на день

        Args:
            session: Сессия БД
            group: Номер группы
            date: Дата
            subgroup: Фильтр по подгруппе
            is_session: Флаг сессии (экзамены)

        Returns:
            Текст сообщения
        """
        # Проверяем праздники
        is_holiday, holiday_type = await self.is_holiday_or_vacation(session, date, group)
        if is_holiday:
            holiday_safe = self._escape_markdown(holiday_type)
            date_safe = self._escape_markdown(date.strftime('%d.%m.%Y'))
            return f"🎉 {date_safe} - {holiday_safe}!\nЗанятий нет."

        if is_session is None:
            mode = await self.resolve_schedule_mode_for_date(session, group, date)
            if mode == "unknown":
                return self._unknown_schedule_message()
            is_session = mode == "session"

        # Получаем расписание
        schedule_data = await self.fetch_schedule(group, is_session)
        if not schedule_data:
            group_safe = self._escape_markdown(group)
            return f"❌ Не удалось получить расписание для группы {group_safe}"

        # Получаем занятия на дату
        lessons = [
            lesson
            for lesson in self.get_schedule_for_date(schedule_data, date)
            if self._is_for_subgroup(lesson, subgroup)
        ]

        date_safe = self._escape_markdown(date.strftime('%d.%m.%Y'))
        weekday_name = self._get_weekday_name(date.weekday())
        weekday_safe = self._escape_markdown(weekday_name)
        weekday_lower_safe = self._escape_markdown(weekday_name.lower())
        group_safe = self._escape_markdown(group)

        if not lessons:
            if use_short_format:
                return f"📅 {group_safe}, {date_safe} \\({weekday_lower_safe}\\)\n\nЗанятий нет 🎉"
            return f"📅 *{date_safe}* \\({weekday_safe}\\)\n\nЗанятий нет 🎉"

        # Формируем ответ
        if use_short_format:
            subgroup_text = ''
            if subgroup:
                subgroup_safe = self._escape_markdown(str(subgroup))
                subgrp_label = self._escape_markdown("подгр.")  # <- экранирует точку
                subgroup_text = f", {subgrp_label} {subgroup_safe}"

            response_parts = [
                f"📅 {group_safe}{subgroup_text}, {date_safe} \\({weekday_lower_safe}\\)",
            ]
        else:
            response = f"📅 *{date_safe}* \\(*{weekday_safe}*\\)\n"
            response += f"*Группа*: *{group_safe}*\n"
            if subgroup:
                subgroup_safe = self._escape_markdown(str(subgroup))
                response += f"*Подгруппа*: *{subgroup_safe}*\n"
            response += "\n"

        # Тип расписания (можно получить из данных или использовать по умолчанию)
        schedule_type = '0'  # По умолчанию используем стандартное расписание

        for lesson in lessons:
            if use_short_format:
                formatted = self.format_short_lesson(
                    lesson,
                    schedule_type=schedule_type,
                    subgroup=subgroup,
                )
                if formatted:
                    response_parts.append(formatted)
            else:
                formatted = self.format_lesson(lesson, schedule_type=schedule_type, subgroup=subgroup)
                if formatted:
                    response += formatted + "\n\n"

        if use_short_format:
            return "\n\n".join(response_parts).strip()

        return response.strip()

    def get_online_lessons_for_date(
        self,
        schedule_data: Dict,
        date: datetime,
        schedule_type: str = '0',
        subgroup: Optional[int] = None,
    ) -> List[Dict]:
        """Получить занятия с онлайн-форматом на выбранную дату"""

        lessons = [
            lesson for lesson in self.get_schedule_for_date(schedule_data, date)
            if self._is_for_subgroup(lesson, subgroup)
        ]

        if not lessons:
            return []

        times = self.times.get(schedule_type, {})
        online_lessons: List[Dict] = []

        for lesson in lessons:
            pair_number = lesson.get('pair_number', 0)
            time_slot = times.get(pair_number)
            if not time_slot:
                continue

            start_time, _ = time_slot.split('-')

            link = (lesson.get('link') or '').strip()
            rooms = lesson.get('rooms') or []
            location = (lesson.get('location') or '').strip()

            rooms_str = ", ".join(str(room) for room in rooms)
            rooms_lower = rooms_str.lower()

            has_link = any(proto in link for proto in ('http://', 'https://'))
            room_has_link = any(proto in rooms_str for proto in ('http://', 'https://'))
            room_mentions_online = any(keyword in rooms_lower for keyword in ('online', 'вебинар', 'webinar', 'zoom', 'teams', 'meet'))

            url = self._extract_first_url(link, rooms_str, location)

            if has_link or room_has_link or room_mentions_online or self._is_webinar_lesson(lesson):
                online_lessons.append({
                    'start_time': start_time,
                    'subject': str(lesson.get('subject', '')),
                    'text': self.format_lesson(
                        lesson,
                        schedule_type=schedule_type,
                        subgroup=subgroup,
                        include_links=False,
                    ),
                    'url': url,
                })

        return online_lessons

    def _get_weekday_name(self, weekday: int) -> str:
        """Получить название дня недели"""
        names = [
            "Понедельник", "Вторник", "Среда",
            "Четверг", "Пятница", "Суббота", "Воскресенье"
        ]
        return names[weekday]

    async def get_current_lesson(
        self,
        session: AsyncSession,
        group: str,
        subgroup: Optional[int] = None,
        is_session: Optional[bool] = None
    ) -> str:
        """
        Получить текущее занятие

        Args:
            session: Сессия БД
            group: Номер группы
            is_session: Флаг сессии (экзамены)

        Returns:
            Текст сообщения
        """
        now = datetime.now()
        current_time = now.strftime("%H:%M")

        if is_session is None:
            mode = await self.resolve_schedule_mode_for_date(session, group, now)
            if mode == "unknown":
                return self._unknown_schedule_message()
            is_session = mode == "session"

        # Получаем расписание
        schedule_data = await self.fetch_schedule(group, is_session)
        if not schedule_data:
            return f"❌ Не удалось получить расписание для группы {group}"

        # Получаем занятия на сегодня
        lessons = [
            lesson for lesson in self.get_schedule_for_date(schedule_data, now)
            if self._is_for_subgroup(lesson, subgroup)
        ]

        if not lessons:
            return "📚 Сейчас занятий нет"

        # Тип расписания
        schedule_type = '0'
        times = self.times.get(schedule_type, {})

        # Ищем текущее занятие
        for lesson in lessons:
            pair_number = lesson.get('pair_number', 0)
            time_slot = times.get(pair_number, "")
            if not time_slot:
                continue

            start_time, end_time = time_slot.split('-')

            # Сравниваем время
            if start_time <= current_time <= end_time:
                time_slot_safe = self._escape_markdown(time_slot)
                response = f"⏰ Текущее занятие \\(*{time_slot_safe}*\\):\n\n"
                response += self.format_lesson(lesson, schedule_type=schedule_type)
                return response

        return "📚 Сейчас окно между парами"

    async def fetch_groups(self) -> Optional[List[Dict]]:
            cache_key = "groups:all"
            cached = self.cache.get(cache_key)
            if cached:
                return cached

            endpoint = "/api/v1/groups/"
            data = await self.api.get(endpoint)
            data = self._unwrap_schedule_payload(data)

            groups_data: Optional[List[Dict]] = None

            if isinstance(data, dict) and "groups" in data:
                groups_data = data["groups"]
            elif isinstance(data, list):
                groups_data = data

            if groups_data:
                self.cache.set(cache_key, groups_data, ttl_hours=168)
                return groups_data

            logger.warning("Unexpected groups response format: {}", type(data).__name__)
            return None

    async def fetch_teachers(self) -> Optional[List[Dict]]:
            cache_key = "teachers:all"
            cached = self.cache.get(cache_key)
            if cached:
                return cached

            endpoint = "/api/v1/teachers/"
            data = await self.api.get(endpoint)
            data = self._unwrap_schedule_payload(data)

            teachers_data: Optional[List[Dict[str, Any]]] = None

            if isinstance(data, dict):
                teachers_data = data.get("teachers")
            elif isinstance(data, list):
                teachers_data = data

            if teachers_data:
                self.cache.set(cache_key, teachers_data, ttl_hours=168)
                return teachers_data

            logger.warning("Unexpected teachers response format: {}", type(data).__name__)
            return None

    async def fetch_schedule_by_teacher(
            self,
            teacher_fullname: str,
            is_session: bool = False
        ) -> Optional[Dict]:
            cache_key = f"schedule:teacher:{teacher_fullname}:{is_session}"
            cached = self.cache.get(cache_key)
            if cached:
                return cached

            encoded_name = quote(teacher_fullname)
            endpoint = f"/api/v1/schedules/teacher/fn/{encoded_name}"

            params = {}
            if is_session:
                params["session"] = 1

            data = await self.api.get(endpoint, params=params)
            data = self._unwrap_schedule_payload(data)

            if data:
                self.cache.set(cache_key, data)

            return data

    async def fetch_schedule_by_room(
            self,
            room_number: str,
            is_session: bool = False
        ) -> Optional[Dict]:
            cache_key = f"schedule:room:{room_number}:{is_session}"
            cached = self.cache.get(cache_key)
            if cached:
                return cached

            endpoint = f"/api/v1/schedules/room/number/{room_number}"

            params = {}
            if is_session:
                params["session"] = 1

            data = await self.api.get(endpoint, params=params)
            data = self._unwrap_schedule_payload(data)

            if data:
                self.cache.set(cache_key, data)

            return data

    def _time_to_minutes(self, time_str: str) -> int:
        """Конвертировать время HH:MM в минуты от начала дня"""
        hours, minutes = map(int, time_str.split(':'))
        return hours * 60 + minutes

    def _minutes_to_time(self, minutes: int) -> str:
        """Конвертировать минуты от начала дня в HH:MM"""
        hours = minutes // 60
        mins = minutes % 60
        return f"{hours:02d}:{mins:02d}"

    def _is_sunday(self, date: datetime) -> bool:
        """Проверить, является ли дата воскресеньем"""
        return date.weekday() == 6

    def _is_webinar_lesson(self, lesson: Dict) -> bool:
        """Проверить, относится ли занятие к онлайн вебинару (без очного присутствия)"""
        location = (lesson.get('location') or '').strip().lower()
        return location == "webinar"

    def _get_busy_intervals(self, lessons: List[Dict], schedule_type: str = '0') -> List[Tuple[int, int, Optional[str]]]:
        """
        Получить занятые временные интервалы в минутах с локацией

        Args:
            lessons: Список занятий
            schedule_type: Тип расписания

        Returns:
            Список кортежей (start_minutes, end_minutes, location)
        """
        times = self.times.get(schedule_type, {})
        intervals = []

        for lesson in lessons:
            if self._is_webinar_lesson(lesson):
                continue
            pair_num = lesson.get('pair_number', 0)
            time_slot = times.get(pair_num, "")
            if not time_slot:
                continue

            start_time, end_time = time_slot.split('-')
            start_minutes = self._time_to_minutes(start_time)
            end_minutes = self._time_to_minutes(end_time)
            location = lesson.get('location', '')
            intervals.append((start_minutes, end_minutes, location))

        # Сортируем и объединяем пересекающиеся интервалы с одинаковой локацией
        if not intervals:
            return []

        intervals.sort()
        merged = [intervals[0]]

        for current in intervals[1:]:
            last = merged[-1]
            # Если интервалы пересекаются или идут встык И имеют одинаковую локацию, объединяем
            if current[0] <= last[1] and current[2] == last[2]:
                merged[-1] = (last[0], max(last[1], current[1]), last[2])
            else:
                merged.append(current)

        return merged

    def _get_group_location_timeline(
        self,
        busy_intervals: List[Tuple[int, int, str]],
        day_start: int,
        day_end: int
    ) -> List[Tuple[int, int, Optional[str]]]:
        """
        Построить временную линию локаций группы на день

        Args:
            busy_intervals: Занятые интервалы с локациями
            day_start: Начало дня в минутах
            day_end: Конец дня в минутах

        Returns:
            Список (start, end, location) где location - где находится группа в это время
            None означает что у группы нет пар в этот день вообще
        """
        if not busy_intervals:
            # У группы нет пар вообще - можно встретиться где угодно
            return [(day_start, day_end, None)]

        # Собираем все уникальные локации за день
        locations_in_day = set(loc for _, _, loc in busy_intervals if loc)

        # Если у группы все пары без указания локации
        if not locations_in_day:
            return [(day_start, day_end, "")]

        # Строим временную линию
        timeline = []
        current_time = day_start

        # Сортируем интервалы по времени
        sorted_intervals = sorted(busy_intervals, key=lambda x: x[0])

        for i, (start, end, location) in enumerate(sorted_intervals):
            # Период до пары - группа находится в локации этой пары
            # (они уже приехали или приедут к началу)
            if current_time < start:
                timeline.append((current_time, start, location))

            # Период самой пары
            timeline.append((start, end, location))
            current_time = end

            # После пары группа остается в этой локации до следующей пары
            # или до конца дня
            if i < len(sorted_intervals) - 1:
                next_start, next_end, next_location = sorted_intervals[i + 1]
                if next_location != location:
                    # Следующая пара в другой локации - нужно время на переезд
                    # В промежутке группа недоступна для встреч
                    timeline.append((end, next_start, f"переезд_{location}_to_{next_location}"))
                else:
                    # Следующая пара в той же локации
                    timeline.append((end, next_start, location))
            else:
                # Последняя пара - группа остается в этой локации до конца дня
                if current_time < day_end:
                    timeline.append((current_time, day_end, location))

        return timeline

    def _find_free_intervals_with_location(
        self,
        all_busy_intervals: List[List[Tuple[int, int, str]]],
        min_duration: int = 0
    ) -> List[Tuple[int, int, Dict[str, int]]]:
        """
        Найти общие свободные интервалы с учетом локаций

        Args:
            all_busy_intervals: Список занятых интервалов с локацией для каждой группы
            min_duration: Минимальная длительность окна в минутах

        Returns:
            Список свободных интервалов (start_minutes, end_minutes, location_info)
        """
        # Рабочий день: 9:00 - 21:00
        day_start = self._time_to_minutes("09:00")
        day_end = self._time_to_minutes("21:00")

        # Строим временные линии для каждой группы
        timelines = []
        for busy_intervals in all_busy_intervals:
            timeline = self._get_group_location_timeline(busy_intervals, day_start, day_end)
            timelines.append(timeline)

        # Создаем список всех временных точек
        time_points = set([day_start, day_end])
        for timeline in timelines:
            for start, end, _ in timeline:
                time_points.add(start)
                time_points.add(end)

        time_points = sorted(time_points)

        # Анализируем каждый временной интервал
        free_intervals = []

        for i in range(len(time_points) - 1):
            interval_start = time_points[i]
            interval_end = time_points[i + 1]

            if interval_end - interval_start < min_duration:
                continue

            # Определяем где находится каждая группа в этот интервал
            groups_locations = {}

            for group_idx, timeline in enumerate(timelines):
                for start, end, location in timeline:
                    # Проверяем пересечение с текущим интервалом
                    if start <= interval_start and end >= interval_end:
                        groups_locations[group_idx] = location
                        break

            # Проверяем условия для общего окна
            if len(groups_locations) != len(timelines):
                continue

            locations = list(groups_locations.values())

            # Фильтруем периоды переезда
            if any(loc and loc.startswith("переезд_") for loc in locations):
                continue

            # Проверяем, заняты ли группы
            is_any_busy = False
            for group_idx, busy_intervals in enumerate(all_busy_intervals):
                for start, end, _ in busy_intervals:
                    if start < interval_end and end > interval_start:
                        is_any_busy = True
                        break
                if is_any_busy:
                    break

            if is_any_busy:
                continue

            # Если у всех нет привязки к корпусу — пропускаем (нельзя гарантировать встречу)
            if all(not loc for loc in locations):
                continue

            # Если все локации одинаковые (и не None)
            if len(set(locations)) == 1 and locations[0]:
                free_intervals.append((interval_start, interval_end, {locations[0]: len(timelines)}))

        return free_intervals

    def _find_free_intervals(
        self,
        all_busy_intervals: List[List[Tuple[int, int, str]]],
        min_duration: int = 0
    ) -> List[Tuple[int, int]]:
        """
        Найти общие свободные интервалы (упрощенная версия без учета локации)

        Args:
            all_busy_intervals: Список занятых интервалов для каждой группы
            min_duration: Минимальная длительность окна в минутах

        Returns:
            Список свободных интервалов (start_minutes, end_minutes)
        """
        # Рабочий день: 9:00 - 21:00
        day_start = self._time_to_minutes("09:00")
        day_end = self._time_to_minutes("21:00")

        # Объединяем все занятые интервалы от всех групп (игнорируя локацию)
        all_busy = []
        for busy_intervals in all_busy_intervals:
            for start, end, _ in busy_intervals:
                all_busy.append((start, end))

        if not all_busy:
            # Весь день свободен
            duration = day_end - day_start
            if duration >= min_duration:
                return [(day_start, day_end)]
            return []

        # Сортируем и объединяем
        all_busy.sort()
        merged = [all_busy[0]]

        for current in all_busy[1:]:
            last = merged[-1]
            if current[0] <= last[1]:
                merged[-1] = (last[0], max(last[1], current[1]))
            else:
                merged.append(current)

        # Находим свободные промежутки
        free_intervals = []

        # Проверяем начало дня
        if merged[0][0] > day_start:
            duration = merged[0][0] - day_start
            if duration >= min_duration:
                free_intervals.append((day_start, merged[0][0]))

        # Проверяем промежутки между занятиями
        for i in range(len(merged) - 1):
            gap_start = merged[i][1]
            gap_end = merged[i + 1][0]
            duration = gap_end - gap_start
            if duration >= min_duration:
                free_intervals.append((gap_start, gap_end))

        # Проверяем конец дня
        if merged[-1][1] < day_end:
            duration = day_end - merged[-1][1]
            if duration >= min_duration:
                free_intervals.append((merged[-1][1], day_end))

        return free_intervals

    def _format_lessons_overview(
        self,
        lessons: List[Dict],
        times: Dict[int, str]
    ) -> str:
        """
        Сформировать краткое описание списка занятий
        """
        filtered = [lesson for lesson in lessons if not self._is_webinar_lesson(lesson)]

        if not filtered:
            return "  Занятий нет\n"

        lines = []
        for lesson in filtered:
            pair_num = lesson.get('pair_number', 0)
            time_slot = times.get(pair_num, "??:??-??:??")
            subject = lesson.get('subject', 'Предмет не указан')
            location = lesson.get('location', '')
            rooms = lesson.get('rooms', [])

            location_str = ""
            if location:
                location_str = f" [{location}]"
            elif rooms:
                if isinstance(rooms, list) and rooms:
                    location_str = f" [{rooms[0]}]"
                elif isinstance(rooms, str):
                    location_str = f" [{rooms}]"

            lines.append(f"  {time_slot}: {subject}{location_str}")

        return "\n".join(lines) + "\n"

    async def compare_groups(
        self,
        session: AsyncSession,
        groups: List[str],
        date: datetime,
        min_duration: int = 0,
        is_session: Optional[bool] = None
    ) -> str:
        """
        Сравнить расписания нескольких групп и найти общие свободные окна

        Args:
            session: Сессия БД
            groups: Список групп для сравнения
            date: Дата для проверки
            min_duration: Минимальная длительность окна в минутах
            is_session: Флаг сессии

        Returns:
            Текст с результатами сравнения
        """
        if len(groups) < 2:
            return "❌ Для сравнения нужно указать минимум 2 группы"

        if self._is_sunday(date):
            return (
                f"📅 {date.strftime('%d.%m.%Y')} ({self._get_weekday_name(date.weekday())})\n"
                "❌ По воскресеньям пары не проводятся, сравнение не требуется."
            )

        mode_flags: Dict[str, Optional[bool]] = {}

        for group in groups:
            resolved_flag = await self._resolve_mode_flag(session, group, date, is_session)
            if resolved_flag is None:
                return self._unknown_schedule_message()
            mode_flags[group] = resolved_flag

        # Получаем расписания для всех групп
        schedules: Dict[str, List[Dict]] = {}
        for group in groups:
            schedule_data = await self.fetch_schedule(group, mode_flags[group])
            if not schedule_data:
                return f"❌ Не удалось получить расписание для группы {group}"
            lessons = self.get_schedule_for_date(schedule_data, date)
            schedules[group] = lessons

        # Определяем занятые временные интервалы для каждой группы
        schedule_type = '0'
        times = self.times.get(schedule_type, {})

        all_busy_intervals = []
        for group in groups:
            lessons = schedules[group]
            busy_intervals = self._get_busy_intervals(lessons, schedule_type)
            all_busy_intervals.append(busy_intervals)

        # Находим общие свободные окна с учетом локации
        free_intervals_with_loc = self._find_free_intervals_with_location(all_busy_intervals, min_duration)

        # Формируем ответ
        response = f"📊 Сравнение расписаний на {date.strftime('%d.%m.%Y')}\n"
        response += f"Группы: {', '.join(groups)}\n"
        if min_duration > 0:
            response += f"Минимальная длительность окна: {min_duration} мин\n"
        response += f"📍 Учитываются локации корпусов\n"
        response += "\n"

        if free_intervals_with_loc:
            response += "✅ Общие свободные окна:\n"
            for start, end, loc_info in free_intervals_with_loc:
                start_time = self._minutes_to_time(start)
                end_time = self._minutes_to_time(end)
                duration = end - start

                # Определяем локацию
                locations = list(loc_info.keys())
                if locations:
                    if locations[0] == "Любая":
                        loc_str = "обе группы свободны, можно выбрать любую локацию"
                    else:
                        loc_str = f"обе группы в {locations[0]}"
                    response += f"🕐 {start_time} - {end_time} ({duration} мин) — {loc_str}\n"
                else:
                    response += f"🕐 {start_time} - {end_time} ({duration} мин)\n"
        else:
            if min_duration > 0:
                response += f"❌ Нет общих свободных окон длительностью от {min_duration} минут\n"
            else:
                response += "❌ Нет общих свободных окон\n"

        # Показываем расписание каждой группы
        response += "\n📚 Расписание по группам:\n\n"
        for group in groups:
            lessons = schedules[group]
            response += f"Группа {group}:\n"
            if not lessons:
                response += "  Занятий нет\n"
            else:
                for lesson in lessons:
                    pair_num = lesson.get('pair_number', 0)
                    time_slot = times.get(pair_num, "??:??-??:??")
                    subject = lesson.get('subject', 'Предмет не указан')
                    location = lesson.get('location', '')
                    rooms = lesson.get('rooms', [])

                    # Формируем строку с локацией/аудиторией
                    location_str = ""
                    if location:
                        location_str = f" [{location}]"
                    elif rooms:
                        if isinstance(rooms, list) and rooms:
                            location_str = f" [{rooms[0]}]"
                        elif isinstance(rooms, str):
                            location_str = f" [{rooms}]"

                    response += f"  {time_slot}: {subject}{location_str}\n"
            response += "\n"

        return response.strip()

    async def compare_groups_period(
        self,
        session: AsyncSession,
        groups: List[str],
        start_date: datetime,
        end_date: datetime,
        min_duration: int = 0,
        is_session: Optional[bool] = None
    ) -> str:
        """
        Сравнить расписания нескольких групп за период и найти общие свободные окна

        Args:
            session: Сессия БД
            groups: Список групп для сравнения
            start_date: Начальная дата периода
            end_date: Конечная дата периода
            min_duration: Минимальная длительность окна в минутах
            is_session: Флаг сессии

        Returns:
            Текст с результатами сравнения
        """
        if len(groups) < 2:
            return "❌ Для сравнения нужно указать минимум 2 группы"

        mode_memo: Dict[Tuple[str, date], Optional[bool]] = {}
        schedule_cache: Dict[Tuple[str, bool], Dict] = {}

        # Формируем ответ
        response = f"📊 Сравнение расписаний на период\n"
        response += f"с {start_date.strftime('%d.%m.%Y')} по {end_date.strftime('%d.%m.%Y')}\n"
        response += f"Группы: {', '.join(groups)}\n"
        if min_duration > 0:
            response += f"Минимальная длительность окна: {min_duration} мин\n"
        response += f"📍 Учитываются локации корпусов\n"
        response += "\n"

        # Проходим по каждому дню в периоде
        current_date = start_date
        days_processed = 0

        schedule_type = '0'
        times = self.times.get(schedule_type, {})

        while current_date <= end_date:
            if self._is_sunday(current_date):
                current_date += timedelta(days=1)
                continue

            day_modes: Dict[str, bool] = {}
            unavailable = False

            for group in groups:
                resolved_flag = await self._resolve_mode_flag(session, group, current_date, is_session, mode_memo)
                if resolved_flag is None:
                    response += (
                        f"\n📅 {current_date.strftime('%d.%m.%Y')} "
                        f"({self._get_weekday_name(current_date.weekday())})\n"
                        "⚠️ Расписание недоступно для одной из групп (переходный период).\n"
                    )
                    unavailable = True
                    break
                day_modes[group] = resolved_flag

            if unavailable:
                current_date += timedelta(days=1)
                continue

            day_schedules = {}
            for group in groups:
                schedule_key = (group, day_modes[group])
                if schedule_key not in schedule_cache:
                    schedule_data = await self.fetch_schedule(group, day_modes[group])
                    if not schedule_data:
                        return f"❌ Не удалось получить расписание для группы {group}"
                    schedule_cache[schedule_key] = schedule_data

                lessons = self.get_schedule_for_date(schedule_cache[schedule_key], current_date)
                day_schedules[group] = lessons

            # Определяем занятые временные интервалы для каждой группы
            all_busy_intervals = []
            for group in groups:
                lessons = day_schedules[group]
                busy_intervals = self._get_busy_intervals(lessons, schedule_type)
                all_busy_intervals.append(busy_intervals)

            # Находим общие свободные окна с учетом локации
            free_intervals_with_loc = self._find_free_intervals_with_location(all_busy_intervals, min_duration)

            # Добавляем информацию о дне, если есть свободные окна
            if free_intervals_with_loc:
                response += f"\n📅 {current_date.strftime('%d.%m.%Y')} ({self._get_weekday_name(current_date.weekday())})\n"
                for start, end, loc_info in free_intervals_with_loc:
                    start_time = self._minutes_to_time(start)
                    end_time = self._minutes_to_time(end)
                    duration = end - start

                    # Определяем локацию
                    locations = list(loc_info.keys())
                    if locations:
                        if locations[0] == "Любая":
                            loc_str = "обе группы свободны, можно выбрать любую локацию"
                        else:
                            loc_str = f"обе группы в {locations[0]}"
                        response += f"🕐 {start_time} - {end_time} ({duration} мин) — {loc_str}\n"
                    else:
                        response += f"🕐 {start_time} - {end_time} ({duration} мин)\n"

            current_date += timedelta(days=1)
            days_processed += 1

        if days_processed == 0:
            response += "\n❌ Нет дней для анализа\n"

        return response.strip()

    async def compare_group_with_teacher(
        self,
        session: AsyncSession,
        group: str,
        teacher_fullname: str,
        date: datetime,
        min_duration: int = 0,
        is_session: Optional[bool] = None,
        include_teacher_overview: bool = True
    ) -> Tuple[str, bool]:
        """
        Найти общие свободные окна между группой и преподавателем на дату
        """
        resolved_flag = await self._resolve_mode_flag(session, group, date, is_session)
        if resolved_flag is None:
            return self._unknown_schedule_message(), False

        group_schedule = await self.fetch_schedule(group, resolved_flag)
        if not group_schedule:
            return f"❌ Не удалось получить расписание для группы {group}", False

        if self._is_sunday(date):
            return (
                f"📅 {date.strftime('%d.%m.%Y')} ({self._get_weekday_name(date.weekday())})\n"
                "❌ По воскресеньям пары не проводятся, сравнение не требуется.",
                False
            )

        teacher_schedule = await self.fetch_schedule_by_teacher(teacher_fullname, resolved_flag)
        if not teacher_schedule:
            return f"❌ Не удалось получить расписание преподавателя {teacher_fullname}", False

        group_lessons = self.get_schedule_for_date(group_schedule, date)
        teacher_lessons = self.get_schedule_for_date(teacher_schedule, date)

        schedule_type = '0'
        times = self.times.get(schedule_type, {})

        busy_group = self._get_busy_intervals(group_lessons, schedule_type)
        busy_teacher = self._get_busy_intervals(teacher_lessons, schedule_type)

        free_intervals = self._find_free_intervals_with_location(
            [busy_group, busy_teacher],
            min_duration
        )

        response = (
            f"🤝 Окна для встречи на {date.strftime('%d.%m.%Y')} "
            f"({self._get_weekday_name(date.weekday())})\n"
            f"Группа: {group}\n"
            f"Преподаватель: {teacher_fullname}\n"
        )
        if min_duration > 0:
            response += f"Минимальная длительность окна: {min_duration} мин\n"
        response += "📍 Учитываются локации корпусов\n\n"

        has_windows = bool(free_intervals)

        if has_windows:
            response += "✅ Свободные окна:\n"
            for start, end, loc_info in free_intervals:
                start_time = self._minutes_to_time(start)
                end_time = self._minutes_to_time(end)
                duration = end - start

                locations = list(loc_info.keys())
                if locations:
                    if locations[0] == "Любая":
                        loc_str = "можно выбрать любую локацию"
                    else:
                        loc_str = f"обе стороны в {locations[0]}"
                    response += f"🕐 {start_time} - {end_time} ({duration} мин) — {loc_str}\n"
                else:
                    response += f"🕐 {start_time} - {end_time} ({duration} мин)\n"
        else:
            if min_duration > 0:
                response += f"❌ Нет общих свободных окон длительностью от {min_duration} минут\n"
            else:
                response += "❌ Нет общих свободных окон\n"

        return response.strip(), has_windows

    async def compare_group_with_teacher_period(
        self,
        session: AsyncSession,
        group: str,
        teacher_fullname: str,
        start_date: datetime,
        end_date: datetime,
        min_duration: int = 0,
        is_session: Optional[bool] = None
    ) -> Tuple[str, bool]:
        """
        Найти общие окна между группой и преподавателем за период
        """
        if end_date < start_date:
            start_date, end_date = end_date, start_date

        mode_memo: Dict[Tuple[str, date], Optional[bool]] = {}
        group_schedule_cache: Dict[Tuple[str, bool], Dict] = {}
        teacher_schedule_cache: Dict[Tuple[str, bool], Dict] = {}

        response = (
            "🤝 Окна для встречи на период\n"
            f"с {start_date.strftime('%d.%m.%Y')} по {end_date.strftime('%d.%m.%Y')}\n"
            f"Группа: {group}\n"
            f"Преподаватель: {teacher_fullname}\n"
        )
        if min_duration > 0:
            response += f"Минимальная длительность окна: {min_duration} мин\n"
        response += "📍 Учитываются локации корпусов\n"

        schedule_type = '0'
        any_windows = False
        current_date = start_date

        while current_date <= end_date:
            if self._is_sunday(current_date):
                current_date += timedelta(days=1)
                continue

            resolved_flag = await self._resolve_mode_flag(session, group, current_date, is_session, mode_memo)
            if resolved_flag is None:
                response += (
                    f"\n📅 {current_date.strftime('%d.%m.%Y')} "
                    f"({self._get_weekday_name(current_date.weekday())})\n"
                    "⚠️ Расписание недоступно для выбранной группы (переходный период).\n"
                )
                current_date += timedelta(days=1)
                continue

            group_key = (group, resolved_flag)
            if group_key not in group_schedule_cache:
                group_schedule = await self.fetch_schedule(group, resolved_flag)
                if not group_schedule:
                    return f"❌ Не удалось получить расписание для группы {group}", False
                group_schedule_cache[group_key] = group_schedule

            teacher_key = (teacher_fullname, resolved_flag)
            if teacher_key not in teacher_schedule_cache:
                teacher_schedule = await self.fetch_schedule_by_teacher(teacher_fullname, resolved_flag)
                if not teacher_schedule:
                    return (
                        f"❌ Не удалось получить расписание преподавателя {teacher_fullname}",
                        False,
                    )
                teacher_schedule_cache[teacher_key] = teacher_schedule

            group_lessons = self.get_schedule_for_date(group_schedule_cache[group_key], current_date)
            teacher_lessons = self.get_schedule_for_date(teacher_schedule_cache[teacher_key], current_date)

            busy_group = self._get_busy_intervals(group_lessons, schedule_type)
            busy_teacher = self._get_busy_intervals(teacher_lessons, schedule_type)

            free_intervals = self._find_free_intervals_with_location(
                [busy_group, busy_teacher],
                min_duration
            )

            if free_intervals:
                any_windows = True
                response += (
                    f"\n📅 {current_date.strftime('%d.%m.%Y')} "
                    f"({self._get_weekday_name(current_date.weekday())})\n"
                )
                for start, end, loc_info in free_intervals:
                    start_time = self._minutes_to_time(start)
                    end_time = self._minutes_to_time(end)
                    duration = end - start

                    locations = list(loc_info.keys())
                    if locations:
                        if locations[0] == "Любая":
                            loc_str = "можно выбрать любую локацию"
                        else:
                            loc_str = f"обе стороны в {locations[0]}"
                        response += f"🕐 {start_time} - {end_time} ({duration} мин) — {loc_str}\n"
                    else:
                        response += f"🕐 {start_time} - {end_time} ({duration} мин)\n"

            current_date += timedelta(days=1)

        if not any_windows:
            if min_duration > 0:
                response += (
                    "\n❌ Нет общих свободных окон с заданной длительностью "
                    "в выбранном периоде"
                )
            else:
                response += "\n❌ Нет общих свободных окон в выбранном периоде"

        return response.strip(), any_windows


# Глобальный экземпляр сервиса расписания
schedule_service = ScheduleService()
