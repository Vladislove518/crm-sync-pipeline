"""
Настройки. Все секреты берём из переменных окружения (.env),
чтобы токены не попадали в git и не светились в коде.

Bitrix и Altcraft настройки разделены на два отдельных конфига:
export.py (пока просто выгрузка) спрашивает только BitrixConfig,
и не падает из-за того, что Altcraft ещё не настроен.
sync.py (когда дойдём до интеграции с Altcraft) будет спрашивать оба.
"""

import os
from dataclasses import dataclass

from dotenv import load_dotenv

# Подхватываем .env из той же папки, если он есть
load_dotenv()


def _required(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise RuntimeError(
            f"Не задана переменная окружения {name}. "
            f"Добавь её в .env (см. .env.example)."
        )
    return value


@dataclass(frozen=True)
class BitrixConfig:
    # Входящий вебхук вида: https://ваш-домен.bitrix24.ru/rest/1/xxxxxxxxxxxxxxxx/
    webhook_url: str

    # ID воронок (категорий) сделок, которые синкаем.
    # Если None - берём сделки из всех воронок.
    category_ids: list[int] | None


@dataclass(frozen=True)
class AltcraftConfig:
    base_url: str  # например https://your-instance.altcraft.com
    token: str
    db_id: int
    batch_size: int = 2000  # лимит платформы - 10 000 профилей / 10 мб за запрос
    mailing_resource_id: int = 10  # ресурс "mailing" - на него подписываем новых


def load_bitrix_config() -> BitrixConfig:
    category_ids_raw = os.environ.get("BITRIX_CATEGORY_IDS", "").strip()
    category_ids = (
        [int(x) for x in category_ids_raw.split(",") if x.strip()]
        if category_ids_raw
        else None
    )
    return BitrixConfig(
        webhook_url=_required("BITRIX_WEBHOOK_URL").rstrip("/") + "/",
        category_ids=category_ids,
    )


def load_altcraft_config() -> AltcraftConfig:
    return AltcraftConfig(
        base_url=_required("ALTCRAFT_BASE_URL").rstrip("/"),
        token=_required("ALTCRAFT_TOKEN"),
        db_id=int(_required("ALTCRAFT_DB_ID")),
        batch_size=int(os.environ.get("ALTCRAFT_BATCH_SIZE", "2000")),
        mailing_resource_id=int(os.environ.get("ALTCRAFT_MAILING_RESOURCE_ID", "10")),
    )


@dataclass(frozen=True)
class MindboxConfig:
    # У этого аккаунта свой выделенный домен API (не публичный api.mindbox.ru,
    # найден через поддержку Mindbox) - см. .env.example.
    base_url: str
    endpoint_id: str  # Системное имя точки интеграции, например company.Custom
    secret_key: str
    operation: str = "BitrixCustomerSync"
    # В Mindbox (в отличие от Altcraft) нет пакетной отправки "много
    # профилей одним запросом" - шлём по одному, с несколькими потоками
    # параллельно, иначе ночной прогон на ~8000 контактов займёт слишком
    # много времени.
    workers: int = 5


def load_mindbox_config() -> MindboxConfig:
    return MindboxConfig(
        base_url=_required("MINDBOX_BASE_URL").rstrip("/"),
        endpoint_id=_required("MINDBOX_ENDPOINT_ID"),
        secret_key=_required("MINDBOX_SECRET_KEY"),
        operation=os.environ.get("MINDBOX_OPERATION", "BitrixCustomerSync"),
        workers=int(os.environ.get("MINDBOX_WORKERS", "5")),
    )
