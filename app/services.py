"""Операции для записей, которые пользователь вводит через веб-интерфейс."""
from datetime import date
import math

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from . import models
from .normalize import norm_inzh, norm_breed

MANUAL_SRC = "Ввод вручную"
BREEDS = ["Голштинская", "Чёрно-пёстрая", "Помесь", "Другая"]
ORIGINS = {"own": "Свой приплод", "import": "Импорт", "purchase": "Покупка"}

EVENT_SCHEMAS = {
    "insemination": {"title": "Осеменение", "model": models.Insemination, "animal_field": "animal_id", "fields": [
        ("date", "Дата", "date", True), ("bull_id", "Бык", "bull", False),
        ("sexed_semen", "Сексированное семя", "checkbox", False),
        ("technician", "Техник", "text", False), ("detection", "Способ выявления охоты", "text", False),
        ("ultrasound_date", "Дата УЗИ", "date", False),
        ("ultrasound_result", "Результат УЗИ", "pregnancy", False),
    ]},
    "calving": {"title": "Отёл", "model": models.Calving, "animal_field": "dam_id", "fields": [
        ("date", "Дата", "date", True), ("lactation_no", "Номер лактации", "int", False),
        ("ease", "Характер отёла", "text", False), ("calf_sex", "Пол телёнка", "sex", False),
        ("calf_weight_kg", "Вес телёнка, кг", "number", False), ("note", "Примечание", "text", False),
    ]},
    "milk": {"title": "Контрольная дойка", "model": models.MilkTest, "animal_field": "animal_id", "fields": [
        ("date", "Дата", "date", True), ("milk_kg", "Удой, кг", "number", False),
        ("fat_pct", "Жир, %", "number", False), ("protein_pct", "Белок, %", "number", False),
        ("scc", "СКК, тыс./мл", "int", False), ("dim", "Дни в доении", "int", False),
    ]},
    "treatment": {"title": "Лечение", "model": models.Treatment, "animal_field": "animal_id", "fields": [
        ("date", "Дата", "date", True), ("diagnosis", "Диагноз", "text", True),
        ("drug", "Препарат", "text", False), ("dose", "Доза", "text", False),
        ("route", "Способ применения", "text", False), ("course_days", "Курс, дней", "int", False),
        ("milk_withdrawal_days", "Срок ожидания по молоку, дней", "int", False),
        ("vet", "Ветврач", "text", False),
    ]},
    "vet": {"title": "Ветмероприятие / вакцинация", "model": models.VetMeasure, "animal_field": "animal_id", "fields": [
        ("date", "Дата", "date", True), ("kind", "Мероприятие", "text", True),
        ("drug_or_method", "Препарат или метод", "text", False), ("batch", "Серия", "text", False),
        ("result", "Результат", "text", False),
    ]},
    "movement": {"title": "Перемещение", "model": models.Movement, "animal_field": "animal_id", "fields": [
        ("date", "Дата", "date", True), ("from_group_id", "Из группы", "group", False),
        ("to_group_id", "В группу", "group", True), ("reason", "Причина", "text", False),
    ]},
    "disposal": {"title": "Выбытие", "model": models.Disposal, "animal_field": "animal_id", "fields": [
        ("date", "Дата", "date", True), ("kind", "Вид выбытия", "disposal_kind", True),
        ("reason", "Причина", "text", False), ("live_weight_kg", "Живой вес, кг", "number", False),
        ("act_no", "Номер акта", "text", False),
    ]},
}


def parse_event_values(event_type: str, values: dict, *, groups: set[int], bulls: set[int]):
    """Validate typed form fields for an animal event; returns (fields, errors)."""
    schema = EVENT_SCHEMAS[event_type]
    parsed, errors = {}, {}
    for name, label, kind, required in schema["fields"]:
        raw = str(values.get(name, "")).strip()
        if kind == "checkbox":
            parsed[name] = raw.lower() in {"1", "true", "on", "yes"}
            continue
        if not raw:
            if required:
                errors[name] = "Это поле обязательно."
            else:
                parsed[name] = None
            continue
        try:
            if kind == "date":
                value = date.fromisoformat(raw)
                if value > date.today():
                    raise ValueError
            elif kind == "int":
                value = int(raw)
                if value < 0 or value > 2_147_483_647:
                    raise ValueError
            elif kind == "number":
                value = float(raw.replace(",", "."))
                if value < 0 or not math.isfinite(value):
                    raise ValueError
            elif kind == "group":
                value = int(raw)
                if value not in groups:
                    raise ValueError
            elif kind == "bull":
                value = int(raw)
                if value not in bulls:
                    raise ValueError
            elif kind == "pregnancy":
                if raw not in {"pregnant", "open"}:
                    raise ValueError
                value = raw
            elif kind == "sex":
                if raw not in {"F", "M"}:
                    raise ValueError
                value = raw
            elif kind == "disposal_kind":
                if raw not in {"sold", "left", "culled", "died"}:
                    raise ValueError
                value = raw
            else:
                value = raw
                column = schema["model"].__table__.columns[name]
                max_length = getattr(column.type, "length", None) or 1000
                if len(value) > max_length:
                    raise ValueError
            parsed[name] = value
        except (ValueError, OverflowError):
            errors[name] = "Проверьте значение поля."
    return parsed, errors


class ValidationError(Exception):
    def __init__(self, errors: dict[str, str], existing_id: int | None = None):
        self.errors = errors
        self.existing_id = existing_id


def create_animal(session: Session, values: dict, owner_id: int | None = None) -> models.Animal:
    errors = {}
    inzh = norm_inzh(values.get("inzh"))
    if not inzh:
        errors["inzh"] = "Укажите ИНЖ в формате KZT и 9 цифр."
    elif session.scalar(select(models.Animal.id).where(models.Animal.inzh == inzh)):
        errors["inzh"] = "Такой ИНЖ уже есть в базе."
    inv_raw = values.get("inv_no", "").strip()
    try:
        inv_no = int(inv_raw)
        if inv_no < 1:
            raise ValueError
    except ValueError:
        inv_no = None
        errors["inv_no"] = "Укажите положительный инвентарный номер."
    sex = values.get("sex")
    if sex not in {"F", "M"}:
        errors["sex"] = "Выберите пол животного."
    try:
        birth = date.fromisoformat(values.get("birth_date", ""))
        if birth > date.today():
            raise ValueError
    except ValueError:
        birth = None
        errors["birth_date"] = "Укажите корректную дату рождения."
    group_id = None
    try:
        group_id = int(values.get("group_id", ""))
    except (TypeError, ValueError):
        pass
    if not group_id or not session.get(models.Group, group_id):
        errors["group_id"] = "Выберите производственную группу."
    origin = values.get("origin_type", "own")
    if origin not in ORIGINS:
        errors["origin_type"] = "Выберите тип происхождения."
    arrival = None
    if origin != "own":
        if not (values.get("origin_country") or "").strip():
            errors["origin_country"] = "Укажите страну происхождения."
        try:
            arrival = date.fromisoformat(values.get("arrival_date", ""))
            if arrival > date.today():
                raise ValueError
        except ValueError:
            errors["arrival_date"] = "Укажите дату поступления не позже сегодняшнего дня."
    dam_id = None
    dam_raw = (values.get("dam") or "").strip()
    if dam_raw:
        if dam_raw.isdigit() and len(dam_raw) <= 5:
            dam_stmt = select(models.Animal.id).join(models.TagAssignment).where(
                models.TagAssignment.inv_no == int(dam_raw),
                or_(models.TagAssignment.valid_from.is_(None), models.TagAssignment.valid_from <= birth if birth else True),
                or_(models.TagAssignment.valid_to.is_(None), models.TagAssignment.valid_to >= birth if birth else True))
        else:
            dam_inzh = norm_inzh(dam_raw)
            dam_stmt = select(models.Animal.id).where(models.Animal.inzh == dam_inzh) if dam_inzh else select(models.Animal.id).where(False)
        if owner_id is not None:
            dam_stmt = dam_stmt.where(models.Animal.owner_id == owner_id)
        dam_matches = session.scalars(dam_stmt.limit(3)).all()
        if len(dam_matches) == 1:
            dam_id = dam_matches[0]
        else:
            errors["dam"] = "Мать не найдена однозначно. Проверьте ИНЖ или инвентарный номер на дату рождения."
    if errors:
        raise ValidationError(errors)
    animal = models.Animal(
        inzh=inzh, name=(values.get("name") or "").strip() or None,
        name_lc=(values.get("name") or "").strip().lower() or None, sex=sex,
        breed=norm_breed(values.get("breed")) if values.get("breed") else None,
        birth_date=birth, origin_type=origin,
        origin_country=(values.get("origin_country") or "").strip() or None,
        origin_country_no=(values.get("origin_country_no") or "").strip() or None,
        arrival_date=arrival,
        group_id=group_id, dam_id=dam_id, status="in_herd", note=(values.get("note") or "").strip() or None,
        owner_id=owner_id, needs_review=False,
    )
    sire_id = values.get("sire_id")
    if sire_id:
        try:
            candidate_sire = int(sire_id)
            if session.get(models.Bull, candidate_sire):
                animal.sire_bull_id = candidate_sire
        except ValueError:
            pass
    session.add(animal)
    session.flush()
    session.add(models.TagAssignment(animal_id=animal.id, inv_no=inv_no, valid_from=birth))
    session.commit()
    session.refresh(animal)
    return animal
