"""
Главный скрипт ночного синка: Bitrix24 (сделки + контакты) -> Mindbox.

Работает параллельно с sync.py (Altcraft) - оба синка активны одновременно,
Altcraft не отключаем (решение автора от 2026-10-13).

Запуск вручную:
    python sync_mindbox.py                # обычный прогон, шлёт данные в Mindbox
    python sync_mindbox.py --dry-run      # тянет из Bitrix и мапит, но не шлёт в Mindbox
    python sync_mindbox.py --limit 100    # ограничить кол-во сделок (для теста маппинга)
"""

import argparse
import logging
import os
import sys
import time
from datetime import datetime, timedelta, timezone

from bitrix_client import BitrixClient
from config import load_bitrix_config, load_mindbox_config
from mapping import (
    _EVENTS_OFFLINE_SPA_ENTITY_TYPE_ID,
    _MANAGERS_OP_CATEGORY_ID,
    created_since,
    deal_to_mindbox_profile,
    is_managers_op_new_lead,
    manager_op_user_ids,
    managers_op_subscription_profile,
    spa_item_to_mindbox_profile,
)
from mindbox_client import MindboxClient

for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    stream=sys.stdout,
)
logger = logging.getLogger("sync_mindbox")

# Выше этой доли ошибок в профилях - считаем прогон реально проваленным
# (не просто "пара битых email", а похоже на системную проблему).
_MAX_ACCEPTABLE_ERROR_RATE = 0.02


def latest_deal_per_contact(deals: list[dict]) -> dict[int, dict]:
    """У одного контакта может быть несколько сделок. Если среди них
    есть хоть одна из воронки "ОП MIGRATE" - берём именно её (среди
    нескольких таких - открытую, а из открытых/закрытых - самую свежую
    по DATE_MODIFY), иначе так же выбираем среди остальных.

    ОП MIGRATE в приоритете не по дате, а всегда - иначе у контактов с
    сделками сразу в двух воронках (ОП MIGRATE + любая другая) выбор
    "последней изменённой" скачет туда-сюда при каждом прогоне синка,
    и подробные bitrix_* поля в Mindbox то заливаются, то должны
    чиститься, но чистки за этим не следует (решение автора от
    2026-10-23, нашли на контакте client@example.com - bitrix_funnel
    менялся по несколько раз в день).

    Внутри одной группы открытая сделка важнее закрытой, и только потом
    смотрим DATE_MODIFY (решение автора 2026-11-12). Иначе старая
    проигранная сделка, которую просто тронули (перевели в «Проиграно»),
    перебивает текущую: так «Континент» (сделка 118359) получил в Mindbox
    дату выдачи теста 25.09 от прошлой сделки 112661 и попал в сегмент
    «выдано демо».

    Логика намеренно продублирована из sync.py (Altcraft) - там этот
    приоритет не нужен (Altcraft не ограничивает поля по воронке), и
    sync_mindbox.py не должен зависеть от sync.py как от модуля."""
    from mapping import _OP_MIGRATE_CATEGORY_ID

    def rank(deal: dict) -> tuple:
        category = str(deal.get("CATEGORY_ID") or "")
        is_migrate = category == _OP_MIGRATE_CATEGORY_ID
        # "Менеджеры ОП" - вторая по приоритету: у неё тоже полный набор полей
        # (2026-11-13), без приоритета поля скакали бы между ней и прочими воронками
        is_managers_op = category == _MANAGERS_OP_CATEGORY_ID
        is_open = deal.get("CLOSED") != "Y"
        return (is_migrate, is_managers_op, is_open, deal.get("DATE_MODIFY") or "")

    result: dict[int, dict] = {}
    for deal in deals:
        if not deal.get("CONTACT_ID"):
            continue
        cid = int(deal["CONTACT_ID"])
        current = result.get(cid)
        if current is None or rank(deal) > rank(current):
            result[cid] = deal
    return result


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

    # Подписка - один раз, только новым (2026-11-19: отписавшихся из письма
    # синк переподписывал каждым прогоном). «Новый» = сделка / регистрация
    # создана за последние SUBSCRIBE_WINDOW_HOURS часов - чуть больше
    # интервала между прогонами (ночной 26, двухчасовой 3), чтобы никого не
    # пропустить. Старым подписку не шлём вовсе - их статус не трогаем.
    window_hours = float(os.environ.get("SUBSCRIBE_WINDOW_HOURS", "26") or 26)
    subscribe_since = datetime.now(timezone.utc) - timedelta(hours=window_hours)
    logger.info("Подписку ставим только созданным после %s (окно %s ч)",
                subscribe_since.isoformat(timespec="minutes"), window_hours)

    logger.info("Тяну сделки из Bitrix24...")
    # Частый прогон (раз в 2 часа): ОП MIGRATE обходим целиком, как раньше
    # (ловит и то, что меняется мимо сделки - время встречи из онлайн-записи),
    # а воронки из SYNC_INCREMENTAL_CATEGORIES ("Менеджеры ОП", ~2,5 тыс.
    # сделок) - только изменённые за SYNC_CHANGED_HOURS часов + все сделки этих
    # контактов в этих воронках (чтобы выбор сделки совпадал с ночным синком).
    # Полный обход "Менеджеров ОП" 12 раз в сутки не влезает в лимит минут
    # GitHub Actions (решение 2026-11-13).
    incremental = [int(x) for x in os.environ.get("SYNC_INCREMENTAL_CATEGORIES", "").split(",") if x.strip()]
    changed_hours = int(os.environ.get("SYNC_CHANGED_HOURS", "3") or 3)
    scope = bitrix_config.category_ids
    full_scope = [c for c in scope if c not in incremental] if (scope and incremental) else scope

    deals = []
    if full_scope or not incremental:
        for deal in bitrix.fetch_deals(category_ids=full_scope):
            deals.append(deal)
            if limit and len(deals) >= limit:
                break
    if incremental:
        since = (datetime.now(timezone.utc) - timedelta(hours=changed_hours)).isoformat(timespec="seconds")
        changed = list(bitrix.fetch_deals(category_ids=incremental, extra_filter={">DATE_MODIFY": since}))
        contact_ids = sorted({int(d["CONTACT_ID"]) for d in changed if d.get("CONTACT_ID")})
        logger.info("Воронки %s: изменено сделок за %s ч: %s, контактов: %s",
                    incremental, changed_hours, len(changed), len(contact_ids))
        for i in range(0, len(contact_ids), 50):
            deals.extend(bitrix.fetch_deals(category_ids=incremental,
                                            extra_filter={"CONTACT_ID": contact_ids[i:i + 50]}))
    logger.info("Сделок получено: %s", len(deals))

    latest_deal_by_contact = latest_deal_per_contact(deals)
    logger.info("Уникальных контактов для подгрузки: %s", len(latest_deal_by_contact))

    contacts_by_id = bitrix.fetch_contacts_by_ids(list(latest_deal_by_contact.keys()))
    logger.info("Контактов получено: %s", len(contacts_by_id))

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
        + [uid for d in latest_deal_by_contact.values() for uid in manager_op_user_ids(d)]
    )
    logger.info("Тяну время встреч из онлайн-записи...")
    booking_starts = bitrix.fetch_booking_starts()
    extras = {
        "maps": extra_maps,
        "companies": companies,
        "manager_names": manager_names,
        "booking_starts": booking_starts,
    }
    logger.info("Компаний получено: %s, имён менеджеров: %s", len(companies), len(manager_names))
    logger.info(
        "Записей онлайн-записи: по сделкам %s, только по контакту %s",
        len(booking_starts["deal"]), len(booking_starts["contact"]),
    )

    # Кого подписывать: у контакта есть сделка, созданная в окне новизны
    # (новый контакт или новое обращение). Остальных - без подписки.
    recent_contacts = {
        int(d["CONTACT_ID"]) for d in deals
        if d.get("CONTACT_ID") and created_since(d.get("DATE_CREATE"), subscribe_since)
    }
    # Тематика "Менеджеры ОП" - по всем сделкам контакта (см. mapping.is_managers_op_new_lead),
    # но тоже только по свежим сделкам: старые сделки в "Новом лиде" раньше
    # переподписывались каждые 2 часа
    managers_op_contacts = {
        int(d["CONTACT_ID"]) for d in deals
        if d.get("CONTACT_ID") and is_managers_op_new_lead(d)
        and created_since(d.get("DATE_CREATE"), subscribe_since)
    }
    logger.info("Новых (с подпиской) контактов: %s из %s", len(recent_contacts), len(latest_deal_by_contact))

    profiles = []
    # Подписка на «Менеджеры ОП» - вторым проходом, после полей (см.
    # mapping.managers_op_subscription_profile): сценарий маркетолога стартует
    # по подписке и сразу смотрит «Источник».
    topic_profiles = []
    skipped_no_contact = 0
    for cid, deal in latest_deal_by_contact.items():
        contact = contacts_by_id.get(cid)
        profile = deal_to_mindbox_profile(
            deal, contact, category_map, stage_map, source_map, hotel_category_map,
            decline_reason_map, lead_invalid_reason_map, extras,
            subscribe=cid in recent_contacts,
        )
        if profile is None:
            skipped_no_contact += 1
            continue
        if cid in managers_op_contacts:
            topic_profiles.append(managers_op_subscription_profile(profile["email"]))
        profiles.append(profile)
    logger.info("Подписываем на тематику «Менеджеры ОП» (вторым проходом): контактов %s", len(topic_profiles))

    logger.info(
        "Готово к отправке профилей: %s (пропущено без email: %s)",
        len(profiles), skipped_no_contact,
    )

    # Офлайн-регистрации на мероприятия - отдельная сущность в Bitrix
    # (смарт-процесс 1074, не сделка), 19+ тысяч записей - тянем только
    # в полном прогоне (не в быстром scoped-прогоне по ОП MIGRATE раз в
    # 2 часа, у которого BITRIX_CATEGORY_IDS всегда задан), иначе эта
    # часть сама по себе будет съедать минуты GitHub Actions каждые 2
    # часа без необходимости (решение автора от 2026-10-27).
    if not bitrix_config.category_ids:
        logger.info("Тяну участников смарт-процесса 'Мероприятия БО' (офлайн-регистрации)...")
        spa_items = []
        spa_select = ["id", "title", "categoryId", "stageId", "contactId", "contactIds",
                      "sourceDescription", "createdTime"]
        for item in bitrix.fetch_spa_items(_EVENTS_OFFLINE_SPA_ENTITY_TYPE_ID, select=spa_select):
            spa_items.append(item)
            if limit and len(spa_items) >= limit:
                break
        logger.info("Записей смарт-процесса получено: %s", len(spa_items))

        spa_contact_ids: set[int] = set()
        for item in spa_items:
            cids = item.get("contactIds") or ([item["contactId"]] if item.get("contactId") else [])
            for cid in cids:
                if cid:
                    spa_contact_ids.add(int(cid))

        spa_contacts_by_id = bitrix.fetch_contacts_by_ids(list(spa_contact_ids))
        logger.info("Контактов смарт-процесса получено: %s", len(spa_contacts_by_id))

        # С новых к старым (id растёт со временем): по каждому email берём
        # самую свежую регистрацию - её мероприятие и ответы анкеты.
        seen_spa_emails: set[str] = set()
        spa_profiles = []
        skipped_spa_no_contact = 0
        with_questionnaire = 0
        for item in sorted(spa_items, key=lambda x: int(x["id"]), reverse=True):
            cids = item.get("contactIds") or ([item["contactId"]] if item.get("contactId") else [])
            contact = spa_contacts_by_id.get(int(cids[0])) if cids else None
            profile = spa_item_to_mindbox_profile(
                contact, item, subscribe=created_since(item.get("createdTime"), subscribe_since))
            if profile is None:
                skipped_spa_no_contact += 1
                continue
            email_key = profile["email"].strip().lower()
            if email_key in seen_spa_emails:
                continue
            seen_spa_emails.add(email_key)
            if profile.get("customFields"):
                with_questionnaire += 1
            spa_profiles.append(profile)
        logger.info("Из них с анкетой сайта (поля + email из анкеты): %s", with_questionnaire)

        logger.info(
            "Готово к отправке профилей из смарт-процесса: %s (пропущено без email: %s)",
            len(spa_profiles), skipped_spa_no_contact,
        )
        profiles.extend(spa_profiles)

    if dry_run:
        logger.info("--dry-run: в Mindbox ничего не отправляю. Пример профиля:")
        if profiles:
            logger.info(profiles[0])
        return 0

    # Mindbox-конфиг спрашиваем только тут, а не в начале функции -
    # чтобы --dry-run работал вообще без настроенного Mindbox.
    mindbox_config = load_mindbox_config()
    mindbox = MindboxClient(
        base_url=mindbox_config.base_url,
        endpoint_id=mindbox_config.endpoint_id,
        secret_key=mindbox_config.secret_key,
        operation=mindbox_config.operation,
    )

    logger.info("Отправляю профили в Mindbox (%s потоков)...", mindbox_config.workers)
    summary = mindbox.import_profiles(profiles, workers=mindbox_config.workers)

    # второй проход - только когда поля у всех уже записаны
    if topic_profiles:
        logger.info("Подписка на «Менеджеры ОП»: отправляю %s...", len(topic_profiles))
        topic_summary = mindbox.import_profiles(topic_profiles, workers=mindbox_config.workers)
        logger.info("Подписка: успешно %s, с ошибкой %s", topic_summary["ok"], topic_summary["failed"])
        summary["failed"] += topic_summary["failed"]
        summary["errors"] += topic_summary["errors"]

    elapsed = time.monotonic() - started_at
    logger.info(
        "Готово за %.1fс. Успешно: %s, с ошибкой: %s",
        elapsed, summary["ok"], summary["failed"],
    )

    if summary["failed"]:
        logger.warning("Примеры ошибок (до 10): %s", summary["errors"][:10])

    # Небольшой процент ошибок - норма (битые email и т.п.). Красным
    # считаем прогон только при подозрительно высокой доле ошибок -
    # похоже на реальный сбой (протухший ключ, недоступный API и т.д.).
    error_rate = summary["failed"] / len(profiles) if profiles else 0
    if error_rate > _MAX_ACCEPTABLE_ERROR_RATE:
        logger.error(
            "Ошибок подозрительно много: %s из %s (%.1f%%) - считаю прогон проваленным",
            summary["failed"], len(profiles), error_rate * 100,
        )
        return 1

    return 0


def main():
    parser = argparse.ArgumentParser(description="Синк сделок Bitrix24 -> профили Mindbox")
    parser.add_argument("--dry-run", action="store_true", help="не отправлять данные в Mindbox")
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
