"""
Контакты Яндекса через CardDAV: поиск людей по ФИО для добавления в участники
событий, и локальный оверрайд для ручных сопоставлений/разрешения неоднозначностей.

Библиотека `caldav` не поддерживает CardDAV (только заглушки DNS-discovery),
поэтому здесь всё сделано напрямую через `httpx.AsyncClient` - PROPFIND/REPORT
запросы по RFC 6764 (discovery) и RFC 6352 (CardDAV), тем же паролем приложения,
что и CalDAV.

Обнаружение адресных книг подтверждено вживую на реальном аккаунте:
    PROPFIND / -> current-user-principal
    PROPFIND <principal> -> addressbook-home-set
    PROPFIND <home-set> Depth:1 -> дочерние коллекции с resourcetype addressbook

CardDAV-сервер Яндекса НЕ поддерживает серверную фильтрацию: `addressbook-query`
отвечает 403 на любой фильтр, включая пустой (подтверждено вживую). Работает
только `addressbook-multiget` (получить карточки по известным href). Поэтому
поиск реализован как "забрать все карточки одним проходом (PROPFIND за href +
addressbook-multiget за address-data) и фильтровать на своей стороне" - список
карточек кешируется в памяти на время жизни процесса.
"""

import os
import json
import xml.etree.ElementTree as ET
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse
import httpx

NS = {
    'd': 'DAV:',
    'c': 'urn:ietf:params:xml:ns:carddav',
}

_PROPFIND_PRINCIPAL = b'''<?xml version="1.0" encoding="utf-8" ?>
<D:propfind xmlns:D="DAV:">
  <D:prop><D:current-user-principal/></D:prop>
</D:propfind>'''

_PROPFIND_HOME_SET = b'''<?xml version="1.0" encoding="utf-8" ?>
<D:propfind xmlns:D="DAV:" xmlns:C="urn:ietf:params:xml:ns:carddav">
  <D:prop><C:addressbook-home-set/></D:prop>
</D:propfind>'''

_PROPFIND_RESOURCETYPE = b'''<?xml version="1.0" encoding="utf-8" ?>
<D:propfind xmlns:D="DAV:">
  <D:prop><D:resourcetype/></D:prop>
</D:propfind>'''

_PROPFIND_HREFS = b'''<?xml version="1.0" encoding="utf-8" ?>
<D:propfind xmlns:D="DAV:"><D:prop><D:getetag/></D:prop></D:propfind>'''


class YandexContacts:
    # Сколько href'ов запрашивать за один addressbook-multiget REPORT - защита от
    # слишком большого тела запроса на книгах с сотнями карточек (например Shared).
    _MULTIGET_BATCH_SIZE = 200

    def __init__(self, username: Optional[str] = None, password: Optional[str] = None,
                 carddav_url: str = "https://carddav.yandex.ru",
                 override_file: Optional[str] = None):
        self.username = username
        self.password = password
        self.carddav_url = carddav_url.rstrip('/')

        self.override_file = override_file or os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "contacts_override.json"
        )
        self._overrides: Dict[str, str] = self._load_overrides()

        self._addressbook_urls: Optional[List[str]] = None
        self._contacts_cache: Optional[List[Dict[str, str]]] = None

    # ------------------------------------------------------------------
    # Оверрайды (локальный файл, без сети)
    # ------------------------------------------------------------------

    @staticmethod
    def _normalize_name(name: str) -> str:
        return " ".join(name.strip().casefold().split())

    def _load_overrides(self) -> Dict[str, str]:
        if not os.path.exists(self.override_file):
            return {}
        try:
            with open(self.override_file, "r", encoding="utf-8") as f:
                return json.load(f) or {}
        except (json.JSONDecodeError, OSError):
            return {}

    def _save_overrides(self):
        try:
            with open(self.override_file, "w", encoding="utf-8") as f:
                json.dump(self._overrides, f, ensure_ascii=False, indent=2)
        except OSError as e:
            print(f"Не удалось сохранить contacts_override.json: {e}")

    def get_override(self, name: str) -> Optional[str]:
        """Email из локального оверрайда для этого имени, если задан."""
        return self._overrides.get(self._normalize_name(name))

    def set_override(self, name: str, email: str) -> None:
        """Сохранить ручное сопоставление ФИО -> email (не трогает CardDAV)."""
        self._overrides[self._normalize_name(name)] = email
        self._save_overrides()

    # ------------------------------------------------------------------
    # CardDAV discovery + fetch (сеть, httpx.AsyncClient)
    # ------------------------------------------------------------------

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(auth=(self.username, self.password), timeout=30)

    @staticmethod
    async def _propfind(client: httpx.AsyncClient, url: str, body: bytes, depth: str = "0"):
        headers = {"Content-Type": "application/xml; charset=utf-8", "Depth": depth}
        r = await client.request("PROPFIND", url, content=body, headers=headers)
        r.raise_for_status()
        return ET.fromstring(r.text)

    async def _discover_addressbook_urls(self, client: httpx.AsyncClient) -> List[str]:
        root = await self._propfind(client, self.carddav_url + "/", _PROPFIND_PRINCIPAL)
        principal_href = root.findtext('.//d:current-user-principal/d:href', namespaces=NS)
        if not principal_href:
            raise RuntimeError("Не удалось определить CardDAV principal (current-user-principal)")

        principal_url = self.carddav_url + principal_href
        root = await self._propfind(client, principal_url, _PROPFIND_HOME_SET)
        home_href = root.findtext('.//c:addressbook-home-set/d:href', namespaces=NS)
        if not home_href:
            raise RuntimeError("Не удалось определить addressbook-home-set")

        home_url = self.carddav_url + home_href
        root = await self._propfind(client, home_url, _PROPFIND_RESOURCETYPE, depth="1")

        home_path = urlparse(home_href).path.rstrip('/')
        urls = []
        for response in root.findall('d:response', NS):
            href = response.findtext('d:href', namespaces=NS)
            if not href or href.rstrip('/') == home_path:
                continue  # это сама домашняя коллекция, не адресная книга
            restype = response.find('.//d:resourcetype', NS)
            if restype is not None and restype.find('c:addressbook', NS) is not None:
                urls.append(self.carddav_url + href)

        return urls

    @staticmethod
    def _unfold_vcard_lines(vcard_text: str) -> List[str]:
        """RFC6350: строки-продолжения начинаются с пробела/таба."""
        lines: List[str] = []
        for raw_line in vcard_text.replace('\r\n', '\n').split('\n'):
            if raw_line.startswith((' ', '\t')) and lines:
                lines[-1] += raw_line[1:]
            elif raw_line:
                lines.append(raw_line)
        return lines

    @classmethod
    def _parse_vcard(cls, vcard_text: str) -> Dict[str, Any]:
        fn = ""
        emails: List[str] = []
        for line in cls._unfold_vcard_lines(vcard_text):
            if ':' not in line:
                continue
            prop_part, value = line.split(':', 1)
            prop_name = prop_part.split(';', 1)[0].upper()
            if prop_name == 'FN':
                fn = value.strip()
            elif prop_name == 'EMAIL':
                value = value.strip()
                if value:
                    emails.append(value)
        return {"fn": fn, "emails": emails}

    async def _fetch_book_contacts(self, client: httpx.AsyncClient, book_url: str) -> List[Dict[str, str]]:
        book_path = urlparse(book_url).path.rstrip('/')

        root = await self._propfind(client, book_url, _PROPFIND_HREFS, depth="1")
        hrefs = []
        for response in root.findall('d:response', NS):
            href = response.findtext('d:href', namespaces=NS)
            if href and href.rstrip('/') != book_path:
                hrefs.append(href)

        contacts: List[Dict[str, str]] = []
        for i in range(0, len(hrefs), self._MULTIGET_BATCH_SIZE):
            batch = hrefs[i:i + self._MULTIGET_BATCH_SIZE]
            href_xml = "".join(f"<D:href>{h}</D:href>" for h in batch)
            body = (
                '<?xml version="1.0" encoding="utf-8" ?>'
                '<C:addressbook-multiget xmlns:D="DAV:" xmlns:C="urn:ietf:params:xml:ns:carddav">'
                '<D:prop><C:address-data/></D:prop>' + href_xml +
                '</C:addressbook-multiget>'
            ).encode('utf-8')
            headers = {"Content-Type": "application/xml; charset=utf-8", "Depth": "1"}
            r = await client.request("REPORT", book_url, content=body, headers=headers)
            r.raise_for_status()
            root = ET.fromstring(r.text)

            for response in root.findall('d:response', NS):
                data_el = response.find('.//c:address-data', NS)
                if data_el is None or not data_el.text:
                    continue
                parsed = self._parse_vcard(data_el.text)
                for email in parsed["emails"]:
                    contacts.append({"name": parsed["fn"], "email": email})

        return contacts

    async def _ensure_loaded(self):
        if self._contacts_cache is not None:
            return

        async with self._client() as client:
            if self._addressbook_urls is None:
                self._addressbook_urls = await self._discover_addressbook_urls(client)

            contacts: List[Dict[str, str]] = []
            for book_url in self._addressbook_urls:
                try:
                    contacts.extend(await self._fetch_book_contacts(client, book_url))
                except httpx.HTTPStatusError as e:
                    # Отдельная адресная книга может быть недоступна (например, пустая
                    # "External" на реальном аккаунте отвечает 404) - не валим весь
                    # fetch из-за одной книги, пропускаем её
                    print(f"Не удалось получить адресную книгу {book_url}: {e}")
                    continue

        self._contacts_cache = contacts

    # ------------------------------------------------------------------
    # Публичный поиск и резолвинг участников
    # ------------------------------------------------------------------

    async def search_contact(self, name_query: str, limit: int = 20) -> List[Dict[str, str]]:
        """
        Найти контакты по подстроке ФИО (без учёта регистра). Если по имени ничего
        не нашлось - пробует ту же подстроку по email. Результат дедуплицирован по
        email и обрезан до `limit`.
        """
        query = name_query.strip().casefold()
        if not query:
            return []

        await self._ensure_loaded()
        contacts = self._contacts_cache or []

        matches = [c for c in contacts if query in c["name"].casefold()]
        if not matches:
            matches = [c for c in contacts if query in c["email"].casefold()]

        seen_emails = set()
        result = []
        for c in matches:
            if c["email"] in seen_emails:
                continue
            seen_emails.add(c["email"])
            result.append(c)
            if len(result) >= limit:
                break
        return result

    async def resolve_attendee(self, name_or_email: str) -> Dict[str, Any]:
        """
        Резолвит строку участника (email или ФИО) в конкретный email.

        Returns:
            {"status": "resolved", "email": ..., "name": ...} либо
            {"status": "not_found", "query": ...} либо
            {"status": "ambiguous", "query": ..., "candidates": [{"name","email"}, ...]}
        """
        entry = name_or_email.strip()
        if '@' in entry:
            return {"status": "resolved", "email": entry, "name": entry}

        override_email = self.get_override(entry)
        if override_email:
            return {"status": "resolved", "email": override_email, "name": entry}

        matches = await self.search_contact(entry)
        unique_emails: Dict[str, str] = {}
        for m in matches:
            unique_emails.setdefault(m["email"], m["name"])

        if not unique_emails:
            return {"status": "not_found", "query": entry}
        if len(unique_emails) > 1:
            candidates = [{"name": n, "email": e} for e, n in unique_emails.items()]
            return {"status": "ambiguous", "query": entry, "candidates": candidates}

        email, name = next(iter(unique_emails.items()))
        return {"status": "resolved", "email": email, "name": name or entry}
