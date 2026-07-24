#!/usr/bin/env python3
# encoding: utf-8

"""
Тест управления календарями Яндекс Календаря

Этот тест демонстрирует:
1. Получение списка всех календарей аккаунта
2. Подключение календаря по id
3. Просмотр списка подключенных календарей
4. Отключение календаря по id

"""

import os
import sys
import json
from dotenv import load_dotenv

# Добавляем корневую директорию проекта в путь поиска модулей
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from yandex_calendar_events2 import YandexCalendarEvents

# Загрузка переменных окружения из файла .env (если есть)
load_dotenv()

CALDAV_URL = os.getenv("YANDEX_CALDAV_URL", "https://caldav.yandex.ru")
USERNAME = os.getenv("YANDEX_USERNAME")
PASSWORD = os.getenv("YANDEX_PASSWORD")


def main():
    calendar = YandexCalendarEvents(
        caldav_url=CALDAV_URL,
        username=USERNAME,
        password=PASSWORD
    )

    if not calendar.caldav_client:
        print("Ошибка: не удалось подключиться к Яндекс Календарю")
        return

    print("1. Все календари аккаунта:")
    all_calendars = calendar.list_calendars()
    print(json.dumps(all_calendars, ensure_ascii=False, indent=2))

    not_connected = [c for c in all_calendars if not c["connected"]]
    if not_connected:
        target = not_connected[0]
        print(f"\n2. Подключение календаря '{target['name']}' (id={target['id']})...")
        print(calendar.connect_calendar(target["id"]))

        print("\n3. Подключенные календари после подключения:")
        print(json.dumps(calendar.list_connected_calendars(), ensure_ascii=False, indent=2))

        print(f"\n4. Отключение календаря '{target['name']}'...")
        print(calendar.disconnect_calendar(target["id"]))
    else:
        print("\nВсе календари аккаунта уже подключены, демонстрация connect/disconnect пропущена.")

    print("\n5. Подключенные календари в итоге:")
    print(json.dumps(calendar.list_connected_calendars(), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
