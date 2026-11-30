"""
Офлайн-проверка скриптов без реального доступа к Bitrix24/Altcraft.

Подменяет HTTP-запросы фейковыми ответами (похожими по структуре на
настоящие ответы Bitrix24 REST API) и прогоняет реальный код -
пагинацию сделок, подтяжку контактов, сборку профиля, нарезку на пачки,
запись CSV - чтобы поймать логические ошибки до того, как появятся
настоящие доступы.

Запуск: python test_offline.py
"""

import json
import os
import sys
import tempfile
import csv
from unittest.mock import patch

# Чтобы русский текст в этом отчёте не превращался в кракозябры на Windows
# (в самих export.py/sync.py та же переключалка стоит на самом верху файла).
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8")

# Тестовые переменные окружения - чтобы config.py не падал на "нет .env"
os.environ["BITRIX_WEBHOOK_URL"] = "https://test.bitrix24.ru/rest/1/faketoken/"
os.environ["BITRIX_CATEGORY_IDS"] = ""
os.environ["ALTCRAFT_BASE_URL"] = "https://test.altcraft.com"
os.environ["ALTCRAFT_TOKEN"] = "faketoken"
os.environ["ALTCRAFT_DB_ID"] = "1"

failures = []


def check(name: str, condition: bool, detail: str = ""):
    status = "OK " if condition else "FAIL"
    print(f"[{status}] {name}" + (f" - {detail}" if detail and not condition else ""))
    if not condition:
        failures.append(name)


# ---------------------------------------------------------------------
# Фейковый Bitrix24: две страницы сделок + контакты одним чанком
# ---------------------------------------------------------------------

FAKE_DEALS_PAGE_1 = {
    "result": [
        {"ID": "1", "TITLE": "Отель Ромашка", "STAGE_ID": "C2:NEW", "CATEGORY_ID": "2",
         "OPPORTUNITY": "10000", "CURRENCY_ID": "RUB", "CONTACT_ID": "101", "CLOSED": "N",
         "DATE_CREATE": "2026-01-01", "DATE_MODIFY": "2026-01-02",
         "UF_CRM_1753866417857": "2769"},  # сырой ID варианта "B" (см. FAKE_HOTEL_CATEGORY_MAP)
        {"ID": "2", "TITLE": "Глэмпинг Сосны", "STAGE_ID": "C2:WON", "CATEGORY_ID": "2",
         "OPPORTUNITY": "5000", "CURRENCY_ID": "RUB", "CONTACT_ID": "102", "CLOSED": "Y",
         "DATE_CREATE": "2026-01-03", "DATE_MODIFY": "2026-01-04"},
    ],
    "next": 2,
    "total": 3,
}

FAKE_DEALS_PAGE_2 = {
    "result": [
        {"ID": "3", "TITLE": "Отель без email", "STAGE_ID": "C2:NEW", "CATEGORY_ID": "2",
         "OPPORTUNITY": "0", "CURRENCY_ID": "RUB", "CONTACT_ID": "103", "CLOSED": "N",
         "DATE_CREATE": "2026-01-05", "DATE_MODIFY": "2026-01-05"},
    ],
    "total": 3,
    # ключа "next" нет - это последняя страница
}

FAKE_CONTACTS = {
    "result": [
        {"ID": "101", "NAME": "Иван", "LAST_NAME": "Иванов",
         "EMAIL": [{"VALUE": "ivan@romashka.ru", "VALUE_TYPE": "WORK"}],
         "PHONE": [{"VALUE": "+79990001122", "VALUE_TYPE": "WORK"}]},
        {"ID": "102", "NAME": "Ольга", "LAST_NAME": "Сосенко",
         "EMAIL": [{"VALUE": "olga@sosny.ru", "VALUE_TYPE": "WORK"}],
         "PHONE": []},
        {"ID": "103", "NAME": "Без", "LAST_NAME": "Почты",
         "EMAIL": [],  # у этого контакта нет email - сделку должны пропустить
         "PHONE": [{"VALUE": "+79990003344", "VALUE_TYPE": "WORK"}]},
    ]
}


class FakeResponse:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self):
        return self._payload


_deal_call_count = {"n": 0}


def fake_post(self, url, json=None, timeout=None):
    method = url.rstrip("/").split("/")[-1]

    if method == "crm.deal.list":
        _deal_call_count["n"] += 1
        start = (json or {}).get("start", 0)
        if start == 0:
            return FakeResponse(FAKE_DEALS_PAGE_1)
        elif start == 2:
            return FakeResponse(FAKE_DEALS_PAGE_2)
        return FakeResponse({"result": []})

    if method == "crm.contact.list":
        return FakeResponse(FAKE_CONTACTS)

    raise AssertionError(f"Неожиданный вызов метода Bitrix: {method}")


# ---------------------------------------------------------------------
# 1. bitrix_client.py - пагинация сделок + подтяжка контактов
# ---------------------------------------------------------------------

with patch("requests.Session.post", new=fake_post):
    from bitrix_client import BitrixClient

    client = BitrixClient("https://test.bitrix24.ru/rest/1/faketoken/")

    deals = list(client.fetch_deals())
    check("fetch_deals: вернул все 3 сделки со всех страниц", len(deals) == 3, f"получено {len(deals)}")
    check("fetch_deals: прошёл именно 2 страницы (пагинация сработала)", _deal_call_count["n"] == 2)
    check("fetch_deals: порядок сохранён (ID 1,2,3)", [d["ID"] for d in deals] == ["1", "2", "3"])

    contacts = client.fetch_contacts_by_ids([101, 102, 103])
    check("fetch_contacts_by_ids: вернул все 3 контакта", len(contacts) == 3)
    check("fetch_contacts_by_ids: email контакта 101 верный", contacts[101]["email"] == "ivan@romashka.ru")
    check("fetch_contacts_by_ids: контакт 102 без телефона -> None", contacts[102]["phone"] is None)
    check("fetch_contacts_by_ids: контакт 103 без email -> None", contacts[103]["email"] is None)

# ---------------------------------------------------------------------
# 2. mapping.py - сборка профиля, пропуск без email
# ---------------------------------------------------------------------

from mapping import deal_to_altcraft_profile

# Карты передаются параметром (тянутся живьём из Bitrix в реальном коде,
# см. bitrix_client.fetch_category_and_stage_maps) - тут подставляем
# фейковые, чтобы проверить и случай "есть в карте", и случай "нет".
FAKE_CATEGORY_MAP = {"2": "Тестовая воронка"}
FAKE_STAGE_MAP = {"C2:NEW": "Новая"}
FAKE_SOURCE_MAP = {}
FAKE_HOTEL_CATEGORY_MAP = {"2769": "B"}  # как реально отдаёт Bitrix: ID варианта -> буква
FAKE_DECLINE_REASON_MAP = {"501": "Дорого"}
FAKE_LEAD_INVALID_REASON_MAP = {"601": "Дубль"}

profile_ok = deal_to_altcraft_profile(
    deals[0], contacts[101], FAKE_CATEGORY_MAP, FAKE_STAGE_MAP, FAKE_SOURCE_MAP, FAKE_HOTEL_CATEGORY_MAP,
    FAKE_DECLINE_REASON_MAP, FAKE_LEAD_INVALID_REASON_MAP,
)
check("mapping: собрал профиль для сделки с email", profile_ok is not None)
check("mapping: email лежит прямо на верхнем уровне (плоская структура)", profile_ok and profile_ok["email"] == "ivan@romashka.ru")
check("mapping: bitrix_stage переведён по карте (не сырой код)", profile_ok and profile_ok["bitrix_stage"] == "Новая")
check("mapping: bitrix_funnel переведён по карте", profile_ok and profile_ok["bitrix_funnel"] == "Тестовая воронка")
check("mapping: bitrix_hotel_category переведён по карте ID->буква (не сырой ID)", profile_ok and profile_ok["bitrix_hotel_category"] == "B")

profile_unknown_stage = deal_to_altcraft_profile(deals[0], contacts[101], {}, {}, {}, {}, {}, {})
check(
    "mapping: неизвестная стадия/воронка/категория (нет в карте) -> остаётся сырой код, а не падает",
    profile_unknown_stage
    and profile_unknown_stage["bitrix_stage"] == "C2:NEW"
    and profile_unknown_stage["bitrix_hotel_category"] == "2769",
)

profile_no_email = deal_to_altcraft_profile(
    deals[2], contacts[103], FAKE_CATEGORY_MAP, FAKE_STAGE_MAP, FAKE_SOURCE_MAP, FAKE_HOTEL_CATEGORY_MAP,
    FAKE_DECLINE_REASON_MAP, FAKE_LEAD_INVALID_REASON_MAP,
)
check("mapping: сделку без email контакта корректно пропускает (None)", profile_no_email is None)

# --- расширенные поля (extras) ---
FAKE_EXTRAS = {
    "maps": {
        "hotel_type_status": {"UC_1VP3IO": "Городской отель"},
        "hotel_type_enum": {"3139": "Хостел"},
        "current_pms_deal": {"1049": "Bnovo"},
        "current_pms_company": {"1009": "TravelLine"},
        "products": {"1515": "Шелтер", "1516": "Сайт"},
        "consent": {"3015": "Дали"},
        "post_deal": {"4277": "Управляющий отелем"},
        "post_contact": {"2337": "Директор"},
        "decision_role": {"2431": "ЛПР"},
    },
    "companies": {900: {"title": "ООО Ромашка", "hotel_name": "Ромашка-отель", "pms_enum": "1009"}},
    "manager_names": {"7": "Пётр Петров"},
}

deal_full = dict(
    deals[0],
    ASSIGNED_BY_ID="7", COMPANY_ID="900",
    UF_CRM_1756470226="UC_1VP3IO",
    UF_CRM_1752049151885="Сочи Краснодарский край, Россия|;|70605",
    UF_CRM_1735217250897=[1515, 1516],
    UF_CRM_1753927978795="Дорого \n  и долго",
    UF_CRM_1755770701204="3015",
)
contact_full = dict(contacts[101], post="", post_enum="2337", decision_role_enum="2431", company_id="", hotel_name="")
p_full = deal_to_altcraft_profile(
    deal_full, contact_full, FAKE_CATEGORY_MAP, FAKE_STAGE_MAP, FAKE_SOURCE_MAP, FAKE_HOTEL_CATEGORY_MAP,
    FAKE_DECLINE_REASON_MAP, FAKE_LEAD_INVALID_REASON_MAP, FAKE_EXTRAS,
)
check("extras: название отеля берётся с компании, когда на сделке пусто", p_full["bitrix_hotel_name"] == "Ромашка-отель")
check("extras: тип объекта из crm_status по коду", p_full["bitrix_hotel_type"] == "Городской отель")
check("extras: регион - текст до '|'", p_full["bitrix_region"] == "Сочи Краснодарский край, Россия")
check("extras: PMS с компании (нет на сделке) переведена своим справочником", p_full["bitrix_current_pms"] == "TravelLine")
check("extras: продукты списком через запятую", p_full["bitrix_products"] == "Шелтер, Сайт")
check("extras: возражения - пробелы/переводы строк схлопнуты", p_full["bitrix_objection"] == "Дорого и долго")
check("extras: компания и должность (из справочника контакта)", p_full["bitrix_company"] == "ООО Ромашка" and p_full["bitrix_post"] == "Директор")
check("extras: ЛПР и согласие переведены", p_full["bitrix_decision_role"] == "ЛПР" and p_full["bitrix_consent"] == "Дали")
check("extras: менеджер - id числом и имя", p_full["bitrix_manager_id"] == 7 and p_full["bitrix_manager_name"] == "Пётр Петров")

p_empty = deal_to_altcraft_profile(
    deals[1], contacts[102], FAKE_CATEGORY_MAP, FAKE_STAGE_MAP, FAKE_SOURCE_MAP, FAKE_HOTEL_CATEGORY_MAP,
    FAKE_DECLINE_REASON_MAP, FAKE_LEAD_INVALID_REASON_MAP, FAKE_EXTRAS,
)
check(
    "extras: пустые данные -> пустые строки, manager_id не отправляется, без падения",
    p_empty["bitrix_hotel_name"] == "" and p_empty["bitrix_products"] == "" and p_empty["bitrix_region"] == ""
    and "bitrix_manager_id" not in p_empty,
)
check("extras: без extras новые поля не добавляются (обратная совместимость)", "bitrix_hotel_name" not in profile_ok)

p_dirty = deal_to_altcraft_profile(
    dict(deals[0], STAGE_ID="X"), contacts[101], {}, {"X": "Отправлено⁠  КП  (Согл.)"}, {}, {}, {}, {},
)
check("mapping: артефакты в названии стадии вычищены", p_dirty["bitrix_stage"] == "Отправлено КП (Согл.)")

profile_no_contact = deal_to_altcraft_profile(
    deals[0], None, FAKE_CATEGORY_MAP, FAKE_STAGE_MAP, FAKE_SOURCE_MAP, FAKE_HOTEL_CATEGORY_MAP,
    FAKE_DECLINE_REASON_MAP, FAKE_LEAD_INVALID_REASON_MAP,
)
check("mapping: сделку без контакта вообще корректно пропускает (None)", profile_no_contact is None)

# ---------------------------------------------------------------------
# 3. altcraft_client.py - нарезка на пачки по количеству и по размеру
# ---------------------------------------------------------------------

from altcraft_client import _chunk_by_size

# 25 маленьких профилей, лимит по количеству - 10 -> должно получиться 3 пачки (10+10+5)
small_profiles = [{"email_data": {"email": f"user{i}@test.ru"}} for i in range(25)]
chunks = list(_chunk_by_size(small_profiles, max_count=10, max_bytes=10_000_000))
check("chunk_by_size: режет по количеству (25 при лимите 10 -> 3 пачки)", len(chunks) == 3, f"получилось {len(chunks)}")
check("chunk_by_size: размеры пачек 10/10/5", [len(c) for c in chunks] == [10, 10, 5])

# Проверка нарезки по размеру в байтах: 5 профилей по ~100 байт, лимит 250 байт -> должно разбить на несколько пачек
big_profiles = [{"email_data": {"email": f"user{i}@test.ru"}, "custom_fields": {"pad": "x" * 80}} for i in range(5)]
size_chunks = list(_chunk_by_size(big_profiles, max_count=1000, max_bytes=250))
check(
    "chunk_by_size: режет по размеру в байтах, а не только по количеству",
    len(size_chunks) > 1,
    f"получилась всего {len(size_chunks)} пачка(и) - лимит байт не сработал",
)
check(
    "chunk_by_size: ни одна пачка не превышает лимит байт",
    all(len(json.dumps(c, ensure_ascii=False).encode()) <= 250 + 50 for c in size_chunks),
)

# ---------------------------------------------------------------------
# 4. config.py - обязательные переменные требуются, а необязательные - нет
# ---------------------------------------------------------------------

from config import load_bitrix_config, load_altcraft_config

bitrix_cfg = load_bitrix_config()
check("config: BitrixConfig собрался из переменных окружения", bitrix_cfg.webhook_url.endswith("/"))

altcraft_cfg = load_altcraft_config()
check("config: AltcraftConfig собрался из переменных окружения", altcraft_cfg.db_id == 1)

old_value = os.environ.pop("BITRIX_WEBHOOK_URL")
try:
    load_bitrix_config()
    check("config: падает с понятной ошибкой при отсутствии обязательной переменной", False)
except RuntimeError as e:
    check("config: падает с понятной ошибкой при отсутствии обязательной переменной", "BITRIX_WEBHOOK_URL" in str(e))
finally:
    os.environ["BITRIX_WEBHOOK_URL"] = old_value

# ---------------------------------------------------------------------
# 5. export.py - весь пайплайн целиком, до записи реального CSV-файла
# ---------------------------------------------------------------------

with patch("requests.Session.post", new=fake_post):
    import export as export_module

    with tempfile.TemporaryDirectory() as tmpdir:
        out_path = os.path.join(tmpdir, "test_export.csv")
        exit_code = export_module.run(out_path=out_path)
        check("export.run: завершился с кодом 0", exit_code == 0)
        check("export.run: файл действительно создан", os.path.exists(out_path))

        with open(out_path, encoding="utf-8-sig") as f:
            rows = list(csv.DictReader(f))

        check("export CSV: строк столько же, сколько сделок (3)", len(rows) == 3, f"получено {len(rows)}")
        check("export CSV: email по первой сделке верный", rows[0]["email"] == "ivan@romashka.ru")
        check("export CSV: у сделки без email в контакте - пустая строка, а не 'None'", rows[2]["email"] == "")
        check("export CSV: заголовок содержит нужные колонки", "deal_id" in rows[0] and "stage_id" in rows[0])

# ---------------------------------------------------------------------
# 6. sync.py - дедупликация: у контакта с 2+ сделками остаётся только
#    самая свежая по DATE_MODIFY, а не все сразу (риск найден при ревью:
#    без этого в один batch-запрос улетело бы несколько записей с одним
#    и тем же email - неизвестно, какая победит на стороне Altcraft).
# ---------------------------------------------------------------------

from sync import latest_deal_per_contact

two_deals_same_contact = [
    {"ID": "501", "CONTACT_ID": "201", "STAGE_ID": "OLD", "DATE_MODIFY": "2026-01-01T10:00:00"},
    {"ID": "502", "CONTACT_ID": "201", "STAGE_ID": "NEW", "DATE_MODIFY": "2026-06-01T10:00:00"},
    {"ID": "503", "CONTACT_ID": "202", "STAGE_ID": "ONLY", "DATE_MODIFY": "2026-03-01T10:00:00"},
]
latest = latest_deal_per_contact(two_deals_same_contact)

check("sync: на 2 сделки одного контакта осталась ровно 1 запись", len(latest) == 2, f"контактов: {len(latest)}")
check("sync: выбрана именно самая свежая сделка (по DATE_MODIFY), а не последняя по порядку", latest[201]["STAGE_ID"] == "NEW")
check("sync: порядок в исходном списке не важен - проверяем сделки в обратном порядке тоже", latest_deal_per_contact(list(reversed(two_deals_same_contact)))[201]["STAGE_ID"] == "NEW")
check("sync: контакт без дублей остался как есть", latest[202]["STAGE_ID"] == "ONLY")

# ---------------------------------------------------------------------
# 6. mark_new_subscribers - подписку на рассылку ставим только тем, кого
#    видим впервые (email не в known_emails). Уже известных не трогаем -
#    иначе при каждом ночном прогоне переподписывали бы даже тех, кто
#    сам отписался.
# ---------------------------------------------------------------------

from sync import mark_new_subscribers

test_profiles = [
    {"email": "new@example.com"},
    {"email": "OLD@Example.com"},  # тот же адрес, что и в known_emails, но другим регистром
    {"email": "another_new@example.com"},
]
known = {"old@example.com"}
new_count = mark_new_subscribers(test_profiles, known, mailing_resource_id=10)

check("mark_new_subscribers: посчитал ровно 2 новых из 3", new_count == 2, f"получилось: {new_count}")
check(
    "mark_new_subscribers: новому профилю проставлена подписка на нужный ресурс",
    test_profiles[0].get("subscriptions") == [{
        "resource_id": 10, "channel": "email", "email": "new@example.com", "status": "subscribed",
    }],
)
check(
    "mark_new_subscribers: уже известного (регистр не важен) не трогает",
    "subscriptions" not in test_profiles[1],
)
check(
    "mark_new_subscribers: второго нового тоже не пропустил",
    "subscriptions" in test_profiles[2],
)

# ---------------------------------------------------------------------
print()
if failures:
    print(f"ПРОВАЛЕНО ПРОВЕРОК: {len(failures)} - {failures}")
    sys.exit(1)
else:
    print(f"Все проверки пройдены.")
    sys.exit(0)
