"""
Просто выгрузка. Без Altcraft.

Раз в сутки: забираем все сделки из Bitrix24 + email/телефон их контактов,
сохраняем в один CSV-файл (перезаписывая предыдущий). Это и есть
"регулярная выгрузка, обновляющая информацию по всем сделкам" - каждую
ночь список собирается заново с нуля, поэтому он всегда актуален
на момент запуска.

Запуск:
    python export.py                     # обычный прогон
    python export.py --limit 50           # для проверки, что вообще работает
    python export.py --out my_export.csv  # своё имя файла
"""

import argparse
import csv
import logging
import sys
from datetime import datetime

from bitrix_client import BitrixClient
from config import load_bitrix_config

# На Windows консоль иногда открывает поток не в UTF-8, и русский текст
# в логах превращается в кракозябры. logging по умолчанию пишет в stderr
# (не в stdout!) - переключаем оба, чтобы не наткнуться на это ещё раз.
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    stream=sys.stdout,  # явно stdout, а не дефолтный stderr
)
logger = logging.getLogger("export")

# Какие колонки будут в итоговом CSV-файле
CSV_COLUMNS = [
    "deal_id",
    "title",
    "stage_id",
    "category_id",
    "opportunity",
    "currency",
    "closed",
    "date_create",
    "date_modify",
    "contact_id",
    "email",
    "phone",
    "contact_name",
    "contact_last_name",
]


def run(out_path: str, limit: int | None = None) -> int:
    config = load_bitrix_config()
    bitrix = BitrixClient(config.webhook_url)

    logger.info("Тяну сделки из Bitrix24...")
    deals = []
    for deal in bitrix.fetch_deals(category_ids=config.category_ids):
        deals.append(deal)
        if limit and len(deals) >= limit:
            break
    logger.info("Сделок получено: %s", len(deals))

    contact_ids = [int(d["CONTACT_ID"]) for d in deals if d.get("CONTACT_ID")]
    logger.info("Тяну контакты (email/телефон)...")
    contacts_by_id = bitrix.fetch_contacts_by_ids(contact_ids)
    logger.info("Контактов получено: %s", len(contacts_by_id))

    logger.info("Пишу файл %s...", out_path)
    with open(out_path, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_COLUMNS)
        writer.writeheader()

        for deal in deals:
            contact = None
            if deal.get("CONTACT_ID"):
                contact = contacts_by_id.get(int(deal["CONTACT_ID"]))

            writer.writerow({
                "deal_id": deal.get("ID"),
                "title": deal.get("TITLE"),
                "stage_id": deal.get("STAGE_ID"),
                "category_id": deal.get("CATEGORY_ID"),
                "opportunity": deal.get("OPPORTUNITY"),
                "currency": deal.get("CURRENCY_ID"),
                "closed": deal.get("CLOSED"),
                "date_create": deal.get("DATE_CREATE"),
                "date_modify": deal.get("DATE_MODIFY"),
                "contact_id": deal.get("CONTACT_ID"),
                "email": contact["email"] if contact else "",
                "phone": contact["phone"] if contact else "",
                "contact_name": contact["name"] if contact else "",
                "contact_last_name": contact["last_name"] if contact else "",
            })

    logger.info("Готово. Файл: %s, строк: %s", out_path, len(deals))
    return 0


def main():
    parser = argparse.ArgumentParser(description="Выгрузка всех сделок Bitrix24 в CSV")
    parser.add_argument(
        "--out",
        default=None,
        help="Имя выходного файла (по умолчанию export_ГГГГ-ММ-ДД.csv)",
    )
    parser.add_argument("--limit", type=int, default=None, help="ограничить число сделок (для теста)")
    args = parser.parse_args()

    out_path = args.out or f"export_{datetime.now():%Y-%m-%d}.csv"

    try:
        exit_code = run(out_path=out_path, limit=args.limit)
    except Exception:
        logger.exception("Выгрузка упала с ошибкой")
        exit_code = 2

    sys.exit(exit_code)


if __name__ == "__main__":
    main()
