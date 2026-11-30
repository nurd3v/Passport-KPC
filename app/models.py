"""Модель данных цифрового паспорта КРС.

Главные идеи:
1. Животное (Animal) идентифицируется по ИНЖ - он постоянный (ушная бирка РК).
2. Инвентарный номер (ошейник) НЕ уникален во времени: после выбытия коровы номер
   отдают новому телёнку. Поэтому номер хранится отдельно, с периодом действия
   (TagAssignment), а все события привязываются к animal_id, а не к номеру.
3. Каждое событие - в своей таблице (удобно считать и фильтровать), у каждого есть
   `src` - откуда строка пришла ("Осеменения!R15"), чтобы любую запись можно
   было проверить по исходному файлу.
4. Всё, что не удалось разобрать при импорте, попадает в ImportIssue
   (очередь на ручной разбор), а не теряется и не гадается.
"""
from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import Boolean, Date, DateTime, Float, ForeignKey, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .db import Base

# --- Допустимые значения (канонические) -------------------------------------
ROLES = {
    "zootechnician": "Зоотехник",
    "vet": "Ветврач",
    "operator": "Оператор",
    "manager": "Руководитель",
}
STATUSES = {
    "in_herd": "в стаде",
    "sold": "продано",
    "left": "выбыло",
    "culled": "выбраковано",
    "died": "пало",
    "unknown": "не определён",
}


class Group(Base):
    """Производственная группа (справочник)."""
    __tablename__ = "groups"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(60), unique=True)
    category: Mapped[str] = mapped_column(String(20), default="other")
    sort_order: Mapped[int] = mapped_column(Integer, default=0)


class Bull(Base):
    """Бык-производитель (справочник)."""
    __tablename__ = "bulls"
    id: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[str] = mapped_column(String(30), unique=True)
    name: Mapped[str] = mapped_column(String(60))
    breed: Mapped[str | None] = mapped_column(String(40))
    supplier: Mapped[str | None] = mapped_column(String(80))
    country: Mapped[str | None] = mapped_column(String(40))


class Animal(Base):
    __tablename__ = "animals"
    id: Mapped[int] = mapped_column(primary_key=True)
    # KZT + 9 цифр. NULL допустим: у части животных ИНЖ в исходных данных нет
    # или он продублирован (такие записи попадают в очередь на разбор).
    inzh: Mapped[str | None] = mapped_column(String(20), unique=True)
    name: Mapped[str | None] = mapped_column(String(60))
    name_lc: Mapped[str | None] = mapped_column(String(60), index=True)  # для поиска
    sex: Mapped[str] = mapped_column(String(1))  # F / M
    breed: Mapped[str | None] = mapped_column(String(40))
    birth_date: Mapped[date | None] = mapped_column(Date)

    origin_type: Mapped[str] = mapped_column(String(10), default="own")  # own/import/purchase
    origin_country: Mapped[str | None] = mapped_column(String(40))
    origin_country_no: Mapped[str | None] = mapped_column(String(40))
    arrival_date: Mapped[date | None] = mapped_column(Date)

    dam_id: Mapped[int | None] = mapped_column(ForeignKey("animals.id"))
    sire_bull_id: Mapped[int | None] = mapped_column(ForeignKey("bulls.id"))

    group_id: Mapped[int | None] = mapped_column(ForeignKey("groups.id"))
    status: Mapped[str] = mapped_column(String(10), default="in_herd")
    note: Mapped[str | None] = mapped_column(Text)
    needs_review: Mapped[bool] = mapped_column(Boolean, default=False)
    owner_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), index=True, nullable=True)
    photo_path: Mapped[str | None] = mapped_column(String(255))
    share_token: Mapped[str | None] = mapped_column(String(64), unique=True, index=True)

    group: Mapped["Group | None"] = relationship()
    sire: Mapped["Bull | None"] = relationship()
    dam: Mapped["Animal | None"] = relationship(remote_side="Animal.id")
    tags: Mapped[list["TagAssignment"]] = relationship(
        back_populates="animal", order_by="TagAssignment.valid_from"
    )
    owner: Mapped["User | None"] = relationship()


class TagAssignment(Base):
    """Какому животному принадлежал инв. № в какой период."""
    __tablename__ = "tag_assignments"
    id: Mapped[int] = mapped_column(primary_key=True)
    animal_id: Mapped[int] = mapped_column(ForeignKey("animals.id"))
    inv_no: Mapped[int] = mapped_column(Integer)
    valid_from: Mapped[date | None] = mapped_column(Date)  # None = с самого начала
    valid_to: Mapped[date | None] = mapped_column(Date)    # None = до сих пор
    animal: Mapped[Animal] = relationship(back_populates="tags")
    __table_args__ = (Index("ix_tag_inv_no", "inv_no"),)


# --- События -----------------------------------------------------------------
class _EventMixin:
    id: Mapped[int] = mapped_column(primary_key=True)
    src: Mapped[str | None] = mapped_column(String(40))  # "Лист!R15"


class Insemination(_EventMixin, Base):
    __tablename__ = "inseminations"
    animal_id: Mapped[int] = mapped_column(ForeignKey("animals.id"), index=True)
    date: Mapped[date] = mapped_column(Date)
    bull_id: Mapped[int | None] = mapped_column(ForeignKey("bulls.id"))
    sexed_semen: Mapped[bool] = mapped_column(Boolean, default=False)
    technician: Mapped[str | None] = mapped_column(String(60))
    detection: Mapped[str | None] = mapped_column(String(30))
    ultrasound_date: Mapped[date | None] = mapped_column(Date)
    ultrasound_result: Mapped[str | None] = mapped_column(String(10))  # pregnant/open
    bull: Mapped["Bull | None"] = relationship()


class Calving(_EventMixin, Base):
    __tablename__ = "calvings"
    dam_id: Mapped[int] = mapped_column(ForeignKey("animals.id"), index=True)
    date: Mapped[date] = mapped_column(Date)
    lactation_no: Mapped[int | None] = mapped_column(Integer)
    ease: Mapped[str | None] = mapped_column(String(20))  # easy/assisted/hard
    calf_sex: Mapped[str | None] = mapped_column(String(1))
    calf_weight_kg: Mapped[float | None] = mapped_column(Float)
    calf_id: Mapped[int | None] = mapped_column(ForeignKey("animals.id"))
    note: Mapped[str | None] = mapped_column(Text)


class MilkTest(_EventMixin, Base):
    __tablename__ = "milk_tests"
    animal_id: Mapped[int] = mapped_column(ForeignKey("animals.id"), index=True)
    date: Mapped[date] = mapped_column(Date)
    milk_kg: Mapped[float | None] = mapped_column(Float)
    fat_pct: Mapped[float | None] = mapped_column(Float)
    protein_pct: Mapped[float | None] = mapped_column(Float)
    scc: Mapped[int | None] = mapped_column(Integer)  # соматические клетки, тыс/мл
    dim: Mapped[int | None] = mapped_column(Integer)  # дни в доении


class Treatment(_EventMixin, Base):
    __tablename__ = "treatments"
    animal_id: Mapped[int] = mapped_column(ForeignKey("animals.id"), index=True)
    date: Mapped[date] = mapped_column(Date)
    diagnosis: Mapped[str] = mapped_column(String(60))      # канонический
    diagnosis_raw: Mapped[str | None] = mapped_column(String(80))
    drug: Mapped[str | None] = mapped_column(String(80))
    dose: Mapped[str | None] = mapped_column(String(40))
    route: Mapped[str | None] = mapped_column(String(30))
    course_days: Mapped[int | None] = mapped_column(Integer)
    milk_withdrawal_days: Mapped[int | None] = mapped_column(Integer)
    vet: Mapped[str | None] = mapped_column(String(60))


class VetMeasure(_EventMixin, Base):
    __tablename__ = "vet_measures"
    animal_id: Mapped[int] = mapped_column(ForeignKey("animals.id"), index=True)
    date: Mapped[date] = mapped_column(Date)
    kind: Mapped[str] = mapped_column(String(60))
    drug_or_method: Mapped[str | None] = mapped_column(String(120))
    batch: Mapped[str | None] = mapped_column(String(30))
    result: Mapped[str | None] = mapped_column(String(40))


class Movement(_EventMixin, Base):
    __tablename__ = "movements"
    animal_id: Mapped[int] = mapped_column(ForeignKey("animals.id"), index=True)
    date: Mapped[date] = mapped_column(Date)
    from_group_id: Mapped[int | None] = mapped_column(ForeignKey("groups.id"))
    to_group_id: Mapped[int | None] = mapped_column(ForeignKey("groups.id"))
    reason: Mapped[str | None] = mapped_column(String(60))
    from_group: Mapped["Group | None"] = relationship(foreign_keys=[from_group_id])
    to_group: Mapped["Group | None"] = relationship(foreign_keys=[to_group_id])


class Disposal(_EventMixin, Base):
    __tablename__ = "disposals"
    animal_id: Mapped[int] = mapped_column(ForeignKey("animals.id"), index=True)
    date: Mapped[date] = mapped_column(Date)
    kind: Mapped[str] = mapped_column(String(40))
    reason: Mapped[str | None] = mapped_column(String(120))
    live_weight_kg: Mapped[float | None] = mapped_column(Float)
    act_no: Mapped[str | None] = mapped_column(String(20))


# --- Служебные ---------------------------------------------------------------
class ImportIssue(Base):
    """Очередь на ручной разбор: что не удалось сопоставить при импорте."""
    __tablename__ = "import_issues"
    id: Mapped[int] = mapped_column(primary_key=True)
    sheet: Mapped[str] = mapped_column(String(40))
    row_no: Mapped[int | None] = mapped_column(Integer)
    severity: Mapped[str] = mapped_column(String(10), default="warning")  # info/warning/error
    code: Mapped[str] = mapped_column(String(40))
    message: Mapped[str] = mapped_column(Text)
    raw: Mapped[str | None] = mapped_column(Text)  # исходная строка в JSON
    resolved: Mapped[bool] = mapped_column(Boolean, default=False)


class AuditLog(Base):
    __tablename__ = "audit_log"
    id: Mapped[int] = mapped_column(primary_key=True)
    animal_id: Mapped[int] = mapped_column(ForeignKey("animals.id"), index=True)
    actor_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    event_type: Mapped[str] = mapped_column(String(24))
    record_id: Mapped[int] = mapped_column(Integer)
    action: Mapped[str] = mapped_column(String(12))
    before_json: Mapped[str | None] = mapped_column(Text)
    after_json: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)


class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(primary_key=True)
    login: Mapped[str] = mapped_column(String(40), unique=True)
    full_name: Mapped[str] = mapped_column(String(80))
    password_hash: Mapped[str] = mapped_column(String(200))
    role: Mapped[str] = mapped_column(String(20))
