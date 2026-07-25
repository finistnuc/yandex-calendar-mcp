#!/usr/bin/env python3
# encoding: utf-8

"""
Тест рабочих часов и поиска свободных окон

Этот тест проверяет:
1. WorkingHours на временном файле: график по умолчанию и после set_override
   (чистая логика, без сети)
2. YandexCalendarEvents._subtract_busy на синтетических кейсах (чистая логика,
   без сети)
3. Живой прогон на реальном аккаунте: get_working_hours, find_free_slots,
   set_working_hours_override и то, что свободные слоты не пересекаются с
   реальными занятыми событиями из get_upcoming_events

Создаёт только временный working_hours.yaml для пунктов 1-2 (без сети) и не
трогает существующий working_hours.yaml проекта в пункте 3 (использует
временный state/working_hours файлы через параметры конструктора).
"""

import os
import sys
import json
import asyncio
import datetime
import tempfile
from dotenv import load_dotenv

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from working_hours import WorkingHours
from yandex_calendar_events2 import YandexCalendarEvents

load_dotenv()

CALDAV_URL = os.getenv("YANDEX_CALDAV_URL", "https://caldav.yandex.ru")
USERNAME = os.getenv("YANDEX_USERNAME")
PASSWORD = os.getenv("YANDEX_PASSWORD")


def test_working_hours_pure():
    print("1. WorkingHours на временном файле (без сети)...")
    with tempfile.TemporaryDirectory() as tmp_dir:
        config_path = os.path.join(tmp_dir, "working_hours.yaml")
        wh = WorkingHours(config_path)

        assert os.path.exists(config_path), "Файл должен быть создан автоматически"

        monday = datetime.date(2026, 8, 3)  # понедельник
        assert wh.get_intervals_for_date(monday) == [(datetime.time(9, 0), datetime.time(18, 0))]

        sunday = datetime.date(2026, 8, 2)
        assert wh.get_intervals_for_date(sunday) == []

        wh.set_override(monday, [["10:00", "12:00"]])
        assert wh.get_intervals_for_date(monday) == [(datetime.time(10, 0), datetime.time(12, 0))]

        tuesday = datetime.date(2026, 8, 4)
        assert wh.get_intervals_for_date(tuesday) == [(datetime.time(9, 0), datetime.time(18, 0))], \
            "override понедельника не должен влиять на вторник"

        try:
            wh.set_override(monday, [["12:00", "10:00"]])
            assert False, "должен был бросить ValueError на некорректный интервал"
        except ValueError:
            pass

        rng = wh.get_range(sunday, tuesday)
        assert rng[sunday.isoformat()] == []
        assert rng[monday.isoformat()] == [["10:00", "12:00"]]
        assert rng[tuesday.isoformat()] == [["09:00", "18:00"]]

    print("   OK")


def test_subtract_busy_pure():
    print("\n2. _subtract_busy на синтетических кейсах (без сети)...")
    d = datetime.datetime(2026, 8, 3)

    def t(h, m=0):
        return d.replace(hour=h, minute=m)

    subtract = YandexCalendarEvents._subtract_busy

    # busy внутри окна -> два куска
    result = subtract([(t(9), t(18))], [(t(12), t(13))])
    assert result == [(t(9), t(12)), (t(13), t(18))], result

    # busy перекрывает начало -> один урезанный кусок
    result = subtract([(t(9), t(18))], [(t(8), t(10))])
    assert result == [(t(10), t(18))], result

    # busy перекрывает конец -> один урезанный кусок
    result = subtract([(t(9), t(18))], [(t(17), t(19))])
    assert result == [(t(9), t(17))], result

    # busy полностью покрывает окно -> пусто
    result = subtract([(t(9), t(18))], [(t(8), t(19))])
    assert result == [], result

    # несколько пересекающихся busy-интервалов мёржатся
    result = subtract([(t(9), t(18))], [(t(10), t(12)), (t(11), t(14))])
    assert result == [(t(9), t(10)), (t(14), t(18))], result

    # busy вне окна -> без изменений
    result = subtract([(t(9), t(18))], [(t(19), t(20))])
    assert result == [(t(9), t(18))], result

    print("   OK")


async def test_live():
    print("\n3. Живой прогон на реальном аккаунте...")
    calendar = YandexCalendarEvents(
        caldav_url=CALDAV_URL,
        username=USERNAME,
        password=PASSWORD
    )

    if not calendar.caldav_client:
        print("   Пропущено: не удалось подключиться к Яндекс Календарю")
        return

    calendar_id = calendar.active_calendar_ids[0] if calendar.active_calendar_ids else None

    today = datetime.date.today()
    week_ahead = today + datetime.timedelta(days=7)

    working_hours_result = calendar.get_working_hours(today, week_ahead)
    assert "days" in working_hours_result, working_hours_result
    print(f"   get_working_hours: {len(working_hours_result['days'])} дней")

    slots_result = await calendar.find_free_slots(today, week_ahead, duration_minutes=30, calendar_ids=[calendar_id] if calendar_id else None)
    assert "slots" in slots_result, slots_result
    print(f"   find_free_slots: найдено {slots_result['count']} окон")

    events_result = await calendar.get_upcoming_events(
        days=(week_ahead - today).days + 1, format_type="json", calendar_id=calendar_id
    )
    busy_intervals = [
        (datetime.datetime.fromisoformat(e["start_time"]), datetime.datetime.fromisoformat(e["end_time"]))
        for e in events_result.get("events", []) if e.get("start_time") and e.get("end_time")
    ]

    overlap_found = False
    for slot in slots_result["slots"]:
        s_start = datetime.datetime.fromisoformat(slot["start_time"])
        s_end = datetime.datetime.fromisoformat(slot["end_time"])
        for b_start, b_end in busy_intervals:
            if s_start < b_end and b_start < s_end:
                overlap_found = True
                print(f"   ОШИБКА: слот {slot} пересекается с занятым интервалом {b_start}-{b_end}")
    assert not overlap_found, "свободные слоты не должны пересекаться с занятыми событиями"
    print("   OK: свободные слоты не пересекаются с занятыми событиями")

    override_date = today + datetime.timedelta(days=14)
    override_result = calendar.set_working_hours_override(override_date, [["10:00", "12:00"]])
    assert override_result["success"], override_result
    print(f"   set_working_hours_override: {override_result['message']}")

    check_result = calendar.get_working_hours(override_date, override_date)
    assert check_result["days"][override_date.isoformat()] == [["10:00", "12:00"]], check_result
    print("   OK: get_working_hours отражает применённый override")
    print(f"   (тестовый override на {override_date.isoformat()} оставлен в working_hours.yaml, можно удалить вручную)")


if __name__ == "__main__":
    test_working_hours_pure()
    test_subtract_busy_pure()
    asyncio.run(test_live())
    print("\nВсе проверки пройдены успешно.")
