"""
Хранит список email'ов, которые уже когда-то попадали в наш синк
Bitrix -> Altcraft. Нужен для одной вещи: понять, кого мы видим
впервые (значит, только что создали профиль в Altcraft и надо сразу
подписать на рассылку), а кого просто обновляем в очередной раз
(трогать подписку не надо - вдруг человек сам отписался).

Файл простой: JSON-список email'ов в нижнем регистре, лежит рядом со
скриптом. Не в .env и не в git (см. .gitignore).
"""

import json
from pathlib import Path

STORE_PATH = Path(__file__).parent / "known_emails.json"


def load_known_emails() -> set[str]:
    if not STORE_PATH.exists():
        return set()
    return set(json.loads(STORE_PATH.read_text(encoding="utf-8")))


def save_known_emails(emails: set[str]) -> None:
    STORE_PATH.write_text(
        json.dumps(sorted(emails), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
