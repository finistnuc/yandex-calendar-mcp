"""
Клиент Yandex Telemost API для создания уникальных ссылок на видеовстречи.

Отдельный OAuth-токен (не пароль приложения, которым работают CalDAV/CardDAV) -
для его получения нужно зарегистрировать OAuth-приложение в Яндекс OAuth с правом
"telemost-api:conferences.create" (см. README). Формат запроса подтверждён по
официальной документации: https://yandex.ru/dev/telemost/doc/ru/conference-create
"""

from typing import Any, Dict, Optional
import httpx

TELEMOST_API_URL = "https://cloud-api.yandex.net/v1/telemost-api/conferences"


class TelemostClient:
    def __init__(self, oauth_token: Optional[str] = None):
        self.oauth_token = oauth_token

    async def create_conference(self) -> Dict[str, Any]:
        """
        Создать новую видеовстречу через Telemost API.

        Returns:
            Dict[str, Any]: {"success": True, "id": ..., "join_url": ...} либо
                {"success": False, "error_code": "TELEMOST_NOT_CONFIGURED"|"TELEMOST_API_ERROR",
                 "error": ...}
        """
        if not self.oauth_token:
            return {
                "success": False,
                "error_code": "TELEMOST_NOT_CONFIGURED",
                "error": "TELEMOST_OAUTH_TOKEN не задан в .env - ссылка на созвон не может "
                         "быть создана автоматически. См. README для инструкции по получению токена."
            }

        headers = {
            "Authorization": f"OAuth {self.oauth_token}",
            "Content-Type": "application/json",
        }

        try:
            async with httpx.AsyncClient(timeout=15) as client:
                response = await client.post(TELEMOST_API_URL, json={}, headers=headers)
        except Exception as e:
            return {
                "success": False, "error_code": "TELEMOST_API_ERROR",
                "error": f"Ошибка запроса к Telemost API: {str(e)}"
            }

        if response.status_code != 201:
            return {
                "success": False, "error_code": "TELEMOST_API_ERROR",
                "error": f"Telemost API вернул {response.status_code}: {response.text[:300]}",
                "status_code": response.status_code
            }

        data = response.json()
        return {"success": True, "id": data.get("id"), "join_url": data.get("join_url")}
