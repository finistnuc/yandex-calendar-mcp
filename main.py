#!/usr/bin/env python3
# encoding: utf-8

"""
MCP-сервер для Яндекс Календаря

Этот модуль реализует MCP-сервер (Model Context Protocol),
предоставляющий Claude доступ к Яндекс Календарю. Основные возможности:

1. Получение предстоящих событий из календаря, включая повторяющиеся (get_upcoming_events)
2. Создание новых событий в календаре, в том числе повторяющихся (create_calendar_event)
3. Изменение событий - одно вхождение / это и последующие / вся серия (update_calendar_event)
4. Удаление событий - целиком или по той же схеме scope (delete_calendar_event)
5. Просмотр всех календарей аккаунта (list_calendars)
6. Подключение/отключение календарей, с которыми работает сервер
   (connect_calendar, disconnect_calendar, list_connected_calendars)
7. Просмотр рабочих часов и точечные исключения из графика (get_working_hours,
   set_working_hours_override)
8. Поиск свободных окон нужной продолжительности с учётом рабочих часов и
   занятости в календарях (find_free_slots)
9. Поиск участников по ФИО через адресную книгу Яндекса и добавление их в события
   (search_contact, set_contact_override, attendees у create/update)
10. Ссылки на созвон через Yandex Telemost - постоянная для серий, новая
    уникальная для разовых онлайн-встреч (create_telemost_conference,
    location/online у create_calendar_event)
11. Проверка занятости участников через CalDAV free/busy - для коллег в той же
    организации Яндекс 360 (check_attendee_availability, attendees у
    find_free_slots, check_availability у create_calendar_event)

Сервер использует библиотеку FastMCP для организации взаимодействия
с Claude через Model Context Protocol.

Для работы требуется:
- Учетные данные Яндекс (логин/пароль приложения)
- Правильно настроенный .env файл
- Установленные зависимости (mcp, httpx, caldav, python-dotenv)

Запуск:
    python main.py
    или
    mcp install main.py --name "Яндекс Календарь"

Автор: Alexander Gorlov
Лицензия: MIT
"""

import os
import json
import datetime
from typing import Dict, Any, List, Optional
from dotenv import load_dotenv
from mcp.server.fastmcp import FastMCP, Context
from yandex_calendar_events2 import YandexCalendarEvents

# Загрузка переменных окружения из файла .env (если есть)
load_dotenv()

# Получение данных аутентификации из переменных окружения
CALDAV_URL = os.getenv("YANDEX_CALDAV_URL", "https://caldav.yandex.ru")
USERNAME = os.getenv("YANDEX_USERNAME")
PASSWORD = os.getenv("YANDEX_PASSWORD")
# Отдельный OAuth-токен для Yandex Telemost API (не пароль приложения) - см. README
TELEMOST_OAUTH_TOKEN = os.getenv("TELEMOST_OAUTH_TOKEN")
# Постоянная личная комната для повторяющихся серий (используется, если явно не задан location)
TELEMOST_PERSONAL_LINK = os.getenv("TELEMOST_PERSONAL_LINK")

# Инициализация FastMCP сервера
mcp = FastMCP("yandex-calendar")

# Создание экземпляра класса YandexCalendarEvents
calendar_event = YandexCalendarEvents(
    caldav_url=CALDAV_URL,
    username=USERNAME,
    password=PASSWORD,
    telemost_oauth_token=TELEMOST_OAUTH_TOKEN,
    telemost_personal_link=TELEMOST_PERSONAL_LINK
)


def _parse_date_time(date_str: str, time_str: str) -> datetime.datetime:
    """
    Разобрать дату/время в формате ДД.ММ.ГГГГ / ЧЧ:ММ в datetime.
    Бросает ValueError с понятным сообщением при некорректном формате.
    """
    try:
        day, month, year = map(int, date_str.split('.'))
        hour, minute = map(int, time_str.split(':'))
        return datetime.datetime(year, month, day, hour, minute)
    except ValueError as e:
        raise ValueError(
            f"Ошибка формата даты или времени: {str(e)}. "
            f"Используйте формат ДД.ММ.ГГГГ для даты и ЧЧ:ММ для времени."
        ) from e


def _parse_date(date_str: str) -> datetime.date:
    """
    Разобрать дату в формате ДД.ММ.ГГГГ в date.
    Бросает ValueError с понятным сообщением при некорректном формате.
    """
    try:
        day, month, year = map(int, date_str.split('.'))
        return datetime.date(year, month, day)
    except ValueError as e:
        raise ValueError(
            f"Ошибка формата даты: {str(e)}. Используйте формат ДД.ММ.ГГГГ."
        ) from e


@mcp.tool()
async def get_upcoming_events(
    days: int = 90,
    format_type: str = "json",
    calendar_id: Optional[str] = None,
    ctx: Context = None
) -> str:
    """
    Получить предстоящие события из Яндекс Календаря.

    Args:
        days (int): Количество дней для просмотра предстоящих событий.
                    По умолчанию: 90.
        format_type (str): Формат вывода: "text" или "json".
                    По умолчанию: "json".
        calendar_id (str, optional): Id конкретного подключенного календаря (см. list_connected_calendars).
                    Если не указан, события собираются из всех подключенных календарей.
        ctx (Context): Контекст MCP, предоставляемый автоматически.

    Returns:
        str: Форматированный текст или JSON с предстоящими событиями, или сообщение об ошибке.
    """
    if ctx:
        await ctx.info(f"Получение предстоящих событий за {days} дней в формате {format_type}")

    if not calendar_event.caldav_client:
        error_msg = "Ошибка: не удалось подключиться к Яндекс Календарю. Проверьте учетные данные."
        if ctx:
            await ctx.error(error_msg)
        return error_msg

    try:
        events_result = await calendar_event.get_upcoming_events(days, format_type, calendar_id)

        # Если результат уже строка, то возвращаем его
        if isinstance(events_result, str):
            return events_result

        # Если результат - словарь, то преобразуем его в JSON строку
        return json.dumps(events_result, ensure_ascii=False, indent=2)

    except Exception as e:
        error_msg = f"Ошибка при получении событий: {str(e)}"
        if ctx:
            ctx.error(error_msg)
        return error_msg


@mcp.tool()
async def create_calendar_event(
    title: str,
    start_date: str,
    start_time: str,
    duration_minutes: int = 60,
    description: str = "",
    calendar_id: Optional[str] = None,
    recurrence: Optional[Dict[str, Any]] = None,
    attendees: Optional[List[str]] = None,
    location: Optional[str] = None,
    online: bool = False,
    check_availability: bool = True,
    ctx: Context = None
) -> str:
    """
    Запланировать новое событие в Яндекс Календаре, в том числе повторяющееся.

    Args:
        title (str): Название события.
        start_date (str): Дата начала события в формате ДД.ММ.ГГГГ (например, 15.05.2025).
        start_time (str): Время начала события в формате ЧЧ:ММ (например, 14:30).
        duration_minutes (int): Продолжительность события в минутах. По умолчанию: 60 минут.
        description (str): Описание события. По умолчанию: пустая строка.
        calendar_id (str, optional): Id подключенного календаря, в котором создать событие
                    (см. list_connected_calendars). Обязателен, если подключено больше одного
                    календаря; если подключен ровно один, используется он.
        recurrence (dict, optional): Параметры повторения события:
                    {"freq": "DAILY"|"WEEKLY"|"MONTHLY", "interval"?: int,
                     "byweekday"?: ["mon".."sun", ...], "until"?: "ДД.ММ.ГГГГ", "count"?: int}.
                    "until" и "count" взаимоисключающие. Если не задан - событие разовое.
        attendees (List[str], optional): Участники - email или ФИО (резолвится через
                    адресную книгу Яндекса). Если хоть один не резолвится однозначно -
                    событие НЕ создаётся, возвращается ATTENDEE_AMBIGUOUS/ATTENDEE_NOT_FOUND
                    с вариантами. ВАЖНО (поведенческое правило, не ограничение этого
                    инструмента): указание attendees означает реальную отправку CalDAV-
                    приглашений этим людям. Прежде чем вызывать этот tool с непустым
                    attendees, нужно явно проговорить список приглашаемых пользователю и
                    получить его подтверждение - не вызывать с attendees "на всякий случай"
                    или по догадке.
        location (str, optional): Место/ссылка на встречу. Если задано - используется
                    как есть, online игнорируется.
        online (bool): Если True и location не задан - подставить ссылку на созвон:
                    для повторяющегося события - постоянная личная комната
                    (TELEMOST_PERSONAL_LINK из .env), для разового - новая уникальная
                    ссылка через Yandex Telemost (см. create_telemost_conference).
                    Если Telemost не настроен/недоступен - событие всё равно создаётся,
                    без ссылки, но в ответе появится "conference_warning".
        check_availability (bool): Если True (по умолчанию) и заданы attendees -
                    проверить их занятость на время события через CalDAV free/busy
                    (работает только для коллег в той же организации Яндекс 360).
                    Конфликт НЕ блокирует создание - решение приглашать занятого
                    человека или нет за пользователем - вместо этого в ответе
                    появляется "attendee_conflicts" (и/или "unavailable_attendees"
                    для тех, чья занятость не проверяется).
        ctx (Context): Контекст MCP, предоставляемый автоматически.

    Returns:
        str: JSON вида {"success": true, "message": "...", "event": {...}} либо
             {"success": false, "error_code": "...", "error": "..."}.
    """
    if ctx:
        await ctx.info(f"Попытка создания события: {title} на {start_date} {start_time}")

    if not calendar_event.caldav_client:
        error_msg = "Ошибка: не удалось подключиться к Яндекс Календарю. Проверьте учетные данные."
        if ctx:
            await ctx.error(error_msg)
        return error_msg

    try:
        start = _parse_date_time(start_date, start_time)
    except ValueError as e:
        if ctx:
            await ctx.error(str(e))
        return str(e)

    end = start + datetime.timedelta(minutes=duration_minutes)

    try:
        result = await calendar_event.create_event(
            title, start, end, description, calendar_id, recurrence, attendees,
            location, online, check_availability
        )

        if ctx:
            if result.get("success"):
                await ctx.info(result.get("message", ""))
            else:
                await ctx.error(result.get("error", ""))

        return json.dumps(result, ensure_ascii=False, indent=2)

    except Exception as e:
        error_msg = f"Ошибка при создании события: {str(e)}"
        if ctx:
            await ctx.error(error_msg)
        return error_msg


@mcp.tool()
async def update_calendar_event(
    uid: str,
    scope: str = "all",
    occurrence_date: Optional[str] = None,
    occurrence_time: Optional[str] = None,
    title: Optional[str] = None,
    start_date: Optional[str] = None,
    start_time: Optional[str] = None,
    duration_minutes: Optional[int] = None,
    description: Optional[str] = None,
    location: Optional[str] = None,
    calendar_id: Optional[str] = None,
    attendees: Optional[List[str]] = None,
    ctx: Context = None
) -> str:
    """
    Изменить существующее событие в Яндекс Календаре.

    Args:
        uid (str): UID события (мастер-события для повторяющихся серий).
        scope (str): "this" - только одно вхождение, "following" - это и все
                    последующие вхождения (заводит новую серию с новым UID), "all" -
                    вся серия/разовое событие целиком. По умолчанию: "all".
        occurrence_date (str, optional): Дата исходного вхождения (ДД.ММ.ГГГГ).
                    Обязателен при scope != "all".
        occurrence_time (str, optional): Время исходного вхождения (ЧЧ:ММ).
                    Обязателен при scope != "all".
        title (str, optional): Новое название события.
        start_date (str, optional): Новая дата начала (ДД.ММ.ГГГГ).
        start_time (str, optional): Новое время начала (ЧЧ:ММ). Обязательно вместе с start_date.
        duration_minutes (int, optional): Новая продолжительность в минутах
                    (учитывается только вместе с start_date/start_time).
        description (str, optional): Новое описание.
        location (str, optional): Новое место/ссылка на встречу.
        calendar_id (str, optional): Id подключенного календаря. Обязателен, если
                    подключено больше одного.
        attendees (List[str], optional): Новый список участников (email или ФИО).
                    None - не менять (при scope="this"/"following" участники наследуются
                    от текущего состояния); пустой список - убрать всех участников.
                    То же поведенческое правило, что у create_calendar_event: указание
                    непустого attendees означает реальную отправку CalDAV-приглашений -
                    список нужно проговорить и получить подтверждение пользователя
                    заранее, не вызывать по догадке.
        ctx (Context): Контекст MCP, предоставляемый автоматически.

    Returns:
        str: JSON вида {"success": true, "message": "...", "event": {...}} (при
             scope="following" дополнительно "series_split": true, "new_uid": "...")
             либо {"success": false, "error_code": "...", "error": "..."}.
    """
    if ctx:
        await ctx.info(f"Попытка изменения события {uid} (scope={scope})")

    if not calendar_event.caldav_client:
        error_msg = "Ошибка: не удалось подключиться к Яндекс Календарю. Проверьте учетные данные."
        if ctx:
            await ctx.error(error_msg)
        return error_msg

    occurrence_start = None
    if scope != "all":
        if not occurrence_date or not occurrence_time:
            error_msg = "Для scope='this'/'following' нужно указать occurrence_date и occurrence_time."
            if ctx:
                await ctx.error(error_msg)
            return error_msg
        try:
            occurrence_start = _parse_date_time(occurrence_date, occurrence_time)
        except ValueError as e:
            if ctx:
                await ctx.error(str(e))
            return str(e)

    start = None
    end = None
    if start_date and start_time:
        try:
            start = _parse_date_time(start_date, start_time)
        except ValueError as e:
            if ctx:
                await ctx.error(str(e))
            return str(e)
        if duration_minutes is not None:
            end = start + datetime.timedelta(minutes=duration_minutes)

    try:
        result = await calendar_event.update_event(
            uid, scope=scope, occurrence_start=occurrence_start,
            title=title, start=start, end=end, description=description,
            location=location, calendar_id=calendar_id, attendees=attendees
        )

        if ctx:
            if result.get("success"):
                await ctx.info(result.get("message", ""))
            else:
                await ctx.error(result.get("error", ""))

        return json.dumps(result, ensure_ascii=False, indent=2)

    except Exception as e:
        error_msg = f"Ошибка при изменении события: {str(e)}"
        if ctx:
            await ctx.error(error_msg)
        return error_msg


@mcp.tool()
async def delete_calendar_event(
    event_uid: str,
    scope: str = "all",
    occurrence_date: Optional[str] = None,
    occurrence_time: Optional[str] = None,
    calendar_id: Optional[str] = None,
    ctx: Context = None
) -> str:
    """
    Удалить событие из Яндекс Календаря по его уникальному идентификатору.

    Args:
        event_uid (str): Уникальный идентификатор события (uid).
        scope (str): "this" - только одно вхождение, "following" - это и все
                    последующие вхождения, "all" - всё событие/вся серия целиком.
                    По умолчанию: "all".
        occurrence_date (str, optional): Дата удаляемого вхождения (ДД.ММ.ГГГГ).
                    Обязателен при scope != "all".
        occurrence_time (str, optional): Время удаляемого вхождения (ЧЧ:ММ).
                    Обязателен при scope != "all".
        calendar_id (str, optional): Id подключенного календаря, из которого удалить событие.
                    Обязателен, если подключено больше одного календаря.
        ctx (Context): Контекст MCP, предоставляемый автоматически.

    Returns:
        str: JSON вида {"success": true, "message": "...", "event": {...}} либо
             {"success": false, "error_code": "...", "error": "..."}.
    """
    if ctx:
        await ctx.info(f"Попытка удаления события с ID: {event_uid} (scope={scope})")

    if not calendar_event.caldav_client:
        error_msg = "Ошибка: не удалось подключиться к Яндекс Календарю. Проверьте учетные данные."
        if ctx:
            await ctx.error(error_msg)
        return error_msg

    occurrence_start = None
    if scope != "all":
        if not occurrence_date or not occurrence_time:
            error_msg = "Для scope='this'/'following' нужно указать occurrence_date и occurrence_time."
            if ctx:
                await ctx.error(error_msg)
            return error_msg
        try:
            occurrence_start = _parse_date_time(occurrence_date, occurrence_time)
        except ValueError as e:
            if ctx:
                await ctx.error(str(e))
            return str(e)

    try:
        result = await calendar_event.delete_event(event_uid, scope=scope,
                                                     occurrence_start=occurrence_start,
                                                     calendar_id=calendar_id)

        if ctx:
            if result.get("success"):
                await ctx.info(result.get("message", ""))
            else:
                await ctx.error(result.get("error", ""))

        return json.dumps(result, ensure_ascii=False, indent=2)

    except Exception as e:
        error_msg = f"Ошибка при удалении события: {str(e)}"
        if ctx:
            await ctx.error(error_msg)
        return error_msg


@mcp.tool()
async def list_calendars(ctx: Context = None) -> str:
    """
    Получить список всех календарей, найденных в аккаунте Яндекс, с отметкой,
    какие из них сейчас подключены для работы (см. connect_calendar/disconnect_calendar).

    Args:
        ctx (Context): Контекст MCP, предоставляемый автоматически.

    Returns:
        str: JSON со списком календарей ({"id", "name", "url", "connected"}), или сообщение об ошибке.
    """
    if ctx:
        await ctx.info("Получение списка доступных календарей")

    if not calendar_event.caldav_client:
        error_msg = "Ошибка: не удалось подключиться к Яндекс Календарю. Проверьте учетные данные."
        if ctx:
            await ctx.error(error_msg)
        return error_msg

    calendars = calendar_event.list_calendars()
    return json.dumps({"calendars": calendars, "count": len(calendars)}, ensure_ascii=False, indent=2)


@mcp.tool()
async def list_connected_calendars(ctx: Context = None) -> str:
    """
    Получить список календарей, которые сейчас подключены и используются
    инструментами get_upcoming_events/create_calendar_event/delete_calendar_event.

    Args:
        ctx (Context): Контекст MCP, предоставляемый автоматически.

    Returns:
        str: JSON со списком подключенных календарей, или сообщение об ошибке.
    """
    if ctx:
        await ctx.info("Получение списка подключенных календарей")

    if not calendar_event.caldav_client:
        error_msg = "Ошибка: не удалось подключиться к Яндекс Календарю. Проверьте учетные данные."
        if ctx:
            await ctx.error(error_msg)
        return error_msg

    calendars = calendar_event.list_connected_calendars()
    return json.dumps({"calendars": calendars, "count": len(calendars)}, ensure_ascii=False, indent=2)


@mcp.tool()
async def connect_calendar(calendar_id: str, ctx: Context = None) -> str:
    """
    Подключить календарь аккаунта для работы с ним (список id доступен через list_calendars).
    Подключение сохраняется между перезапусками сервера.

    Args:
        calendar_id (str): Id календаря для подключения.
        ctx (Context): Контекст MCP, предоставляемый автоматически.

    Returns:
        str: Сообщение о результате подключения.
    """
    if ctx:
        await ctx.info(f"Попытка подключения календаря: {calendar_id}")

    if not calendar_event.caldav_client:
        error_msg = "Ошибка: не удалось подключиться к Яндекс Календарю. Проверьте учетные данные."
        if ctx:
            await ctx.error(error_msg)
        return error_msg

    result = calendar_event.connect_calendar(calendar_id)

    if ctx:
        if "успешно" in result or "уже подключен" in result:
            await ctx.info(result)
        else:
            await ctx.error(result)

    return result


@mcp.tool()
async def disconnect_calendar(calendar_id: str, ctx: Context = None) -> str:
    """
    Отключить календарь от работы с сервером (список подключенных id доступен
    через list_connected_calendars). Изменение сохраняется между перезапусками сервера.

    Args:
        calendar_id (str): Id календаря для отключения.
        ctx (Context): Контекст MCP, предоставляемый автоматически.

    Returns:
        str: Сообщение о результате отключения.
    """
    if ctx:
        await ctx.info(f"Попытка отключения календаря: {calendar_id}")

    if not calendar_event.caldav_client:
        error_msg = "Ошибка: не удалось подключиться к Яндекс Календарю. Проверьте учетные данные."
        if ctx:
            await ctx.error(error_msg)
        return error_msg

    result = calendar_event.disconnect_calendar(calendar_id)

    if ctx:
        if "отключен" in result:
            await ctx.info(result)
        else:
            await ctx.error(result)

    return result


@mcp.tool()
async def get_working_hours(date_from: str, date_to: str, ctx: Context = None) -> str:
    """
    Получить эффективный график работы (недельный шаблон + применённые точечные
    исключения) на диапазон дат.

    Args:
        date_from (str): Начало диапазона (ДД.ММ.ГГГГ).
        date_to (str): Конец диапазона, включительно (ДД.ММ.ГГГГ).
        ctx (Context): Контекст MCP, предоставляемый автоматически.

    Returns:
        str: JSON вида {"date_from", "date_to", "days": {"ГГГГ-ММ-ДД": [["09:00","18:00"], ...]}}
             либо {"error_code": "...", "error": "..."}.
    """
    if ctx:
        await ctx.info(f"Получение рабочих часов с {date_from} по {date_to}")

    try:
        d_from = _parse_date(date_from)
        d_to = _parse_date(date_to)
    except ValueError as e:
        if ctx:
            await ctx.error(str(e))
        return str(e)

    result = calendar_event.get_working_hours(d_from, d_to)
    return json.dumps(result, ensure_ascii=False, indent=2)


@mcp.tool()
async def set_working_hours_override(date: str, intervals: List[List[str]], ctx: Context = None) -> str:
    """
    Задать точечное исключение из недельного шаблона рабочих часов на конкретную
    дату (укороченный день, отпуск, внеплановый выходной). Не меняет сам шаблон
    (он редактируется вручную в working_hours.yaml).

    Args:
        date (str): Дата исключения (ДД.ММ.ГГГГ).
        intervals (List[List[str]]): Список интервалов [["09:00","13:00"], ...] в формате ЧЧ:ММ.
                    Пустой список означает выходной день.
        ctx (Context): Контекст MCP, предоставляемый автоматически.

    Returns:
        str: JSON вида {"success": true, "message": "...", "override": {...}} либо
             {"success": false, "error_code": "...", "error": "..."}.
    """
    if ctx:
        await ctx.info(f"Изменение рабочих часов на {date}: {intervals}")

    try:
        d = _parse_date(date)
    except ValueError as e:
        if ctx:
            await ctx.error(str(e))
        return str(e)

    result = calendar_event.set_working_hours_override(d, intervals)

    if ctx:
        if result.get("success"):
            await ctx.info(result.get("message", ""))
        else:
            await ctx.error(result.get("error", ""))

    return json.dumps(result, ensure_ascii=False, indent=2)


@mcp.tool()
async def find_free_slots(
    date_from: str,
    date_to: str,
    duration_minutes: int,
    calendar_ids: Optional[List[str]] = None,
    attendees: Optional[List[str]] = None,
    ctx: Context = None
) -> str:
    """
    Найти свободные окна нужной продолжительности: рабочие часы (из
    get_working_hours) минус занятые интервалы в календарях (и, если заданы
    attendees, минус занятость приглашаемых коллег).

    Args:
        date_from (str): Начало диапазона поиска (ДД.ММ.ГГГГ).
        date_to (str): Конец диапазона поиска, включительно (ДД.ММ.ГГГГ).
        duration_minutes (int): Минимальная продолжительность окна в минутах.
        calendar_ids (List[str], optional): Id календарей для проверки занятости.
                    Если не заданы, используются все подключенные календари.
        attendees (List[str], optional): Участники (email или ФИО), чью занятость
                    тоже нужно учесть - работает только для коллег в той же
                    организации Яндекс 360 (см. "unavailable_attendees" в ответе
                    для тех, чья занятость не проверяется).
        ctx (Context): Контекст MCP, предоставляемый автоматически.

    Returns:
        str: JSON вида {"slots": [{"start_time","start_display","end_time","end_display"}, ...],
             "count": N, "unavailable_attendees"?: [...]} - максимальные свободные окна
             (не нарезанные по duration_minutes), либо {"error_code": "...", "error": "..."}.
    """
    if ctx:
        await ctx.info(
            f"Поиск свободных окон от {duration_minutes} мин. с {date_from} по {date_to}"
        )

    try:
        d_from = _parse_date(date_from)
        d_to = _parse_date(date_to)
    except ValueError as e:
        if ctx:
            await ctx.error(str(e))
        return str(e)

    result = await calendar_event.find_free_slots(d_from, d_to, duration_minutes, calendar_ids, attendees)

    if ctx and "error" in result:
        await ctx.error(result.get("error", ""))

    return json.dumps(result, ensure_ascii=False, indent=2)


@mcp.tool()
async def check_attendee_availability(
    attendees: List[str],
    date_from: str,
    date_to: str,
    ctx: Context = None
) -> str:
    """
    Проверить занятость участников (email или ФИО) на диапазон дат через CalDAV
    free/busy (RFC 6638). Read-only - никаких уведомлений/приглашений не отправляется.
    Работает только для коллег в той же организации Яндекс 360 - для остальных
    "available" будет null с пояснением, а не ошибочное "свободен".

    Args:
        attendees (List[str]): Участники - email или ФИО (резолвится через адресную книгу).
        date_from (str): Начало диапазона (ДД.ММ.ГГГГ).
        date_to (str): Конец диапазона, включительно (ДД.ММ.ГГГГ).
        ctx (Context): Контекст MCP, предоставляемый автоматически.

    Returns:
        str: JSON вида {"attendees": [{"name","email","busy": [...]} либо
             {"name","email","available": null, "note": "..."}, ...]} либо
             {"success": false, "error_code": "...", "error": "..."}.
    """
    if ctx:
        await ctx.info(f"Проверка занятости участников: {attendees} с {date_from} по {date_to}")

    if not calendar_event.caldav_client:
        error_msg = "Ошибка: не удалось подключиться к Яндекс Календарю. Проверьте учетные данные."
        if ctx:
            await ctx.error(error_msg)
        return error_msg

    try:
        d_from = _parse_date(date_from)
        d_to = _parse_date(date_to)
    except ValueError as e:
        if ctx:
            await ctx.error(str(e))
        return str(e)

    start = datetime.datetime.combine(d_from, datetime.time())
    end = datetime.datetime.combine(d_to, datetime.time()) + datetime.timedelta(days=1)

    result = await calendar_event.get_attendee_availability(attendees, start, end)

    if ctx and "error" in result:
        await ctx.error(result.get("error", ""))

    return json.dumps(result, ensure_ascii=False, indent=2)


@mcp.tool()
async def search_contact(name_query: str, ctx: Context = None) -> str:
    """
    Найти контакты в адресной книге Яндекса по подстроке ФИО (или email, если по
    имени ничего не нашлось). Результат можно использовать для уточнения email
    перед вызовом create_calendar_event/update_calendar_event с attendees.

    Args:
        name_query (str): Строка поиска (ФИО или его часть).
        ctx (Context): Контекст MCP, предоставляемый автоматически.

    Returns:
        str: JSON вида {"matches": [{"name","email"}, ...], "count": N} либо
             {"error_code": "...", "error": "..."}.
    """
    if ctx:
        await ctx.info(f"Поиск контакта: {name_query}")

    if not calendar_event.caldav_client:
        error_msg = "Ошибка: не удалось подключиться к Яндекс Календарю. Проверьте учетные данные."
        if ctx:
            await ctx.error(error_msg)
        return error_msg

    result = await calendar_event.search_contact(name_query)

    if ctx and "error" in result:
        await ctx.error(result.get("error", ""))

    return json.dumps(result, ensure_ascii=False, indent=2)


@mcp.tool()
async def set_contact_override(name: str, email: str, ctx: Context = None) -> str:
    """
    Сохранить ручное сопоставление ФИО -> email - для людей, которых нет в
    адресной книге Яндекса, или чтобы один раз разрешить неоднозначность
    (несколько тёзок) и больше не переспрашивать. Не отправляет ничего в CardDAV,
    только локальный файл (contacts_override.json).

    Args:
        name (str): ФИО (или его вариант), как его будут называть в attendees.
        email (str): Email, который нужно использовать для этого имени.
        ctx (Context): Контекст MCP, предоставляемый автоматически.

    Returns:
        str: JSON вида {"success": true, "message": "...", "override": {...}} либо
             {"success": false, "error_code": "...", "error": "..."}.
    """
    if ctx:
        await ctx.info(f"Сохранение сопоставления контакта: {name} -> {email}")

    result = calendar_event.set_contact_override(name, email)

    if ctx:
        if result.get("success"):
            await ctx.info(result.get("message", ""))
        else:
            await ctx.error(result.get("error", ""))

    return json.dumps(result, ensure_ascii=False, indent=2)


@mcp.tool()
async def create_telemost_conference(ctx: Context = None) -> str:
    """
    Создать новую видеовстречу через Yandex Telemost API (без привязки к событию
    календаря - разовый вызов, чтобы получить ссылку заранее). Для автоматической
    подстановки ссылки при создании события проще использовать online=True у
    create_calendar_event - этот tool полезен, если ссылка нужна отдельно от события.

    Требует TELEMOST_OAUTH_TOKEN в .env (отдельный OAuth-токен, не пароль
    приложения, которым работают CalDAV/CardDAV - см. README для инструкции).

    Args:
        ctx (Context): Контекст MCP, предоставляемый автоматически.

    Returns:
        str: JSON вида {"success": true, "id": "...", "join_url": "..."} либо
             {"success": false, "error_code": "TELEMOST_NOT_CONFIGURED"|"TELEMOST_API_ERROR",
              "error": "..."}.
    """
    if ctx:
        await ctx.info("Создание видеовстречи через Telemost")

    result = await calendar_event.create_telemost_conference()

    if ctx:
        if result.get("success"):
            await ctx.info(f"Создана встреча: {result.get('join_url')}")
        else:
            await ctx.error(result.get("error", ""))

    return json.dumps(result, ensure_ascii=False, indent=2)


if __name__ == "__main__":
    mcp.run(transport='stdio')
