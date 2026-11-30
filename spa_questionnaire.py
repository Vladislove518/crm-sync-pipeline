"""
Анкета регистрации на мероприятие из смарт-процесса 1074 -> поля Mindbox.

Форма сайта (Contact Form 7 на WordPress, xmlId записи "cf7-...") кладёт в
Битрикс по отдельным полям только отель / номера / категорию, а всё
остальное - текстом в «Дополнительно об источнике» (sourceDescription):

    utm_source: manager8
    Имя: Иван Петров
    Email: ivan@example.com
    Телефон: +70000000000
    Должность: Управляющий отеля
    Название отеля: Demo Hotel
    Кол-во номеров: 14
    url: https://example.com/event/18-11-2026/?utm_source=manager8

Битрикс привязывает человека к старому контакту по телефону, а email
с формы в контакт не дописывает. Поэтому в Mindbox шлём email из анкеты,
а значения раскладываем по полям.
"""

import re

# event/eventcity из регистрации. Выключено, пока не проверено, что на
# изменение поля event не висят цепочки (иначе уйдут письма о прошедших событиях).
SEND_EVENT_FIELDS = False

# Ключи анкеты (как пишет форма) -> наши имена
_KEYS = {
    "имя": "name",
    "email": "email",
    "телефон": "phone",
    "должность": "post",
    "название отеля": "hotel",
    "кол-во номеров": "rooms",
    "тип отеля": "hotel_type",
    "url": "url",
    "utm_source": "utm_source",
    "utm_medium": "utm_medium",
    "utm_campaign": "utm_campaign",
}

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[a-z]{2,}$", re.I)
# /event/18-11-2026/ или /event/22-10-26/
_EVENT_URL_RE = re.compile(r"/event/(\d{2})-(\d{2})-(\d{2}|\d{4})(?:/|$|\?)")

# Коды городов как в Mindbox (поле eventcity). Остальное - транслит.
_CITY_CODES = {
    "москва": "msk", "санкт-петербург": "spb", "екатеринбург": "ekb",
    "ростов-на-дону": "rostov", "великий новгород": "novgorod",
}
_TRANSLIT = dict(zip(
    "абвгдеёжзийклмнопрстуфхцчшщъыьэюя",
    ["a", "b", "v", "g", "d", "e", "e", "zh", "z", "i", "y", "k", "l", "m", "n", "o", "p",
     "r", "s", "t", "u", "f", "kh", "ts", "ch", "sh", "shch", "", "y", "", "e", "yu", "ya"],
))


def parse_questionnaire(text: str | None) -> dict:
    """Текст «Ключ: значение» построчно -> {name, email, phone, ...}.
    Неизвестные ключи пропускаем."""
    result = {}
    for line in (text or "").splitlines():
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        field = _KEYS.get(key.strip().lower())
        value = value.strip()
        if field and value:
            result[field] = value
    return result


def city_from_title(title: str | None) -> str:
    """«Мероприятия, Вологда I партнеры» -> «Вологда». Записи с другим
    названием (например, имя отеля) и «Онлайн» - без города."""
    m = re.match(r"\s*Мероприятия[^,]*,\s*(.+)", title or "")
    if not m:
        return ""
    city = re.split(r"\s*[|,]\s*|\s+I\s+|\s+партн[её]ры", m.group(1), maxsplit=1, flags=re.I)[0].strip()
    return "" if city.lower() == "онлайн" else city


def city_code(city: str) -> str:
    key = city.strip().lower().replace("ё", "е")
    if not key:
        return ""
    if key in _CITY_CODES:
        return _CITY_CODES[key]
    code = "".join(_TRANSLIT.get(ch, "_" if ch in " -" else ch) for ch in key)
    return re.sub(r"_+", "_", re.sub(r"[^a-z0-9_]", "", code)).strip("_")


def event_date_from_url(url: str | None) -> str | None:
    """https://example.com/event/18-11-2026/ -> 2026-11-18"""
    m = _EVENT_URL_RE.search(url or "")
    if not m:
        return None
    day, month, year = m.groups()
    if len(year) == 2:
        year = "20" + year
    if not (1 <= int(month) <= 12 and 1 <= int(day) <= 31):
        return None
    return f"{year}-{month}-{day}"


def registration_email(item: dict) -> str | None:
    """Email из анкеты записи 1074 (или None, если анкеты/адреса нет)."""
    email = parse_questionnaire(item.get("sourceDescription")).get("email", "").strip().lower()
    return email if _EMAIL_RE.match(email) else None


def registration_custom_fields(item: dict) -> dict:
    """Поля клиента Mindbox из анкеты и названия записи 1074:
    dolzhnost / namehotel / numberofrooms / type / eventutmsource / eventutmmedium,
    плюс event (дата) и eventcity (код города), если включено SEND_EVENT_FIELDS."""
    q = parse_questionnaire(item.get("sourceDescription"))
    fields = {}
    if q.get("post"):
        fields["dolzhnost"] = q["post"]
    if q.get("hotel"):
        fields["namehotel"] = q["hotel"]
    if q.get("rooms"):
        fields["numberofrooms"] = q["rooms"]
    if q.get("hotel_type"):
        fields["type"] = q["hotel_type"]
    if q.get("utm_source"):
        fields["eventutmsource"] = q["utm_source"]
    if q.get("utm_medium"):
        fields["eventutmmedium"] = q["utm_medium"]

    event_date = event_date_from_url(q.get("url"))
    code = city_code(city_from_title(item.get("title")))
    # дату ставим только вместе с городом: онлайн-записи и записи без города
    # не должны попадать в офлайн-сегменты «по event + eventcity»
    if SEND_EVENT_FIELDS and event_date and code:
        fields["event"] = event_date
        fields["eventcity"] = code
    return fields
