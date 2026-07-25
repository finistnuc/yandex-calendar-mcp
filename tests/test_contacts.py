#!/usr/bin/env python3
# encoding: utf-8

"""
Тест участников событий (CardDAV-контакты)

Этот тест проверяет:
1. search_contact на реальном аккаунте (read-only, безопасно)
2. contacts_override (файловая операция, без сети) и то, что resolve_attendee
   находит override раньше CardDAV
3. resolve_attendee: not_found на выдуманном имени, ambiguous на частом реальном имени
4. Единственный "живой" тест с attendees на реальном CalDAV-событии - self-invite
   (участник = собственный email аккаунта). Создаёт событие и сразу удаляет.

ВАЖНО: этот тест никогда не должен вызывать create_event/update_event с attendees,
содержащим email РЕАЛЬНОГО чужого контакта из адресной книги - это отправило бы
настоящее CalDAV-приглашение живому человеку. Единственный проверяемый на CalDAV
attendee - собственный email аккаунта (self.username), это безопасно и не требует
похода в CardDAV (резолвится как литеральный email).
"""

import os
import sys
import asyncio
import datetime
import tempfile
from dotenv import load_dotenv

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from yandex_calendar_events2 import YandexCalendarEvents

load_dotenv()

CALDAV_URL = os.getenv("YANDEX_CALDAV_URL", "https://caldav.yandex.ru")
USERNAME = os.getenv("YANDEX_USERNAME")
PASSWORD = os.getenv("YANDEX_PASSWORD")


async def main():
    with tempfile.TemporaryDirectory() as tmp_dir:
        override_file = os.path.join(tmp_dir, "contacts_override.json")

        calendar = YandexCalendarEvents(
            caldav_url=CALDAV_URL,
            username=USERNAME,
            password=PASSWORD,
            contacts_override_file=override_file
        )

        if not calendar.caldav_client:
            print("Ошибка: не удалось подключиться к Яндекс Календарю")
            return

        calendar_id = calendar.active_calendar_ids[0] if calendar.active_calendar_ids else None

        # 1. search_contact
        print("1. Поиск контакта по частому имени...")
        search_result = await calendar.search_contact("Андрей")
        assert "matches" in search_result, search_result
        print(f"   OK: найдено {search_result['count']} совпадений")
        if search_result["matches"]:
            print(f"   пример: {search_result['matches'][0]}")

        # 2. contacts_override
        print("\n2. contacts_override (без сети)...")
        override_result = calendar.set_contact_override("Тестовый Контакт", "test-contact@example.com")
        assert override_result["success"], override_result
        print(f"   OK: {override_result['message']}")

        resolved = await calendar.contacts.resolve_attendee("тестовый контакт")
        assert resolved["status"] == "resolved", resolved
        assert resolved["email"] == "test-contact@example.com", resolved
        print("   OK: resolve_attendee находит override (регистронезависимо)")

        bad_email_result = calendar.set_contact_override("Плохой Email", "не-похоже-на-email")
        assert not bad_email_result["success"], bad_email_result
        assert bad_email_result["error_code"] == "INVALID_INPUT", bad_email_result
        print("   OK: невалидный email отклонён")

        # 3. resolve_attendee: not_found / ambiguous
        print("\n3. resolve_attendee: not_found и ambiguous...")
        not_found = await calendar.contacts.resolve_attendee("совершенно-несуществующее-имя-xyz-123")
        assert not_found["status"] == "not_found", not_found
        print(f"   OK: not_found для выдуманного имени")

        if search_result["count"] > 1:
            ambiguous = await calendar.contacts.resolve_attendee("Андрей")
            assert ambiguous["status"] == "ambiguous", ambiguous
            print(f"   OK: ambiguous с {len(ambiguous['candidates'])} кандидатами для частого имени")
        else:
            print("   Пропущено: не набралось >1 уникального email для проверки ambiguous")

        # 4. Единственный живой тест с attendees - self-invite
        print("\n4. Создание события с attendees=[собственный email] (self-invite)...")
        start = (datetime.datetime.now() + datetime.timedelta(days=230)).replace(
            hour=9, minute=0, second=0, microsecond=0
        )
        end = start + datetime.timedelta(minutes=30)
        create_result = await calendar.create_event(
            "Тест: self-invite (удалить)", start, end,
            calendar_id=calendar_id, attendees=[USERNAME]
        )
        assert create_result["success"], create_result
        event = create_result["event"]
        assert event["attendees"], event
        assert event["attendees"][0]["email"] == USERNAME, event
        print(f"   OK: событие создано с участником {event['attendees'][0]}")

        delete_result = await calendar.delete_event(event["uid"], scope="all", calendar_id=calendar_id)
        assert delete_result["success"], delete_result
        print("   OK: тестовое событие удалено")

    print("\nВсе проверки пройдены успешно.")


if __name__ == "__main__":
    asyncio.run(main())
