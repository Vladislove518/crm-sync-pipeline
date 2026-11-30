"""
Клиент для Altcraft API - отправка пачек профилей в /profiles/import_batch.

Почему именно import_batch, а не add_batch:
add_batch только добавляет новых и не трогает существующих, а нам нужно
и добавлять новых отельеров, и обновлять уже существующих (полная
актуализация базы раз в сутки) - это и есть import_batch.

Лимит платформы - не больше 10 000 профилей и не больше 10 мб в одном
запросе, поэтому здесь пачки режутся по обоим лимитам сразу.
"""

import json
import logging
import time

import requests

logger = logging.getLogger(__name__)

_MAX_PROFILES_PER_REQUEST = 10_000
_MAX_BYTES_PER_REQUEST = 9_500_000  # берём с запасом от лимита в 10 мб
_MAX_RETRIES = 3
_RETRY_DELAY_SEC = 5


class AltcraftClient:
    def __init__(self, base_url: str, token: str, db_id: int):
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.db_id = db_id
        self._session = requests.Session()

    def import_profiles(self, profiles: list[dict], matching: str = "email_phone") -> dict:
        """Отправляет список профилей в Altcraft, сам разбивая его на
        безопасные по размеру пачки. Возвращает сводку: сколько успешно,
        сколько с ошибкой, и сами ошибки - для лога и алерта, если что-то
        пошло не так."""

        summary = {"ok": 0, "failed": 0, "errors": []}

        for batch in _chunk_by_size(profiles, _MAX_PROFILES_PER_REQUEST, _MAX_BYTES_PER_REQUEST):
            batch_result = self._send_batch(batch, matching)
            summary["ok"] += batch_result["ok"]
            summary["failed"] += batch_result["failed"]
            summary["errors"].extend(batch_result["errors"])

        return summary

    def _send_batch(self, batch: list[dict], matching: str) -> dict:
        url = f"{self.base_url}/api/v1.1/profiles/import_batch"
        body = {
            "db_id": self.db_id,
            "matching": matching,
            "skip_invalid_subscriptions": True,
            # Импорт из Битрикса - это синхронизация данных, а не подписка
            # на рассылку. Без этого флага новые профили автоматически
            # попадут в велком-цепочку и другие сценарии, привязанные
            # к добавлению в базу - этого быть не должно.
            "skip_triggers": True,
            "data": batch,
        }

        for attempt in range(1, _MAX_RETRIES + 1):
            try:
                response = self._session.post(
                    url,
                    headers={"Authorization": f"Bearer {self.token}"},
                    json=body,
                    timeout=60,
                )
                response.raise_for_status()
                payload = response.json()
                return _summarize_batch_response(payload)

            except requests.RequestException as exc:
                logger.warning(
                    "Altcraft: ошибка отправки пачки из %s профилей (попытка %s/%s): %s",
                    len(batch), attempt, _MAX_RETRIES, exc,
                )
                if attempt == _MAX_RETRIES:
                    return {
                        "ok": 0,
                        "failed": len(batch),
                        "errors": [f"Пачка не отправлена после {_MAX_RETRIES} попыток: {exc}"],
                    }
                time.sleep(_RETRY_DELAY_SEC)

        # сюда не дойдём, но для типизации
        return {"ok": 0, "failed": len(batch), "errors": ["unreachable"]}


def _summarize_batch_response(payload: dict) -> dict:
    """Altcraft возвращает {"error": 0, "result": [{"error":0,...}, ...]} -
    по одному статусу на каждый профиль в пачке. Разбираем на ok/failed."""

    if payload.get("error"):
        # Ошибка на уровне всего запроса (например, неверный db_id/токен)
        return {
            "ok": 0,
            "failed": 0,
            "errors": [f"Altcraft вернул ошибку запроса: {payload}"],
        }

    ok = 0
    failed = 0
    errors = []
    for item in payload.get("result", []):
        if item.get("error"):
            failed += 1
            errors.append(item.get("error_text", str(item)))
        else:
            ok += 1

    return {"ok": ok, "failed": failed, "errors": errors}


def _chunk_by_size(items: list[dict], max_count: int, max_bytes: int):
    """Режет список профилей на пачки так, чтобы не превысить ни лимит
    по количеству, ни лимит по размеру JSON в байтах."""

    batch: list[dict] = []
    batch_bytes = 2  # учитываем обрамляющие []

    for item in items:
        item_bytes = len(json.dumps(item, ensure_ascii=False).encode("utf-8"))

        would_exceed_count = len(batch) + 1 > max_count
        would_exceed_size = batch_bytes + item_bytes > max_bytes

        if batch and (would_exceed_count or would_exceed_size):
            yield batch
            batch = []
            batch_bytes = 2

        batch.append(item)
        batch_bytes += item_bytes + 1  # запятая-разделитель

    if batch:
        yield batch
