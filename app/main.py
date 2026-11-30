"""Точка входа приложения."""
from datetime import date, datetime
from pathlib import Path
import re
import hashlib
import hmac
import os
import secrets
import json
from io import BytesIO
from uuid import uuid4
from statistics import median
from datetime import timedelta

from fastapi import Depends, FastAPI, HTTPException, Request, UploadFile, File, Form
from fastapi.responses import HTMLResponse, RedirectResponse, FileResponse, JSONResponse, Response
from starlette.middleware.sessions import SessionMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import and_, func, or_, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, selectinload
from pydantic import BaseModel, Field
import pandas as pd

from . import models, services
from .db import Base, engine, get_session, SessionLocal, upgrade_schema
from . import config

APP_DIR = Path(__file__).parent

app = FastAPI(title="Цифровой паспорт КРС")
app.mount("/static", StaticFiles(directory=str(APP_DIR / "static")), name="static")
templates = Jinja2Templates(directory=str(APP_DIR / "templates"))

_STAFF_ROLES = set(models.ROLES)
_EVENT_PERMISSIONS = {
    "manager": set(services.EVENT_SCHEMAS),
    "zootechnician": {"insemination", "calving", "milk", "movement", "disposal"},
    "vet": {"treatment", "vet"},
    "operator": {"milk", "movement"},
}
_EVENT_READ_PERMISSIONS = {
    "zootechnician": {"insemination", "calving", "milk", "movement", "disposal"},
    "vet": {"insemination", "calving", "milk", "treatment", "vet", "movement", "disposal"},
    "operator": {"milk", "movement"},
}
_EVENT_TYPE_BY_MODEL = {schema["model"]: event_type
                        for event_type, schema in services.EVENT_SCHEMAS.items()}


def _has_full_herd_access(request: Request) -> bool:
    return request.state.user["role"] in {"admin", *_STAFF_ROLES}


def _can_add_animals(request: Request) -> bool:
    return request.state.user["role"] in {"admin", "manager", "zootechnician", "user"}


def _can_edit_event(request: Request, event_type: str) -> bool:
    role = request.state.user["role"]
    return role == "admin" or event_type in _EVENT_PERMISSIONS.get(role, set()) or role == "user"


def _visible_event_types(request: Request) -> set[str]:
    role = request.state.user["role"]
    if role in {"admin", "manager", "user"}:
        return set(services.EVENT_SCHEMAS)
    return _EVENT_READ_PERMISSIONS.get(role, set())


class AssistantQuestion(BaseModel):
    message: str = Field(min_length=1, max_length=500)


@app.post("/api/assistant")
def assistant_reply(body: AssistantQuestion, request: Request, session: Session = Depends(get_session)):
    """Локальный помощник: отвечает только по данным текущей базы."""
    question = body.message.strip()
    q = question.lower()
    if not q:
        return {"answer": "Напишите вопрос о животных или данных хозяйства.", "links": []}

    # Сначала определяем запрос конкретного животного (ИНЖ, кличка или инв. №).
    token = re.search(r"(?<!\w)(?:kzt\s*)?\d{5,12}(?!\w)|(?:инв\.?\s*(?:№|номер)?\s*)\d{1,5}", question, re.I)
    if token:
        value = re.sub(r"\D", "", token.group(0))
        if len(value) <= 5:
            stmt = select(models.Animal).where(models.Animal.id.in_(
                select(models.TagAssignment.animal_id).where(models.TagAssignment.inv_no == int(value))))
        else:
            normalized = "KZT" + value[-9:]
            stmt = select(models.Animal).where(models.Animal.inzh.like(f"%{normalized[-9:]}%"))
        if not _has_full_herd_access(request):
            stmt = stmt.where(models.Animal.owner_id == request.state.user["id"])
        animals_found = session.scalars(stmt.options(selectinload(models.Animal.tags)).limit(6)).all()
        if len(animals_found) == 1:
            a = animals_found[0]
            tag = _current_tag(a)
            label = a.name or a.inzh or f"Животное {a.id}"
            answer = f"{label}: статус — {models.STATUSES.get(a.status, a.status)}; ИНЖ — {a.inzh or 'не указан'}; инв. № — {tag or 'не указан'}; порода — {a.breed or 'не указана'}; дата рождения — {a.birth_date.strftime('%d.%m.%Y') if a.birth_date else 'не указана'}."
            if a.needs_review:
                answer += " Запись помечена на проверку."
            return {"answer": answer, "links": [{"label": "Открыть паспорт", "url": f"/animals/{a.id}"}]}
        if animals_found:
            links = [{"label": (a.name or a.inzh or f"Животное {a.id}"), "url": f"/animals/{a.id}"} for a in animals_found]
            return {"answer": f"Нашёл несколько животных с этим инвентарным номером ({len(animals_found)} совпадений). Выберите нужное:", "links": links}
        return {"answer": "В базе не нашёл животное по этому номеру. Проверьте ИНЖ или инвентарный номер.", "links": []}

    if any(word in q for word in ("разбор", "ошибк", "проблем", "очеред")):
        if request.state.user["role"] != "admin":
            return {"answer": "Очередь импорта доступна только администратору.", "links": []}
        open_issues = session.scalar(select(func.count()).select_from(models.ImportIssue).where(models.ImportIssue.resolved.is_(False)))
        return {"answer": f"В очереди на ручной разбор {open_issues} нерешённых записей.", "links": [{"label": "Открыть очередь разбора", "url": "/issues"}]}

    if any(word in q for word in ("анализ", "сигнал", "удой", "стадо проверить")):
        return {"answer": "Я сравниваю последние контрольные дойки с предыдущими измерениями каждой коровы и отмечаю резкие изменения для проверки.", "links": [{"label": "Открыть анализ стада", "url": "/insights"}]}

    if any(word in q for word in ("сколько", "количество", "поголов", "стад")):
        owner_id = request.state.user["id"]
        is_admin = _has_full_herd_access(request)
        if any(word in q for word in ("лечен", "лечени")):
            model, label = models.Treatment, "Записей о лечении"
        elif "осемен" in q:
            model, label = models.Insemination, "Записей об осеменении"
        elif "отел" in q or "отёл" in q:
            model, label = models.Calving, "Записей об отёлах"
        elif "дойк" in q or "молок" in q:
            model, label = models.MilkTest, "Контрольных доек"
        else:
            model, label = models.Animal, "Животных"
        event_type = _EVENT_TYPE_BY_MODEL.get(model)
        if event_type and event_type not in _visible_event_types(request):
            return {"answer": "Эти записи недоступны для вашей рабочей роли.", "links": []}
        stmt = select(func.count()).select_from(model)
        if not _has_full_herd_access(request):
            if model is models.Animal:
                stmt = stmt.where(models.Animal.owner_id == owner_id)
            else:
                animal_fk = models.Calving.dam_id if model is models.Calving else model.animal_id
                stmt = stmt.join(models.Animal, animal_fk == models.Animal.id).where(models.Animal.owner_id == owner_id)
        total = session.scalar(stmt) or 0
        if model is models.Animal:
            animal_count = select(func.count()).select_from(models.Animal).where(models.Animal.status == "in_herd")
            if not _has_full_herd_access(request):
                animal_count = animal_count.where(models.Animal.owner_id == owner_id)
            in_herd = session.scalar(animal_count) or 0
            return {"answer": f"В базе {total} животных, из них {in_herd} числятся в стаде.", "links": [{"label": "Список животных", "url": "/animals"}]}
        return {"answer": f"{label}: {total}.", "links": []}

    links = [{"label": "Список животных", "url": "/animals"}]
    if request.state.user["role"] == "admin":
        links.extend([{"label": "Очередь разбора", "url": "/issues"},
                      {"label": "Сотрудники", "url": "/team"}])
    return {"answer": "Пока я умею искать животное по ИНЖ или инв. №, показывать число животных и записей, а также считать вопросы импорта. Например: «Найди KZT…», «Сколько животных в стаде?» или «Сколько записей на разборе?»", "links": links}

# Создаём таблицы при старте (для хакатона достаточно, миграции - потом).
Base.metadata.create_all(engine)
upgrade_schema()


def _hash_password(password: str, salt: bytes | None = None) -> str:
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 310_000)
    return f"pbkdf2_sha256${salt.hex()}${digest.hex()}"


def _password_ok(password: str, encoded: str) -> bool:
    try:
        scheme, salt, expected = encoded.split("$")
        actual = _hash_password(password, bytes.fromhex(salt)).split("$")[-1]
        return scheme == "pbkdf2_sha256" and hmac.compare_digest(actual, expected)
    except (ValueError, TypeError):
        return False


@app.on_event("startup")
def ensure_admin():
    with SessionLocal() as session:
        if session.scalar(select(models.Group.id).limit(1)) is None:
            session.add(models.Group(name="Личное хозяйство", category="other", sort_order=1))
        if config.ADMIN_LOGIN and len(config.ADMIN_PASSWORD) >= 12:
            user = session.scalar(select(models.User).where(models.User.login == config.ADMIN_LOGIN))
            if user is None:
                session.add(models.User(login=config.ADMIN_LOGIN, full_name=config.ADMIN_NAME,
                                        password_hash=_hash_password(config.ADMIN_PASSWORD), role="admin"))
            else:
                user.role = "admin"
                user.password_hash = _hash_password(config.ADMIN_PASSWORD)
                user.full_name = config.ADMIN_NAME or user.full_name
        session.commit()


@app.middleware("http")
async def authentication_gate(request: Request, call_next):
    path = request.url.path
    if path.startswith("/static/") or path.startswith("/shared/") or path in {"/login", "/register", "/health"}:
        return await call_next(request)
    uid = request.session.get("user_id")
    # Публичная стартовая страница даёт выбрать модуль; остальные разделы
    # по-прежнему требуют входа.
    if path == "/" and not uid:
        return await call_next(request)
    user = None
    if uid:
        with SessionLocal() as session:
            user = session.get(models.User, uid)
            if user:
                request.state.user = {"id": user.id, "login": user.login, "name": user.full_name, "role": user.role}
                request.session["role"] = user.role
    if not user:
        request.session.clear()
        if path.startswith("/api/"):
            return JSONResponse({"detail": "Требуется вход"}, status_code=401)
        return RedirectResponse(f"/login?next={path}", status_code=303)
    if (path.startswith("/issues") or path.startswith("/team")) and user.role != "admin":
        return HTMLResponse("Доступ доступен только администратору.", status_code=403)
    return await call_next(request)


# Starlette applies the most recently added middleware first. Sessions must wrap
# the authentication gate so request.session is available inside it.
app.add_middleware(SessionMiddleware, secret_key=config.SECRET_KEY, same_site="lax",
                   https_only=os.getenv("COOKIE_HTTPS_ONLY", "0") == "1")


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request, error: str = "", next: str = ""):
    return templates.TemplateResponse(request, "login.html", {"error": error, "active": "", "next": next})


@app.post("/login")
async def login(request: Request, login: str = Form(...), password: str = Form(...), next: str = Form("")):
    with SessionLocal() as session:
        user = session.scalar(select(models.User).where(models.User.login == login.strip().lower()))
        if len(password) > 256 or not user or not _password_ok(password, user.password_hash):
            return templates.TemplateResponse(request, "login.html", {
                "error": "Неверный логин или пароль", "active": "", "next": next,
            }, status_code=401)
        uid = user.id
        role = user.role
    request.session.clear()
    request.session["user_id"] = uid
    request.session["role"] = role
    destination = next if next.startswith("/") and not next.startswith("//") and "\\" not in next else "/"
    return RedirectResponse(destination, status_code=303)


@app.get("/register", response_class=HTMLResponse)
def register_page(request: Request, error: str = ""):
    return templates.TemplateResponse(request, "register.html", {"error": error, "active": ""})


@app.post("/register")
async def register(request: Request, login: str = Form(...), full_name: str = Form(...), password: str = Form(...), password_confirm: str = Form(...)):
    login = login.strip().lower()
    full_name = full_name.strip()
    if not re.fullmatch(r"[a-z0-9_.-]{3,40}", login):
        error = "Логин: 3–40 символов, латинские буквы, цифры, точка, дефис или подчёркивание."
    elif not full_name or len(full_name) > 80:
        error = "Укажите имя (до 80 символов)."
    elif len(password) < 10 or len(password) > 256:
        error = "Пароль должен содержать от 10 до 256 символов."
    elif password != password_confirm:
        error = "Пароли не совпадают."
    else:
        error = ""
    with SessionLocal() as session:
        if not error and session.scalar(select(models.User.id).where(models.User.login == login)):
            error = "Такой логин уже занят."
        if error:
            return templates.TemplateResponse(request, "register.html", {"error": error, "active": ""}, status_code=422)
        user = models.User(login=login, full_name=full_name, password_hash=_hash_password(password), role="user")
        session.add(user)
        session.commit()
        request.session["user_id"] = user.id
        request.session["role"] = "user"
    return RedirectResponse("/", status_code=303)


@app.post("/logout")
def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/login", status_code=303)


@app.get("/team", response_class=HTMLResponse)
def team_page(request: Request, created: int = 0, error: str = "",
              session: Session = Depends(get_session)):
    users = session.scalars(select(models.User).order_by(models.User.full_name)).all()
    return templates.TemplateResponse(request, "team.html", {
        "active": "team", "users": users, "roles": models.ROLES,
        "assignable_roles": {**models.ROLES, "user": "Владелец животных"},
        "created": created, "error": error,
    })


@app.post("/team/create")
async def team_create(request: Request, session: Session = Depends(get_session)):
    form = await request.form()
    login = str(form.get("login", "")).strip().lower()
    full_name = str(form.get("full_name", "")).strip()
    password = str(form.get("password", ""))
    role = str(form.get("role", ""))
    error = ""
    if not re.fullmatch(r"[a-z0-9_.-]{3,40}", login):
        error = "Логин: 3–40 символов, латинские буквы, цифры, точка, дефис или подчёркивание."
    elif not full_name or len(full_name) > 80:
        error = "Укажите имя сотрудника (до 80 символов)."
    elif role not in models.ROLES:
        error = "Выберите роль сотрудника."
    elif len(password) < 10 or len(password) > 256:
        error = "Пароль должен содержать от 10 до 256 символов."
    elif session.scalar(select(models.User.id).where(models.User.login == login)):
        error = "Такой логин уже занят."
    if error:
        users = session.scalars(select(models.User).order_by(models.User.full_name)).all()
        return templates.TemplateResponse(request, "team.html", {
            "active": "team", "users": users, "roles": models.ROLES,
            "assignable_roles": {**models.ROLES, "user": "Владелец животных"},
            "created": 0, "error": error,
        }, status_code=422)
    session.add(models.User(login=login, full_name=full_name,
        password_hash=_hash_password(password), role=role))
    session.commit()
    return RedirectResponse("/team?created=1", status_code=303)


@app.post("/team/{user_id}/role")
async def team_change_role(request: Request, user_id: int, session: Session = Depends(get_session)):
    form = await request.form()
    role = str(form.get("role", ""))
    user = session.get(models.User, user_id)
    if not user or user.role == "admin" or role not in {**models.ROLES, "user": "Владелец животных"}:
        raise HTTPException(400, "Нельзя изменить эту роль")
    user.role = role
    session.commit()
    return RedirectResponse("/team", status_code=303)

# --- Подписи для шаблонов ----------------------------------------------------
_SEX = {"F": "Самка", "M": "Самец"}
_ORIGIN = {"own": "Свой приплод", "import": "Импорт", "purchase": "Покупка"}
_US = {"pregnant": "стельна", "open": "не стельна"}
_PROBLEM_CATEGORIES = {
    "equipment": "Оборудование",
    "milk_quality": "Качество молока",
    "animal_health": "Здоровье животных",
    "utilities": "Коммуникации и инфраструктура",
    "safety": "Охрана труда и безопасность",
    "other": "Другое",
}
_PROBLEM_PRIORITIES = {"low": "Низкий", "normal": "Обычный", "high": "Высокий", "critical": "Критический"}
_PROBLEM_STATUSES = {"open": "Открыта", "in_progress": "В работе", "resolved": "Решена"}
_HANDOVER_SHIFTS = {"morning": "Утренняя", "evening": "Вечерняя", "night": "Ночная"}
_HANDOVER_PRIORITIES = {"normal": "Обычный", "high": "Высокий", "critical": "Срочный"}
_HANDOVER_STATUSES = {"open": "Ожидает передачи", "accepted": "Принято сменой", "done": "Выполнено"}


def _current_tag(animal: models.Animal) -> int | None:
    """Действующий инв. № (период без даты окончания), иначе последний."""
    if not animal.tags:
        return None
    open_ = [t for t in animal.tags if t.valid_to is None]
    return (open_ or animal.tags)[-1].inv_no


templates.env.filters["fdate"] = lambda d: d.strftime("%d.%m.%Y") if d else "—"
templates.env.filters["fdatetime"] = lambda d: d.strftime("%d.%m.%Y %H:%M") if d else "—"
templates.env.globals.update(
    STATUSES=models.STATUSES, SEX=_SEX, ORIGIN=_ORIGIN, current_tag=_current_tag
)

# Какие таблицы показывать на главной: (название, модель, страница или None)
_TABLES = [
    ("Животные", models.Animal, "/animals"),
    ("Осеменения", models.Insemination, None),
    ("Отёлы", models.Calving, None),
    ("Контрольные дойки", models.MilkTest, None),
    ("Лечения", models.Treatment, None),
    ("Ветмероприятия", models.VetMeasure, None),
    ("Перемещения", models.Movement, None),
    ("Выбытия", models.Disposal, None),
    ("На ручной разбор", models.ImportIssue, "/issues"),
]


def _j(*parts) -> str:
    return " · ".join(str(p) for p in parts if p) or "—"


def _status_for_disposal(kind: str | None) -> str | None:
    raw = (kind or "").strip().lower()
    if raw in {"sold", "left", "culled", "died"}:
        return raw
    if "прод" in raw:
        return "sold"
    if "выбрак" in raw:
        return "culled"
    if "погиб" in raw or "пало" in raw or "падеж" in raw:
        return "died"
    if "выбыл" in raw or "выбыт" in raw:
        return "left"
    return None


def _snapshot(record) -> str:
    data = {}
    for column in record.__table__.columns:
        value = getattr(record, column.name)
        data[column.name] = value.isoformat() if hasattr(value, "isoformat") else value
    return json.dumps(data, ensure_ascii=False, default=str)


def _audit_event(session: Session, actor: dict, animal_id: int, event_type: str,
                 record_id: int, action: str, before: str | None, after: str | None):
    session.add(models.AuditLog(animal_id=animal_id, actor_id=actor["id"],
        event_type=event_type, record_id=record_id, action=action,
        before_json=before, after_json=after))


def _event_form_ctx(session: Session, animal: models.Animal, event_type: str,
                    record=None, errors=None, values=None):
    schema = services.EVENT_SCHEMAS[event_type]
    if values is None:
        values = {}
        if record:
            for name, _, kind, _ in schema["fields"]:
                value = getattr(record, name)
                values[name] = "" if value is None else (value.isoformat() if hasattr(value, "isoformat") else value)
    return {
        "active": "animals", "animal": animal, "event_type": event_type,
        "schema": schema, "values": values, "errors": errors or {},
        "today": date.today().isoformat(),
        "groups": session.scalars(select(models.Group).order_by(models.Group.sort_order)).all(),
        "bulls": session.scalars(select(models.Bull).order_by(models.Bull.name)).all(),
        "record": record,
    }


def _visible_animal(session: Session, request: Request, animal_id: int):
    animal = session.get(models.Animal, animal_id)
    if not animal or (not _has_full_herd_access(request) and animal.owner_id != request.state.user["id"]):
        raise HTTPException(404, "Животное не найдено")
    return animal


def _events(s: Session, a: models.Animal) -> list[dict]:
    """Единая лента событий животного из всех таблиц (кроме контрольных доек)."""
    m, ev = models, []

    def add(model, col, event_type, kind, fmt, tone=""):
        for r in s.scalars(select(model).where(col == a.id)):
            ev.append(dict(date=r.date, kind=kind, text=fmt(r), src=r.src, tone=tone,
                           event_type=event_type, event_id=r.id))

    add(m.Insemination, m.Insemination.animal_id, "insemination", "Осеменение", lambda r: _j(
        f"бык {r.bull.name}" if r.bull else None,
        "сексированное" if r.sexed_semen else None,
        _US.get(r.ultrasound_result or "")))
    add(m.Calving, m.Calving.dam_id, "calving", "Отёл", lambda r: _j(
        f"лактация №{r.lactation_no}" if r.lactation_no else None, r.ease,
        f"телёнок {r.calf_weight_kg} кг" if r.calf_weight_kg else None))
    add(m.Treatment, m.Treatment.animal_id, "treatment", "Лечение", lambda r: _j(
        r.diagnosis, r.drug, f"молоко не сдавать {r.milk_withdrawal_days} дн."
        if r.milk_withdrawal_days else None), "warn")
    add(m.VetMeasure, m.VetMeasure.animal_id, "vet", "Ветмероприятие",
        lambda r: _j(r.kind, r.drug_or_method, r.result))
    add(m.Movement, m.Movement.animal_id, "movement", "Перемещение", lambda r: _j(
        f"{r.from_group.name if r.from_group else '—'} → "
        f"{r.to_group.name if r.to_group else '—'}", r.reason))
    add(m.Disposal, m.Disposal.animal_id, "disposal", "Выбытие",
        lambda r: _j({"sold": "Продано", "left": "Выбыло", "culled": "Выбраковка", "died": "Пало"}.get(r.kind, r.kind), r.reason, f"{r.live_weight_kg} кг" if r.live_weight_kg else None),
        "warn")
    return sorted(ev, key=lambda e: e["date"], reverse=True)


# --- Страницы ----------------------------------------------------------------
@app.get("/", response_class=HTMLResponse)
def index(request: Request, session: Session = Depends(get_session)):
    if not getattr(request.state, "user", None):
        return RedirectResponse("/login", status_code=303)
    user = request.state.user
    is_admin = user["role"] == "admin"
    has_full_herd = _has_full_herd_access(request)
    counts = []
    for title, model, href in _TABLES:
        if not is_admin and model is models.ImportIssue:
            continue
        event_type = _EVENT_TYPE_BY_MODEL.get(model)
        if event_type and event_type not in _visible_event_types(request):
            continue
        count_stmt = select(func.count()).select_from(model)
        if not has_full_herd:
            if model is models.Animal:
                count_stmt = count_stmt.where(models.Animal.owner_id == user["id"])
            else:
                animal_fk = models.Calving.dam_id if model is models.Calving else model.animal_id
                count_stmt = count_stmt.join(models.Animal, animal_fk == models.Animal.id).where(
                    models.Animal.owner_id == user["id"])
        if event_type:
            href = f"/records/{event_type}"
        counts.append((title, session.scalar(count_stmt) or 0, href))
    status_stmt = select(models.Animal.status, func.count()).group_by(models.Animal.status)
    if not has_full_herd:
        status_stmt = status_stmt.where(models.Animal.owner_id == user["id"])
    by_status = dict(session.execute(status_stmt).all())
    group_names = {g.id: g.name for g in session.scalars(select(models.Group).order_by(models.Group.sort_order))}
    group_counts = {gid: {status: 0 for status in models.STATUSES} for gid in group_names}
    group_counts[None] = {status: 0 for status in models.STATUSES}
    groups_query = select(models.Animal.group_id, models.Animal.status, func.count())
    if not has_full_herd:
        groups_query = groups_query.where(models.Animal.owner_id == user["id"])
    for group_id, animal_status, count in session.execute(
        groups_query.group_by(models.Animal.group_id, models.Animal.status)
    ):
        group_counts.setdefault(group_id, {status: 0 for status in models.STATUSES})[animal_status] = count
    incomplete = session.scalar(select(func.count()).select_from(models.Animal).where(
        _incomplete_animal_condition())) or 0
    if not has_full_herd:
        incomplete = session.scalar(select(func.count()).select_from(models.Animal).where(
            models.Animal.owner_id == user["id"], _incomplete_animal_condition())) or 0
    return templates.TemplateResponse(request, "index.html", {
        "active": "home", "counts": counts, "by_status": by_status,
        "group_names": group_names, "group_counts": group_counts,
        "status_columns": list(models.STATUSES.items()), "incomplete_count": incomplete})


_RECORD_DETAILS = {
    "insemination": (models.Insemination, "animal_id", "Осеменения"),
    "calving": (models.Calving, "dam_id", "Отёлы"),
    "milk": (models.MilkTest, "animal_id", "Контрольные дойки"),
    "treatment": (models.Treatment, "animal_id", "Лечения"),
    "vet": (models.VetMeasure, "animal_id", "Ветмероприятия"),
    "movement": (models.Movement, "animal_id", "Перемещения"),
    "disposal": (models.Disposal, "animal_id", "Выбытия"),
}
_RECORD_LABELS = {
    "insemination": ["Бык", "Техник", "Результат УЗИ"],
    "calving": ["Лактация", "Пол телёнка", "Вес телёнка, кг", "Примечание"],
    "milk": ["Удой, кг", "Жир, %", "Белок, %", "Соматические клетки"],
    "treatment": ["Диагноз", "Препарат", "Доза", "Ветеринар"],
    "vet": ["Мероприятие", "Препарат или метод", "Результат"],
    "movement": ["Из группы", "В группу", "Причина"],
    "disposal": ["Вид выбытия", "Причина", "Живой вес, кг", "Номер акта"],
}


@app.get("/records/{kind}", response_class=HTMLResponse)
def records_list(request: Request, kind: str, page: int = 1, session: Session = Depends(get_session)):
    entry = _RECORD_DETAILS.get(kind)
    if not entry:
        raise HTTPException(404, "Раздел записей не найден")
    if kind not in _visible_event_types(request):
        raise HTTPException(403, "Нет доступа к этому разделу")
    model, animal_field, title = entry
    page = max(page, 1)
    animal_fk = getattr(model, animal_field)
    stmt = select(model, models.Animal).join(models.Animal, animal_fk == models.Animal.id)
    if not _has_full_herd_access(request):
        stmt = stmt.where(models.Animal.owner_id == request.state.user["id"])
    total = session.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    page_size = 50
    rows = session.execute(stmt.order_by(model.date.desc(), model.id.desc())
                           .limit(page_size).offset((page - 1) * page_size)).all()
    items = []
    for record, animal in rows:
        if kind == "insemination":
            values = [record.bull.name if record.bull else None, record.technician, record.ultrasound_result]
        elif kind == "calving":
            values = [record.lactation_no, record.calf_sex, record.calf_weight_kg, record.note]
        elif kind == "milk":
            values = [record.milk_kg, record.fat_pct, record.protein_pct, record.scc]
        elif kind == "treatment":
            values = [record.diagnosis, record.drug, record.dose, record.vet]
        elif kind == "vet":
            values = [record.kind, record.drug_or_method, record.result]
        elif kind == "movement":
            values = [record.from_group.name if record.from_group else None,
                      record.to_group.name if record.to_group else None, record.reason]
        else:
            values = [record.kind, record.reason, record.live_weight_kg, record.act_no]
        details = [(label, value) for label, value in zip(_RECORD_LABELS[kind], values)
                   if value not in (None, "")]
        items.append({"record": record, "animal": animal, "details": details})
    pages = max((total + page_size - 1) // page_size, 1)
    return templates.TemplateResponse(request, "records.html", {
        "active": "", "title": title, "items": items, "total": total, "page": page, "pages": pages,
    })


def _problem_visibility_stmt(request: Request):
    stmt = select(models.FacilityProblem)
    if not _has_full_herd_access(request):
        stmt = stmt.where(models.FacilityProblem.reporter_id == request.state.user["id"])
    return stmt


def _problem_form_context(values=None, error=""):
    return {
        "active": "problems", "values": values or {}, "error": error,
        "categories": _PROBLEM_CATEGORIES, "priorities": _PROBLEM_PRIORITIES,
    }


@app.get("/problems", response_class=HTMLResponse)
def problems_page(request: Request, status: str = "", category: str = "", session: Session = Depends(get_session)):
    stmt = _problem_visibility_stmt(request)
    if status in _PROBLEM_STATUSES:
        stmt = stmt.where(models.FacilityProblem.status == status)
    if category in _PROBLEM_CATEGORIES:
        stmt = stmt.where(models.FacilityProblem.category == category)
    problems = session.scalars(stmt.options(
        selectinload(models.FacilityProblem.reporter),
        selectinload(models.FacilityProblem.assignee),
    ).order_by(models.FacilityProblem.priority.desc(), models.FacilityProblem.updated_at.desc()).limit(300)).all()
    counts_stmt = _problem_visibility_stmt(request).with_only_columns(
        models.FacilityProblem.status, func.count(models.FacilityProblem.id)).group_by(models.FacilityProblem.status)
    counts = dict(session.execute(counts_stmt).all())
    return templates.TemplateResponse(request, "problems.html", {
        "active": "problems", "problems": problems, "total": sum(counts.values()),
        "counts": counts, "status_labels": _PROBLEM_STATUSES,
        "category_labels": _PROBLEM_CATEGORIES, "priority_labels": _PROBLEM_PRIORITIES,
        "selected_status": status, "selected_category": category,
    })


@app.get("/problems/new", response_class=HTMLResponse)
def problem_new(request: Request):
    return templates.TemplateResponse(request, "problem_new.html", _problem_form_context())


@app.post("/problems/new", response_class=HTMLResponse)
async def problem_create(request: Request, session: Session = Depends(get_session)):
    form = await request.form()
    values = {key: str(form.get(key, "")).strip() for key in
              ("title", "category", "location", "description", "priority")}
    error = ""
    if not values["title"] or len(values["title"]) > 120:
        error = "Укажите краткое название проблемы (до 120 символов)."
    elif values["category"] not in _PROBLEM_CATEGORIES:
        error = "Выберите категорию."
    elif not values["location"] or len(values["location"]) > 100:
        error = "Укажите участок или место (до 100 символов)."
    elif not values["description"] or len(values["description"]) > 5000:
        error = "Опишите проблему (до 5000 символов)."
    elif values["priority"] not in _PROBLEM_PRIORITIES:
        error = "Выберите приоритет."
    if error:
        return templates.TemplateResponse(request, "problem_new.html",
                                          _problem_form_context(values, error), status_code=422)
    problem = models.FacilityProblem(
        title=values["title"], category=values["category"], location=values["location"],
        description=values["description"], priority=values["priority"], status="open",
        reporter_id=request.state.user["id"],
    )
    session.add(problem)
    session.flush()
    session.add(models.FacilityProblemActivity(
        problem_id=problem.id, actor_id=request.state.user["id"], action="created", note="Проблема зарегистрирована."))
    session.commit()
    return RedirectResponse(f"/problems/{problem.id}", status_code=303)


@app.get("/problems/{problem_id}", response_class=HTMLResponse)
def problem_detail(request: Request, problem_id: int, session: Session = Depends(get_session)):
    problem = session.scalar(_problem_visibility_stmt(request).where(
        models.FacilityProblem.id == problem_id).options(
            selectinload(models.FacilityProblem.reporter),
            selectinload(models.FacilityProblem.assignee),
            selectinload(models.FacilityProblem.activities).selectinload(models.FacilityProblemActivity.actor),
        ))
    if not problem:
        raise HTTPException(404, "Запись не найдена")
    staff = _has_full_herd_access(request)
    employees = session.scalars(select(models.User).where(
        models.User.role.in_(list(_STAFF_ROLES) + ["admin"])).order_by(models.User.full_name)).all() if request.state.user["role"] in {"admin", "manager"} else []
    return templates.TemplateResponse(request, "problem_detail.html", {
        "active": "problems", "problem": problem, "staff": staff,
        "can_assign": request.state.user["role"] in {"admin", "manager"},
        "employees": employees, "categories": _PROBLEM_CATEGORIES,
        "statuses": _PROBLEM_STATUSES, "priorities": _PROBLEM_PRIORITIES,
    })


@app.post("/problems/{problem_id}/update")
async def problem_update(request: Request, problem_id: int, session: Session = Depends(get_session)):
    if not _has_full_herd_access(request):
        raise HTTPException(403, "Обновлять статус могут только сотрудники комплекса.")
    problem = session.get(models.FacilityProblem, problem_id)
    if not problem:
        raise HTTPException(404, "Запись не найдена")
    form = await request.form()
    status = str(form.get("status", problem.status))
    priority = str(form.get("priority", problem.priority))
    note = str(form.get("note", "")).strip()
    if status not in _PROBLEM_STATUSES or priority not in _PROBLEM_PRIORITIES or len(note) > 2000:
        raise HTTPException(422, "Проверьте статус, приоритет и комментарий.")
    old_status, old_priority, old_assignee = problem.status, problem.priority, problem.assignee_id
    problem.status = status
    problem.priority = priority
    if status == "resolved" and note:
        problem.resolution = note
    if request.state.user["role"] in {"admin", "manager"}:
        assignee_raw = str(form.get("assignee_id", "")).strip()
        if assignee_raw:
            try:
                assignee_id = int(assignee_raw)
            except ValueError as exc:
                raise HTTPException(422, "Некорректный ответственный.") from exc
            assignee = session.get(models.User, assignee_id)
            if not assignee or assignee.role not in _STAFF_ROLES and assignee.role != "admin":
                raise HTTPException(422, "Выберите сотрудника комплекса.")
            problem.assignee_id = assignee_id
        else:
            problem.assignee_id = None
    changes = []
    if status != old_status:
        changes.append(f"Статус: {_PROBLEM_STATUSES[old_status]} → {_PROBLEM_STATUSES[status]}")
    if priority != old_priority:
        changes.append(f"Приоритет: {_PROBLEM_PRIORITIES[old_priority]} → {_PROBLEM_PRIORITIES[priority]}")
    if problem.assignee_id != old_assignee:
        changes.append("Изменён ответственный.")
    if note:
        changes.append(note)
    session.add(models.FacilityProblemActivity(
        problem_id=problem.id, actor_id=request.state.user["id"], action="updated",
        note=" ".join(changes) or "Карточка обновлена."))
    problem.updated_at = datetime.utcnow()
    session.commit()
    return RedirectResponse(f"/problems/{problem.id}", status_code=303)


def _require_staff(request: Request):
    if not _has_full_herd_access(request):
        raise HTTPException(403, "Журнал передачи смены доступен сотрудникам комплекса.")


@app.get("/handover", response_class=HTMLResponse)
def handover_page(request: Request, status: str = "", session: Session = Depends(get_session)):
    _require_staff(request)
    stmt = select(models.ShiftHandover).options(
        selectinload(models.ShiftHandover.creator), selectinload(models.ShiftHandover.assignee))
    if status in _HANDOVER_STATUSES:
        stmt = stmt.where(models.ShiftHandover.status == status)
    records = session.scalars(stmt.order_by(
        models.ShiftHandover.priority.desc(), models.ShiftHandover.updated_at.desc()).limit(300)).all()
    counts = dict(session.execute(select(
        models.ShiftHandover.status, func.count(models.ShiftHandover.id)
    ).group_by(models.ShiftHandover.status)).all())
    return templates.TemplateResponse(request, "handover.html", {
        "active": "handover", "records": records, "counts": counts, "total": sum(counts.values()),
        "statuses": _HANDOVER_STATUSES, "shifts": _HANDOVER_SHIFTS,
        "priorities": _HANDOVER_PRIORITIES, "selected_status": status,
    })


def _handover_form_context(values=None, error=""):
    return {"active": "handover", "values": values or {}, "error": error,
            "shifts": _HANDOVER_SHIFTS, "priorities": _HANDOVER_PRIORITIES}


@app.get("/handover/new", response_class=HTMLResponse)
def handover_new(request: Request):
    _require_staff(request)
    return templates.TemplateResponse(request, "handover_new.html", _handover_form_context())


@app.post("/handover/new", response_class=HTMLResponse)
async def handover_create(request: Request, session: Session = Depends(get_session)):
    _require_staff(request)
    form = await request.form()
    values = {key: str(form.get(key, "")).strip() for key in
              ("title", "area", "details", "shift", "priority", "due_at")}
    error = ""
    if not values["title"] or len(values["title"]) > 120:
        error = "Укажите короткое описание дела (до 120 символов)."
    elif not values["area"] or len(values["area"]) > 100:
        error = "Укажите участок или место (до 100 символов)."
    elif not values["details"] or len(values["details"]) > 3000:
        error = "Добавьте подробности (до 3000 символов)."
    elif values["shift"] not in _HANDOVER_SHIFTS:
        error = "Выберите смену."
    elif values["priority"] not in _HANDOVER_PRIORITIES:
        error = "Выберите приоритет."
    due_at = None
    if not error and values["due_at"]:
        try:
            due_at = datetime.fromisoformat(values["due_at"])
        except ValueError:
            error = "Проверьте дату и время выполнения."
    if error:
        return templates.TemplateResponse(request, "handover_new.html",
            _handover_form_context(values, error), status_code=422)
    record = models.ShiftHandover(
        title=values["title"], area=values["area"], details=values["details"],
        shift=values["shift"], priority=values["priority"], status="open",
        created_by_id=request.state.user["id"], due_at=due_at,
    )
    session.add(record)
    session.flush()
    session.add(models.ShiftHandoverActivity(
        handover_id=record.id, actor_id=request.state.user["id"], action="created",
        note=f"Передача из смены «{_HANDOVER_SHIFTS[values['shift']]}»."))
    session.commit()
    return RedirectResponse(f"/handover/{record.id}", status_code=303)


@app.get("/handover/{handover_id}", response_class=HTMLResponse)
def handover_detail(request: Request, handover_id: int, session: Session = Depends(get_session)):
    _require_staff(request)
    record = session.scalar(select(models.ShiftHandover).where(
        models.ShiftHandover.id == handover_id).options(
            selectinload(models.ShiftHandover.creator), selectinload(models.ShiftHandover.assignee),
            selectinload(models.ShiftHandover.activities).selectinload(models.ShiftHandoverActivity.actor)))
    if not record:
        raise HTTPException(404, "Запись передачи смены не найдена.")
    employees = session.scalars(select(models.User).where(
        models.User.role.in_(list(_STAFF_ROLES) + ["admin"])).order_by(models.User.full_name)).all()
    return templates.TemplateResponse(request, "handover_detail.html", {
        "active": "handover", "record": record, "shifts": _HANDOVER_SHIFTS,
        "statuses": _HANDOVER_STATUSES, "priorities": _HANDOVER_PRIORITIES,
        "employees": employees, "can_assign": request.state.user["role"] in {"admin", "manager"},
    })


@app.post("/handover/{handover_id}/update")
async def handover_update(request: Request, handover_id: int, session: Session = Depends(get_session)):
    _require_staff(request)
    record = session.get(models.ShiftHandover, handover_id)
    if not record:
        raise HTTPException(404, "Запись передачи смены не найдена.")
    form = await request.form()
    status = str(form.get("status", record.status))
    priority = str(form.get("priority", record.priority))
    note = str(form.get("note", "")).strip()
    if status not in _HANDOVER_STATUSES or priority not in _HANDOVER_PRIORITIES or len(note) > 2000:
        raise HTTPException(422, "Проверьте статус, приоритет и комментарий.")
    old_status, old_priority, old_assignee = record.status, record.priority, record.assignee_id
    record.status, record.priority = status, priority
    if request.state.user["role"] in {"admin", "manager"}:
        raw_assignee = str(form.get("assignee_id", "")).strip()
        if raw_assignee:
            try:
                assignee_id = int(raw_assignee)
            except ValueError as exc:
                raise HTTPException(422, "Некорректный ответственный.") from exc
            assignee = session.get(models.User, assignee_id)
            if not assignee or assignee.role not in _STAFF_ROLES and assignee.role != "admin":
                raise HTTPException(422, "Выберите сотрудника комплекса.")
            record.assignee_id = assignee_id
        else:
            record.assignee_id = None
    changes = []
    if status != old_status:
        changes.append(f"Статус: {_HANDOVER_STATUSES[old_status]} → {_HANDOVER_STATUSES[status]}")
    if priority != old_priority:
        changes.append(f"Приоритет: {_HANDOVER_PRIORITIES[old_priority]} → {_HANDOVER_PRIORITIES[priority]}")
    if record.assignee_id != old_assignee:
        changes.append("Изменён ответственный.")
    if note:
        changes.append(note)
    session.add(models.ShiftHandoverActivity(
        handover_id=record.id, actor_id=request.state.user["id"], action="updated",
        note=" ".join(changes) or "Запись обновлена."))
    record.updated_at = datetime.utcnow()
    session.commit()
    return RedirectResponse(f"/handover/{record.id}", status_code=303)


PER_PAGE = 50


def _incomplete_animal_condition():
    has_tag = select(models.TagAssignment.id).where(
        models.TagAssignment.animal_id == models.Animal.id,
        models.TagAssignment.valid_to.is_(None)).exists()
    has_calving = select(models.Calving.id).where(
        models.Calving.dam_id == models.Animal.id).exists()
    has_milk = select(models.MilkTest.id).where(
        models.MilkTest.animal_id == models.Animal.id).exists()
    old_dairy_cow_without_history = and_(
        models.Animal.sex == "F", models.Animal.birth_date <= date.today() - timedelta(days=730),
        or_(~has_calving, ~has_milk))
    return or_(models.Animal.needs_review.is_(True), and_(
        models.Animal.status == "in_herd",
        or_(~has_tag, models.Animal.group_id.is_(None), old_dairy_cow_without_history)))


@app.get("/insights", response_class=HTMLResponse)
def herd_insights(request: Request, session: Session = Depends(get_session)):
    """Explainable, local anomaly screening based on each cow's own milk-test history."""
    user = request.state.user
    herd_stmt = select(models.Animal).where(models.Animal.status == "in_herd")
    if not _has_full_herd_access(request):
        herd_stmt = herd_stmt.where(models.Animal.owner_id == user["id"])
    herd = session.scalars(herd_stmt.options(selectinload(models.Animal.tags))).all()
    animal_by_id = {a.id: a for a in herd}
    if animal_by_id:
        measurements = session.scalars(
            select(models.MilkTest)
            .where(models.MilkTest.animal_id.in_(animal_by_id),
                   or_(models.MilkTest.milk_kg.is_not(None), models.MilkTest.scc.is_not(None)))
            .order_by(models.MilkTest.animal_id, models.MilkTest.date)
        ).all()
    else:
        measurements = []

    by_animal: dict[int, list[models.MilkTest]] = {}
    for row in measurements:
        by_animal.setdefault(row.animal_id, []).append(row)
    data_date = max((row.date for row in measurements), default=None)
    recent_from = data_date - timedelta(days=60) if data_date else None
    fresh_ids = {aid for aid, rows in by_animal.items() if recent_from and rows[-1].date >= recent_from}
    findings = []

    for aid in fresh_ids:
        rows = by_animal[aid]
        latest = rows[-1]
        signals = []
        previous_milk = [r for r in rows[:-1] if r.milk_kg is not None]
        if latest.milk_kg is not None and len(previous_milk) >= 3:
            baseline_rows = previous_milk[-3:]
            baseline = median(r.milk_kg for r in baseline_rows)
            if baseline > 0 and latest.date - baseline_rows[-1].date <= timedelta(days=60):
                change = (latest.milk_kg / baseline - 1) * 100
                if change <= -20:
                    points = ", ".join(f"{r.date.strftime('%d.%m.%Y')}: {r.milk_kg:.1f} кг" for r in baseline_rows)
                    signals.append({
                        "title": "Удой заметно снизился",
                        "detail": f"Последнее измерение {latest.date.strftime('%d.%m.%Y')}: {latest.milk_kg:.1f} кг. Это на {abs(change):.0f}% ниже медианы {baseline:.1f} кг по трём предыдущим: {points}.",
                        "tone": "warning",
                    })

        previous_scc = [r for r in rows[:-1] if r.scc is not None and r.scc > 0]
        if latest.scc is not None and len(previous_scc) >= 3:
            baseline_rows = previous_scc[-3:]
            baseline_scc = median(r.scc for r in baseline_rows)
            if baseline_scc > 0 and latest.date - baseline_rows[-1].date <= timedelta(days=60):
                ratio = latest.scc / baseline_scc
                if ratio >= 2:
                    points = ", ".join(f"{r.date.strftime('%d.%m.%Y')}: {r.scc:,}" for r in baseline_rows)
                    signals.append({
                        "title": "СКК вырос относительно обычного уровня",
                        "detail": f"Последнее измерение {latest.date.strftime('%d.%m.%Y')}: {latest.scc:,} тыс./мл — примерно в {ratio:.1f} раза выше медианы {baseline_scc:,.0f} тыс./мл. Предыдущие значения: {points}. Проверьте запись с ветврачом.",
                        "tone": "warning",
                    })
        if signals:
            animal = animal_by_id[aid]
            findings.append({
                "animal": animal,
                "label": animal.name or animal.inzh or f"Животное {animal.id}",
                "tag": _current_tag(animal),
                "latest": latest,
                "signals": signals,
            })

    findings.sort(key=lambda item: (len(item["signals"]), item["latest"].date), reverse=True)
    return templates.TemplateResponse(request, "insights.html", {
        "active": "insights", "herd_count": len(herd), "fresh_count": len(fresh_ids),
        "stale_count": max(len(herd) - len(fresh_ids), 0), "findings": findings,
        "data_date": data_date, "window_days": 60,
    })


@app.get("/reminders", response_class=HTMLResponse)
def reminders(request: Request, session: Session = Depends(get_session)):
    user = request.state.user
    animals_stmt = select(models.Animal).where(models.Animal.status == "in_herd")
    if not _has_full_herd_access(request):
        animals_stmt = animals_stmt.where(models.Animal.owner_id == user["id"])
    herd = session.scalars(animals_stmt.options(selectinload(models.Animal.tags))).all()
    ids = [animal.id for animal in herd]
    due_items = []
    today = date.today()
    if ids:
        inseminations = session.scalars(select(models.Insemination).where(
            models.Insemination.animal_id.in_(ids)).order_by(models.Insemination.date, models.Insemination.id)).all()
        calvings = session.scalars(select(models.Calving).where(
            models.Calving.dam_id.in_(ids)).order_by(models.Calving.date, models.Calving.id)).all()
        treatments = session.scalars(select(models.Treatment).where(
            models.Treatment.animal_id.in_(ids), models.Treatment.milk_withdrawal_days.is_not(None),
            models.Treatment.milk_withdrawal_days > 0).order_by(models.Treatment.date)).all()
        by_animal = {a.id: a for a in herd}
        last_calving = {}
        for event in calvings:
            last_calving[event.dam_id] = event.date
        last_insemination = {}
        for event in inseminations:
            last_insemination[event.animal_id] = event
        reproductive_reminders = last_insemination.items() if "insemination" in _visible_event_types(request) else ()
        for animal_id, event in reproductive_reminders:
            if last_calving.get(animal_id) and event.date <= last_calving[animal_id]:
                continue
            animal = by_animal[animal_id]
            if event.ultrasound_result == "pregnant":
                expected = event.date + timedelta(days=283)
                days = (expected - today).days
                if -30 <= days <= 30:
                    due_items.append({"animal": animal, "title": "Ориентировочный срок отёла",
                        "due": expected, "days": days,
                        "detail": f"Осеменение {event.date.strftime('%d.%m.%Y')}; расчётная дата — через 283 дня."})
            elif not event.ultrasound_date and not event.ultrasound_result:
                due = event.date + timedelta(days=30)
                days = (due - today).days
                if -60 <= days <= 7:
                    due_items.append({"animal": animal, "title": "Проверить результат осеменения",
                        "due": due, "days": days,
                        "detail": f"Осеменение {event.date.strftime('%d.%m.%Y')}; запись о проверке пока отсутствует."})
        for treatment in treatments:
            end = treatment.date + timedelta(days=treatment.milk_withdrawal_days)
            if treatment.date <= today <= end:
                animal = by_animal[treatment.animal_id]
                if "treatment" in _visible_event_types(request):
                    treatment_detail = f"Лечение «{treatment.diagnosis}»; срок по записи заканчивается {end.strftime('%d.%m.%Y')}. Проверьте назначение ветврача."
                else:
                    treatment_detail = f"По записи о лечении действует срок ожидания; дата окончания по записи — {end.strftime('%d.%m.%Y')}. Сверьте животное и назначение с ветврачом."
                due_items.append({"animal": animal, "title": "Срок ожидания по молоку",
                    "due": end, "days": (end - today).days,
                    "detail": treatment_detail})
    due_items.sort(key=lambda item: (item["due"], item["title"]))
    return templates.TemplateResponse(request, "reminders.html", {
        "active": "reminders", "items": due_items, "today": today,
    })


@app.get("/audit", response_class=HTMLResponse)
def audit_log(request: Request, session: Session = Depends(get_session)):
    stmt = (select(models.AuditLog, models.User.full_name, models.Animal.name, models.Animal.inzh)
        .join(models.Animal, models.AuditLog.animal_id == models.Animal.id)
        .outerjoin(models.User, models.AuditLog.actor_id == models.User.id)
        .order_by(models.AuditLog.created_at.desc(), models.AuditLog.id.desc()))
    if not _has_full_herd_access(request):
        stmt = stmt.where(models.Animal.owner_id == request.state.user["id"])
    logs = []
    if request.state.user["role"] not in {"admin", "manager", "user"}:
        stmt = stmt.where(models.AuditLog.event_type.in_(_visible_event_types(request)))
    for record, actor_name, animal_name, inzh in session.execute(stmt.limit(300)):
        before = json.loads(record.before_json) if record.before_json else None
        after = json.loads(record.after_json) if record.after_json else None
        logs.append({"record": record, "actor": actor_name or "Аккаунт удалён",
                     "animal": animal_name or inzh or f"Животное {record.animal_id}",
                     "before": json.dumps(before, ensure_ascii=False, indent=2) if before else None,
                     "after": json.dumps(after, ensure_ascii=False, indent=2) if after else None})
    return templates.TemplateResponse(request, "audit.html", {"active": "audit", "logs": logs})


_REPORT_EVENTS = [
    ("Осеменения", models.Insemination, "animal_id"), ("Отёлы", models.Calving, "dam_id"),
    ("Контрольные дойки", models.MilkTest, "animal_id"), ("Лечения", models.Treatment, "animal_id"),
    ("Ветмероприятия", models.VetMeasure, "animal_id"), ("Перемещения", models.Movement, "animal_id"),
    ("Выбытия", models.Disposal, "animal_id"),
]


def _report_animal_rows(animals):
    result = []
    for a in animals:
        result.append({
            "ID паспорта": a.id, "ИНЖ": a.inzh, "Кличка": a.name, "Пол": _SEX.get(a.sex, a.sex),
            "Порода": a.breed, "Дата рождения": a.birth_date,
            "Инвентарные номера": ", ".join(str(t.inv_no) for t in a.tags),
            "Группа": a.group.name if a.group else None,
            "Статус": models.STATUSES.get(a.status, a.status),
            "Происхождение": _ORIGIN.get(a.origin_type, a.origin_type),
            "Страна": a.origin_country, "ИНЖ матери": a.dam.inzh if a.dam else None,
            "Отец": a.sire.name if a.sire else None, "Проверить": a.needs_review,
            "Примечание": a.note,
        })
    return result


def _report_event_rows(session: Session, model, animal_field: str, animals_by_id: dict):
    ids = list(animals_by_id)
    if not ids:
        return []
    rows = session.scalars(select(model).where(getattr(model, animal_field).in_(ids))).all()
    result = []
    for record in rows:
        animal = animals_by_id[getattr(record, animal_field)]
        item = {"ID записи": record.id, "ИНЖ": animal.inzh, "Кличка": animal.name}
        for column in model.__table__.columns:
            if column.name in {"id", "animal_id", "dam_id"}:
                continue
            value = getattr(record, column.name)
            if column.name == "bull_id" and record.bull:
                value = record.bull.name
            elif column.name in {"from_group_id", "to_group_id"}:
                relation = "from_group" if column.name == "from_group_id" else "to_group"
                value = getattr(record, relation).name if getattr(record, relation) else None
            item["Источник" if column.name == "src" else column.name] = value
        result.append(item)
    return result


def _report_context(session: Session, request: Request):
    stmt = select(models.Animal).options(selectinload(models.Animal.tags), selectinload(models.Animal.group),
                                        selectinload(models.Animal.sire), selectinload(models.Animal.dam))
    if not _has_full_herd_access(request):
        stmt = stmt.where(models.Animal.owner_id == request.state.user["id"])
    animals = session.scalars(stmt.order_by(models.Animal.id)).all()
    animal_map = {a.id: a for a in animals}
    tables = {"Животные": _report_animal_rows(animals)}
    counts = {"Животные": len(animals)}
    for title, model, animal_field in _REPORT_EVENTS:
        event_type = _EVENT_TYPE_BY_MODEL[model]
        if event_type not in _visible_event_types(request):
            continue
        rows = _report_event_rows(session, model, animal_field, animal_map)
        tables[title] = rows
        counts[title] = len(rows)
    return tables, counts


@app.get("/reports", response_class=HTMLResponse)
def reports(request: Request, session: Session = Depends(get_session)):
    _, counts = _report_context(session, request)
    return templates.TemplateResponse(request, "reports.html", {"active": "reports", "counts": counts})


@app.get("/reports/export.xlsx")
def reports_export(request: Request, session: Session = Depends(get_session)):
    tables, _ = _report_context(session, request)
    output = BytesIO()
    with pd.ExcelWriter(output, engine="openpyxl") as writer:
        for title, rows in tables.items():
            frame = pd.DataFrame(rows)
            frame.to_excel(writer, sheet_name=title[:31], index=False)
            worksheet = writer.sheets[title[:31]]
            worksheet.freeze_panes = "A2"
            if worksheet.max_column and worksheet.max_row:
                worksheet.auto_filter.ref = worksheet.dimensions
                for cells in worksheet.columns:
                    letter = cells[0].column_letter
                    width = min(max(max(len(str(cell.value or "")) for cell in cells) + 2, 12), 42)
                    worksheet.column_dimensions[letter].width = width
    filename = f"kpc_report_{date.today().isoformat()}.xlsx"
    return Response(output.getvalue(), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'})


@app.get("/animals", response_class=HTMLResponse)
def animals(request: Request, q: str = "", status: str = "", incomplete: int = 0, page: int = 1,
            session: Session = Depends(get_session)):
    q = q.strip()
    page = max(page, 1)
    stmt = select(models.Animal)
    if not _has_full_herd_access(request):
        stmt = stmt.where(models.Animal.owner_id == request.state.user["id"])
    if q:
        if q.isdigit() and len(q) <= 5:
            # короткое число - инв. №. Ищем по ВСЕМ периодам: номер мог носить другое животное
            cond = [models.Animal.id.in_(
                select(models.TagAssignment.animal_id).where(models.TagAssignment.inv_no == int(q)))]
        else:
            # SQLite не умеет регистронезависимый поиск по кириллице, поэтому ищем в name_lc
            cond = [models.Animal.name_lc.like(f"%{q.lower()}%"),
                    models.Animal.inzh.like(f"%{q.upper().replace(' ', '')}%")]
        stmt = stmt.where(or_(*cond))
    if status in models.STATUSES:
        stmt = stmt.where(models.Animal.status == status)
    if incomplete:
        stmt = stmt.where(_incomplete_animal_condition())
    total = session.scalar(select(func.count()).select_from(stmt.subquery()))
    rows = session.scalars(
        stmt.options(selectinload(models.Animal.tags), selectinload(models.Animal.group))
        .order_by(models.Animal.status != "in_herd", models.Animal.id)
        .limit(PER_PAGE).offset((page - 1) * PER_PAGE)).all()
    review_ids = set(session.scalars(select(models.Animal.id).where(
        models.Animal.id.in_([a.id for a in rows]), _incomplete_animal_condition())).all()) if rows else set()
    pages = max((total + PER_PAGE - 1) // PER_PAGE, 1)
    return templates.TemplateResponse(request, "animals.html", {
        "active": "animals", "rows": rows, "q": q, "status": status, "incomplete": incomplete,
        "review_ids": review_ids, "total": total, "page": page, "pages": pages})


def _new_form_ctx(session: Session, values: dict | None = None, errors: dict | None = None,
                  existing_id: int | None = None) -> dict:
    """Всё, что нужно шаблону формы: справочники и введённые значения."""
    return {
        "active": "animals", "values": values or {"origin_type": "own"}, "errors": errors or {},
        "today": date.today().isoformat(),
        "existing_id": existing_id, "breeds": services.BREEDS, "origins": services.ORIGINS,
        "groups": session.scalars(select(models.Group).order_by(models.Group.sort_order)).all(),
        "bulls": session.scalars(select(models.Bull).order_by(models.Bull.name)).all(),
    }


# ВАЖНО: этот маршрут должен идти раньше /animals/{animal_id}, иначе "new" воспримется как номер
@app.get("/animals/new", response_class=HTMLResponse)
def animal_new(request: Request, session: Session = Depends(get_session)):
    if not _can_add_animals(request):
        raise HTTPException(403, "Добавлять животных может зоотехник или руководитель")
    return templates.TemplateResponse(request, "animals_new.html", _new_form_ctx(session))


@app.post("/animals/new", response_class=HTMLResponse)
async def animal_create(request: Request, session: Session = Depends(get_session)):
    if not _can_add_animals(request):
        raise HTTPException(403, "Добавлять животных может зоотехник или руководитель")
    values = {k: str(v) for k, v in (await request.form()).items()}
    try:
        owner_id = None if _has_full_herd_access(request) else request.state.user["id"]
        a = services.create_animal(session, values, owner_id=owner_id)
    except services.ValidationError as e:
        return templates.TemplateResponse(
            request, "animals_new.html", _new_form_ctx(session, values, e.errors, e.existing_id), status_code=422)
    _audit_event(session, request.state.user, a.id, "animal", a.id, "create", None, _snapshot(a))
    session.commit()
    return RedirectResponse(f"/animals/{a.id}?created=1", status_code=303)


@app.get("/animals/{animal_id}/events/new", response_class=HTMLResponse)
def event_new(request: Request, animal_id: int, type: str, session: Session = Depends(get_session)):
    animal = _visible_animal(session, request, animal_id)
    if type not in services.EVENT_SCHEMAS:
        raise HTTPException(404, "Неизвестный тип записи")
    if not _can_edit_event(request, type):
        raise HTTPException(403, "У вашей роли нет прав на этот вид записи")
    return templates.TemplateResponse(request, "event_form.html",
                                      _event_form_ctx(session, animal, type))


@app.post("/animals/{animal_id}/events/new", response_class=HTMLResponse)
async def event_create(request: Request, animal_id: int, type: str, session: Session = Depends(get_session)):
    animal = _visible_animal(session, request, animal_id)
    if type not in services.EVENT_SCHEMAS:
        raise HTTPException(404, "Неизвестный тип записи")
    if not _can_edit_event(request, type):
        raise HTTPException(403, "У вашей роли нет прав на этот вид записи")
    values = {k: str(v) for k, v in (await request.form()).items()}
    groups = set(session.scalars(select(models.Group.id)).all())
    bulls = set(session.scalars(select(models.Bull.id)).all())
    parsed, errors = services.parse_event_values(type, values, groups=groups, bulls=bulls)
    if errors:
        return templates.TemplateResponse(request, "event_form.html",
            _event_form_ctx(session, animal, type, errors=errors, values=values), status_code=422)
    schema = services.EVENT_SCHEMAS[type]
    record = schema["model"](**parsed)
    setattr(record, schema["animal_field"], animal.id)
    record.src = f"web:user:{request.state.user['id']}"
    session.add(record)
    session.flush()
    if type == "movement" and parsed.get("to_group_id"):
        animal.group_id = parsed["to_group_id"]
    if type == "disposal":
        animal.status = _status_for_disposal(parsed["kind"]) or animal.status
    _audit_event(session, request.state.user, animal.id, type, record.id, "create", None, _snapshot(record))
    session.commit()
    return RedirectResponse(f"/animals/{animal.id}", status_code=303)


@app.get("/animals/{animal_id}/events/{type}/{record_id}/edit", response_class=HTMLResponse)
def event_edit(request: Request, animal_id: int, type: str, record_id: int, session: Session = Depends(get_session)):
    animal = _visible_animal(session, request, animal_id)
    if type not in services.EVENT_SCHEMAS:
        raise HTTPException(404, "Неизвестный тип записи")
    if not _can_edit_event(request, type):
        raise HTTPException(403, "У вашей роли нет прав на этот вид записи")
    schema = services.EVENT_SCHEMAS[type]
    record = session.get(schema["model"], record_id)
    if not record or getattr(record, schema["animal_field"]) != animal.id:
        raise HTTPException(404, "Запись не найдена")
    return templates.TemplateResponse(request, "event_form.html",
        _event_form_ctx(session, animal, type, record=record))


@app.post("/animals/{animal_id}/events/{type}/{record_id}/edit", response_class=HTMLResponse)
async def event_update(request: Request, animal_id: int, type: str, record_id: int, session: Session = Depends(get_session)):
    animal = _visible_animal(session, request, animal_id)
    if type not in services.EVENT_SCHEMAS:
        raise HTTPException(404, "Неизвестный тип записи")
    if not _can_edit_event(request, type):
        raise HTTPException(403, "У вашей роли нет прав на этот вид записи")
    schema = services.EVENT_SCHEMAS[type]
    record = session.get(schema["model"], record_id)
    if not record or getattr(record, schema["animal_field"]) != animal.id:
        raise HTTPException(404, "Запись не найдена")
    values = {k: str(v) for k, v in (await request.form()).items()}
    groups = set(session.scalars(select(models.Group.id)).all())
    bulls = set(session.scalars(select(models.Bull.id)).all())
    parsed, errors = services.parse_event_values(type, values, groups=groups, bulls=bulls)
    if errors:
        return templates.TemplateResponse(request, "event_form.html",
            _event_form_ctx(session, animal, type, record=record, errors=errors, values=values), status_code=422)
    before = _snapshot(record)
    for name, value in parsed.items():
        setattr(record, name, value)
    if type == "movement" and parsed.get("to_group_id"):
        animal.group_id = parsed["to_group_id"]
    if type == "disposal":
        animal.status = _status_for_disposal(parsed["kind"]) or animal.status
    _audit_event(session, request.state.user, animal.id, type, record.id, "update", before, _snapshot(record))
    session.commit()
    return RedirectResponse(f"/animals/{animal.id}", status_code=303)


@app.post("/animals/{animal_id}/events/{type}/{record_id}/delete")
def event_delete(request: Request, animal_id: int, type: str, record_id: int, session: Session = Depends(get_session)):
    animal = _visible_animal(session, request, animal_id)
    if type not in services.EVENT_SCHEMAS:
        raise HTTPException(404, "Неизвестный тип записи")
    if not _can_edit_event(request, type):
        raise HTTPException(403, "У вашей роли нет прав на этот вид записи")
    schema = services.EVENT_SCHEMAS[type]
    record = session.get(schema["model"], record_id)
    if not record or getattr(record, schema["animal_field"]) != animal.id:
        raise HTTPException(404, "Запись не найдена")
    before = _snapshot(record)
    if type == "movement" and animal.group_id == record.to_group_id:
        prior = session.scalar(select(models.Movement).where(
            models.Movement.animal_id == animal.id, models.Movement.id != record.id)
            .order_by(models.Movement.date.desc(), models.Movement.id.desc()).limit(1))
        animal.group_id = prior.to_group_id if prior else record.from_group_id
    if type == "disposal":
        prior_disposal = session.scalar(select(models.Disposal).where(
            models.Disposal.animal_id == animal.id, models.Disposal.id != record.id)
            .order_by(models.Disposal.date.desc(), models.Disposal.id.desc()).limit(1))
        animal.status = _status_for_disposal(prior_disposal.kind) if prior_disposal else "in_herd"
    _audit_event(session, request.state.user, animal.id, type, record.id, "delete", before, None)
    session.delete(record)
    session.commit()
    return RedirectResponse(f"/animals/{animal.id}", status_code=303)


@app.get("/animals/{animal_id}", response_class=HTMLResponse)
def animal_card(request: Request, animal_id: int, session: Session = Depends(get_session)):
    a = session.get(models.Animal, animal_id)
    if not a or (not _has_full_herd_access(request) and a.owner_id != request.state.user["id"]):
        raise HTTPException(404, "Животное не найдено")
    calves_stmt = select(models.Animal).where(models.Animal.dam_id == a.id)
    if not _has_full_herd_access(request):
        calves_stmt = calves_stmt.where(models.Animal.owner_id == request.state.user["id"])
    calves = session.scalars(calves_stmt.order_by(models.Animal.birth_date)).all()
    milk_rows = session.scalars(select(models.MilkTest).where(
        models.MilkTest.animal_id == a.id).order_by(models.MilkTest.date, models.MilkTest.id)).all()
    calving_rows = session.scalars(select(models.Calving).where(
        models.Calving.dam_id == a.id).order_by(models.Calving.date, models.Calving.id)).all()
    lactation_for_milk = {}
    lactation_rows = {}
    calving_index = -1
    for measurement in milk_rows:
        while calving_index + 1 < len(calving_rows) and calving_rows[calving_index + 1].date <= measurement.date:
            calving_index += 1
        if calving_index < 0:
            lactation_label = "До первого отёла"
        else:
            declared = calving_rows[calving_index].lactation_no
            lactation_label = f"Лактация {declared or calving_index + 1}"
        lactation_for_milk[measurement.id] = lactation_label
        lactation_rows.setdefault(lactation_label, []).append(measurement)
    lactation_summary = []
    for label, tests in lactation_rows.items():
        yields = [row.milk_kg for row in tests if row.milk_kg is not None]
        lactation_summary.append({"label": label, "tests": len(tests),
            "average": sum(yields) / len(yields) if yields else None,
            "latest": next((row.milk_kg for row in reversed(tests) if row.milk_kg is not None), None),
            "last_date": tests[-1].date})
    lactation_summary.reverse()
    role = request.state.user["role"]
    allowed_events = set(services.EVENT_SCHEMAS) if role in {"admin", "manager", "user"} else _EVENT_PERMISSIONS.get(role, set())
    visible_events = _visible_event_types(request)
    can_upload_photo = role in {"admin", "manager", "zootechnician", "operator", "user"}
    incomplete = session.scalar(select(models.Animal.id).where(
        models.Animal.id == a.id, _incomplete_animal_condition()).limit(1)) is not None
    return templates.TemplateResponse(request, "animal.html", {
        "active": "animals", "a": a,
        "events": [event for event in _events(session, a) if event["event_type"] in visible_events],
        "milk": milk_rows[-12:][::-1], "calves": calves,
        "lactation_for_milk": lactation_for_milk, "lactation_summary": lactation_summary,
        "allowed_events": allowed_events, "can_upload_photo": can_upload_photo,
        "incomplete": incomplete})


def _share_token(session: Session, request: Request, animal: models.Animal) -> str:
    if not animal.share_token:
        animal.share_token = secrets.token_urlsafe(32)
        _audit_event(session, request.state.user, animal.id, "share", animal.id,
                     "create", None, json.dumps({"share_link": "created"}))
        session.commit()
    return animal.share_token


@app.get("/animals/{animal_id}/qr.svg")
def animal_qr(request: Request, animal_id: int, session: Session = Depends(get_session)):
    import segno
    animal = _visible_animal(session, request, animal_id)
    token = _share_token(session, request, animal)
    base = config.PUBLIC_BASE_URL or str(request.base_url).rstrip("/")
    target = f"{base}/shared/{token}"
    qr = segno.make_qr(target)
    output = BytesIO()
    qr.save(output, kind="svg", scale=6, dark="#214f39", light="#ffffff")
    return Response(output.getvalue(), media_type="image/svg+xml",
                    headers={"Cache-Control": "private, no-store"})


@app.get("/animals/{animal_id}/print", response_class=HTMLResponse)
def animal_print(request: Request, animal_id: int, session: Session = Depends(get_session)):
    animal = _visible_animal(session, request, animal_id)
    _share_token(session, request, animal)
    return templates.TemplateResponse(request, "animal_print.html", {
        "active": "animals", "a": animal,
        "events": [event for event in _events(session, animal)
                   if event["event_type"] in _visible_event_types(request)],
        "qr_url": f"/animals/{animal.id}/qr.svg",
    })


@app.post("/animals/{animal_id}/share/revoke")
def revoke_share(request: Request, animal_id: int, session: Session = Depends(get_session)):
    animal = _visible_animal(session, request, animal_id)
    if animal.share_token:
        animal.share_token = None
        _audit_event(session, request.state.user, animal.id, "share", animal.id,
                     "delete", json.dumps({"share_link": "revoked"}), None)
        session.commit()
    return RedirectResponse(f"/animals/{animal.id}", status_code=303)


@app.get("/shared/{token}", response_class=HTMLResponse)
def shared_passport(request: Request, token: str, session: Session = Depends(get_session)):
    animal = session.scalar(select(models.Animal).options(
        selectinload(models.Animal.tags), selectinload(models.Animal.group),
        selectinload(models.Animal.sire), selectinload(models.Animal.dam)
    ).where(models.Animal.share_token == token))
    if not animal:
        raise HTTPException(404, "Публичная ссылка недействительна или отозвана")
    return templates.TemplateResponse(request, "shared_passport.html", {"a": animal})


@app.get("/shared/{token}/photo")
def shared_photo(token: str, session: Session = Depends(get_session)):
    animal = session.scalar(select(models.Animal).where(models.Animal.share_token == token))
    if not animal or not animal.photo_path:
        raise HTTPException(404, "Фотография не найдена")
    path = (config.BASE_DIR / "data" / "animal_photos" / animal.photo_path).resolve()
    if path.parent != (config.BASE_DIR / "data" / "animal_photos").resolve() or not path.is_file():
        raise HTTPException(404, "Фотография не найдена")
    return FileResponse(path, headers={"Cache-Control": "private, no-store"})


@app.post("/animals/{animal_id}/photo")
async def animal_photo_upload(request: Request, animal_id: int, photo: UploadFile = File(...), session: Session = Depends(get_session)):
    if request.state.user["role"] == "vet":
        raise HTTPException(403, "Загружать фотографии может зоотехник, оператор или руководитель")
    a = session.get(models.Animal, animal_id)
    if not a or (not _has_full_herd_access(request) and a.owner_id != request.state.user["id"]):
        raise HTTPException(404, "Животное не найдено")
    content = await photo.read(5 * 1024 * 1024 + 1)
    if len(content) > 5 * 1024 * 1024:
        raise HTTPException(413, "Максимальный размер фотографии — 5 МБ")
    signatures = {".jpg": b"\xff\xd8\xff", ".png": b"\x89PNG\r\n\x1a\n", ".webp": b"RIFF"}
    ext = next((suffix for suffix, signature in signatures.items() if content.startswith(signature)), None)
    if ext == ".webp" and content[8:12] != b"WEBP":
        ext = None
    if ext is None:
        raise HTTPException(415, "Загрузите фотографию в формате JPG, PNG или WebP")
    folder = config.BASE_DIR / "data" / "animal_photos"
    folder.mkdir(parents=True, exist_ok=True)
    filename = f"{animal_id}-{uuid4().hex}{ext}"
    target = folder / filename
    target.write_bytes(content)
    old_path = folder / a.photo_path if a.photo_path else None
    previous_path = a.photo_path
    a.photo_path = filename
    _audit_event(session, request.state.user, a.id, "photo", a.id, "update",
                 json.dumps({"photo_path": previous_path}), json.dumps({"photo_path": filename}))
    session.commit()
    if old_path and old_path.exists() and old_path.parent == folder:
        old_path.unlink(missing_ok=True)
    return RedirectResponse(f"/animals/{animal_id}", status_code=303)


@app.get("/animals/{animal_id}/photo")
def animal_photo(request: Request, animal_id: int, session: Session = Depends(get_session)):
    a = session.get(models.Animal, animal_id)
    if not a or not a.photo_path or (not _has_full_herd_access(request) and a.owner_id != request.state.user["id"]):
        raise HTTPException(404, "Фотография не найдена")
    path = (config.BASE_DIR / "data" / "animal_photos" / a.photo_path).resolve()
    if path.parent != (config.BASE_DIR / "data" / "animal_photos").resolve() or not path.is_file():
        raise HTTPException(404, "Фотография не найдена")
    return FileResponse(path, headers={"Cache-Control": "private, no-store"})


@app.get("/issues", response_class=HTMLResponse)
def issues(request: Request, show: str = "open", session: Session = Depends(get_session)):
    stmt = select(models.ImportIssue).order_by(models.ImportIssue.resolved,
                                               models.ImportIssue.id)
    if show == "open":
        stmt = stmt.where(models.ImportIssue.resolved.is_(False))
    rows = session.scalars(stmt.limit(300)).all()
    return templates.TemplateResponse(request, "issues.html", {
        "active": "issues", "rows": rows, "show": show})


@app.get("/health")
def health():
    try:
        with engine.connect() as connection:
            connection.execute(select(1))
    except SQLAlchemyError as exc:
        raise HTTPException(503, "Database is unavailable") from exc
    return {"status": "ok", "database": "ok"}
