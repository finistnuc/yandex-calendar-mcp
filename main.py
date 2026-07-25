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
from typing import Dict, Any, Optional
from dotenv import load_dotenv
from mcp.server.fastmcp import FastMCP, Context
from yandex_calendar_events2 import YandexCalendarEvents

# Загрузка переменных окружения из файла .env (если есть)
load_dotenv()

# Получение данных аутентификации из переменных окружения
CALDAV_URL = os.getenv("YANDEX_CALDAV_URL", "https://caldav.yandex.ru")
USERNAME = os.getenv("YANDEX_USERNAME")
PASSWORD = os.getenv("YANDEX_PASSWORD")

# Инициализация FastMCP сервера
mcp = FastMCP("yandex-calendar")

# Создание экземпляра класса YandexCalendarEvents
calendar_event = YandexCalendarEvents(
    caldav_url=CALDAV_URL,
    username=USERNAME,
    password=PASSWORD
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
        result = await calendar_event.create_event(title, start, end, description, calendar_id, recurrence)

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
            location=location, calendar_id=calendar_id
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

if __name__ == "__main__":
    mcp.run(transport='stdio')
