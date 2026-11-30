"""
Превращает сырую пару (сделка, контакт) из Bitrix в профиль для Altcraft.

Формат: Altcraft ждёт плоскую структуру - все поля (включая
кастомные) лежат прямо на верхнем уровне объекта "data", без обёрток
вида "email_data"/"custom_fields".

Кастомные поля нельзя создать через API - их заводят вручную в
интерфейсе Altcraft (Настройки базы -> Добавить поле). Прежде чем
использовать код поля здесь, он должен уже существовать в базе,
иначе Altcraft ответит "Field does not exist in the database".

Названия воронок/стадий/источников (category_map/stage_map/source_map)
сюда приходят параметром, а не хранятся в файле - их тянут живьём из
Bitrix перед стартом синка (см. bitrix_client.fetch_category_and_stage_maps
и fetch_source_map), чтобы новая стадия в Bitrix не превращалась в сырой
код вроде "C31:UC_DA6ZCW" из-за устаревшего локального файла.
"""

from datetime import datetime, timezone
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from spa_questionnaire import registration_custom_fields, registration_email

# Воронка "ОП MIGRATE" в Bitrix (id, не название - не ломается при
# переименовании). Только её сделкам принадлежат все подробные поля
# (название сделки, категория отеля, дата встречи и т.д.) - у сделок
# из любых других воронок эти поля не имеют смысла (решение автора
# от 2026-10-20), для Mindbox шлём только воронку и стадию.
_OP_MIGRATE_CATEGORY_ID = "85"

# Тематики рассылки в Mindbox (внешние идентификаторы, Данные -> Тематики) -
# на обе подписываем всех при синке из Bitrix (решение автора от 2026-10-21).
# Формат подтверждён тестовым вызовом API: topic - просто строка с внешним
# идентификатором тематики, не объект.
_MINDBOX_SUBSCRIPTION_TOPICS = ["magazine", "sales_funnel1"]

# Воронка "Маркетинг" - сюда попадают регистрации на онлайн-мероприятия
# (офлайн-регистрации уходят в смарт-процесс "Регистрации", 1074, его
# этот синк не читает).
# Сделки этой воронки дополнительно подписываем на тематику "events_online".
_MARKETING_CATEGORY_ID = "91"
_EVENTS_ONLINE_TOPIC = "events_online"

# Офлайн-регистрации на мероприятия - смарт-процесс (SPA) 1074
# "Мероприятия", отдельная от сделок сущность в Bitrix, читается
# своим кодом (fetch_spa_items и т.д. в bitrix_client.py), не через
# deal_to_mindbox_profile. Подписываем
# всех из любой категории этого смарт-процесса (их 20 - по городам,
# плюс общие), только подписка на тематику, bitrix_funnel/bitrix_stage
# не трогаем - у контакта могла быть сделка с другими значениями этих
# же полей, незачем их перезатирать записью из смарт-процесса.
_EVENTS_OFFLINE_SPA_ENTITY_TYPE_ID = 1074
_EVENTS_OFFLINE_TOPIC = "events_offline"

# Воронка маркетолога "Менеджеры ОП" (задача менеджера 2026-11-11):
# - всех, кто появляется на стадии "Новый лид", подписываем на тематику
#   "Менеджеры ОП" (sales_funnel2, тематику менеджер создал сам);
# - кроме воронки/стадии шлём должность и возражения (список).
# Подписка считается по всем сделкам контакта (sync_mindbox.run), а не по
# одной выбранной: у контакта может быть ещё и сделка ОП MIGRATE, которая
# при выборе приоритетнее. "Появился в Новом лиде" = сделка воронки сейчас
# на стадии NEW или создана с даты запуска (успела уйти дальше между
# ночными прогонами - через NEW проходят все).
_MANAGERS_OP_CATEGORY_ID = "93"
_MANAGERS_OP_NEW_STAGE = "C93:NEW"
_MANAGERS_OP_TOPIC = "sales_funnel2"
_MANAGERS_OP_SUBSCRIBE_FROM = "2026-11-12"


def is_managers_op_new_lead(deal: dict) -> bool:
    """Сделка воронки "Менеджеры ОП", которая сейчас в "Новом лиде" или
    создана с даты запуска подписки (значит, через "Новый лид" прошла)."""
    if str(deal.get("CATEGORY_ID") or "") != _MANAGERS_OP_CATEGORY_ID:
        return False
    return deal.get("STAGE_ID") == _MANAGERS_OP_NEW_STAGE or (deal.get("DATE_CREATE") or "")[:10] >= _MANAGERS_OP_SUBSCRIBE_FROM


def managers_op_subscription_profile(email: str) -> dict:
    """Отдельный запрос «подписать на Менеджеры ОП» - шлётся после профиля
    с полями, а не в одном запросе с ними (2026-11-16, сценарий маркетолога):
    сценарий стартует по подписке и сразу проверяет «Источник», и клиенты
    с правильным источником в Битриксе (client@example.com, сделка 6267)
    уходили в ветку «нет» - подписка оказывалась раньше полей. Повторная
    подписка уже подписанного ничего не перезапускает."""
    return {
        "email": email,
        "subscriptions": [{"pointOfContact": "Email", "topic": _MANAGERS_OP_TOPIC, "isSubscribed": True}],
    }


def created_since(created: str | None, since_utc: datetime | None) -> bool:
    """Создано ли (DATE_CREATE / createdTime Битрикса, ISO с поясом) не раньше
    since_utc. since_utc=None - проверка выключена (считаем «новым»)."""
    if since_utc is None:
        return True
    try:
        return datetime.fromisoformat(created or "").astimezone(timezone.utc) >= since_utc
    except ValueError:
        return False


def spa_item_to_mindbox_profile(contact: dict | None, item: dict | None = None,
                                subscribe: bool = True) -> dict | None:
    """Профиль регистрации на офлайн-мероприятие (смарт-процесс 1074).

    С 2026-11-18: если в записи есть анкета с сайта («Дополнительно об
    источнике», см. spa_questionnaire.py) - шлём email из анкеты (контакт в
    Битриксе часто старый, найденный по телефону, без этого email) и
    раскладываем ответы по полям. Нет анкеты - как раньше: email контакта и
    только подписка. Возвращает None, если email взять неоткуда."""
    item = item or {}
    email = registration_email(item) or (contact or {}).get("email")
    if not email:
        return None

    profile = {"email": email}
    # подписка - только для свежей регистрации (см. deal_to_mindbox_profile)
    if subscribe:
        profile["subscriptions"] = [
            {"pointOfContact": "Email", "isSubscribed": True},
            {"pointOfContact": "Email", "topic": _EVENTS_OFFLINE_TOPIC, "isSubscribed": True},
        ]
    custom_fields = registration_custom_fields(item)
    if custom_fields:
        profile["customFields"] = custom_fields
    return profile


def _normalize_phone(raw: str | None) -> str | None:
    """Приводит номер к формату +7XXXXXXXXXX. В реальных данных Битрикса
    встречаются: мусорные символы (#, пробелы, скобки), опечатка "+8"
    вместо "+7"/"8" (номер вводили с восьмёрки по привычке и добавили
    плюс), номер без кода страны (10 цифр). Если после очистки не
    получается ровно 11 цифр, начинающихся на 7/8 - считаем номер
    безнадёжно битым и возвращаем None (лучше не отправлять телефон
    вообще, чем упасть с ошибкой валидации и не обновить остальные поля)."""
    if not raw:
        return None

    digits = "".join(ch for ch in raw if ch.isdigit())

    if len(digits) == 10 and digits[0] == "9":
        # 10 цифр и начинается на 9 - похоже на мобильный без кода страны.
        digits = "7" + digits
    elif len(digits) == 11 and digits[0] == "8":
        digits = "7" + digits[1:]

    if len(digits) != 11 or digits[0] != "7":
        return None

    return "+" + digits


def _to_altcraft_date(raw: str | None) -> str:
    """Bitrix отдаёт дату в ISO (2026-02-19T10:00:06+03:00), а поле типа
    "Дата" в Altcraft у нас заведено в формате %d-%m-%Y - конвертируем,
    иначе Altcraft либо отклонит значение, либо перепутает день с месяцем."""
    if not raw:
        return ""
    try:
        return datetime.fromisoformat(raw).strftime("%d-%m-%Y")
    except ValueError:
        return ""


def _to_altcraft_datetime(raw: str | None) -> str:
    """Как _to_altcraft_date, но сохраняет и время - нужно для полей вида
    "Дата и время онлайн встречи", где важен не только день. Поле в
    Altcraft под это заведено типом "Строка" (не "Дата" - тот тип у нас
    хранит только день, без времени)."""
    if not raw:
        return ""
    try:
        return datetime.fromisoformat(raw).strftime("%d-%m-%Y %H:%M")
    except ValueError:
        return ""


def _meeting_tier(raw: str | None) -> int | None:
    """Переводит дату встречи в "тир" давности (1-4) - число, а не сырую
    дату, потому что bitrix_meeting_datetime в Altcraft хранится как
    Строка (специально, чтобы не терять время), а по строке Altcraft не
    умеет фильтровать "давность" в сегментах. Число сравнивать легко:
    условие вроде "тир = 3" или "тир > 1" работает из коробки.

    Границы - как обсуждали с Катей: 1 - обновлено < 2 недель назад,
    2 - от 2 недель до 2 месяцев, 3 - от 2 до 4 месяцев, 4 - старше
    4 месяцев. Месяц здесь = 30 дней (то же приближение, что и в
    split_cohorts.py для "меньше 4 месяцев").

    Если даты встречи нет вообще - возвращаем None (поле просто не
    попадёт в профиль), а не тир 4: "давно" и "никогда не было" - это
    разные вещи, путать их нельзя."""
    if not raw:
        return None
    try:
        meeting_dt = datetime.fromisoformat(raw)
    except ValueError:
        return None

    now = datetime.now(meeting_dt.tzinfo)
    days_since = (now - meeting_dt).days

    if days_since < 14:
        return 1
    elif days_since < 60:
        return 2
    elif days_since < 120:
        return 3
    else:
        return 4


# Длинные тексты (возражения) режем: в Altcraft это поле-строка, а в CRM
# туда могут вставить хоть простыню переписки.
_MAX_TEXT_LEN = 500


def _clean_stage_name(name: str) -> str:
    """Чистит артефакты в названиях (невидимый U+2060, двойные пробелы,
    пробелы по краям) - иначе в Altcraft один и тот же этап живёт в двух
    "разных" вариантах и сегменты по названию ломаются."""
    return " ".join(name.replace("⁠", "").replace("​", "").split())


def _enum_name(raw, mapping: dict[str, str]) -> str:
    """ID варианта списка -> текст. Нет в справочнике - отдаём сырое
    значение (как и для стадий), пустое -> пустая строка."""
    if raw in (None, "", False, "0"):
        return ""
    key = str(raw)
    return mapping.get(key, key)


def _extra_fields(deal: dict, contact: dict, extras: dict) -> dict:
    """Поля расширенной модели данных (отель, PMS, продукты, лпр, менеджер...).
    Источники идут по приоритету: сделка -> контакт -> компания. Если ничего
    не нашли - пустая строка (так мы затираем устаревшее значение в
    Altcraft, если в CRM поле очистили)."""
    maps = extras.get("maps", {})
    companies = extras.get("companies", {})
    manager_names = extras.get("manager_names", {})

    company_id = deal.get("COMPANY_ID") or contact.get("company_id") or ""
    company = companies.get(int(company_id)) if str(company_id).isdigit() and company_id != "0" else None
    company = company or {}

    hotel_name = (
        (deal.get("UF_CRM_688A22AE671E1") or "").strip()
        or (contact.get("hotel_name") or "").strip()
        or (company.get("hotel_name") or "").strip()
    )

    # Тип объекта: основной источник - crm_status "Тип объекта сделка",
    # запасной - обычный список "Тип объекта".
    hotel_type = _enum_name(deal.get("UF_CRM_1756470226"), maps.get("hotel_type_status", {})) or _enum_name(
        deal.get("UF_CRM_1756378867708"), maps.get("hotel_type_enum", {})
    )

    # Регион: адресное поле приходит как "Сочи Краснодарский край, Россия|;|70605" -
    # нужен только текст до первого "|".
    region_raw = deal.get("UF_CRM_1752049151885") or ""
    region = str(region_raw).split("|")[0].strip() if region_raw else ""

    # PMS: на сделке ID варианта из одного справочника, на компании - из другого.
    current_pms = _enum_name(deal.get("UF_CRM_671B4CCD1E7DF"), maps.get("current_pms_deal", {})) or _enum_name(
        company.get("pms_enum"), maps.get("current_pms_company", {})
    )

    # Продукты: множественный список - False/пусто или список ID.
    products_raw = deal.get("UF_CRM_1735217250897")
    if isinstance(products_raw, list):
        products = ", ".join(
            n for n in (_enum_name(p, maps.get("products", {})) for p in products_raw) if n
        )
    else:
        products = _enum_name(products_raw, maps.get("products", {}))

    objection = " ".join(str(deal.get("UF_CRM_1753927978795") or "").split())[:_MAX_TEXT_LEN]

    post = (
        (contact.get("post") or "").strip()
        or _enum_name(contact.get("post_enum"), maps.get("post_contact", {}))
        or _enum_name(deal.get("UF_CRM_1787917034"), maps.get("post_deal", {}))
    )

    manager_id = deal.get("ASSIGNED_BY_ID")

    fields = {
        "bitrix_hotel_name": hotel_name,
        "bitrix_hotel_type": hotel_type,
        "bitrix_region": region,
        "bitrix_current_pms": current_pms,
        "bitrix_products": products,
        "bitrix_objection": objection,
        "bitrix_company": (company.get("title") or "").strip(),
        "bitrix_post": post,
        "bitrix_decision_role": _enum_name(contact.get("decision_role_enum"), maps.get("decision_role", {})),
        "bitrix_consent": _enum_name(deal.get("UF_CRM_1755770701204"), maps.get("consent", {})),
        "bitrix_manager_name": manager_names.get(str(manager_id), "") if manager_id else "",
    }
    if manager_id and str(manager_id).isdigit():
        fields["bitrix_manager_id"] = int(manager_id)
    return fields


def deal_to_altcraft_profile(
    deal: dict,
    contact: dict | None,
    category_map: dict[str, str],
    stage_map: dict[str, str],
    source_map: dict[str, str],
    hotel_category_map: dict[str, str],
    decline_reason_map: dict[str, str],
    lead_invalid_reason_map: dict[str, str],
    extras: dict | None = None,
) -> dict | None:
    """Собирает объект профиля для Altcraft из сделки и связанного контакта.
    Возвращает None, если у сделки нет привязанного контакта или у контакта
    нет email - такую запись синкать нельзя (матчим профили по email).

    category_map/stage_map/source_map/hotel_category_map/decline_reason_map/
    lead_invalid_reason_map - свежие карты названий, полученные живьём из
    Bitrix перед стартом синка (см. докстринг файла).

    extras - необязательный набор данных для полей расширенной модели
    ({"maps": {...}, "companies": {...}, "manager_names": {...}}, см.
    _extra_fields). Не передан - новые поля просто не добавляются."""

    if contact is None or not contact.get("email"):
        return None

    category_id = str(deal.get("CATEGORY_ID") or "")
    stage_id = deal.get("STAGE_ID") or ""
    source_id = deal.get("SOURCE_ID") or ""
    hotel_category_id = deal.get("UF_CRM_1753866417857") or ""
    decline_reason_id = deal.get("UF_CRM_1755008264988") or ""
    lead_invalid_reason_id = deal.get("UF_CRM_6A8D4B260F4BF") or ""

    data: dict = {
        "email": contact["email"],
        "bitrix_funnel": _clean_stage_name(category_map.get(category_id, category_id)),
        "bitrix_stage": _clean_stage_name(stage_map.get(stage_id, stage_id)),
        "bitrix_deal_title": deal.get("TITLE") or "",
        "bitrix_amount": _safe_float(deal.get("OPPORTUNITY")) or 0.0,
        "bitrix_currency": deal.get("CURRENCY_ID") or "",
        "bitrix_closed": deal.get("CLOSED") == "Y",
        "bitrix_source": source_map.get(source_id, source_id),
        "bitrix_date_create": _to_altcraft_date(deal.get("DATE_CREATE")),
        "bitrix_date_modify": _to_altcraft_date(deal.get("DATE_MODIFY")),
        "bitrix_bo_id": deal.get("UF_CRM_1726477474020") or "",
        "bitrix_meeting_datetime": _to_altcraft_datetime(deal.get("UF_CRM_1730185143")),
        "bitrix_hotel_category": hotel_category_map.get(hotel_category_id, hotel_category_id),
        "bitrix_decline_reason": decline_reason_map.get(decline_reason_id, decline_reason_id),
        "bitrix_lead_invalid_reason": lead_invalid_reason_map.get(lead_invalid_reason_id, lead_invalid_reason_id),
    }

    if extras is not None:
        data.update(_extra_fields(deal, contact, extras))

    meeting_tier = _meeting_tier(deal.get("UF_CRM_1730185143"))
    if meeting_tier is not None:
        data["bitrix_meeting_tier"] = meeting_tier

    normalized_phone = _normalize_phone(contact.get("phone"))
    if normalized_phone:
        # Именно "phones" (множественное число, массив) - так называется
        # это поле в реальной схеме Altcraft, не "phone" (проверено на бою:
        # "phone" вызывало "Field does not exist in the database").
        data["phones"] = [normalized_phone]
    if contact.get("name"):
        data["_fname"] = contact["name"]
    if contact.get("last_name"):
        data["_lname"] = contact["last_name"]

    return data


def _safe_float(value) -> float | None:
    if value in (None, ""):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


# === Mindbox ===
#
# Та же логика маппинга, что и для Altcraft выше, но:
# - результат - не плоский dict, а {"email", "customFields", ...} (так
#   ждёт Mindbox customer-объект);
# - системные имена кастомных полей - без подчёркиваний (Mindbox не
#   разрешает "_" в системном имени, подчёркивание там только в
#   человекочитаемом "Имя поля", см. bitrix_funnel -> bitrixfunnel);
# - даты/время - в форматах, которые понимает Mindbox (Дата: YYYY-MM-DD,
#   Дата и время UTC: ISO с "Z", с переводом из московского времени
#   Bitrix в UTC).


def _to_mindbox_date(raw: str | None) -> str | None:
    """Для поля типа "Дата" в Mindbox - просто YYYY-MM-DD, без времени."""
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw).strftime("%Y-%m-%d")
    except ValueError:
        return None


def _to_mindbox_datetime_utc(raw: str | None) -> str | None:
    """Для поля типа "Дата и время UTC". Bitrix отдаёт время по Москве
    (+03:00) - переводим в UTC, иначе время в Mindbox "уедет" на 3 часа
    вперёд относительно реального времени встречи."""
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _booking_start_iso(deal: dict, extras: dict | None) -> str | None:
    """Время начала встречи из онлайн-записи (см. bitrix_client.fetch_booking_starts)
    в ISO с часовым поясом - тот же формат, что Bitrix отдаёт для полей
    дат, чтобы дальше работали те же _to_mindbox_datetime_utc и _meeting_tier.
    Сначала ищем запись по сделке, потом по контакту. None - записи нет."""
    starts = (extras or {}).get("booking_starts") or {}
    ts = (starts.get("deal") or {}).get(str(deal.get("ID") or "")) or (
        starts.get("contact") or {}
    ).get(str(deal.get("CONTACT_ID") or ""))
    if ts is None:
        return None
    return datetime.fromtimestamp(ts, timezone.utc).isoformat()


# Рекламные метки, которые убираем из ссылки-источника: в Mindbox поле
# bitrixsourceurl - перечисление, и без чистки каждый yqrid/utm_term
# плодил бы отдельное значение списка. Смысловые параметры
# (?open-form=demo и т.п.) остаются.
_TRACKING_PARAMS = ("utm_", "rs", "yqrid", "yclid", "gclid", "fbclid", "_openstat", "roistat", "yabizcmpgn")


def _clean_source_url(raw: str | None) -> str:
    """"Дополнительно об источнике" сделки -> ссылка для Mindbox.

    Bitrix сам копирует это поле из лида при конвертации; у заявок с
    сайта там ссылка страницы заявки (/module/, /stoimost/,
    ?open-form=demo, /event/.../offer/?utm_...). У звонков - служебный
    текст атс ("Звонок поступил на номер..."), это не ссылка -> "".
    """
    value = str(raw or "").strip()
    if not value.lower().startswith(("http://", "https://")):
        return ""
    parts = urlsplit(value)
    query = [
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if not (k.lower().startswith("utm_") or k.lower() in _TRACKING_PARAMS)
    ]
    cleaned = urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), ""))
    return cleaned[:_MAX_TEXT_LEN]


def _extra_fields_mindbox(deal: dict, contact: dict, extras: dict) -> dict:
    """То же самое, что _extra_fields выше, но с системными именами без
    подчёркиваний - под кастомные поля Mindbox."""
    maps = extras.get("maps", {})
    companies = extras.get("companies", {})
    manager_names = extras.get("manager_names", {})

    company_id = deal.get("COMPANY_ID") or contact.get("company_id") or ""
    company = companies.get(int(company_id)) if str(company_id).isdigit() and company_id != "0" else None
    company = company or {}

    hotel_name = (
        (deal.get("UF_CRM_688A22AE671E1") or "").strip()
        or (contact.get("hotel_name") or "").strip()
        or (company.get("hotel_name") or "").strip()
    )

    hotel_type = _enum_name(deal.get("UF_CRM_1756470226"), maps.get("hotel_type_status", {})) or _enum_name(
        deal.get("UF_CRM_1756378867708"), maps.get("hotel_type_enum", {})
    )

    region_raw = deal.get("UF_CRM_1752049151885") or ""
    region = str(region_raw).split("|")[0].strip() if region_raw else ""

    current_pms = _enum_name(deal.get("UF_CRM_671B4CCD1E7DF"), maps.get("current_pms_deal", {})) or _enum_name(
        company.get("pms_enum"), maps.get("current_pms_company", {})
    )

    products_raw = deal.get("UF_CRM_1735217250897")
    if isinstance(products_raw, list):
        products = ", ".join(
            n for n in (_enum_name(p, maps.get("products", {})) for p in products_raw) if n
        )
    else:
        products = _enum_name(products_raw, maps.get("products", {}))

    objection = " ".join(str(deal.get("UF_CRM_1753927978795") or "").split())[:_MAX_TEXT_LEN]

    post = _mindbox_post(deal, contact, maps)

    manager_id = deal.get("ASSIGNED_BY_ID")

    fields = {
        "bitrixhotelname": hotel_name,
        "bitrixhoteltype": hotel_type,
        "bitrixregion": region,
        "bitrixcurrentpms": current_pms,
        "bitrixproducts": products,
        "bitrixobjection": objection,
        "bitrixcompany": (company.get("title") or "").strip(),
        "bitrixpost": post,
        "bitrixdecisionrole": _enum_name(contact.get("decision_role_enum"), maps.get("decision_role", {})),
        "bitrixconsent": _enum_name(deal.get("UF_CRM_1755770701204"), maps.get("consent", {})),
        "bitrixmanagername": manager_names.get(str(manager_id), "") if manager_id else "",
        # "Контакт не установлен - Причина": ндз / Негатив / Не удалось
        # назначить/провести встречу / Дубль
        "bitrixnocontactreason": _enum_name(deal.get("UF_CRM_1789561704829"), maps.get("no_contact_reason", {})),
    }
    if manager_id and str(manager_id).isdigit():
        fields["bitrixmanagerid"] = int(manager_id)
    fields.update(_objection_list_field(deal, maps))
    return fields


def _mindbox_post(deal: dict, contact: dict, maps: dict) -> str:
    """Должность. Первым - список должностей на сделке (UF_CRM_1787917034,
    16 вариантов, список коллеги): менеджер просил, чтобы значения этого списка
    доходили до Mindbox (2026-11-11). Если на сделке пусто - текст/список
    должности из контакта, как было раньше."""
    return (
        _enum_name(deal.get("UF_CRM_1787917034"), maps.get("post_deal", {}))
        or (contact.get("post") or "").strip()
        or _enum_name(contact.get("post_enum"), maps.get("post_contact", {}))
    )


def _objection_list_field(deal: dict, maps: dict) -> dict:
    """Возражения - новое поле-список Битрикса (UF_CRM_1794383260417, 5
    вариантов) -> bitrixobjectionlist, в Mindbox тип "Перечисление".
    Пустое не шлём: формат очистки перечисления в Mindbox не проверен.
    Старое текстовое "Возражения" по-прежнему идёт в bitrixobjection."""
    value = _enum_name(deal.get("UF_CRM_1794383260417"), maps.get("objection_list", {}))
    return {"bitrixobjectionlist": value} if value else {}


def _user_id(raw) -> str:
    """Поле-сотрудник Битрикса: 123 / "123" / "user_123" -> "123"."""
    value = str(raw or "").strip()
    return value[5:] if value.startswith("user_") else value


def _join_enum(raw, mapping: dict[str, str]) -> str:
    """Множественный список -> «вариант 1, вариант 2»."""
    return ", ".join(n for n in (_enum_name(v, mapping) for v in _as_list(raw)) if n)[:_MAX_TEXT_LEN]


def _text(raw) -> str:
    return " ".join(str(raw or "").split())[:_MAX_TEXT_LEN]


def _as_list(raw) -> list[str]:
    """Множественное поле Битрикса -> список непустых строк."""
    values = raw if isinstance(raw, list) else [raw]
    return [str(v) for v in values if v not in (None, "", False)]


def manager_op_user_ids(deal: dict) -> list[str]:
    """Сотрудники из полей воронки "Менеджеры ОП" - их имена тянем вместе с ответственными."""
    return [_user_id(deal.get(f)) for f in ("UF_CRM_1726477220", "UF_CRM_1774516395") if _user_id(deal.get(f))]


def _managers_op_fields(deal: dict, extras: dict) -> dict:
    """только для воронки маркетолога "Менеджеры ОП" (решение автора 2026-11-13):
    - поля, общие с ОП MIGRATE, уходят в те же поля Mindbox (это делает
      общий блок deal_to_mindbox_profile, здесь их нет);
    - здесь - поля, которые есть только в "Менеджерах ОП" (реально
      заполняются с 09.2026); поля в Mindbox автор создаёт сам: строки ->
      перечисление с автосозданием значений, даты -> «Дата»;
    - номерной фонд -> bitrixrooms (целое число).
    ОП MIGRATE этих полей не получает - там набор прежний.
    Пустые строки не шлём, пустые даты -> null (очистка).
    не передаём "Данные для демо атлантик" - там логины/пароли к демо."""
    maps = extras.get("maps", {})
    names = extras.get("manager_names", {})

    fields: dict = {
        "bitrixformurl": _text(deal.get("UF_CRM_1743671797")),  # ссылка на анкету
        "bitrixsites": _text(", ".join(_as_list(deal.get("UF_CRM_1728055186118")))),  # сайты через запятую
        "bitrixbookingservices": _join_enum(deal.get("UF_CRM_1752029363400"), maps.get("booking_services", {})),
        "bitrixleadmanager": names.get(_user_id(deal.get("UF_CRM_1726477220")), ""),  # ФИО
        "bitrixavgnightprice": _text(deal.get("UF_CRM_1754554611989") or deal.get("UF_CRM_6A8D4B25DAC35")),
        "bitrixleadcomment": _text(deal.get("UF_CRM_1754556963794")),
        "bitrixlpr": _text(deal.get("UF_CRM_1753928160811")),  # кто лпр
        "bitrixmeetingreason": _join_enum(deal.get("UF_CRM_1788775258543"), maps.get("meeting_reason", {})),
        "bitrixcontrolmanager": names.get(_user_id(deal.get("UF_CRM_1774516395")), ""),  # ФИО
        "bitrixpaymentprobability": _enum_name(deal.get("UF_CRM_1752069542970"), maps.get("payment_probability", {})),
    }
    fields = {k: v for k, v in fields.items() if v}

    rooms = _safe_float(deal.get("UF_CRM_66F65D0B19955"))  # "Номерной фонд отеля"
    if rooms:
        fields["bitrixrooms"] = int(rooms)  # автор создал отдельное целочисленное поле (2026-11-13)

    fields["bitrixtakenworkdate"] = _to_mindbox_date(deal.get("UF_CRM_1791975987184") or deal.get("UF_CRM_1765185223669"))
    fields["bitrixlprdate"] = _to_mindbox_date(deal.get("UF_CRM_1744892120454"))
    fields["bitrixmeetingheldate"] = _to_mindbox_date(deal.get("UF_CRM_1747387755780"))
    fields["bitrixhandoverdate"] = _to_mindbox_date(deal.get("UF_CRM_1744894509723"))
    fields["bitrixleadcontactdate"] = _to_mindbox_date(deal.get("UF_CRM_1751448258428"))
    fields["bitrixfirsttouchdate"] = _to_mindbox_date(deal.get("UF_CRM_1744892060694"))
    fields["bitrixnexttouchdate"] = _to_mindbox_date(deal.get("UF_CRM_1794382676671"))
    fields["bitrixcalldatetime"] = _to_mindbox_datetime_utc(deal.get("UF_CRM_1730185143"))  # «Дата и время UTC»
    return fields


def deal_to_mindbox_profile(
    deal: dict,
    contact: dict | None,
    category_map: dict[str, str],
    stage_map: dict[str, str],
    source_map: dict[str, str],
    hotel_category_map: dict[str, str],
    decline_reason_map: dict[str, str],
    lead_invalid_reason_map: dict[str, str],
    extras: dict | None = None,
    subscribe: bool = True,
) -> dict | None:
    """Собирает customer-объект для Mindbox (операция BitrixCustomerSync)
    из сделки и связанного контакта. Возвращает None, если у сделки нет
    привязанного контакта или у контакта нет email - такую запись
    синкать нельзя (матчим по email, как и в Altcraft).

    Параметры - те же справочники и extras, что и у deal_to_altcraft_profile
    (см. его докстринг)."""

    if contact is None or not contact.get("email"):
        return None

    category_id = str(deal.get("CATEGORY_ID") or "")
    stage_id = deal.get("STAGE_ID") or ""

    # Полный набор полей - у ОП MIGRATE и (с 2026-11-13) у воронки маркетолога
    # "Менеджеры ОП": менеджер попросил прокинуть все поля этой воронки.
    if category_id in (_OP_MIGRATE_CATEGORY_ID, _MANAGERS_OP_CATEGORY_ID):
        source_id = deal.get("SOURCE_ID") or ""
        hotel_category_id = deal.get("UF_CRM_1753866417857") or ""
        decline_reason_id = deal.get("UF_CRM_1755008264988") or ""
        lead_invalid_reason_id = deal.get("UF_CRM_6A8D4B260F4BF") or ""

        custom_fields: dict = {
            "bitrixfunnel": _clean_stage_name(category_map.get(category_id, category_id)),
            "bitrixstage": _clean_stage_name(stage_map.get(stage_id, stage_id)),
            "bitrixdealtitle": deal.get("TITLE") or "",
            "bitrixamount": _safe_float(deal.get("OPPORTUNITY")) or 0.0,
            "bitrixcurrency": deal.get("CURRENCY_ID") or "",
            "bitrixclosed": deal.get("CLOSED") == "Y",
            "bitrixsource": source_map.get(source_id, source_id),
            "bitrixboid": deal.get("UF_CRM_1726477474020") or "",
            "bitrixhotelcategory": hotel_category_map.get(hotel_category_id, hotel_category_id),
            "bitrixdeclinereason": decline_reason_map.get(decline_reason_id, decline_reason_id),
            "bitrixleadinvalidreason": lead_invalid_reason_map.get(lead_invalid_reason_id, lead_invalid_reason_id),
        }

        # Даты - отдельно от "всегда есть" строк выше: если не распарсились,
        # лучше не слать поле вообще, чем послать мусор в поле типа "Дата".
        date_create = _to_mindbox_date(deal.get("DATE_CREATE"))
        if date_create is not None:
            custom_fields["bitrixdatecreate"] = date_create
        date_modify = _to_mindbox_date(deal.get("DATE_MODIFY"))
        if date_modify is not None:
            custom_fields["bitrixdatemodify"] = date_modify

        # Даты теста/демо шлём всегда: пустое -> null (очистка в Mindbox).
        # Иначе при смене сделки контакта (старая проигранная -> новая без
        # теста) в Mindbox остаётся дата от прошлой сделки, и контакт сидит в
        # сегменте «выдано демо» (случай «Континент», сделка 118359, 2026-11-12).
        # null для полей-дат проверен ранее в fix_bitrixbegindate.py.
        custom_fields["bitrixdemountildate"] = _to_mindbox_date(deal.get("UF_CRM_1788352782654"))
        custom_fields["bitrixtestuntildate"] = _to_mindbox_date(deal.get("UF_CRM_1788958539216"))
        # bitrixbegindate = UF_CRM_1788954998204 "Дата выдачи теста(Авто)".
        # Поле было скрыто правами доступа (не видно ни в карточке, ни
        # вебхуку через API) - автор попросил Валеру открыть права
        # 2026-11-03, после чего поле появилось и в API с честной формой-
        # меткой. Проверено на 3 сделках (114367=14.10.2026,
        # 113549=30.09.2026, 112667=02.11.2026) - автор подтвердил все три
        # глазами в карточке. Два предыдущих варианта (BEGINDATE "Взял в
        # работу"; UF_CRM_1765182554288 "Дата начала тестирования";
        # UF_CRM_1788958539216 "До какого числа тест" он же
        # bitrixtestuntildate) - все оказались не тем полем, не трогать.
        custom_fields["bitrixbegindate"] = _to_mindbox_date(deal.get("UF_CRM_1788954998204"))

        # Продуктовый интерес: страница, с которой пришла заявка.
        # Пустое (звонок, ручная сделка) - поле не шлём вовсе.
        source_url = _clean_source_url(deal.get("SOURCE_DESCRIPTION"))
        if source_url:
            custom_fields["bitrixsourceurl"] = source_url

        if extras is not None:
            custom_fields.update(_extra_fields_mindbox(deal, contact, extras))
            if category_id == _MANAGERS_OP_CATEGORY_ID:
                custom_fields.update(_managers_op_fields(deal, extras))

        # UF_CRM_1763123058634 - актуальное поле "Дата и время назначенной
        # онлайн встречи". Старое UF_CRM_1730185143 команда больше не
        # заполняет (найдено 2026-10-22 - у части сделок оно держит
        # устаревшую дату, а новое поле актуально), но им всё ещё
        # пользуется Altcraft-синк, поэтому здесь меняем только источник
        # для Mindbox, само старое поле не трогаем.
        # Но онлайн-запись кладёт в это поле только дату (00:00), поэтому
        # в первую очередь берём точное время из самой записи.
        meeting_raw = _booking_start_iso(deal, extras) or deal.get("UF_CRM_1763123058634")
        meeting_dt_utc = _to_mindbox_datetime_utc(meeting_raw)
        if meeting_dt_utc is not None:
            custom_fields["bitrixmeetingdatetime"] = meeting_dt_utc

        meeting_tier = _meeting_tier(meeting_raw)
        if meeting_tier is not None:
            custom_fields["bitrixmeetingtier"] = meeting_tier
    else:
        # не "ОП MIGRATE" - эти подробные поля сделке не принадлежат,
        # шлём только воронку и стадию
        custom_fields = {
            "bitrixfunnel": _clean_stage_name(category_map.get(category_id, category_id)),
            "bitrixstage": _clean_stage_name(stage_map.get(stage_id, stage_id)),
        }

    topics = list(_MINDBOX_SUBSCRIPTION_TOPICS)
    if category_id == _MARKETING_CATEGORY_ID:
        topics.append(_EVENTS_ONLINE_TOPIC)

    profile: dict = {
        "email": contact["email"],
        "customFields": custom_fields,
    }
    # Подписка: все из Bitrix - подтверждённые контакты, поэтому подписываем
    # на Email + тематики (решения автора 14.10, 21.10, 27.10). но только один
    # раз - для новых (subscribe=True решает sync_mindbox по дате создания).
    # До 19.11.2026 подписка уходила каждым прогоном, и ОП MIGRATE раз в 2 часа
    # переподписывал всех, кто отписался из письма. Нет ключа subscriptions -
    # Mindbox статус подписки не трогает.
    if subscribe:
        profile["subscriptions"] = [{"pointOfContact": "Email", "isSubscribed": True}] + [
            {"pointOfContact": "Email", "topic": topic, "isSubscribed": True}
            for topic in topics
        ]

    normalized_phone = _normalize_phone(contact.get("phone"))
    if normalized_phone:
        # важно: формат номера для Mindbox (customer.mobilePhone) здесь
        # пока не проверен боевым тестом - цифры без "+" (как в
        # документации Mindbox), но перед первым реальным прогоном это
        # стоит проверить одним тестовым вызовом, как мы уже делали для
        # customFields.
        profile["mobilePhone"] = normalized_phone.lstrip("+")
    if contact.get("name"):
        profile["firstName"] = contact["name"]
    if contact.get("last_name"):
        profile["lastName"] = contact["last_name"]

    return profile
