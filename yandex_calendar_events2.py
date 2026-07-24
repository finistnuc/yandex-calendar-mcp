"""
Яндекс Календарь для интеграции в MCP

Этот модуль обеспечивает полноценный доступ к Яндекс Календарю
через протокол CalDAV, выступая посредником между Claude и расписанием пользователя.
Он реализует:

1. Подключение к календарю с использованием учетных данных Яндекс
2. Обнаружение всех календарей аккаунта и управление тем, с какими из них
   работает сервер (подключение/отключение конкретных календарей)
3. Создание новых событий в календаре
4. Получение списка предстоящих событий в текстовом или JSON формате
5. Удаление событий по их уникальному идентификатору (UID)
6. Парсинг и форматирование данных iCal

Требования:
- Учетная запись Яндекс
- Пароль приложения (создается на странице https://id.yandex.ru/security/app-passwords)
- Установленные зависимости (caldav, bs4, httpx)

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

    # Создание события в конкретном календаре
    result = await calendar.create_event("Встреча", start, end, "Описание", calendar_id="calendar_id")

    # Удаление события (ищет по всем подключенным календарям, если calendar_id не задан)
    result = await calendar.delete_event("event_uid")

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

class YandexCalendarEvents:
    def __init__(self, caldav_url: str = None,
                 username: str = None, password: str = None,
                 state_file: str = None):
        self.caldav_url = caldav_url
        self.username = username
        self.password = password
        self.caldav_client = None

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

            # Получаем principal (основной календарь)
            principal = self.caldav_client.principal()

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
            self.available_calendars = {}
            self.calendar_meta = {}
            self.active_calendar_ids = []
            self.caldav_calendar = None

    @staticmethod
    def _calendar_id(calendar) -> str:
        """Стабильный короткий идентификатор календаря на основе его URL"""
        return str(calendar.url).rstrip('/').split('/')[-1]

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

    def _resolve_calendar(self, calendar_id: Optional[str] = None) -> Tuple[Any, Optional[str], Optional[str]]:
        """
        Определить, с каким подключенным календарем работать для операций,
        которым нужен ровно один календарь (создание события, получение
        событий без указания calendar_id).

        Returns:
            Tuple[calendar, calendar_id, error]: calendar и calendar_id заполнены,
            если ошибок нет, иначе заполнено error.
        """
        if calendar_id:
            if calendar_id not in self.active_calendar_ids:
                return None, None, (
                    f"Календарь с id '{calendar_id}' не подключен. "
                    f"Подключите его через connect_calendar или выберите id из list_connected_calendars."
                )
            return self.available_calendars[calendar_id], calendar_id, None

        if not self.active_calendar_ids:
            return None, None, (
                "Нет подключенных календарей. Используйте list_calendars и connect_calendar, "
                "чтобы выбрать календарь для работы."
            )

        if len(self.active_calendar_ids) > 1:
            options = ", ".join(
                f"{cid} ({self.calendar_meta[cid]['name']})" for cid in self.active_calendar_ids
            )
            return None, None, (
                f"Подключено несколько календарей: {options}. "
                f"Укажите calendar_id, с каким из них работать."
            )

        only_id = self.active_calendar_ids[0]
        return self.available_calendars[only_id], only_id, None

    def _parse_ical_event(self, event_data: str) -> Dict[str, Any]:
        """
        Парсинг iCal данных события
        
        Args:
            event_data (str): Сырые данные события в формате iCal
            
        Returns:
            Dict[str, Any]: Словарь с данными события
        """
        event_dict = {}
        event_lines = event_data.split('\n')
        
        # Общие поля, которые мы хотим извлечь
        for line in event_lines:
            line = line.strip()
            if line.startswith('SUMMARY:'):
                event_dict['title'] = line.replace('SUMMARY:', '')
            elif line.startswith('DESCRIPTION:'):
                event_dict['description'] = line.replace('DESCRIPTION:', '')
            elif line.startswith('LOCATION:'):
                event_dict['location'] = line.replace('LOCATION:', '')
            elif line.startswith('UID:'):
                event_dict['uid'] = line.replace('UID:', '')
            elif line.startswith('DTSTART'):
                try:
                    date_str = line.split(':')[1]
                    # Преобразуем дату из формата YYYYMMDDTHHMMSS
                    dt = datetime.datetime.strptime(date_str[:15], '%Y%m%dT%H%M%S')
                    event_dict['start_time'] = dt.isoformat()
                    event_dict['start_display'] = dt.strftime('%d.%m.%Y %H:%M')
                except Exception:
                    # Если формат даты другой, пропускаем
                    pass
            elif line.startswith('DTEND'):
                try:
                    date_str = line.split(':')[1]
                    dt = datetime.datetime.strptime(date_str[:15], '%Y%m%dT%H%M%S')
                    event_dict['end_time'] = dt.isoformat()
                    event_dict['end_display'] = dt.strftime('%d.%m.%Y %H:%M')
                except Exception:
                    # Если формат даты другой, пропускаем
                    pass
            elif line.startswith('CREATED'):
                try:
                    date_str = line.split(':')[1]
                    dt = datetime.datetime.strptime(date_str[:15], '%Y%m%dT%H%M%S')
                    event_dict['created'] = dt.isoformat()
                except Exception:
                    # Если формат даты другой, пропускаем
                    pass
            elif line.startswith('LAST-MODIFIED'):
                try:
                    date_str = line.split(':')[1]
                    dt = datetime.datetime.strptime(date_str[:15], '%Y%m%dT%H%M%S')
                    event_dict['last_modified'] = dt.isoformat()
                except Exception:
                    # Если формат даты другой, пропускаем
                    pass
            elif line.startswith('CATEGORIES:'):
                event_dict['categories'] = line.replace('CATEGORIES:', '').split(',')
            elif line.startswith('STATUS:'):
                event_dict['status'] = line.replace('STATUS:', '')
            elif line.startswith('TRANSP:'):
                event_dict['transparency'] = line.replace('TRANSP:', '')
            elif line.startswith('SEQUENCE:'):
                try:
                    event_dict['sequence'] = int(line.replace('SEQUENCE:', ''))
                except ValueError:
                    pass
                
        return event_dict

    async def create_event(self, title: str, start: datetime.datetime,
                           end: datetime.datetime, description: str = "",
                           calendar_id: Optional[str] = None) -> str:
        """
        Создать новое событие через CalDAV

        Args:
            title (str): Название события
            start (datetime.datetime): Дата и время начала события
            end (datetime.datetime): Дата и время окончания события
            description (str, optional): Описание события. По умолчанию: ""
            calendar_id (str, optional): Id подключенного календаря, в котором создать событие.
                Если не указан и подключен ровно один календарь - используется он.

        Returns:
            str: Сообщение о результате создания события
        """
        calendar, resolved_id, error = self._resolve_calendar(calendar_id)
        if error:
            return error

        event_uid = f"{datetime.datetime.now().timestamp()}@yandex.ru"
        ical = f"""BEGIN:VCALENDAR
VERSION:2.0
BEGIN:VEVENT
DTSTART:{start.strftime('%Y%m%dT%H%M%S')}
DTEND:{end.strftime('%Y%m%dT%H%M%S')}
SUMMARY:{title}
DESCRIPTION:{description}
UID:{event_uid}
END:VEVENT
END:VCALENDAR"""

        try:
            # Выполняем синхронную операцию в отдельном потоке
            # чтобы не блокировать основной поток выполнения
            def _add_event():
                return calendar.add_event(ical)

            await asyncio.to_thread(_add_event)
            calendar_name = self.calendar_meta[resolved_id]["name"]
            return f"Событие '{title}' успешно создано в календаре '{calendar_name}'"
        except Exception as e:
            return f"Ошибка создания события: {str(e)}"

    async def delete_event(self, event_uid: str, calendar_id: Optional[str] = None) -> str:
        """
        Удалить событие по UID

        Args:
            event_uid (str): Уникальный идентификатор события для удаления
            calendar_id (str, optional): Id подключенного календаря, из которого удалить событие.
                Если не указан, поиск ведется по всем подключенным календарям.

        Returns:
            str: Сообщение о результате удаления события
        """
        if calendar_id:
            if calendar_id not in self.active_calendar_ids:
                return (
                    f"Календарь с id '{calendar_id}' не подключен. "
                    f"Подключите его через connect_calendar или выберите id из list_connected_calendars."
                )
            search_ids = [calendar_id]
        else:
            if not self.active_calendar_ids:
                return (
                    "Нет подключенных календарей. Используйте list_calendars и connect_calendar, "
                    "чтобы выбрать календарь для работы."
                )
            search_ids = list(self.active_calendar_ids)

        try:
            # Выполняем синхронные операции CalDAV в отдельном потоке
            def _delete_event():
                for cid in search_ids:
                    calendar = self.available_calendars[cid]
                    event = calendar.object_by_uid(event_uid)
                    if event:
                        event.delete()
                        calendar_name = self.calendar_meta[cid]["name"]
                        return f"Событие {event_uid} успешно удалено из календаря '{calendar_name}'"
                return "Событие не найдено"

            result = await asyncio.to_thread(_delete_event)
            return result
        except Exception as e:
            return f"Ошибка удаления: {str(e)}"

    async def get_upcoming_events(self, days: int = 90, format_type: str = "json",
                                  calendar_id: Optional[str] = None) -> Union[str, Dict[str, Any]]:
        """
        Получить предстоящие события из календаря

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

                for cid in target_ids:
                    calendar = self.available_calendars[cid]
                    events = calendar.date_search(start=start, end=end)

                    for event in events:
                        try:
                            # Получить полные данные события
                            event_data = self._parse_ical_event(event.data)

                            # Получаем URL события (для обновления/удаления) - преобразуем в строку
                            event_data["url"] = str(event.url)
                            event_data["calendar_id"] = cid
                            event_data["calendar_name"] = self.calendar_meta[cid]["name"]

                            events_data.append(event_data)
                        except Exception as e:
                            print(f"Ошибка при обработке события: {str(e)}")
                            continue

                return events_data

            # Выполняем в отдельном потоке, чтобы не блокировать асинхронный контекст
            events_data = await asyncio.to_thread(_get_events)

            if not events_data:
                if format_type.lower() == "json":
                    return {"events": [], "count": 0}
                return "Нет предстоящих событий"

            # Сортируем события по дате начала
            events_data.sort(key=lambda x: x.get('start_time', ''))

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

                    if 'end_display' in event:
                        event_str += f"   Окончание: {event['end_display']}\n"

                    if 'description' in event and event['description']:
                        event_str += f"   Описание: {event['description']}\n"

                    if 'location' in event and event['location']:
                        event_str += f"   Место: {event['location']}\n"

                    result.append(event_str)

                return "\n".join(result) if result else "Нет предстоящих событий"

        except Exception as e:
            error_msg = f"Ошибка при получении событий: {str(e)}"
            if format_type.lower() == "json":
                return {"error": error_msg}
            return error_msg
