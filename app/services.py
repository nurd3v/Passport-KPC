"""Операции для записей, которые пользователь вводит через веб-интерфейс."""
from datetime import date

from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from . import models
from .normalize import norm_inzh, norm_breed

MANUAL_SRC = "Ввод вручную"
BREEDS = ["Голштинская", "Чёрно-пёстрая", "Помесь", "Другая"]
ORIGINS = {"own": "Свой приплод", "import": "Импорт", "purchase": "Покупка"}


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
