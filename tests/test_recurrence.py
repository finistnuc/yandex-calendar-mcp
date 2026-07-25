#!/usr/bin/env python3
# encoding: utf-8

"""
Тест повторяющихся событий и структурированных результатов

Этот тест демонстрирует и проверяет:
1. Создание разового события (структурированный success/event результат)
2. Создание повторяющегося события (WEEKLY, count=4) и его развертку
   в get_upcoming_events
3. Изменение одного вхождения серии (scope="this")
4. Разделение серии на прошлую и новую (scope="following")
5. Удаление одного вхождения (scope="this") и всей серии (scope="all")
6. Ошибку CALENDAR_AMBIGUOUS при нескольких подключенных календарях

Создает только тестовые события в далеком будущем и подчищает их за собой.
"""

import os
import sys
import asyncio
import datetime
from dotenv import load_dotenv

# Добавляем корневую директорию проекта в путь поиска модулей
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from yandex_calendar_events2 import YandexCalendarEvents

load_dotenv()

CALDAV_URL = os.getenv("YANDEX_CALDAV_URL", "https://caldav.yandex.ru")
USERNAME = os.getenv("YANDEX_USERNAME")
PASSWORD = os.getenv("YANDEX_PASSWORD")


async def main():
    calendar = YandexCalendarEvents(
        caldav_url=CALDAV_URL,
        username=USERNAME,
        password=PASSWORD
    )

    if not calendar.caldav_client:
        print("Ошибка: не удалось подключиться к Яндекс Календарю")
        return

    uids_to_cleanup = []
    calendar_id = calendar.active_calendar_ids[0] if calendar.active_calendar_ids else None

    try:
        # 1. Разовое событие
        print("1. Создание разового тестового события...")
        base_day = datetime.datetime.now() + datetime.timedelta(days=200)
        single_start = base_day.replace(hour=9, minute=0, second=0, microsecond=0)
        single_end = single_start + datetime.timedelta(minutes=30)
        result = await calendar.create_event(
            "Тест: разовое событие (удалить)", single_start, single_end, calendar_id=calendar_id
        )
        assert result["success"], result
        assert "event" in result and result["event"]["uid"], result
        uids_to_cleanup.append(result["event"]["uid"])
        print(f"   OK, uid={result['event']['uid']}")

        # 2. Повторяющееся событие WEEKLY count=4
        print("\n2. Создание повторяющегося события (WEEKLY, count=4)...")
        rec_start = base_day.replace(hour=10, minute=0, second=0, microsecond=0)
        rec_end = rec_start + datetime.timedelta(minutes=30)
        result = await calendar.create_event(
            "Тест: серия (удалить)", rec_start, rec_end,
            calendar_id=calendar_id, recurrence={"freq": "WEEKLY", "count": 4}
        )
        assert result["success"], result
        series_uid = result["event"]["uid"]
        uids_to_cleanup.append(series_uid)
        print(f"   OK, uid={series_uid}")

        print("\n   Проверка развертки в get_upcoming_events...")
        days_ahead = (rec_start - datetime.datetime.now()).days + 40
        events_result = await calendar.get_upcoming_events(days=days_ahead, format_type="json", calendar_id=calendar_id)
        occurrences = [e for e in events_result["events"] if e["uid"] == series_uid]
        occurrences.sort(key=lambda e: e["start_time"])
        assert len(occurrences) == 4, f"Ожидалось 4 вхождения, получено {len(occurrences)}"
        print(f"   OK, найдено {len(occurrences)} вхождений: " +
              ", ".join(o["start_display"] for o in occurrences))

        # 3. scope="this" на второе вхождение
        print("\n3. Изменение одного вхождения (scope=this)...")
        second_occurrence_start = datetime.datetime.fromisoformat(occurrences[1]["start_time"])
        update_result = await calendar.update_event(
            series_uid, scope="this", occurrence_start=second_occurrence_start,
            title="Тест: серия, перенесённое вхождение (удалить)", calendar_id=calendar_id
        )
        assert update_result["success"], update_result
        print(f"   OK: {update_result['message']}")

        events_result = await calendar.get_upcoming_events(days=days_ahead, format_type="json", calendar_id=calendar_id)
        occurrences_after = sorted(
            [e for e in events_result["events"] if e["uid"] == series_uid],
            key=lambda e: e["start_time"]
        )
        assert len(occurrences_after) == 4, occurrences_after
        assert occurrences_after[1]["title"] == "Тест: серия, перенесённое вхождение (удалить)"
        assert occurrences_after[0]["title"] == "Тест: серия (удалить)"
        assert occurrences_after[2]["title"] == "Тест: серия (удалить)"
        print("   OK: изменилось только второе вхождение, остальные не тронуты")

        # 4. scope="following" на третье вхождение
        print("\n4. Разделение серии (scope=following) с третьего вхождения...")
        third_occurrence_start = datetime.datetime.fromisoformat(occurrences_after[2]["start_time"])
        following_result = await calendar.update_event(
            series_uid, scope="following", occurrence_start=third_occurrence_start,
            title="Тест: новая серия после разделения (удалить)", calendar_id=calendar_id
        )
        assert following_result["success"], following_result
        new_uid = following_result["new_uid"]
        uids_to_cleanup.append(new_uid)
        print(f"   OK: {following_result['message']} (new_uid={new_uid})")

        events_result = await calendar.get_upcoming_events(days=days_ahead, format_type="json", calendar_id=calendar_id)
        old_series_occurrences = [e for e in events_result["events"] if e["uid"] == series_uid]
        new_series_occurrences = [e for e in events_result["events"] if e["uid"] == new_uid]
        assert len(old_series_occurrences) == 2, old_series_occurrences  # первое + переименованное второе
        assert len(new_series_occurrences) == 2, new_series_occurrences  # третье и четвёртое вхождения
        print(f"   OK: старая серия - {len(old_series_occurrences)} вхождений, "
              f"новая серия - {len(new_series_occurrences)} вхождений")

        # 5. Удаление одного вхождения новой серии (scope=this)
        print("\n5. Удаление одного вхождения новой серии (scope=this)...")
        new_series_occurrences.sort(key=lambda e: e["start_time"])
        occurrence_to_delete = datetime.datetime.fromisoformat(new_series_occurrences[0]["start_time"])
        delete_this_result = await calendar.delete_event(
            new_uid, scope="this", occurrence_start=occurrence_to_delete, calendar_id=calendar_id
        )
        assert delete_this_result["success"], delete_this_result
        print(f"   OK: {delete_this_result['message']}")

        events_result = await calendar.get_upcoming_events(days=days_ahead, format_type="json", calendar_id=calendar_id)
        remaining_new_series = [e for e in events_result["events"] if e["uid"] == new_uid]
        assert len(remaining_new_series) == 1, remaining_new_series
        print("   OK: осталось на 1 вхождение меньше")

        # 6. CALENDAR_AMBIGUOUS при нескольких подключенных календарях
        print("\n6. Проверка CALENDAR_AMBIGUOUS...")
        all_calendars = calendar.list_calendars()
        other_calendar = next((c for c in all_calendars if not c["connected"]), None)
        if other_calendar:
            calendar.connect_calendar(other_calendar["id"])
            try:
                ambiguous_result = await calendar.delete_event(uids_to_cleanup[0], scope="all")
                assert ambiguous_result["success"] is False
                assert ambiguous_result["error_code"] == "CALENDAR_AMBIGUOUS", ambiguous_result
                print(f"   OK: {ambiguous_result['error_code']} - {ambiguous_result['error']}")
            finally:
                calendar.disconnect_calendar(other_calendar["id"])
        else:
            print("   Пропущено: в аккаунте только один календарь, нечего подключать для проверки")

        print("\nВсе проверки пройдены успешно.")

    finally:
        print("\nОчистка тестовых событий...")
        for uid in uids_to_cleanup:
            result = await calendar.delete_event(uid, scope="all", calendar_id=calendar_id)
            status = "OK" if result.get("success") else f"уже нет / ошибка: {result.get('error')}"
            print(f"   {uid}: {status}")


if __name__ == "__main__":
    asyncio.run(main())
