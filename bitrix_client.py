"""
Клиент для Bitrix24 REST API (через входящий вебхук).

Тянем два типа сущностей:
1. Сделки (crm.deal.list) - стадия, воронка, сумма, кастомные поля.
2. Контакты (crm.contact.list) - оттуда берём email/телефон, потому что
   на самой сделке их обычно нет, они привязаны через CONTACT_ID.

Bitrix отдаёт списки страницами по 50 штук - это фиксированный лимит
платформы, его нельзя увеличить параметром. Поэтому везде ниже -
постраничный обход через параметр "start".
"""

import time
import logging
from collections.abc import Iterator

import requests

logger = logging.getLogger(__name__)

# Сколько раз повторить запрос, если Bitrix ответил "превышен лимит" запросов
_MAX_RETRIES = 5
_RETRY_DELAY_SEC = 2

# Отдельный, куда более редкий вид блокировки: если суммарное время
# выполнения конкретного метода превышает 480 секунд за последние 10 минут,
# Bitrix блокирует именно этот метод на 10 минут ("Method is blocked due to
# operation time limit") - это не то же самое, что 503 QUERY_LIMIT_EXCEEDED
# (там лимит на количество запросов, тут - на суммарное время их выполнения).
# Пришло с реального прогона на полной базе (~39к сделок). Ждём столько же,
# сколько держится блокировка, и пробуем ещё раз - но не бесконечно.
_OPERATION_TIME_LIMIT_MARKER = "operation time limit"
_OPERATION_TIME_LIMIT_WAIT_SEC = 600
_OPERATION_TIME_LIMIT_MAX_RETRIES = 2

# Bitrix24 считает нагрузку "дырявым ведром": счётчик запросов растёт
# с каждым вызовом и стекает со скоростью 2/сек (на обычных тарифах).
# Если держаться строго в этом темпе - лимит не всплывёт вообще, и не
# будет риска "систематического превышения", за которое Bitrix блокирует
# вебхук целиком. Поэтому не полагаемся только на повтор при 503,
# а сами тормозим себя перед каждым запросом.
_MIN_SECONDS_BETWEEN_REQUESTS = 0.55  # с запасом от лимита в 2/сек


class _MethodBlockedByTimeLimit(Exception):
    """Внутренний сигнал: конкретный метод временно заблокирован Bitrix
    по суммарному времени выполнения (см. комментарий у констант выше)."""


class BitrixClient:
    def __init__(self, webhook_url: str):
        self.webhook_url = webhook_url
        self._session = requests.Session()
        self._last_request_at: float = 0.0

    def _throttle(self) -> None:
        """Ждём, если с прошлого запроса прошло меньше минимального интервала."""
        elapsed = time.monotonic() - self._last_request_at
        wait = _MIN_SECONDS_BETWEEN_REQUESTS - elapsed
        if wait > 0:
            time.sleep(wait)
        self._last_request_at = time.monotonic()

    def _call(self, method: str, params: dict) -> dict:
        """Низкоуровневый вызов метода REST API с повтором при rate-limit,
        при блокировке метода по суммарному времени выполнения И при обрыве
        соединения (это не выдумка - реально ловили обрыв TLS-хендшейка на
        длинных прогонах в несколько тысяч запросов)."""
        for time_limit_attempt in range(1, _OPERATION_TIME_LIMIT_MAX_RETRIES + 2):
            try:
                return self._call_once(method, params)
            except _MethodBlockedByTimeLimit:
                if time_limit_attempt > _OPERATION_TIME_LIMIT_MAX_RETRIES:
                    raise RuntimeError(
                        f"Bitrix заблокировал метод {method} по времени выполнения - "
                        f"не помогло даже после {_OPERATION_TIME_LIMIT_MAX_RETRIES} "
                        f"ожиданий по {_OPERATION_TIME_LIMIT_WAIT_SEC}с"
                    )
                logger.warning(
                    "Bitrix: метод %s заблокирован по лимиту времени выполнения, "
                    "жду %sс и пробую ещё раз (%s/%s)",
                    method, _OPERATION_TIME_LIMIT_WAIT_SEC,
                    time_limit_attempt, _OPERATION_TIME_LIMIT_MAX_RETRIES,
                )
                time.sleep(_OPERATION_TIME_LIMIT_WAIT_SEC)

    def _call_once(self, method: str, params: dict) -> dict:
        url = f"{self.webhook_url}{method}"

        for attempt in range(1, _MAX_RETRIES + 1):
            self._throttle()
            try:
                response = self._session.post(url, json=params, timeout=30)
            except requests.RequestException as exc:
                logger.warning(
                    "Bitrix: обрыв соединения на методе %s, попытка %s/%s: %s",
                    method, attempt, _MAX_RETRIES, exc,
                )
                if attempt == _MAX_RETRIES:
                    raise
                time.sleep(_RETRY_DELAY_SEC)
                continue

            # Bitrix при превышении лимита запросов возвращает 503
            # с кодом ошибки QUERY_LIMIT_EXCEEDED - просто ждём и повторяем.
            if response.status_code == 503:
                logger.warning(
                    "Bitrix rate-limit, попытка %s/%s, жду %sс",
                    attempt, _MAX_RETRIES, _RETRY_DELAY_SEC,
                )
                time.sleep(_RETRY_DELAY_SEC)
                continue

            # Bitrix почти всегда возвращает осмысленный JSON с текстом ошибки
            # даже на 400/403 - читаем тело раньше, чем проверять HTTP-статус,
            # иначе raise_for_status() выстрелит первым и мы никогда не увидим
            # нормальное сообщение вида "Access denied" или "недостаточно прав".
            try:
                payload = response.json()
            except ValueError:
                payload = None

            if payload and (payload.get("error") or payload.get("error_description")):
                error_text = payload.get("error_description") or payload.get("error")
                if _OPERATION_TIME_LIMIT_MARKER in str(error_text).lower():
                    raise _MethodBlockedByTimeLimit(error_text)
                raise RuntimeError(
                    f"Bitrix API вернул ошибку на методе {method}: {error_text}"
                )

            response.raise_for_status()
            return payload

        raise RuntimeError(f"Bitrix API: не удалось выполнить {method} после {_MAX_RETRIES} попыток")

    def fetch_deals(
        self,
        category_ids: list[int] | None = None,
        select: list[str] | None = None,
        extra_filter: dict | None = None,
    ) -> Iterator[dict]:
        """Отдаёт сделки по одной (генератор), постранично обходя весь список.

        select - какие поля забирать. Если не передано, берём базовый набор.
        Кастомные поля (UF_CRM_...) добавляй сюда же, когда узнаешь их коды
        в конкретном аккаунте Битрикса.
        """
        if select is None:
            select = [
                "ID",
                "TITLE",
                "STAGE_ID",
                "CATEGORY_ID",
                "OPPORTUNITY",
                "CURRENCY_ID",
                "CONTACT_ID",
                "COMPANY_ID",
                "DATE_CREATE",
                "DATE_MODIFY",
                "BEGINDATE",  # "Дата начала" - в карточке ОП MIGRATE подписано как "Взял в работу (Авто)", к демо/тесту отношения не имеет (не путать с UF_CRM_1765182554288)
                "CLOSED",
                "SOURCE_ID",
                "SOURCE_DESCRIPTION",  # "Дополнительно об источнике" - ссылка страницы заявки, переезжает из лида -> bitrixsourceurl
                "UF_CRM_1726477474020",  # "ID Б.О." - внутренний номер объекта
                "UF_CRM_1730185143",  # "Дата и время онлайн встречи" (старое, использует только Altcraft)
                "UF_CRM_1763123058634",  # "Дата и время назначенной онлайн встречи" (актуальное, для Mindbox)
                "UF_CRM_1753866417857",  # "Категория отеля" - значения A/B/C
                "UF_CRM_1755008264988",  # "Причина отказа" (Дорого, Купили у конкурента и т.п.)
                "UF_CRM_6A8D4B260F4BF",  # "Причина невалидности лида" (Брак, Дубль, Тест и т.п.)
                # --- поля для расширенной модели данных (bitrix_hotel_name и др.) ---
                "ASSIGNED_BY_ID",  # ответственный менеджер
                "UF_CRM_688A22AE671E1",  # "Название_объекта"
                "UF_CRM_1756470226",  # "Тип объекта сделка" (справочник COMPANY_TYPE)
                "UF_CRM_1756378867708",  # "Тип объекта" (список, запасной вариант)
                "UF_CRM_1752049151885",  # "Регион (сделка)" (адрес)
                "UF_CRM_671B4CCD1E7DF",  # "Текущее облачное решение в отеле" (PMS)
                "UF_CRM_1735217250897",  # "Продукт" (список, множественный)
                "UF_CRM_1753927978795",  # "Возражения" (текст)
                "UF_CRM_1755770701204",  # "Согласие на рассылки"
                "UF_CRM_1787917034",  # "Должность человека, через которого ведётся сделка"
                "UF_CRM_1788352782654",  # "До какого числа демо"
                "UF_CRM_1788958539216",  # "До какого числа тест"
                "UF_CRM_1788954998204",  # "Дата выдачи теста(Авто)" -> bitrixbegindate (было скрыто правами до 2026-11-03)
                "UF_CRM_1789561704829",  # "Контакт не установлен - Причина" (список) -> bitrixnocontactreason
                "UF_CRM_1794383260417",  # "Возражения" (список, новый, 5 вариантов) -> bitrixobjectionlist (задача менеджера 2026-11-11)
                # Поля воронки "Менеджеры ОП" (93), которые реально заполняются с 09.2026
                # -> mapping._managers_op_fields (задача менеджера 2026-11-11, «все поля»)
                "UF_CRM_1743671797",  # "Ссылка на анкету"
                "UF_CRM_1730185143",  # "Дата и время звонка"
                "UF_CRM_66F65D0B19955",  # "Номерной фонд отеля"
                "UF_CRM_1728055186118",  # "Сайты" (множ.)
                "UF_CRM_1752029363400",  # "Доп. подключенные сервисы для учета бронирований" (список, множ.)
                "UF_CRM_1726477220",  # "Лид - Менеджер" (сотрудник)
                "UF_CRM_1754554611989",  # "Средняя стоимость за ночь"
                "UF_CRM_6A8D4B25DAC35",  # "Средняя стоимость ночи" (дубль, запасной)
                "UF_CRM_1754556963794",  # "Комментарий от лид-менеджера для ведущего менеджера"
                "UF_CRM_1791975987184",  # "Взял в работу (Авто)"
                "UF_CRM_1765185223669",  # "Дата взятия в работу" (ручное, запасное)
                "UF_CRM_1744892120454",  # "Дата выхода на лпр"
                "UF_CRM_1753928160811",  # "Кто лпр"
                "UF_CRM_1788775258543",  # "Причина согласия на встречу?" (список, множ.)
                "UF_CRM_1747387755780",  # "Дата и время проведения онлайн встречи"
                "UF_CRM_1744894509723",  # "Дата передачи Ведущему менеджеру"
                "UF_CRM_1751448258428",  # "Дата контакта для ведущего менеджера"
                "UF_CRM_1774516395",  # "Менеджер контроля" (сотрудник)
                "UF_CRM_1752069542970",  # "Вероятность оплаты" (список)
                "UF_CRM_1744892060694",  # "Дата первого касания"
                "UF_CRM_1794382676671",  # "Дата следующего касания"
            ]

        filter_ = {}
        if category_ids:
            filter_["CATEGORY_ID"] = category_ids
        if extra_filter:
            # например {">DATE_MODIFY": "..."} или {"CONTACT_ID": [...]} - для частого прогона
            filter_.update(extra_filter)

        start = 0
        while True:
            payload = self._call(
                "crm.deal.list",
                {
                    "select": select,
                    "filter": filter_,
                    "start": start,
                    "order": {"ID": "ASC"},
                },
            )
            deals = payload.get("result", [])
            if not deals:
                break

            yield from deals

            # Bitrix сам подсказывает смещение для следующей страницы.
            # Если ключа "next" нет - список закончился.
            if "next" not in payload:
                break
            start = payload["next"]

    def fetch_contacts_by_ids(self, contact_ids: list[int]) -> dict[int, dict]:
        """Забирает контакты пачками по 50 ID (это же лимит страницы Битрикса,
        так что filter по <=50 ID гарантированно вернёт их все за один вызов).

        Возвращает словарь {contact_id: {EMAIL: ..., PHONE: ...}} для удобного
        джойна со сделками дальше в mapping.py.
        """
        result: dict[int, dict] = {}
        unique_ids = sorted(set(contact_ids))

        chunk_size = 50
        for i in range(0, len(unique_ids), chunk_size):
            chunk = unique_ids[i : i + chunk_size]

            payload = self._call(
                "crm.contact.list",
                {
                    "select": [
                        "ID", "NAME", "LAST_NAME", "EMAIL", "PHONE",
                        "POST", "COMPANY_ID",
                        "UF_CRM_1752049531999",  # "Должность контакт" (список)
                        "UF_CRM_1752053906415",  # "лпр\лвр" (список)
                        "UF_CRM_688A22ADB0B36",  # "Название_объекта" на контакте
                    ],
                    "filter": {"ID": chunk},
                },
            )

            for contact in payload.get("result", []):
                result[int(contact["ID"])] = {
                    "email": _first_multifield_value(contact.get("EMAIL")),
                    "phone": _first_multifield_value(contact.get("PHONE")),
                    "name": contact.get("NAME") or "",
                    "last_name": contact.get("LAST_NAME") or "",
                    "post": contact.get("POST") or "",
                    "company_id": contact.get("COMPANY_ID") or "",
                    "post_enum": contact.get("UF_CRM_1752049531999") or "",
                    "decision_role_enum": contact.get("UF_CRM_1752053906415") or "",
                    "hotel_name": contact.get("UF_CRM_688A22ADB0B36") or "",
                }

        return result

    def fetch_company_info(self, company_ids: list[int]) -> dict[int, dict]:
        """Компании пачками по 50 ID. Нужны для названия компании и как
        запасной источник названия объекта / текущей PMS, когда на сделке
        эти поля пустые. Возвращает {company_id: {title, hotel_name, pms_enum}}."""
        result: dict[int, dict] = {}
        unique_ids = sorted({int(i) for i in company_ids if i})

        chunk_size = 50
        for i in range(0, len(unique_ids), chunk_size):
            chunk = unique_ids[i : i + chunk_size]
            payload = self._call(
                "crm.company.list",
                {
                    "select": [
                        "ID", "TITLE",
                        "UF_CRM_688A22AE08ABF",  # "Название_объекта" на компании
                        "UF_CRM_6718D6BF53721",  # "Текущее облачное решение" на компании
                    ],
                    "filter": {"ID": chunk},
                },
            )
            for company in payload.get("result", []):
                result[int(company["ID"])] = {
                    "title": company.get("TITLE") or "",
                    "hotel_name": company.get("UF_CRM_688A22AE08ABF") or "",
                    "pms_enum": company.get("UF_CRM_6718D6BF53721") or "",
                }
        return result

    def fetch_user_names(self, user_ids: list[int]) -> dict[str, str]:
        """Имена ответственных менеджеров (user.get). Вебхук может не иметь
        права «Пользователи» - тогда Bitrix отвечает «requires higher
        privileges». Это не должно ронять ночной синк: логируем один раз
        и возвращаем пустой словарь (bitrix_manager_name останется пустым,
        bitrix_manager_id заполнится в любом случае)."""
        ids = sorted({int(i) for i in user_ids if i})
        result: dict[str, str] = {}
        chunk_size = 50
        for i in range(0, len(ids), chunk_size):
            chunk = ids[i : i + chunk_size]
            try:
                payload = self._call("user.get", {"filter": {"ID": chunk}})
            except RuntimeError as exc:
                logger.warning(
                    "Имена менеджеров недоступны (user.get): %s. "
                    "bitrix_manager_name будет пустым; для заполнения дайте вебхуку право «Пользователи».",
                    exc,
                )
                return {}
            for user in payload.get("result", []):
                name = " ".join(p for p in (user.get("NAME"), user.get("LAST_NAME")) if p).strip()
                if name:
                    result[str(user["ID"])] = name
        return result

    def fetch_booking_starts(
        self, days_back: int = 30, days_forward: int = 60
    ) -> dict[str, dict[str, int]]:
        """Точное время начала встреч из модуля "Онлайн-запись" (booking).

        Зачем: онлайн-запись сама кладёт в поле сделки "Дата и время
        назначенной онлайн встречи" только дату (время всегда 00:00), а
        для Mindbox нужно время - достаём его прямо из записи (найдено
        2026-10-28 на сделке с записью 30.10 13:00, в поле было 00:00).

        Возвращает {"deal": {deal_id: unix_ts}, "contact": {contact_id: unix_ts}}.
        По контакту - запасной вариант: часть записей (~3%) привязана
        только к контакту и компании, без сделки. Если у сделки/контакта
        несколько записей - берём самую свежую по созданию (больший id):
        при переносе встречи актуальна новая запись. Отменённые записи
        API не отдаёт вообще (поля статуса у записи нет).

        Вебхуку нужно право "Онлайн-запись (booking)". Без него, как и при
        любом сбое этого API, не роняем синк: логируем и возвращаем пустые
        словари - время встречи тогда возьмётся из поля сделки, как раньше."""
        empty: dict[str, dict[str, int]] = {"deal": {}, "contact": {}}
        now = int(time.time())
        try:
            bookings = self._fetch_bookings_within(now - days_back * 86400, now + days_forward * 86400)
            links = self._fetch_booking_links([b["id"] for b in bookings])
        except (RuntimeError, requests.RequestException) as exc:
            logger.warning(
                "Онлайн-запись недоступна (%s) - время встреч возьмётся из поля сделки, "
                "проверьте право вебхука «Онлайн-запись (booking)».",
                exc,
            )
            return empty

        result = empty
        best_booking_id: dict[tuple[str, str], int] = {}
        for booking in bookings:
            start_ts = booking["datePeriod"]["from"]["timestamp"]
            for link in links.get(booking["id"], []):
                if link.get("moduleId") != "crm":
                    continue
                kind = {"DEAL": "deal", "CONTACT": "contact"}.get(link.get("entityTypeId"))
                if kind is None:
                    continue
                key = (kind, str(link["value"]))
                if booking["id"] > best_booking_id.get(key, 0):
                    best_booking_id[key] = booking["id"]
                    result[kind][key[1]] = start_ts
        return result

    def _fetch_bookings_within(self, date_from: int, date_to: int) -> list[dict]:
        """Все записи, попадающие в интервал (unix-время). Страницы по 50,
        ключа "next" этот метод не отдаёт - идём, пока страница полная."""
        bookings: list[dict] = []
        start = 0
        while True:
            payload = self._call(
                "booking.v1.booking.list",
                {
                    "filter": {"within": {"dateFrom": date_from, "dateTo": date_to}},
                    "order": {"id": "ASC"},
                    "start": start,
                },
            )
            page = payload.get("result", {}).get("booking", [])
            bookings.extend(page)
            if len(page) < 50:
                return bookings
            start += 50

    def _fetch_booking_links(self, booking_ids: list[int]) -> dict[int, list[dict]]:
        """Привязки записей к CRM (сделка/контакт/компания). У метода нет
        списочной версии - только по одной записи, поэтому собираем вызовы
        в batch по 50 (лимит batch в Bitrix): ~600 записей = ~12 запросов."""
        links: dict[int, list[dict]] = {}
        chunk_size = 50
        for i in range(0, len(booking_ids), chunk_size):
            chunk = booking_ids[i : i + chunk_size]
            payload = self._call(
                "batch",
                {
                    "halt": 0,
                    "cmd": {
                        f"b{bid}": f"booking.v1.booking.externalData.list?bookingId={bid}"
                        for bid in chunk
                    },
                },
            )
            batch_result = payload.get("result", {})
            # Ошибки отдельных команд batch не поднимает наверх - они лежат
            # в result_error, а не в общем "error" ответа.
            if batch_result.get("result_error"):
                logger.warning(
                    "Онлайн-запись: часть привязок не получена: %s",
                    str(batch_result["result_error"])[:300],
                )
            for key, value in (batch_result.get("result") or {}).items():
                links[int(key[1:])] = (value or {}).get("externalData", [])
        return links

    def fetch_extra_maps(self) -> dict[str, dict[str, str]]:
        """Справочники ID -> текст для полей расширенной модели данных.
        Все тянутся живьём (как стадии/воронки), не хардкодятся."""
        type_status = self._call("crm.status.list", {"filter": {"ENTITY_ID": "COMPANY_TYPE"}})
        return {
            # "Тип объекта сделка": crm_status -> STATUS_ID (UC_1VP3IO) -> название
            "hotel_type_status": {s["STATUS_ID"]: s["NAME"] for s in type_status.get("result", [])},
            # "Тип объекта" (обычный список) - запасной вариант
            "hotel_type_enum": self._fetch_enum_field_map("UF_CRM_1756378867708"),
            "current_pms_deal": self._fetch_enum_field_map("UF_CRM_671B4CCD1E7DF"),
            # на компании тот же справочник PMS, но с другими ID вариантов
            "current_pms_company": self._fetch_enum_field_map("UF_CRM_6718D6BF53721", entity="company"),
            "products": self._fetch_enum_field_map("UF_CRM_1735217250897"),
            "consent": self._fetch_enum_field_map("UF_CRM_1755770701204"),
            "post_deal": self._fetch_enum_field_map("UF_CRM_1787917034"),
            "post_contact": self._fetch_enum_field_map("UF_CRM_1752049531999", entity="contact"),
            "decision_role": self._fetch_enum_field_map("UF_CRM_1752053906415", entity="contact"),
            "no_contact_reason": self._fetch_enum_field_map("UF_CRM_1789561704829"),
            "objection_list": self._fetch_enum_field_map("UF_CRM_1794383260417"),
            # воронка "Менеджеры ОП"
            "booking_services": self._fetch_enum_field_map("UF_CRM_1752029363400"),
            "meeting_reason": self._fetch_enum_field_map("UF_CRM_1788775258543"),
            "payment_probability": self._fetch_enum_field_map("UF_CRM_1752069542970"),
        }

    def fetch_category_and_stage_maps(self) -> tuple[dict[str, str], dict[str, str]]:
        """Тянет живые названия воронок и стадий прямо из Bitrix при каждом
        запуске - раньше эти карты лежали в статичном JSON-файле и могли
        устареть (новую стадию в Bitrix создали - а в файле её нет, в
        профиль улетал сырой код вроде "C31:UC_DA6ZCW" вместо названия).
        Теперь такого не может случиться в принципе: свежая стадия
        подхватится уже следующим прогоном.

        Именно crm.category.list, а не crm.dealcategory.list - второй
        почему-то не отдаёт воронку по умолчанию (ID=0, "Отдел продаж"),
        из-за чего сделки в ней получали сырой номер "0" вместо названия
        (поймали на реальном dry-run). entityTypeId=2 - это сделки."""
        payload = self._call("crm.category.list", {"entityTypeId": 2})
        categories = payload.get("result", {}).get("categories", [])

        category_map = {str(cat["id"]): cat["name"] for cat in categories}

        stage_map: dict[str, str] = {}
        for cat in categories:
            stages_payload = self._call("crm.dealcategory.stage.list", {"id": cat["id"]})
            for stage in stages_payload.get("result", []):
                stage_map[stage["STATUS_ID"]] = stage["NAME"]

        return category_map, stage_map

    def fetch_spa_items(self, entity_type_id: int, select: list[str] | None = None) -> Iterator[dict]:
        """Отдаёт элементы смарт-процесса (SPA, например 1074 - офлайн
        регистрации на мероприятия) по одному, постранично обходя весь
        список - аналог fetch_deals, но для crm.item.list (смарт-процессы
        это отдельная сущность в Bitrix, не "Сделка")."""
        if select is None:
            select = ["id", "title", "categoryId", "stageId", "contactId", "contactIds"]

        start = 0
        while True:
            payload = self._call(
                "crm.item.list",
                {
                    "entityTypeId": entity_type_id,
                    "select": select,
                    "start": start,
                    "order": {"id": "ASC"},
                },
            )
            items = payload.get("result", {}).get("items", [])
            if not items:
                break

            yield from items

            if "next" not in payload:
                break
            start = payload["next"]

    def fetch_spa_category_map(self, entity_type_id: int) -> dict[str, str]:
        """Названия категорий (воронок) смарт-процесса - {id: название}."""
        payload = self._call("crm.category.list", {"entityTypeId": entity_type_id})
        categories = payload.get("result", {}).get("categories", [])
        return {str(cat["id"]): cat["name"] for cat in categories}

    def fetch_spa_stage_map(self, entity_type_id: int, category_ids: list[str]) -> dict[str, str]:
        """Названия стадий смарт-процесса по всем его категориям -
        {STATUS_ID: название}. У SPA, в отличие от сделок, нет метода
        вроде crm.dealcategory.stage.list - стадии тянутся через
        crm.status.list с ENTITY_ID вида "DYNAMIC_<entityTypeId>_STAGE_<id категории>"
        (формат подобран и проверен вживую на entityTypeId=1074)."""
        stage_map: dict[str, str] = {}
        for cid in category_ids:
            payload = self._call(
                "crm.status.list",
                {"filter": {"ENTITY_ID": f"DYNAMIC_{entity_type_id}_STAGE_{cid}"}},
            )
            for stage in payload.get("result", []):
                stage_map[stage["STATUS_ID"]] = stage["NAME"]
        return stage_map

    def fetch_source_map(self) -> dict[str, str]:
        """Тянет живые названия источников лида (SOURCE_ID -> название) -
        та же логика, что и для стадий: без статичного файла, без риска
        устареть."""
        payload = self._call("crm.status.list", {"filter": {"ENTITY_ID": "SOURCE"}})
        return {s["STATUS_ID"]: s["NAME"] for s in payload.get("result", [])}

    def fetch_hotel_category_map(self) -> dict[str, str]:
        """Поле "Категория отеля" (UF_CRM_1753866417857) - это список
        (enumeration), и crm.deal.list отдаёт для него внутренний ID
        варианта (например "2771"), а не букву "A"/"B"/"C" - поймали
        на реальной отправке: в Altcraft вместо буквы улетел сырой ID.
        Тянем живое соответствие ID -> буква, как и для стадий/воронок/
        источников - чтобы не хардкодить ID вариантов (могут поменяться,
        если кто-то отредактирует список в интерфейсе Bitrix)."""
        return self._fetch_enum_field_map("UF_CRM_1753866417857")

    def fetch_decline_reason_map(self) -> dict[str, str]:
        """Поле "Причина отказа" (UF_CRM_1755008264988) - тоже список
        (Дорого, Купили у конкурента, Негатив и т.п.), та же логика
        ID -> текст, что и для категории отеля."""
        return self._fetch_enum_field_map("UF_CRM_1755008264988")

    def fetch_lead_invalid_reason_map(self) -> dict[str, str]:
        """Поле "Причина невалидности лида" (UF_CRM_6A8D4B260F4BF) -
        список (Брак, Дубль, Тест, Не прошёл квалификацию, Гость партнёра),
        та же логика ID -> текст."""
        return self._fetch_enum_field_map("UF_CRM_6A8D4B260F4BF")

    def _fetch_enum_field_map(self, field_name: str, entity: str = "deal") -> dict[str, str]:
        """Общая логика для любого поля-списка (enumeration) на сделке
        (или на контакте/компании - параметр entity): тянет живое
        соответствие ID варианта -> текст варианта. См. комментарий в
        fetch_hotel_category_map - без этого в Altcraft улетает сырой
        внутренний ID вместо читаемого текста."""
        payload = self._call(
            f"crm.{entity}.userfield.list",
            {"filter": {"FIELD_NAME": field_name}},
        )
        results = payload.get("result", [])
        if not results:
            return {}
        items = results[0].get("LIST", [])
        return {item["ID"]: item["VALUE"] for item in items}


def _first_multifield_value(multifield: list[dict] | None) -> str | None:
    """Bitrix отдаёт email/телефон как список {VALUE, VALUE_TYPE, ID}
    (у контакта может быть несколько email/телефонов). Берём первый -
    для рассылок этого достаточно; если нужна конкретно "рабочая" почта,
    можно фильтровать по VALUE_TYPE == "WORK"."""
    if not multifield:
        return None
    return multifield[0].get("VALUE") or None
