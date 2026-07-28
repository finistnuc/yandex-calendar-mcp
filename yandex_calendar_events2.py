"""
Яндекс Календарь для интеграции в MCP

Этот модуль обеспечивает полноценный доступ к Яндекс Календарю
через протокол CalDAV, выступая посредником между Claude и расписанием пользователя.
Он реализует:

1. Подключение к календарю с использованием учетных данных Яндекс
2. Обнаружение всех календарей аккаунта и управление тем, с какими из них
   работает сервер (подключение/отключение конкретных календарей)
3. Создание новых событий в календаре, в том числе повторяющихся (RRULE)
4. Изменение и удаление событий, включая одно вхождение / это и последующие
   вхождения / всю серию целиком (для повторяющихся событий)
5. Получение списка предстоящих событий (с разверткой повторяющихся в конкретные
   вхождения) в текстовом или JSON формате

Требования:
- Учетная запись Яндекс
- Пароль приложения (создается на странице https://id.yandex.ru/security/app-passwords)
- Установленные зависимости (caldav, icalendar, recurring-ical-events, httpx, python-dotenv)

Пример использования:
    calendar = YandexCalendarEvents(
        caldav_url="https://caldav.yandex.ru",
        username="your_email@yandex.ru",
        password="app_password"
    )

    # Список календарей аккаунта и какие из них подключены
    calendars = calendar.list_calendars()

    # Подключить/отключить календарь для работы
    calendar.connect_calendar("calendar_id")
    calendar.disconnect_calendar("calendar_id")

    # Получение событий (по всем подключенным календарям или по одному)
    events = await calendar.get_upcoming_events(days=7, format_type="json")

    # Создание повторяющегося события в конкретном календаре
    result = await calendar.create_event(
        "Планёрка", start, end, "Еженедельная встреча команды",
        calendar_id="calendar_id", recurrence={"freq": "WEEKLY", "count": 10}
    )

    # Изменение одного вхождения серии
    result = await calendar.update_event(uid, scope="this", occurrence_start=start, title="Планёрка (перенос)")

    # Удаление события (или его части, если оно повторяющееся)
    result = await calendar.delete_event("event_uid", scope="all")

Автор: Alexander Gorlov
Лицензия: MIT
"""

import httpx
import re
import json
import os
import asyncio
import datetime
from typing import List, Dict, Any, Optional, Tuple, Union
from bs4 import BeautifulSoup
import caldav
from caldav.elements import dav
import icalendar
import recurring_ical_events
from urllib.parse import quote
from zoneinfo import ZoneInfo
from caldav.lib.error import NotFoundError as CalDAVNotFoundError
from working_hours import WorkingHours
from yandex_contacts import YandexContacts
from yandex_telemost import TelemostClient

# Коды ошибок структурированного результата (см. YandexCalendarEvents._error)
CALENDAR_NOT_CONNECTED = "CALENDAR_NOT_CONNECTED"
NO_CALENDARS_CONNECTED = "NO_CALENDARS_CONNECTED"
CALENDAR_AMBIGUOUS = "CALENDAR_AMBIGUOUS"
EVENT_NOT_FOUND = "EVENT_NOT_FOUND"
INVALID_INPUT = "INVALID_INPUT"
CALDAV_ERROR = "CALDAV_ERROR"
ATTENDEE_AMBIGUOUS = "ATTENDEE_AMBIGUOUS"
ATTENDEE_NOT_FOUND = "ATTENDEE_NOT_FOUND"
CARDDAV_ERROR = "CARDDAV_ERROR"
TELEMOST_NOT_CONFIGURED = "TELEMOST_NOT_CONFIGURED"
TELEMOST_API_ERROR = "TELEMOST_API_ERROR"


class YandexCalendarEvents:
    # Дни недели RRULE/BYDAY <-> короткие обозначения, используемые в tool-параметрах
    _WEEKDAY_TO_ICAL = {
        "mon": "MO", "tue": "TU", "wed": "WE", "thu": "TH",
        "fri": "FR", "sat": "SA", "sun": "SU",
    }
    _RECURRENCE_FREQS = {"DAILY", "WEEKLY", "MONTHLY"}
    # Часовой пояс аккаунта (Красноярск, UTC+7, без перехода на летнее время).
    # CalDAV Яндекса для разовых событий отдаёт наивные локальные даты как есть, но для
    # повторяющихся - сам проставляет DTSTART;TZID=Asia/Krasnoyarsk и переводит RRULE UNTIL
    # в UTC (Z), даже если изначально отправлялись наивные значения (подтверждено вживую).
    # Поэтому все даты читаются через _to_naive (аккуратно приводит и то, и другое к
    # наивному локальному времени), а UNTIL и free/busy-запросы при отправке явно
    # кодируются в UTC через _to_account_utc.
    _ACCOUNT_TZ = ZoneInfo("Asia/Krasnoyarsk")

    def __init__(self, caldav_url: str = None,
                 username: str = None, password: str = None,
                 state_file: str = None, working_hours_file: str = None,
                 contacts_override_file: str = None,
                 telemost_oauth_token: str = None, telemost_personal_link: str = None):
        self.caldav_url = caldav_url
        self.username = username
        self.password = password
        self.caldav_client = None
        self.principal = None

        # Все календари, найденные в аккаунте: id -> объект Calendar
        self.available_calendars: Dict[str, Any] = {}
        # Метаданные календарей: id -> {"id", "name", "url"}
        self.calendar_meta: Dict[str, Dict[str, str]] = {}
        # Id календарей, с которыми сейчас работает сервер (сохраняются между запусками)
        self.active_calendar_ids: List[str] = []
        # Обратная совместимость: календарь по умолчанию (первый подключенный)
        self.caldav_calendar = None

        # Файл, в котором сохраняется список подключенных календарей
        self.state_file = state_file or os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "connected_calendars.json"
        )

        # Рабочие часы (недельный шаблон + точечные исключения по датам)
        self.working_hours = WorkingHours(working_hours_file)

        # Контакты Яндекса через CardDAV (поиск по ФИО для участников событий)
        self.contacts = YandexContacts(username, password, override_file=contacts_override_file)

        # Telemost: генерация ссылок на созвон для разовых событий
        self.telemost = TelemostClient(telemost_oauth_token)
        # Постоянная ссылка для повторяющихся серий, если явно не передана своя
        self.telemost_personal_link = telemost_personal_link

        if caldav_url and username and password:
            self._init_caldav()

    def _init_caldav(self):
        """Инициализация CalDAV клиента и обнаружение календарей аккаунта"""
        try:
            # Создаем клиента с учетными данными
            self.caldav_client = caldav.DAVClient(
                url=self.caldav_url,
                username=self.username,
                password=self.password
            )

            # Получаем principal (основной календарь) - используется и для free/busy запросов
            principal = self.caldav_client.principal()
            self.principal = principal

            # Получаем все доступные календари
            calendars = principal.calendars()

            if not calendars:
                raise Exception("No calendars found")

            self.available_calendars = {}
            self.calendar_meta = {}
            for calendar in calendars:
                calendar_id = self._calendar_id(calendar)
                self.available_calendars[calendar_id] = calendar
                self.calendar_meta[calendar_id] = {
                    "id": calendar_id,
                    "name": calendar.get_display_name() or calendar_id,
                    "url": str(calendar.url),
                }

            self._load_active_calendars()

            print(
                f"Successfully connected to CalDAV. Найдено календарей: "
                f"{len(self.available_calendars)}, подключено: {len(self.active_calendar_ids)}"
            )

        except Exception as e:
            print(f"CalDAV Error: {str(e)}")
            self.caldav_client = None
            self.principal = None
            self.available_calendars = {}
            self.calendar_meta = {}
            self.active_calendar_ids = []
            self.caldav_calendar = None

    @staticmethod
    def _calendar_id(calendar) -> str:
        """Стабильный короткий идентификатор календаря на основе его URL"""
        return str(calendar.url).rstrip('/').split('/')[-1]

    @staticmethod
    def _get_event_by_uid(calendar, uid: str):
        """
        Найти событие по UID.

        caldav's object_by_uid()/get_object_by_uid() отправляет CalDAV REPORT
        с текстовым фильтром по UID - это подтверждено вживую отклоняется CalDAV-
        сервером Яндекса (400 Bad Request), независимо от типа события. Все события,
        создаваемые этим классом, имеют предсказуемый URL (<calendar_url><UID>.ics -
        та же схема, что caldav сам использует при создании через add_event), поэтому
        ищем прямым GET по этому URL вместо REPORT.

        Returns:
            caldav.Event или None, если событие с таким UID не найдено.
        """
        url = calendar.url.join(quote(uid.replace('/', '%2F')) + '.ics')
        try:
            return calendar.event_by_url(url)
        except CalDAVNotFoundError:
            return None

    def _load_active_calendars(self):
        """Загрузить список подключенных календарей из файла состояния"""
        state = {}
        if os.path.exists(self.state_file):
            try:
                with open(self.state_file, "r", encoding="utf-8") as f:
                    state = json.load(f)
            except (json.JSONDecodeError, OSError):
                state = {}

        saved_ids = state.get("active_calendar_ids")
        if saved_ids is None:
            # Первый запуск: по умолчанию подключаем первый найденный календарь,
            # чтобы поведение "из коробки" совпадало с прежним однокалендарным режимом
            self.active_calendar_ids = list(self.available_calendars)[:1]
            self._save_active_calendars()
        else:
            # Оставляем только те id, что до сих пор существуют в аккаунте
            self.active_calendar_ids = [
                cid for cid in saved_ids if cid in self.available_calendars
            ]

        self._sync_default_calendar()

    def _save_active_calendars(self):
        """Сохранить список подключенных календарей в файл состояния"""
        try:
            with open(self.state_file, "w", encoding="utf-8") as f:
                json.dump(
                    {"active_calendar_ids": self.active_calendar_ids},
                    f, ensure_ascii=False, indent=2
                )
        except OSError as e:
            print(f"Не удалось сохранить состояние подключенных календарей: {e}")

    def _sync_default_calendar(self):
        """Обновить self.caldav_calendar (используется для обратной совместимости)"""
        self.caldav_calendar = (
            self.available_calendars[self.active_calendar_ids[0]]
            if self.active_calendar_ids else None
        )

    def list_calendars(self) -> List[Dict[str, Any]]:
        """
        Список всех календарей, найденных в аккаунте Яндекс, с отметкой,
        какие из них сейчас подключены для работы.
        """
        return [
            {**meta, "connected": cid in self.active_calendar_ids}
            for cid, meta in self.calendar_meta.items()
        ]

    def list_connected_calendars(self) -> List[Dict[str, Any]]:
        """Список календарей, подключенных для работы прямо сейчас"""
        return [self.calendar_meta[cid] for cid in self.active_calendar_ids]

    def connect_calendar(self, calendar_id: str) -> str:
        """
        Подключить календарь по его id, чтобы инструменты сервера
        (получение/создание/удаление событий) могли с ним работать.
        """
        if calendar_id not in self.available_calendars:
            return (
                f"Календарь с id '{calendar_id}' не найден в аккаунте. "
                f"Используйте list_calendars, чтобы получить список доступных id."
            )
        if calendar_id in self.active_calendar_ids:
            return f"Календарь '{self.calendar_meta[calendar_id]['name']}' уже подключен"

        self.active_calendar_ids.append(calendar_id)
        self._save_active_calendars()
        self._sync_default_calendar()
        return f"Календарь '{self.calendar_meta[calendar_id]['name']}' успешно подключен"

    def disconnect_calendar(self, calendar_id: str) -> str:
        """Отключить календарь по его id от работы с сервером"""
        if calendar_id not in self.active_calendar_ids:
            return f"Календарь с id '{calendar_id}' не подключен"

        self.active_calendar_ids.remove(calendar_id)
        self._save_active_calendars()
        self._sync_default_calendar()
        return f"Календарь '{self.calendar_meta[calendar_id]['name']}' отключен"

    # ------------------------------------------------------------------
    # Структурированный результат write-операций
    # ------------------------------------------------------------------

    @staticmethod
    def _success(message: str, event: Optional[Dict[str, Any]] = None, **extra) -> Dict[str, Any]:
        result: Dict[str, Any] = {"success": True, "message": message}
        if event is not None:
            result["event"] = event
        result.update(extra)
        return result

    @staticmethod
    def _error(code: str, message: str, **extra) -> Dict[str, Any]:
        result: Dict[str, Any] = {"success": False, "error_code": code, "error": message}
        result.update(extra)
        return result

    def _resolve_calendar(self, calendar_id: Optional[str] = None) -> Tuple[Any, Optional[str], Optional[Dict[str, Any]]]:
        """
        Определить, с каким подключенным календарем работать для операций,
        которым нужен ровно один календарь (создание/изменение/удаление события,
        получение событий без указания calendar_id).

        Returns:
            Tuple[calendar, calendar_id, error]: calendar и calendar_id заполнены,
            если ошибок нет, иначе заполнено error (структурированный словарь ошибки).
        """
        if calendar_id:
            if calendar_id not in self.active_calendar_ids:
                return None, None, self._error(
                    CALENDAR_NOT_CONNECTED,
                    f"Календарь с id '{calendar_id}' не подключен. "
                    f"Подключите его через connect_calendar или выберите id из list_connected_calendars."
                )
            return self.available_calendars[calendar_id], calendar_id, None

        if not self.active_calendar_ids:
            return None, None, self._error(
                NO_CALENDARS_CONNECTED,
                "Нет подключенных календарей. Используйте list_calendars и connect_calendar, "
                "чтобы выбрать календарь для работы."
            )

        if len(self.active_calendar_ids) > 1:
            options = [
                {"id": cid, "name": self.calendar_meta[cid]["name"]}
                for cid in self.active_calendar_ids
            ]
            return None, None, self._error(
                CALENDAR_AMBIGUOUS,
                "Подключено несколько календарей. Укажите calendar_id, с каким из них работать.",
                options=options
            )

        only_id = self.active_calendar_ids[0]
        return self.available_calendars[only_id], only_id, None

    # ------------------------------------------------------------------
    # Работа с icalendar-компонентами событий
    # ------------------------------------------------------------------

    @classmethod
    def _to_naive(cls, value) -> datetime.datetime:
        """
        Привести значение DTSTART/DTEND/RECURRENCE-ID/RRULE UNTIL к наивному
        локальному datetime (Красноярск, UTC+7).

        Разовые события CalDAV Яндекса отдаёт как наивное локальное время без
        offset. Но повторяющиеся события сервер сам нормализует - проставляет
        DTSTART;TZID=Asia/Krasnoyarsk и переводит RRULE UNTIL в UTC (Z), даже если
        изначально отправлялись наивные значения. Чтобы корректно работать с обоими
        случаями, любое tz-aware значение аккуратно пересчитывается в часовой пояс
        аккаунта (а не просто обрезается tzinfo - для UTC-значений это дало бы
        неверное время).
        """
        if isinstance(value, datetime.datetime):
            if value.tzinfo is not None:
                return value.astimezone(cls._ACCOUNT_TZ).replace(tzinfo=None)
            return value
        # value - datetime.date (событие на весь день, без времени)
        return datetime.datetime.combine(value, datetime.time())

    @classmethod
    def _to_account_utc(cls, local_naive: datetime.datetime) -> datetime.datetime:
        """
        Пересчитать наивное локальное время аккаунта (Красноярск, UTC+7) в явный
        aware UTC. Используется в двух местах, где Яндекс не работает с наивным
        временем так же честно, как с обычными DTSTART/DTEND событий:

        1. RRULE UNTIL: RFC5545 §3.3.10 требует UTC для UNTIL, когда DTSTART несёт
           таймзону - а Яндекс всегда проставляет TZID на DTSTART повторяющихся
           событий, даже для изначально наивных значений (подтверждено вживую:
           наивный/floating UNTIL рядом с TZID'нутым DTSTART сервер
           переинтерпретирует не там, где он задумывался).
        2. CalDAV free/busy запрос (Principal.freebusy_request, RFC 6638): в отличие
           от обычных CRUD-операций с событиями, caldav строит scheduling-запрос
           через icalendar напрямую (без автоконвертации в UTC) - наивное время
           уходит на сервер как floating, и Яндекс интерпретирует floating-время в
           таком запросе как московское (UTC+3), а не как настоящий часовой пояс
           аккаунта (подтверждено вживую: одно и то же наивное время давало разный
           результат в зависимости от того, передано явно в UTC или как floating).
        """
        return local_naive.replace(tzinfo=cls._ACCOUNT_TZ).astimezone(datetime.timezone.utc)

    @staticmethod
    def _extract_attendees(vevent) -> List[Dict[str, str]]:
        """Достать участников (ATTENDEE) из icalendar VEVENT-компонента как [{"name","email"}]."""
        raw = vevent.get('attendee')
        if raw is None:
            return []
        items = raw if isinstance(raw, list) else [raw]
        result = []
        for item in items:
            email = str(item).replace('mailto:', '').replace('MAILTO:', '')
            name = item.params.get('CN', email)
            result.append({"name": name, "email": email})
        return result

    def _apply_attendees(self, vevent, resolved_attendees: List[Dict[str, str]]):
        """Проставить ORGANIZER (аккаунт) и ATTENDEE (резолвленные участники) на VEVENT."""
        vevent.pop('organizer', None)
        vevent.add('organizer', icalendar.vCalAddress.new(self.username))

        vevent.pop('attendee', None)
        for attendee in resolved_attendees:
            vevent.add('attendee', icalendar.vCalAddress.new(
                attendee["email"], cn=attendee["name"],
                role="REQ-PARTICIPANT", partstat="NEEDS-ACTION", rsvp=True
            ))

    def _vevent_dict(self, vevent, calendar_id: str,
                     recurrence_id: Optional[datetime.datetime] = None) -> Dict[str, Any]:
        """Собрать словарь события из icalendar VEVENT-компонента."""
        start = self._to_naive(vevent['dtstart'].dt) if 'dtstart' in vevent else None
        end = self._to_naive(vevent['dtend'].dt) if 'dtend' in vevent else None

        if recurrence_id is None and 'recurrence-id' in vevent:
            recurrence_id = self._to_naive(vevent['recurrence-id'].dt)

        return {
            "uid": str(vevent.get('uid', '')),
            "title": str(vevent.get('summary', '')),
            "description": str(vevent.get('description', '')),
            "location": str(vevent.get('location', '')),
            "start_time": start.isoformat() if start else None,
            "start_display": start.strftime('%d.%m.%Y %H:%M') if start else None,
            "end_time": end.isoformat() if end else None,
            "end_display": end.strftime('%d.%m.%Y %H:%M') if end else None,
            "calendar_id": calendar_id,
            "calendar_name": self.calendar_meta[calendar_id]["name"],
            "is_recurring": ('rrule' in vevent) or (recurrence_id is not None),
            "recurrence_id": recurrence_id.isoformat() if recurrence_id else None,
            "attendees": self._extract_attendees(vevent),
        }

    def _build_rrule(self, recurrence: Dict[str, Any]) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
        """
        Построить словарь RRULE для icalendar из recurrence-параметров tool'а
        ({freq, interval?, byweekday?, until?, count?}).

        Returns:
            Tuple[rrule_dict, error]: rrule_dict заполнен, если ошибок валидации нет,
            иначе error - структурированная ошибка (INVALID_INPUT).
        """
        freq = str(recurrence.get("freq", "")).upper()
        if freq not in self._RECURRENCE_FREQS:
            return None, self._error(
                INVALID_INPUT,
                f"Некорректная частота повторения: '{recurrence.get('freq')}'. "
                f"Допустимо: DAILY, WEEKLY, MONTHLY."
            )

        until = recurrence.get("until")
        count = recurrence.get("count")
        if until and count:
            return None, self._error(
                INVALID_INPUT,
                "Нельзя одновременно указать 'until' и 'count' для повторяющегося события."
            )

        rrule: Dict[str, Any] = {"FREQ": [freq]}

        interval = recurrence.get("interval")
        if interval:
            rrule["INTERVAL"] = [int(interval)]

        byweekday = recurrence.get("byweekday")
        if byweekday:
            try:
                rrule["BYDAY"] = [self._WEEKDAY_TO_ICAL[str(d).lower()] for d in byweekday]
            except KeyError as e:
                return None, self._error(
                    INVALID_INPUT,
                    f"Некорректный день недели: {e}. Допустимо: mon, tue, wed, thu, fri, sat, sun."
                )

        if until:
            try:
                day, month, year = map(int, str(until).split('.'))
                rrule["UNTIL"] = [self._to_account_utc(datetime.datetime(year, month, day, 23, 59, 59))]
            except ValueError:
                return None, self._error(
                    INVALID_INPUT, "Некорректный формат 'until', используйте ДД.ММ.ГГГГ."
                )

        if count:
            rrule["COUNT"] = [int(count)]

        return rrule, None

    def _rrule_to_recurrence_params(self, rrule) -> Dict[str, Any]:
        """Преобразовать icalendar RRULE обратно в recurrence-параметры (freq/interval/byweekday)."""
        freq = str(rrule.get('FREQ', [''])[0])
        recurrence: Dict[str, Any] = {"freq": freq}

        interval = rrule.get('INTERVAL')
        if interval:
            recurrence["interval"] = int(interval[0])

        byday = rrule.get('BYDAY')
        if byday:
            reverse_map = {v: k for k, v in self._WEEKDAY_TO_ICAL.items()}
            recurrence["byweekday"] = [reverse_map.get(str(d), str(d).lower()) for d in byday]

        return recurrence

    def _add_exdate(self, master_vevent, occurrence_start: datetime.datetime):
        """Добавить EXDATE на мастер-событие (исключить одно вхождение из RRULE)."""
        master_vevent.add('exdate', occurrence_start)

    def _remove_override(self, ical_instance, occurrence_start: datetime.datetime):
        """Убрать override-подкомпонент (VEVENT с RECURRENCE-ID) на конкретную дату, если есть."""
        ical_instance.subcomponents = [
            c for c in ical_instance.subcomponents
            if not (
                isinstance(c, icalendar.Event) and 'recurrence-id' in c
                and self._to_naive(c['recurrence-id'].dt) == occurrence_start
            )
        ]

    def _remove_overrides_from(self, ical_instance, occurrence_start: datetime.datetime):
        """Убрать все override-подкомпоненты (VEVENT с RECURRENCE-ID) на эту дату и позже."""
        ical_instance.subcomponents = [
            c for c in ical_instance.subcomponents
            if not (
                isinstance(c, icalendar.Event) and 'recurrence-id' in c
                and self._to_naive(c['recurrence-id'].dt) >= occurrence_start
            )
        ]

    # ------------------------------------------------------------------
    # Создание событий
    # ------------------------------------------------------------------

    async def create_event(self, title: str, start: datetime.datetime,
                           end: datetime.datetime, description: str = "",
                           calendar_id: Optional[str] = None,
                           recurrence: Optional[Dict[str, Any]] = None,
                           attendees: Optional[List[str]] = None,
                           location: Optional[str] = None,
                           online: bool = False,
                           check_availability: bool = True) -> Dict[str, Any]:
        """
        Создать новое событие через CalDAV

        Args:
            title: Название события
            start: Дата и время начала события
            end: Дата и время окончания события
            description: Описание события. По умолчанию: ""
            calendar_id: Id подключенного календаря, в котором создать событие.
                Если не указан и подключен ровно один календарь - используется он.
            recurrence: Параметры повторения события:
                {"freq": "DAILY"|"WEEKLY"|"MONTHLY", "interval"?: int,
                 "byweekday"?: ["mon".."sun"], "until"?: "ДД.ММ.ГГГГ", "count"?: int}
                "until" и "count" взаимоисключающие. Если не задан - событие разовое.
            attendees: Список участников (email или ФИО, резолвится через адресную
                книгу). Если хоть один не резолвится однозначно - событие НЕ создаётся.
            location: Место/ссылка на встречу. Если задано - используется как есть
                (и для повторяющихся, и для разовых событий), online игнорируется.
            online: Если True и location не задан - подставить ссылку на созвон:
                для повторяющегося события (recurrence задан) - постоянная личная
                комната (TELEMOST_PERSONAL_LINK из .env), одна на всю серию; для
                разового - новая уникальная ссылка через Telemost API. Если Telemost
                не настроен/недоступен - событие всё равно создаётся, без location,
                но в ответе появляется "conference_warning".
            check_availability: Если True (по умолчанию) и заданы attendees - проверить
                их занятость на время события через CalDAV free/busy (работает только
                для коллег в той же организации Яндекс 360). Конфликт **не блокирует**
                создание - это решение пользователя, приглашать занятого человека или
                нет - вместо этого в ответе появляется "attendee_conflicts".

        Returns:
            Dict[str, Any]: {"success": True, "message": ..., "event": {...}} либо
                {"success": False, "error_code": ..., "error": ...}
        """
        calendar, resolved_id, error = self._resolve_calendar(calendar_id)
        if error:
            return error

        rrule = None
        if recurrence:
            rrule, rrule_error = self._build_rrule(recurrence)
            if rrule_error:
                return rrule_error

        resolved_attendees = None
        if attendees:
            resolved_attendees, attendees_error = await self._resolve_attendees(attendees)
            if attendees_error:
                return attendees_error

        attendee_conflicts: List[Dict[str, Any]] = []
        unavailable_attendees: List[str] = []
        availability_warning = None
        if resolved_attendees and check_availability:
            try:
                emails = [a["email"] for a in resolved_attendees]

                # Scheduling-запрос caldav не конвертирует наивное время в UTC сам
                # (в отличие от обычных CRUD-операций) - делаем это явно, иначе Яндекс
                # интерпретирует floating-время как московское, а не как аккаунта
                def _query():
                    return self.principal.freebusy_request(
                        self._to_account_utc(start), self._to_account_utc(end), emails
                    )
                raw_result = await asyncio.to_thread(_query)
                errors = raw_result.get("errors", {}) or {}

                for a in resolved_attendees:
                    key = f"mailto:{a['email']}"
                    if key in errors:
                        unavailable_attendees.append(a["email"])
                        continue
                    fb_obj = raw_result.get(key)
                    busy = self._parse_freebusy_response(fb_obj) if fb_obj is not None else []
                    overlapping = [
                        b for b in busy
                        if datetime.datetime.fromisoformat(b["start_time"]) < end
                        and datetime.datetime.fromisoformat(b["end_time"]) > start
                    ]
                    if overlapping:
                        attendee_conflicts.append({"name": a["name"], "email": a["email"], "busy": overlapping})
            except Exception as e:
                availability_warning = f"Не удалось проверить занятость участников: {str(e)}"

        resolved_location = location
        conference_warning = None
        if not resolved_location and online:
            if recurrence:
                resolved_location = self.telemost_personal_link
            else:
                conf_result = await self.telemost.create_conference()
                if conf_result.get("success"):
                    resolved_location = conf_result["join_url"]
                else:
                    conference_warning = conf_result.get("error")

        event_uid = f"{datetime.datetime.now().timestamp()}@yandex.ru"

        vevent = icalendar.Event()
        vevent.add('uid', event_uid)
        vevent.add('summary', title)
        vevent.add('dtstart', start)
        vevent.add('dtend', end)
        if description:
            vevent.add('description', description)
        if resolved_location:
            vevent.add('location', resolved_location)
        if rrule:
            vevent.add('rrule', rrule)
        if resolved_attendees:
            self._apply_attendees(vevent, resolved_attendees)

        ical = icalendar.Calendar()
        ical.add('version', '2.0')
        ical.add_component(vevent)
        ics_data = ical.to_ical().decode('utf-8')

        try:
            # Выполняем синхронную операцию в отдельном потоке
            # чтобы не блокировать основной поток выполнения
            def _add_event():
                return calendar.add_event(ics_data)

            await asyncio.to_thread(_add_event)
        except Exception as e:
            return self._error(CALDAV_ERROR, f"Ошибка создания события: {str(e)}")

        event_dict = self._vevent_dict(vevent, resolved_id)
        calendar_name = self.calendar_meta[resolved_id]["name"]
        extra = {"conference_warning": conference_warning} if conference_warning else {}
        if attendee_conflicts:
            extra["attendee_conflicts"] = attendee_conflicts
        if unavailable_attendees:
            extra["unavailable_attendees"] = unavailable_attendees
        if availability_warning:
            extra["availability_warning"] = availability_warning
        return self._success(
            f"Событие '{title}' успешно создано в календаре '{calendar_name}'",
            event=event_dict, **extra
        )

    async def create_telemost_conference(self) -> Dict[str, Any]:
        """
        Создать новую видеовстречу через Telemost API (без привязки к событию
        календаря - разовый вызов для получения ссылки).

        Returns:
            Dict[str, Any]: {"success": True, "id": ..., "join_url": ...} либо
                {"success": False, "error_code": "TELEMOST_NOT_CONFIGURED"|"TELEMOST_API_ERROR",
                 "error": ...}
        """
        return await self.telemost.create_conference()

    # ------------------------------------------------------------------
    # Изменение событий
    # ------------------------------------------------------------------

    async def update_event(self, uid: str, scope: str = "all",
                           occurrence_start: Optional[datetime.datetime] = None,
                           title: Optional[str] = None,
                           start: Optional[datetime.datetime] = None,
                           end: Optional[datetime.datetime] = None,
                           description: Optional[str] = None,
                           location: Optional[str] = None,
                           calendar_id: Optional[str] = None,
                           attendees: Optional[List[str]] = None) -> Dict[str, Any]:
        """
        Изменить существующее событие.

        Args:
            uid: UID события (мастер-события для повторяющихся серий)
            scope: "this" - только одно вхождение, "following" - это и все
                последующие вхождения (заводит новую серию с новым UID), "all" -
                вся серия/разовое событие целиком. По умолчанию: "all".
            occurrence_start: Исходные дата и время вхождения, которое редактируется.
                Обязателен при scope != "all".
            title, start, end, description, location: поля для изменения
                (None - оставить как есть).
            calendar_id: Id подключенного календаря. Обязателен, если подключено
                больше одного.
            attendees: Новый список участников (email или ФИО). None - не менять
                (для scope="this"/"following" участники наследуются от текущего
                состояния события/серии); пустой список - убрать всех участников.

        Returns:
            Dict[str, Any]: структурированный результат (см. _success/_error).
            При scope="following" в результат добавляются "series_split": True,
            "original_uid" и "new_uid" - хвост серии переносится в новое событие.
        """
        if scope not in ("this", "following", "all"):
            return self._error(
                INVALID_INPUT, f"Некорректный scope: '{scope}'. Допустимо: this, following, all."
            )

        if scope != "all" and occurrence_start is None:
            return self._error(
                INVALID_INPUT,
                "Для scope='this'/'following' нужно указать occurrence_start "
                "(дату и время исходного вхождения)."
            )

        calendar, resolved_id, error = self._resolve_calendar(calendar_id)
        if error:
            return error

        try:
            def _fetch():
                return self._get_event_by_uid(calendar, uid)
            caldav_event = await asyncio.to_thread(_fetch)
        except Exception as e:
            return self._error(CALDAV_ERROR, f"Ошибка поиска события: {str(e)}")

        if not caldav_event:
            return self._error(
                EVENT_NOT_FOUND,
                f"Событие с uid '{uid}' не найдено в календаре '{self.calendar_meta[resolved_id]['name']}'."
            )

        resolved_attendees: Optional[List[Dict[str, str]]] = None
        if attendees is not None:
            resolved_attendees, attendees_error = await self._resolve_attendees(attendees)
            if attendees_error:
                return attendees_error

        try:
            master_vevent = caldav_event.icalendar_component

            if scope == "all":
                if title is not None:
                    master_vevent.pop('summary', None)
                    master_vevent.add('summary', title)
                if start is not None:
                    master_vevent.pop('dtstart', None)
                    master_vevent.add('dtstart', start)
                if end is not None:
                    master_vevent.pop('dtend', None)
                    master_vevent.add('dtend', end)
                if description is not None:
                    master_vevent.pop('description', None)
                    if description:
                        master_vevent.add('description', description)
                if location is not None:
                    master_vevent.pop('location', None)
                    if location:
                        master_vevent.add('location', location)
                if resolved_attendees is not None:
                    self._apply_attendees(master_vevent, resolved_attendees)

                def _save_all():
                    caldav_event.save()
                await asyncio.to_thread(_save_all)

                event_dict = self._vevent_dict(master_vevent, resolved_id)
                return self._success(f"Событие '{event_dict['title']}' обновлено", event=event_dict)

            if 'rrule' not in master_vevent:
                return self._error(INVALID_INPUT, "Событие не повторяющееся, используйте scope='all'.")

            if scope == "this":
                return await self._update_this_occurrence(
                    resolved_id, uid, caldav_event, master_vevent, occurrence_start,
                    title, start, end, description, location, resolved_attendees
                )

            return await self._update_following_occurrences(
                resolved_id, uid, caldav_event, master_vevent, occurrence_start,
                title, start, end, description, location, resolved_attendees
            )

        except Exception as e:
            return self._error(CALDAV_ERROR, f"Ошибка изменения события: {str(e)}")

    async def _update_this_occurrence(self, calendar_id: str, uid: str, caldav_event, master_vevent,
                                      occurrence_start: datetime.datetime,
                                      title, start, end, description, location,
                                      resolved_attendees: Optional[List[Dict[str, str]]]) -> Dict[str, Any]:
        """scope='this': переопределить одно вхождение через RECURRENCE-ID override.

        caldav's save(only_this_recurrence=True) сам заново ищет мастер-событие через
        get_event_by_uid() - тот же REPORT-запрос, который CalDAV Яндекса отклоняет
        (см. _get_event_by_uid). Поэтому мёржим override вручную в уже полученный
        объект caldav_event (тот же алгоритм, что и caldav._incorporate_recurrence_into_parent),
        вместо того чтобы полагаться на внутренний re-fetch caldav.
        """
        master_start = self._to_naive(master_vevent['dtstart'].dt)
        master_end = self._to_naive(master_vevent['dtend'].dt) if 'dtend' in master_vevent else master_start
        duration = master_end - master_start

        new_start = start if start is not None else occurrence_start
        new_end = end if end is not None else new_start + duration

        override = icalendar.Event()
        override.add('uid', uid)
        override.add('recurrence-id', occurrence_start)
        override.add('summary', title if title is not None else str(master_vevent.get('summary', '')))
        override.add('dtstart', new_start)
        override.add('dtend', new_end)

        desc = description if description is not None else str(master_vevent.get('description', ''))
        if desc:
            override.add('description', desc)
        loc = location if location is not None else str(master_vevent.get('location', ''))
        if loc:
            override.add('location', loc)

        # Override - самостоятельный VEVENT, полностью заменяющий это вхождение: если не
        # задать участников явно, они не "унаследуются" от мастера автоматически (в отличие
        # от title/description/location, читаемых с master_vevent построчно) - поэтому здесь
        # явно копируем текущих участников мастера, если для этого вхождения не передали свои
        occurrence_attendees = (
            resolved_attendees if resolved_attendees is not None
            else self._extract_attendees(master_vevent)
        )
        if occurrence_attendees:
            self._apply_attendees(override, occurrence_attendees)

        ical_instance = caldav_event.icalendar_instance
        existing_idx = [
            i for i, c in enumerate(ical_instance.subcomponents)
            if isinstance(c, icalendar.Event) and 'recurrence-id' in c
            and self._to_naive(c['recurrence-id'].dt) == occurrence_start
        ]
        if existing_idx:
            ical_instance.subcomponents[existing_idx[0]] = override
        else:
            ical_instance.add_component(override)

        def _save():
            caldav_event.save()
        await asyncio.to_thread(_save)

        event_dict = self._vevent_dict(override, calendar_id, recurrence_id=occurrence_start)
        return self._success(
            f"Обновлено одно вхождение события '{event_dict['title']}'", event=event_dict, scope="this"
        )

    async def _update_following_occurrences(self, calendar_id: str, uid: str, caldav_event, master_vevent,
                                             occurrence_start: datetime.datetime,
                                             title, start, end, description, location,
                                             resolved_attendees: Optional[List[Dict[str, str]]]) -> Dict[str, Any]:
        """
        scope='following': обрезать старую серию по UNTIL и завести новую серию
        (новый UID) с обновлёнными полями, начиная с occurrence_start.
        """
        old_rrule = master_vevent.get('rrule')
        master_start = self._to_naive(master_vevent['dtstart'].dt)
        master_end = self._to_naive(master_vevent['dtend'].dt) if 'dtend' in master_vevent else master_start
        duration = master_end - master_start

        continuation_recurrence = self._rrule_to_recurrence_params(old_rrule)
        if 'UNTIL' in old_rrule:
            continuation_recurrence['until'] = self._to_naive(old_rrule['UNTIL'][0]).strftime('%d.%m.%Y')
        elif 'COUNT' in old_rrule:
            original_count = int(old_rrule['COUNT'][0])

            def _count_before():
                return len(recurring_ical_events.of(caldav_event.icalendar_instance).between(
                    master_start, occurrence_start - datetime.timedelta(seconds=1)
                ))
            occurred_before = await asyncio.to_thread(_count_before)
            continuation_recurrence['count'] = max(original_count - occurred_before, 1)

        # Обрезаем старую серию по UNTIL - фиксирует прошлые вхождения под тем же UID
        truncated_rrule = dict(old_rrule)
        truncated_rrule.pop('COUNT', None)
        truncated_rrule['UNTIL'] = [self._to_account_utc(occurrence_start - datetime.timedelta(seconds=1))]
        master_vevent.pop('rrule')
        master_vevent.add('rrule', truncated_rrule)

        def _save_master():
            caldav_event.save()
        await asyncio.to_thread(_save_master)

        new_title = title if title is not None else str(master_vevent.get('summary', ''))
        new_start = start if start is not None else occurrence_start
        new_end = end if end is not None else new_start + duration
        new_description = description if description is not None else str(master_vevent.get('description', ''))
        new_location = location if location is not None else str(master_vevent.get('location', ''))

        # Как и для scope="this": продолжающаяся серия не наследует участников автоматически
        # (create_event строит новое событие с нуля), поэтому переносим их явно, если для
        # разделения не задали новых участников
        if resolved_attendees is not None:
            new_attendees = [a["email"] for a in resolved_attendees]
        else:
            existing = self._extract_attendees(master_vevent)
            new_attendees = [a["email"] for a in existing] if existing else None

        create_result = await self.create_event(
            new_title, new_start, new_end, new_description,
            calendar_id=calendar_id, recurrence=continuation_recurrence, attendees=new_attendees
        )
        if not create_result.get('success'):
            return create_result

        new_uid = create_result['event']['uid']

        if new_location:
            location_result = await self.update_event(
                new_uid, scope="all", location=new_location, calendar_id=calendar_id
            )
            if location_result.get('success'):
                create_result = location_result

        event_dict = create_result['event']
        return self._success(
            f"Серия разделена: вхождения до {occurrence_start.strftime('%d.%m.%Y %H:%M')} остались "
            f"в исходной серии, начиная с этой даты действует новая серия '{event_dict['title']}'",
            event=event_dict, scope="following", original_uid=uid, new_uid=new_uid
        )

    # ------------------------------------------------------------------
    # Удаление событий
    # ------------------------------------------------------------------

    async def delete_event(self, event_uid: str, scope: str = "all",
                           occurrence_start: Optional[datetime.datetime] = None,
                           calendar_id: Optional[str] = None) -> Dict[str, Any]:
        """
        Удалить событие (или его часть, если оно повторяющееся) по UID.

        Args:
            event_uid: UID события для удаления
            scope: "this" - только одно вхождение, "following" - это и все
                последующие вхождения, "all" - всё событие/вся серия целиком.
                По умолчанию: "all".
            occurrence_start: Дата и время вхождения, которое удаляется.
                Обязателен при scope != "all".
            calendar_id: Id подключенного календаря. Обязателен, если подключено
                больше одного (без него операция больше не ищет по всем
                подключенным календарям - это поведенческое отличие от прежней версии).

        Returns:
            Dict[str, Any]: структурированный результат (см. _success/_error).
        """
        if scope not in ("this", "following", "all"):
            return self._error(
                INVALID_INPUT, f"Некорректный scope: '{scope}'. Допустимо: this, following, all."
            )

        if scope != "all" and occurrence_start is None:
            return self._error(
                INVALID_INPUT, "Для scope='this'/'following' нужно указать occurrence_start."
            )

        calendar, resolved_id, error = self._resolve_calendar(calendar_id)
        if error:
            return error

        try:
            def _fetch():
                return self._get_event_by_uid(calendar, event_uid)
            caldav_event = await asyncio.to_thread(_fetch)
        except Exception as e:
            return self._error(CALDAV_ERROR, f"Ошибка поиска события: {str(e)}")

        if not caldav_event:
            return self._error(
                EVENT_NOT_FOUND,
                f"Событие с uid '{event_uid}' не найдено в календаре "
                f"'{self.calendar_meta[resolved_id]['name']}'."
            )

        try:
            master_vevent = caldav_event.icalendar_component
            calendar_name = self.calendar_meta[resolved_id]["name"]

            if scope == "all":
                event_dict = self._vevent_dict(master_vevent, resolved_id)

                def _delete():
                    caldav_event.delete()
                await asyncio.to_thread(_delete)

                return self._success(
                    f"Событие '{event_dict['title']}' успешно удалено из календаря '{calendar_name}'",
                    event=event_dict
                )

            if 'rrule' not in master_vevent:
                return self._error(INVALID_INPUT, "Событие не повторяющееся, используйте scope='all'.")

            event_dict = self._vevent_dict(master_vevent, resolved_id, recurrence_id=occurrence_start)

            if scope == "this":
                self._add_exdate(master_vevent, occurrence_start)
                self._remove_override(caldav_event.icalendar_instance, occurrence_start)
                message = (
                    f"Удалено одно вхождение события '{event_dict['title']}' "
                    f"({occurrence_start.strftime('%d.%m.%Y %H:%M')})"
                )
            else:  # following
                old_rrule = master_vevent.get('rrule')
                truncated_rrule = dict(old_rrule)
                truncated_rrule.pop('COUNT', None)
                truncated_rrule['UNTIL'] = [self._to_account_utc(occurrence_start - datetime.timedelta(seconds=1))]
                master_vevent.pop('rrule')
                master_vevent.add('rrule', truncated_rrule)
                self._remove_overrides_from(caldav_event.icalendar_instance, occurrence_start)
                message = (
                    f"Удалены вхождения события '{event_dict['title']}' начиная с "
                    f"{occurrence_start.strftime('%d.%m.%Y %H:%M')}"
                )

            def _save():
                caldav_event.save()
            await asyncio.to_thread(_save)

            return self._success(message, event=event_dict, scope=scope)

        except Exception as e:
            return self._error(CALDAV_ERROR, f"Ошибка удаления: {str(e)}")

    # ------------------------------------------------------------------
    # Получение событий
    # ------------------------------------------------------------------

    def _fetch_occurrences(self, target_ids: List[str], start: datetime.datetime,
                           end: datetime.datetime) -> List[Tuple[str, Any, Any]]:
        """
        Получить все вхождения событий (с разверткой повторяющихся) за период по
        заданным календарям. Синхронный метод - вызывающая сторона сама оборачивает
        его в asyncio.to_thread.

        Returns:
            List[Tuple[calendar_id, occurrence_vevent, raw_caldav_event]]
        """
        results: List[Tuple[str, Any, Any]] = []

        for cid in target_ids:
            calendar = self.available_calendars[cid]
            events = calendar.date_search(start=start, end=end)

            for event in events:
                try:
                    parsed = icalendar.Calendar.from_ical(event.data)
                    occurrences = recurring_ical_events.of(parsed).between(start, end)

                    for occ in occurrences:
                        results.append((cid, occ, event))
                except Exception as e:
                    print(f"Ошибка при обработке события: {str(e)}")
                    continue

        return results

    async def get_upcoming_events(self, days: int = 90, format_type: str = "json",
                                  calendar_id: Optional[str] = None) -> Union[str, Dict[str, Any]]:
        """
        Получить предстоящие события из календаря. Повторяющиеся события
        разворачиваются в конкретные вхождения в пределах диапазона дат.

        Args:
            days (int): Количество дней для просмотра предстоящих событий. По умолчанию: 90.
            format_type (str): Формат вывода: "text" или "json". По умолчанию: "json".
            calendar_id (str, optional): Id подключенного календаря, из которого взять события.
                Если не указан, события собираются из всех подключенных календарей.

        Returns:
            Union[str, Dict[str, Any]]: Форматированный текст или JSON со списком событий, или сообщение об ошибке
        """
        if calendar_id:
            if calendar_id not in self.active_calendar_ids:
                error_msg = (
                    f"Календарь с id '{calendar_id}' не подключен. "
                    f"Подключите его через connect_calendar или выберите id из list_connected_calendars."
                )
                return {"error": error_msg} if format_type.lower() == "json" else error_msg
            target_ids = [calendar_id]
        else:
            if not self.active_calendar_ids:
                error_msg = (
                    "Нет подключенных календарей. Используйте list_calendars и connect_calendar, "
                    "чтобы выбрать календарь для работы."
                )
                return {"error": error_msg} if format_type.lower() == "json" else error_msg
            target_ids = list(self.active_calendar_ids)

        try:
            # Вычисляем даты начала и конца периода
            start = datetime.datetime.now()
            end = start + datetime.timedelta(days=days)

            # Выполняем синхронные операции в отдельном потоке
            def _get_events():
                events_data = []
                for cid, occ, event in self._fetch_occurrences(target_ids, start, end):
                    event_data = self._vevent_dict(occ, cid)
                    event_data["url"] = str(event.url)
                    events_data.append(event_data)
                return events_data

            # Выполняем в отдельном потоке, чтобы не блокировать асинхронный контекст
            events_data = await asyncio.to_thread(_get_events)

            if not events_data:
                if format_type.lower() == "json":
                    return {"events": [], "count": 0}
                return "Нет предстоящих событий"

            # Сортируем события по дате начала
            events_data.sort(key=lambda x: x.get('start_time') or '')

            if format_type.lower() == "json":
                return {
                    "events": events_data,
                    "count": len(events_data)
                }
            else:
                # Формируем текстовый вывод
                result = []
                for event in events_data:
                    event_str = f"📅 {event.get('title', 'Без названия')}\n"
                    event_str += f"   ID: {event.get('uid', 'Нет ID')}\n"
                    event_str += f"   Календарь: {event.get('calendar_name', 'Неизвестно')}\n"
                    event_str += f"   Начало: {event.get('start_display', 'Не указано')}\n"

                    if event.get('end_display'):
                        event_str += f"   Окончание: {event['end_display']}\n"

                    if event.get('description'):
                        event_str += f"   Описание: {event['description']}\n"

                    if event.get('location'):
                        event_str += f"   Место: {event['location']}\n"

                    result.append(event_str)

                return "\n".join(result) if result else "Нет предстоящих событий"

        except Exception as e:
            error_msg = f"Ошибка при получении событий: {str(e)}"
            if format_type.lower() == "json":
                return {"error": error_msg}
            return error_msg

    # ------------------------------------------------------------------
    # Рабочие часы и поиск свободного времени
    # ------------------------------------------------------------------

    def get_working_hours(self, date_from: datetime.date, date_to: datetime.date) -> Dict[str, Any]:
        """
        Получить эффективный график работы (шаблон + применённые исключения)
        на диапазон дат.

        Args:
            date_from: Начало диапазона
            date_to: Конец диапазона (включительно)

        Returns:
            Dict[str, Any]: {"date_from", "date_to", "days": {ISO-дата: [[HH:MM, HH:MM], ...]}}
                либо структурированная ошибка (_error).
        """
        if date_to < date_from:
            return self._error(INVALID_INPUT, "date_to не может быть раньше date_from.")

        return {
            "date_from": date_from.isoformat(),
            "date_to": date_to.isoformat(),
            "days": self.working_hours.get_range(date_from, date_to),
        }

    def set_working_hours_override(self, date: datetime.date,
                                   intervals: List[List[str]]) -> Dict[str, Any]:
        """
        Задать точечное исключение из недельного шаблона на конкретную дату
        (укороченный день, отпуск, внеплановый выходной). Не трогает сам шаблон.

        Args:
            date: Дата исключения
            intervals: Список интервалов [["HH:MM","HH:MM"], ...], пустой список - выходной

        Returns:
            Dict[str, Any]: структурированный результат (см. _success/_error).
        """
        try:
            self.working_hours.set_override(date, intervals)
        except ValueError as e:
            return self._error(INVALID_INPUT, str(e))

        return self._success(
            f"Расписание на {date.strftime('%d.%m.%Y')} обновлено",
            override={"date": date.isoformat(), "intervals": intervals}
        )

    @staticmethod
    def _subtract_busy(base: List[Tuple[datetime.datetime, datetime.datetime]],
                       busy: List[Tuple[datetime.datetime, datetime.datetime]]
                       ) -> List[Tuple[datetime.datetime, datetime.datetime]]:
        """
        Вычесть занятые интервалы (busy) из базовых интервалов (base).
        Оба списка - пары (start, end) datetime. Возвращает оставшиеся куски base
        (0, 1 или несколько на каждый исходный интервал).
        """
        merged_busy: List[Tuple[datetime.datetime, datetime.datetime]] = []
        for s, e in sorted(busy):
            if merged_busy and s <= merged_busy[-1][1]:
                merged_busy[-1] = (merged_busy[-1][0], max(merged_busy[-1][1], e))
            else:
                merged_busy.append((s, e))

        result: List[Tuple[datetime.datetime, datetime.datetime]] = []
        for b_start, b_end in base:
            cursor = b_start
            for busy_start, busy_end in merged_busy:
                if busy_end <= cursor or busy_start >= b_end:
                    continue
                if busy_start > cursor:
                    result.append((cursor, min(busy_start, b_end)))
                cursor = max(cursor, busy_end)
                if cursor >= b_end:
                    break
            if cursor < b_end:
                result.append((cursor, b_end))

        return result

    async def find_free_slots(self, date_from: datetime.date, date_to: datetime.date,
                              duration_minutes: int,
                              calendar_ids: Optional[List[str]] = None,
                              attendees: Optional[List[str]] = None) -> Dict[str, Any]:
        """
        Найти свободные окна нужной продолжительности: рабочие часы (из конфига)
        минус занятые интервалы в выбранных (или всех подключенных) календарях, и
        (если заданы attendees) минус занятость приглашаемых коллег.

        Args:
            date_from: Начало диапазона поиска
            date_to: Конец диапазона поиска (включительно)
            duration_minutes: Минимальная продолжительность окна в минутах
            calendar_ids: Id календарей для проверки занятости. Если не заданы -
                используются все подключенные календари.
            attendees: Участники (email или ФИО), чью занятость тоже нужно учесть -
                работает только для коллег в той же организации Яндекс 360, для
                остальных слот не гарантирован (см. "unavailable_attendees" в ответе).

        Returns:
            Dict[str, Any]: {"slots": [...], "count": N, "unavailable_attendees"?: [...]}
                - максимальные свободные окна (не нарезанные по duration_minutes),
                либо структурированная ошибка (_error).
        """
        if calendar_ids:
            missing = [cid for cid in calendar_ids if cid not in self.active_calendar_ids]
            if missing:
                return self._error(
                    CALENDAR_NOT_CONNECTED,
                    f"Календари не подключены: {', '.join(missing)}. "
                    f"Используйте list_connected_calendars, чтобы увидеть подключенные id."
                )
            target_ids = calendar_ids
        else:
            if not self.active_calendar_ids:
                return self._error(
                    NO_CALENDARS_CONNECTED,
                    "Нет подключенных календарей. Используйте list_calendars и connect_calendar, "
                    "чтобы выбрать календарь для работы."
                )
            target_ids = list(self.active_calendar_ids)

        if date_to < date_from:
            return self._error(INVALID_INPUT, "date_to не может быть раньше date_from.")

        range_start = datetime.datetime.combine(date_from, datetime.time())
        range_end = datetime.datetime.combine(date_to, datetime.time()) + datetime.timedelta(days=1)

        attendee_busy: List[Tuple[datetime.datetime, datetime.datetime]] = []
        unavailable_attendees: List[str] = []
        if attendees:
            resolved, error = await self._resolve_attendees(attendees)
            if error:
                return error
            emails = [a["email"] for a in resolved]
            try:
                attendee_busy, unavailable_attendees = await self._fetch_busy_for_emails(
                    emails, range_start, range_end
                )
            except Exception as e:
                return self._error(CALDAV_ERROR, f"Ошибка при проверке занятости участников: {str(e)}")

        try:
            def _compute():
                busy: List[Tuple[datetime.datetime, datetime.datetime]] = list(attendee_busy)
                for _cid, occ, _event in self._fetch_occurrences(target_ids, range_start, range_end):
                    # Событие с TRANSP:TRANSPARENT помечено как "не занят" - не блокирует слот
                    if str(occ.get('transp', '')).upper() == 'TRANSPARENT':
                        continue
                    occ_start = self._to_naive(occ['dtstart'].dt)
                    occ_end = self._to_naive(occ['dtend'].dt) if 'dtend' in occ else occ_start
                    busy.append((occ_start, occ_end))

                slots: List[Tuple[datetime.datetime, datetime.datetime]] = []
                day = date_from
                while day <= date_to:
                    day_intervals = self.working_hours.get_intervals_for_date(day)
                    base = [
                        (datetime.datetime.combine(day, s), datetime.datetime.combine(day, e))
                        for s, e in day_intervals
                    ]
                    for f_start, f_end in self._subtract_busy(base, busy):
                        if (f_end - f_start).total_seconds() >= duration_minutes * 60:
                            slots.append((f_start, f_end))
                    day += datetime.timedelta(days=1)

                return slots

            slots = await asyncio.to_thread(_compute)
        except Exception as e:
            return self._error(CALDAV_ERROR, f"Ошибка при поиске свободных окон: {str(e)}")

        slot_dicts = [
            {
                "start_time": s.isoformat(), "start_display": s.strftime('%d.%m.%Y %H:%M'),
                "end_time": e.isoformat(), "end_display": e.strftime('%d.%m.%Y %H:%M'),
            }
            for s, e in slots
        ]
        result = {"slots": slot_dicts, "count": len(slot_dicts)}
        if unavailable_attendees:
            result["unavailable_attendees"] = unavailable_attendees
        return result

    # ------------------------------------------------------------------
    # Контакты и участники событий
    # ------------------------------------------------------------------

    async def search_contact(self, name_query: str) -> Dict[str, Any]:
        """
        Найти контакты в адресной книге Яндекса по подстроке ФИО (или email,
        если по имени ничего не нашлось).

        Args:
            name_query: Строка поиска (ФИО или его часть)

        Returns:
            Dict[str, Any]: {"matches": [{"name","email"}, ...], "count": N}
                либо структурированная ошибка (_error(CARDDAV_ERROR, ...)).
        """
        try:
            matches = await self.contacts.search_contact(name_query)
        except Exception as e:
            return self._error(CARDDAV_ERROR, f"Ошибка поиска контакта: {str(e)}")

        return {"matches": matches, "count": len(matches)}

    def set_contact_override(self, name: str, email: str) -> Dict[str, Any]:
        """
        Сохранить ручное сопоставление ФИО -> email - для людей, которых нет в
        адресной книге, или чтобы один раз разрешить неоднозначность (несколько
        тёзок) на будущее. Не обращается к CardDAV.

        Args:
            name: ФИО (или его вариант), как его будут называть в attendees
            email: Email, который нужно использовать для этого имени

        Returns:
            Dict[str, Any]: структурированный результат (см. _success/_error).
        """
        if '@' not in email:
            return self._error(INVALID_INPUT, f"'{email}' не похоже на email.")

        self.contacts.set_override(name, email)
        return self._success(
            f"Сопоставление '{name}' -> '{email}' сохранено", override={"name": name, "email": email}
        )

    async def _resolve_attendees(self, attendees: List[str]) -> Tuple[Optional[List[Dict[str, str]]], Optional[Dict[str, Any]]]:
        """
        Резолвит список участников (email или ФИО) в конкретные {"name","email"}.
        Прерывается на первом же не однозначно резолвящемся элементе - ничего не
        создаётся/не меняется частично, если хоть один участник не резолвится.

        Returns:
            Tuple[resolved, error]: resolved заполнен, если все участники
            резолвятся однозначно, иначе error (ATTENDEE_AMBIGUOUS/ATTENDEE_NOT_FOUND).
        """
        resolved: List[Dict[str, str]] = []
        for entry in attendees:
            try:
                result = await self.contacts.resolve_attendee(entry)
            except Exception as e:
                return None, self._error(CARDDAV_ERROR, f"Ошибка резолвинга участника '{entry}': {str(e)}")

            if result["status"] == "not_found":
                return None, self._error(
                    ATTENDEE_NOT_FOUND,
                    f"Участник '{entry}' не найден в адресной книге. Используйте search_contact "
                    f"для поиска или set_contact_override, чтобы задать email вручную.",
                    attendee=entry
                )
            if result["status"] == "ambiguous":
                return None, self._error(
                    ATTENDEE_AMBIGUOUS,
                    f"Участник '{entry}' неоднозначен: найдено несколько контактов. "
                    f"Уточните email напрямую или сохраните выбор через set_contact_override.",
                    attendee=entry, candidates=result["candidates"]
                )
            resolved.append({"name": result["name"], "email": result["email"]})

        return resolved, None

    # ------------------------------------------------------------------
    # Занятость участников (CalDAV free/busy, RFC 6638)
    # ------------------------------------------------------------------

    def _parse_freebusy_response(self, fb_obj) -> List[Dict[str, Any]]:
        """
        Распарсить объект FreeBusy (ответ на freebusy_request) в список занятых
        интервалов. Периоды в VFREEBUSY всегда приходят как честный aware UTC -
        конвертируем в локальное время аккаунта тем же _to_naive, что и везде.
        """
        data = getattr(fb_obj, 'data', None)
        if not data:
            return []

        parsed = icalendar.Calendar.from_ical(data)
        intervals: List[Dict[str, Any]] = []
        for comp in parsed.walk('VFREEBUSY'):
            raw = comp.get('freebusy')
            if raw is None:
                continue
            items = raw if isinstance(raw, list) else [raw]
            for item in items:
                start_dt, end_dt = item.dt
                start_local = self._to_naive(start_dt)
                end_local = self._to_naive(end_dt)
                intervals.append({
                    "start_time": start_local.isoformat(),
                    "start_display": start_local.strftime('%d.%m.%Y %H:%M'),
                    "end_time": end_local.isoformat(),
                    "end_display": end_local.strftime('%d.%m.%Y %H:%M'),
                    "status": str(item.params.get('FBTYPE', 'BUSY')),
                })

        intervals.sort(key=lambda x: x['start_time'])
        return intervals

    async def _fetch_busy_for_emails(self, emails: List[str], start: datetime.datetime,
                                     end: datetime.datetime) -> Tuple[List[Tuple[datetime.datetime, datetime.datetime]], List[str]]:
        """
        Получить занятые интервалы (BUSY и BUSY-TENTATIVE) для списка email через
        CalDAV free/busy. Работает только для людей в той же организации Яндекс 360 -
        для остальных Яндекс возвращает ошибку авторизации ("No authority"), такие
        email возвращаются отдельным списком unavailable, а не молча считаются свободными.

        Returns:
            Tuple[busy_intervals, unavailable_emails]
        """
        if not emails or not self.principal:
            return [], list(emails)

        def _query():
            return self.principal.freebusy_request(
                self._to_account_utc(start), self._to_account_utc(end), emails
            )

        raw_result = await asyncio.to_thread(_query)
        errors = raw_result.get("errors", {}) or {}

        busy: List[Tuple[datetime.datetime, datetime.datetime]] = []
        unavailable: List[str] = []
        for email in emails:
            key = f"mailto:{email}"
            if key in errors:
                unavailable.append(email)
                continue
            fb_obj = raw_result.get(key)
            if fb_obj is None:
                unavailable.append(email)
                continue
            for interval in self._parse_freebusy_response(fb_obj):
                busy.append((
                    datetime.datetime.fromisoformat(interval["start_time"]),
                    datetime.datetime.fromisoformat(interval["end_time"]),
                ))

        return busy, unavailable

    async def get_attendee_availability(self, attendees: List[str],
                                        start: datetime.datetime,
                                        end: datetime.datetime) -> Dict[str, Any]:
        """
        Проверить занятость участников (email или ФИО, резолвится через адресную
        книгу) в указанном диапазоне через CalDAV free/busy. Работает только для
        коллег в той же организации Яндекс 360 - для остальных возвращается
        "available": null с пояснением, а не ошибочное "свободен".

        Args:
            attendees: Список участников (email или ФИО)
            start: Начало диапазона
            end: Конец диапазона

        Returns:
            Dict[str, Any]: {"attendees": [{"name","email","available","busy","note"?}, ...]}
                либо структурированная ошибка (_error).
        """
        resolved, error = await self._resolve_attendees(attendees)
        if error:
            return error

        emails = [a["email"] for a in resolved]

        try:
            def _query():
                return self.principal.freebusy_request(
                    self._to_account_utc(start), self._to_account_utc(end), emails
                )
            raw_result = await asyncio.to_thread(_query)
        except Exception as e:
            return self._error(CALDAV_ERROR, f"Ошибка запроса занятости: {str(e)}")

        errors = raw_result.get("errors", {}) or {}
        results = []
        for attendee in resolved:
            key = f"mailto:{attendee['email']}"
            if key in errors:
                results.append({
                    "name": attendee["name"], "email": attendee["email"],
                    "available": None, "busy": [],
                    "note": "Занятость недоступна: человек не в вашей организации Яндекс 360 "
                            "(free/busy работает только для коллег того же домена)."
                })
                continue

            fb_obj = raw_result.get(key)
            busy = self._parse_freebusy_response(fb_obj) if fb_obj is not None else []
            results.append({"name": attendee["name"], "email": attendee["email"], "busy": busy})

        return {"attendees": results}
