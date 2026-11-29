"""Функции очистки данных: из «как кто написал» в единый вид.

Все словари соответствий собраны здесь, в одном месте. Если жюри или заказчик
скажет «эти две группы - разные», достаточно поправить словарь.
"""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta


def is_blank(v) -> bool:
    return v is None or (isinstance(v, float) and v != v) or (isinstance(v, str) and not v.strip())


def clean_str(v) -> str | None:
    return None if is_blank(v) else re.sub(r"\s+", " ", str(v)).strip()


# --- Числа и даты ------------------------------------------------------------
_DATE_FORMATS = ("%Y-%m-%d", "%d.%m.%Y", "%d.%m.%y", "%Y-%m-%d %H:%M:%S", "%d/%m/%Y", "%d-%m-%Y")


def parse_date(v) -> date | None:
    if is_blank(v):
        return None
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    if hasattr(v, "to_pydatetime"):  # pandas.Timestamp
        return v.to_pydatetime().date()
    if isinstance(v, (int, float)) and 30000 < v < 70000:  # серийный номер Excel
        return (datetime(1899, 12, 30) + timedelta(days=float(v))).date()
    s = str(v).strip()
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            pass
    return None


def parse_float(v) -> float | None:
    if is_blank(v):
        return None
    try:
        return float(str(v).strip().replace(",", ".").replace(" ", ""))
    except ValueError:
        return None


def parse_int(v) -> int | None:
    f = parse_float(v)
    return None if f is None else int(round(f))


# --- ИНЖ ---------------------------------------------------------------------
_CYR2LAT = str.maketrans({"К": "K", "Т": "T", "Z": "Z", "к": "K", "т": "T"})


def norm_inzh(v) -> str | None:
    """'KZ T1 98581599', 'kzt143738613', 'T126346630' -> 'KZT...' (KZT + 9 цифр)."""
    if is_blank(v):
        return None
    s = re.sub(r"\s+", "", str(v)).upper().translate(_CYR2LAT)
    if re.fullmatch(r"T\d{9}", s):
        s = "KZ" + s
    return s if re.fullmatch(r"KZT\d{9}", s) else None


# --- Справочники -------------------------------------------------------------
def _key(s) -> str:
    return re.sub(r"[\s.]+", " ", str(s).lower().replace("ё", "е")).strip()


# (каноническое название, категория, порядок)
GROUPS = [
    ("Карантин", "quarantine"),
    ("Родильное", "fresh"),
    ("Новотельные", "fresh"),
    ("Раздой", "milking"),
    ("Дойное 1", "milking"),
    ("Дойное 2", "milking"),
    ("Сухостой", "dry"),
    ("Нетели", "heifer"),
    ("Телки случного возраста", "heifer"),
    ("Телки 6-12 мес", "heifer"),
    ("Телки 3-6 мес", "heifer"),
    ("Телята до 3 мес", "calf"),
    ("Профилакторий", "sick"),
    ("Госпиталь", "sick"),
]
GROUP_CATEGORIES = {
    "milking": "Дойные коровы", "dry": "Сухостой", "fresh": "Отёл и новотельные",
    "heifer": "Тёлки и нетели", "calf": "Телята", "sick": "Лечение", "quarantine": "Карантин",
    "other": "Прочее",
}
_GROUP_ALIASES = {
    "дойная гр 1": "Дойное 1", "дойн 1": "Дойное 1", "дойн1": "Дойное 1",
    "дойная гр 2": "Дойное 2", "дойн 2": "Дойное 2",
    "сухостойные": "Сухостой",
}
_GROUP_MAP = {_key(n): n for n, _ in GROUPS} | _GROUP_ALIASES


def norm_group(v) -> str | None:
    return None if is_blank(v) else _GROUP_MAP.get(_key(v))


_BREED_MAP = {
    "голштинская": "Голштинская", "голштино фризская": "Голштинская", "голшт": "Голштинская",
    "черно пестрая": "Чёрно-пёстрая", "черно пестр": "Чёрно-пёстрая", "ч/п": "Чёрно-пёстрая",
    "ангус x голшт": "Помесь (ангус × голштин.)", "помесь (ангус)": "Помесь (ангус × голштин.)",
    "помесь": "Помесь",
}


def norm_breed(v) -> str | None:
    if is_blank(v):
        return None
    return _BREED_MAP.get(_key(v).replace("-", " "), clean_str(v))


_STATUS_MAP = {
    "в стаде": "in_herd", "продан": "sold", "продана": "sold", "выбыл": "left", "выбыла": "left",
    "выбракована": "culled", "выбракован": "culled", "погибла": "died", "погиб": "died",
}


def norm_status(v) -> str | None:
    return None if is_blank(v) else _STATUS_MAP.get(_key(v))


def norm_sex(v) -> str | None:
    if is_blank(v):
        return None
    k = _key(v)
    if k in ("тeлка", "телка", "т", "телочка", "ж"):
        return "F"
    if k in ("бычок", "б", "бык", "м"):
        return "M"
    return None


def parse_origin(v) -> tuple[str, str | None]:
    """'импорт, Германия' -> ('import', 'Германия')."""
    s = clean_str(v) or ""
    k = s.lower()
    country = s.split(",", 1)[1].strip() if "," in s else None
    if k.startswith("импорт"):
        return "import", country
    if k.startswith("покупка"):
        return "purchase", country
    return "own", None


_DIAG_KEYWORDS = [
    ("мастит", "Мастит"), ("эндометрит", "Эндометрит"), ("кетоз", "Кетоз"),
    ("послед", "Задержание последа"), ("пододерматит", "Пододерматит"), ("ламинит", "Ламинит"),
    ("мортелл", "Болезнь Мортелларо"), ("язва", "Язва подошвы"), ("хромот", "Хромота"),
    ("прерыван", "Прерывание стельности"), ("гипокальц", "Гипокальциемия"),
    ("парез", "Родильный парез"),
]


def norm_diagnosis(v) -> str | None:
    if is_blank(v):
        return None
    k = str(v).lower().replace("ё", "е")
    for kw, canon in _DIAG_KEYWORDS:
        if kw in k:
            return canon
    return None


def norm_vet_result(v) -> str | None:
    if is_blank(v):
        return None
    k = _key(v)
    if k in ("отр", "-", "отрицательно", "отрицательный"):
        return "отрицательно"
    if k in ("пол", "+", "положительно", "положительный"):
        return "положительно"
    return clean_str(v)


# --- Быки --------------------------------------------------------------------
_BULL_CODE = re.compile(r"\d{3}HO\d{5}|KZ-[A-Z]{2}-\d{4}")


class BullMatcher:
    """Сопоставляет «Maverick», '200HO11873', 'Арлан (KZ-HO-0418)' с быком из справочника."""

    def __init__(self, bulls):  # bulls: [(id, code, name)]
        self.by_code = {code.upper(): bid for bid, code, _ in bulls}
        self.by_name = {_key(name): bid for bid, _, name in bulls}

    def match(self, raw) -> int | None:
        if is_blank(raw):
            return None
        s = str(raw)
        m = _BULL_CODE.search(s.upper())
        if m and m.group(0) in self.by_code:
            return self.by_code[m.group(0)]
        k = _key(re.sub(r"[()]", " ", s))
        if k in self.by_name:
            return self.by_name[k]
        for name, bid in self.by_name.items():
            if name in k:
                return bid
        return None