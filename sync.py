"""
Главный скрипт ночного синка: Bitrix24 (сделки + контакты) -> Altcraft.

Запуск вручную:
    python sync.py                # обычный прогон, шлёт данные в Altcraft
    python sync.py --dry-run      # тянет из Bitrix и мапит, но не шлёт в Altcraft
    python sync.py --limit 100    # ограничить кол-во сделок (для теста маппинга)

Запуск по расписанию (крон, ночь по МСК):
    0 2 * * * cd /path/to/sync-bitrix-altcraft && /path/to/venv/bin/python sync.py >> sync.log 2>&1
"""

import argparse
import logging
import os
import sys
import time

from altcraft_client import AltcraftClient
from bitrix_client import BitrixClient
from config import load_altcraft_config, load_bitrix_config
from known_emails_store import load_known_emails, save_known_emails
from mapping import deal_to_altcraft_profile

# См. комментарий в export.py - logging по умолчанию пишет в stderr,
# и на Windows-консоли это может превращаться в кракозябры, если не
# переключить кодировку явно.
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    stream=sys.stdout,
)
logger = logging.getLogger("sync")

# Выше этой доли ошибок в профилях - считаем прогон реально проваленным
# (не просто "пара битых email", а похоже на системную проблему).
_MAX_ACCEPTABLE_ERROR_RATE = 0.02


def latest_deal_per_contact(deals: list[dict]) -> dict[int, dict]:
    """У одного контакта может быть несколько сделок (повторные продажи,
    разные воронки). Если отправить их все разом под одним email в одном
    batch-запросе - неизвестно и не проверено, какая из них "победит" в
    Altcraft. Поэтому берём только самую свежую (по DATE_MODIFY) сделку
    на контакт - ровно так же, как это уже сделано в разовых скриптах
    run_update_matched.py / run_add_missing.py."""
    result: dict[int, dict] = {}
    for deal in deals:
        if not deal.get("CONTACT_ID"):
            continue
        cid = int(deal["CONTACT_ID"])
        current = result.get(cid)
        if current is None or deal["DATE_MODIFY"] > current["DATE_MODIFY"]:
            result[cid] = deal
    return result


def mark_new_subscribers(
    profiles: list[dict], known_emails: set[str], mailing_resource_id: int
) -> int:
    """Тем профилям, чей email мы видим впервые (нет в known_emails),
    добавляет подписку на рассылку - иначе письмо потом физически
    некуда слать (сценарии автоматизации на подписку не влияют, это
    отдельная вещь). Тех, кого уже видели раньше, не трогаем - если
    человек сам отписался, мы не должны его переподписывать заново
    каждую ночь.

    Меняет profiles на месте, возвращает сколько профилей пометил
    как новых (для лога)."""

    new_count = 0
    for profile in profiles:
        email = (profile.get("email") or "").strip().lower()
        if not email or email in known_emails:
            continue
        profile["subscriptions"] = [{
            "resource_id": mailing_resource_id,
            "channel": "email",
            "email": email,
            "status": "subscribed",
        }]
        new_count += 1
    return new_count


def run(dry_run: bool = False, limit: int | None = None) -> int:
    started_at = time.monotonic()
    bitrix_config = load_bitrix_config()

    bitrix = BitrixClient(bitrix_config.webhook_url)

    logger.info("Тяну актуальные названия воронок/стадий/источников...")
    category_map, stage_map = bitrix.fetch_category_and_stage_maps()
    source_map = bitrix.fetch_source_map()
    hotel_category_map = bitrix.fetch_hotel_category_map()
    decline_reason_map = bitrix.fetch_decline_reason_map()
    lead_invalid_reason_map = bitrix.fetch_lead_invalid_reason_map()

    logger.info("Тяну сделки из Bitrix24...")
    deals = []
    for deal in bitrix.fetch_deals(category_ids=bitrix_config.category_ids):
        deals.append(deal)
        if limit and len(deals) >= limit:
            break
    logger.info("Сделок получено: %s", len(deals))

    latest_deal_by_contact = latest_deal_per_contact(deals)
    logger.info("Уникальных контактов для подгрузки: %s", len(latest_deal_by_contact))

    contacts_by_id = bitrix.fetch_contacts_by_ids(list(latest_deal_by_contact.keys()))
    logger.info("Контактов получено: %s", len(contacts_by_id))

    # Данные для расширенной модели (название отеля, PMS, менеджер и т.д.):
    # справочники, компании (только те, что реально нужны) и имена менеджеров.
    extra_maps = bitrix.fetch_extra_maps()
    company_ids = {
        int(cid)
        for cid in (
            [d.get("COMPANY_ID") for d in latest_deal_by_contact.values()]
            + [c.get("company_id") for c in contacts_by_id.values()]
        )
        if cid and str(cid).isdigit() and int(cid) > 0
    }
    companies = bitrix.fetch_company_info(sorted(company_ids))
    manager_names = bitrix.fetch_user_names(
        [d.get("ASSIGNED_BY_ID") for d in latest_deal_by_contact.values()]
    )
    extras = {"maps": extra_maps, "companies": companies, "manager_names": manager_names}
    logger.info("Компаний получено: %s, имён менеджеров: %s", len(companies), len(manager_names))

    profiles = []
    skipped_no_contact = 0
    for cid, deal in latest_deal_by_contact.items():
        contact = contacts_by_id.get(cid)
        profile = deal_to_altcraft_profile(
            deal, contact, category_map, stage_map, source_map, hotel_category_map,
            decline_reason_map, lead_invalid_reason_map, extras,
        )
        if profile is None:
            skipped_no_contact += 1
            continue
        profiles.append(profile)

    logger.info(
        "Готово к отправке профилей: %s (пропущено без email: %s)",
        len(profiles), skipped_no_contact,
    )

    if dry_run:
        logger.info("--dry-run: в Altcraft ничего не отправляю. Пример профиля:")
        if profiles:
            logger.info(profiles[0])
        return 0

    # Altcraft-конфиг спрашиваем только тут, а не в начале функции -
    # чтобы --dry-run работал вообще без настроенного Altcraft.
    altcraft_config = load_altcraft_config()

    # Подписка новых email'ов - только по явному флагу SUBSCRIBE_NEW_EMAILS=1.
    # Логика опирается на локальный known_emails.json (в .gitignore). На
    # GitHub Actions этого файла нет -> каждую ночь все email'ы сочли бы
    # "новыми" и переподписали бы даже тех, кто отписался. Поэтому по
    # умолчанию выключено; включать только там, где known_emails.json живёт
    # постоянно (локальная машина / сервер).
    subscribe_new = os.environ.get("SUBSCRIBE_NEW_EMAILS", "").strip().lower() in ("1", "true", "yes")
    known_emails: set[str] = set()
    if subscribe_new:
        known_emails = load_known_emails()
        new_count = mark_new_subscribers(profiles, known_emails, altcraft_config.mailing_resource_id)
        logger.info(
            "Новых email'ов (ставим подписку на рассылку): %s из %s",
            new_count, len(profiles),
        )
    else:
        logger.info("Подписка новых email'ов отключена (SUBSCRIBE_NEW_EMAILS не задан) - обновляю только поля")

    altcraft = AltcraftClient(
        base_url=altcraft_config.base_url,
        token=altcraft_config.token,
        db_id=altcraft_config.db_id,
    )

    logger.info("Отправляю профили в Altcraft (пачками по %s)...", altcraft_config.batch_size)
    # Специально matching="email", а не "email_phone" (хоть последний и
    # используется в AltcraftClient по умолчанию для разовых ручных
    # прогонов). Ночью это работает без присмотра человека - если разрешить
    # сопоставление по телефону, есть риск случайно приписать данные одной
    # сделки к чужому профилю с другим email, но тем же телефоном (ровно
    # такой случай - 99 контактов - разбирали руками, автоматически такое
    # трогать нельзя).
    summary = altcraft.import_profiles(profiles, matching="email")

    # Запоминаем все email'ы из этого прогона как "уже виденные" - чтобы
    # завтра их не сочли новыми и не полезли переподписывать повторно.
    # Делаем это даже если у части были ошибки - редкий битый email не
    # стоит того, чтобы усложнять логику ради него.
    if subscribe_new:
        known_emails.update(p["email"].strip().lower() for p in profiles if p.get("email"))
        save_known_emails(known_emails)

    elapsed = time.monotonic() - started_at
    logger.info(
        "Готово за %.1fс. Успешно: %s, с ошибкой: %s",
        elapsed, summary["ok"], summary["failed"],
    )

    if summary["failed"]:
        logger.warning("Примеры ошибок (до 10): %s", summary["errors"][:10])

    # Небольшой процент ошибок - это норма (битые email, дубли в самом
    # Altcraft и т.п.), они были и будут всегда, это не поломка синка.
    # Красным (не-нулевой код возврата) считаем прогон, только если ошибок
    # подозрительно много - это уже похоже на реальный сбой (сломанный
    # токен, недоступный API и т.д.), а не на грязные данные.
    error_rate = summary["failed"] / len(profiles) if profiles else 0
    if error_rate > _MAX_ACCEPTABLE_ERROR_RATE:
        logger.error(
            "Ошибок подозрительно много: %s из %s (%.1f%%) - считаю прогон проваленным",
            summary["failed"], len(profiles), error_rate * 100,
        )
        return 1

    return 0


def main():
    parser = argparse.ArgumentParser(description="Синк сделок Bitrix24 -> профили Altcraft")
    parser.add_argument("--dry-run", action="store_true", help="не отправлять данные в Altcraft")
    parser.add_argument("--limit", type=int, default=None, help="ограничить число сделок (для теста)")
    args = parser.parse_args()

    try:
        exit_code = run(dry_run=args.dry_run, limit=args.limit)
    except Exception:
        logger.exception("Синк упал с ошибкой")
        exit_code = 2

    sys.exit(exit_code)


if __name__ == "__main__":
    main()
