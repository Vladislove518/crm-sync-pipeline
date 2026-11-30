"""
Клиент для Mindbox API v3 - отправка профиля клиента через операцию
BitrixCustomerSync (шаг "Клиент - Импортировать", ищет по email,
создаёт или обновляет).

В отличие от Altcraft, у Mindbox в этой операции нет пакетной отправки
"много профилей одним запросом" - один вызов /v3/operations/sync это
один клиент. Поэтому шлём профили по одному, с несколькими потоками
параллельно (иначе ночной прогон на ~8000 контактов растянется на
слишком долго при последовательной отправке).
"""

import logging
import re
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests

logger = logging.getLogger(__name__)

_MAX_RETRIES = 3
_RETRY_DELAY_SEC = 5
_MAX_RATE_LIMIT_WAITS = 8  # до ~3 мин ожидания суммарно на одного клиента

# Значение поля-перечисления в Mindbox - не длиннее 250 символов, иначе
# отклоняется весь клиент (24.11.2026: длинные «Комментарии лида»,
# bitrixleadcomment, ~500 клиентов за прогон). Режем все строки полей.
_MAX_FIELD_LEN = 240

# Ошибки, при которых клиента можно отправить ещё раз без проблемного куска:
# занятый другим клиентом телефон, недопустимые символы в ФИО. Остальные
# данные клиента важнее, чем телефон/ФИО, которые Mindbox всё равно не примет.
_DROPPABLE = {
    "/customer/mobilePhone": ["mobilePhone"],
    "/customer/lastName": ["lastName"],
    "/customer/firstName": ["firstName"],
    "/customer/fullName": ["fullName"],
}


# Невидимые служебные символы (направление текста U+202A–U+202E, U+2066–U+2069,
# нулевой ширины U+200B–U+200F, BOM) - Mindbox отклоняет с ними значение
# перечисления, а с ним и клиента целиком (24.11.2026, bitrixleadcomment).
_INVISIBLE = re.compile("[​-‏‪-‮⁦-⁩﻿]")


def _clean(v):
    if not isinstance(v, str):
        return v
    v = _INVISIBLE.sub("", v)
    return v[:_MAX_FIELD_LEN].rstrip() + "…" if len(v) > _MAX_FIELD_LEN else v


def _cap_fields(profile: dict) -> dict:
    fields = profile.get("customFields")
    if not isinstance(fields, dict):
        return profile
    return {**profile, "customFields": {k: _clean(v) for k, v in fields.items()}}


def _drop_rejected(profile: dict, error_message: str) -> dict | None:
    """Копия профиля без полей, на которые ругнулся Mindbox, или None, если
    убрать нечего (тогда повторять бессмысленно)."""
    drop = [key for marker, keys in _DROPPABLE.items() if marker in error_message for key in keys]
    drop = [k for k in drop if k in profile]
    if not drop:
        return None
    return {k: v for k, v in profile.items() if k not in drop}


class MindboxClient:
    def __init__(self, base_url: str, endpoint_id: str, secret_key: str, operation: str):
        self.base_url = base_url.rstrip("/")
        self.endpoint_id = endpoint_id
        self.secret_key = secret_key
        self.operation = operation
        self._session = requests.Session()

    def _send_one(self, profile: dict) -> tuple[bool, str | None]:
        """Шлёт одного клиента. Возвращает (успех, текст_ошибки_или_None)."""
        url = f"{self.base_url}/v3/operations/sync"
        params = {
            "endpointId": self.endpoint_id,
            "operation": self.operation,
            # Новый transactionId на каждый вызов - мы шлём актуальное
            # состояние сделки, а не повторяем один и тот же запрос
            # (повтор с тем же ID Mindbox просто дедуплицирует).
            "transactionId": str(uuid.uuid4()),
        }
        profile = _cap_fields(profile)
        body = {"customer": profile}
        dropped_once = False
        network_fails = 0   # сетевые сбои - до _MAX_RETRIES
        rate_waits = 0      # «слишком много запросов» - отдельный счётчик

        while True:
            try:
                response = self._session.post(
                    url,
                    params=params,
                    headers={
                        "Authorization": f"SecretKey {self.secret_key}",
                        "Content-Type": "application/json; charset=utf-8",
                    },
                    json=body,
                    timeout=30,
                )
                payload = response.json()
                if payload.get("status") == "Success":
                    return True, None

                # 429 "Too many requests" - это rate-limit Mindbox, а не
                # ошибка данных (найдена на ~40% "ошибок" при 10 потоках).
                # Её нужно повторить с паузой, а не считать окончательным
                # провалом, как обычный ProtocolError по данным клиента.
                if payload.get("httpStatusCode") == 429:
                    # 24.11: 3 попыток по 5 с не хватало (~200 клиентов за полный
                    # прогон) - свой счётчик, пауза растёт: 5, 10, 15… с
                    rate_waits += 1
                    if rate_waits > _MAX_RATE_LIMIT_WAITS:
                        return False, str(payload)
                    time.sleep(_RETRY_DELAY_SEC * rate_waits)
                    continue

                # телефон занят другим клиентом / кривое ФИО - один повтор без них
                if not dropped_once:
                    lighter = _drop_rejected(profile, str(payload.get("errorMessage", "")))
                    if lighter is not None:
                        profile, dropped_once = lighter, True
                        body = {"customer": profile}
                        params["transactionId"] = str(uuid.uuid4())
                        continue

                return False, str(payload)

            except requests.RequestException as exc:
                network_fails += 1
                if network_fails >= _MAX_RETRIES:
                    return False, f"не отправлено после {_MAX_RETRIES} попыток: {exc}"
                time.sleep(_RETRY_DELAY_SEC)

    def import_profiles(self, profiles: list[dict], workers: int = 10) -> dict:
        """Шлёт список профилей (параллельно, в несколько потоков).
        Возвращает сводку: сколько успешно, сколько с ошибкой, и сами
        ошибки (для лога и алерта)."""

        summary = {"ok": 0, "failed": 0, "errors": []}

        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {pool.submit(self._send_one, p): p for p in profiles}
            for future in as_completed(futures):
                ok, error = future.result()
                if ok:
                    summary["ok"] += 1
                else:
                    summary["failed"] += 1
                    email = futures[future].get("email", "?")
                    summary["errors"].append(f"{email}: {error}")

        return summary
