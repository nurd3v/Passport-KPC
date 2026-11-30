"""Точка входа приложения."""
from datetime import date
from pathlib import Path
import re
import hashlib
import hmac
import os
import secrets
from uuid import uuid4
from statistics import median
from datetime import timedelta

from fastapi import Depends, FastAPI, HTTPException, Request, UploadFile, File, Form
from fastapi.responses import HTMLResponse, RedirectResponse, FileResponse, JSONResponse
from starlette.middleware.sessions import SessionMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, selectinload
from pydantic import BaseModel, Field

from . import models, services
from .db import Base, engine, get_session, SessionLocal, ensure_animal_schema
from . import config

APP_DIR = Path(__file__).parent

app = FastAPI(title="Цифровой паспорт КРС")
app.mount("/static", StaticFiles(directory=str(APP_DIR / "static")), name="static")
templates = Jinja2Templates(directory=str(APP_DIR / "templates"))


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
        if request.state.user["role"] != "admin":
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
        is_admin = request.state.user["role"] == "admin"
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
        stmt = select(func.count()).select_from(model)
        if not is_admin:
            if model is models.Animal:
                stmt = stmt.where(models.Animal.owner_id == owner_id)
            else:
                animal_fk = models.Calving.dam_id if model is models.Calving else model.animal_id
                stmt = stmt.join(models.Animal, animal_fk == models.Animal.id).where(models.Animal.owner_id == owner_id)
        total = session.scalar(stmt) or 0
        if model is models.Animal:
            animal_count = select(func.count()).select_from(models.Animal).where(models.Animal.status == "in_herd")
            if not is_admin:
                animal_count = animal_count.where(models.Animal.owner_id == owner_id)
            in_herd = session.scalar(animal_count) or 0
            return {"answer": f"В базе {total} животных, из них {in_herd} числятся в стаде.", "links": [{"label": "Список животных", "url": "/animals"}]}
        return {"answer": f"{label}: {total}.", "links": []}

    links = [{"label": "Список животных", "url": "/animals"}]
    if request.state.user["role"] == "admin":
        links.append({"label": "Очередь разбора", "url": "/issues"})
    return {"answer": "Пока я умею искать животное по ИНЖ или инв. №, показывать число животных и записей, а также считать вопросы импорта. Например: «Найди KZT…», «Сколько животных в стаде?» или «Сколько записей на разборе?»", "links": links}

# Создаём таблицы при старте (для хакатона достаточно, миграции - потом).
Base.metadata.create_all(engine)
ensure_animal_schema()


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
    if path.startswith("/static/") or path in {"/login", "/register", "/health"}:
        return await call_next(request)
    uid = request.session.get("user_id")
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
    if path.startswith("/issues") and user.role != "admin":
        return HTMLResponse("Доступ доступен только администратору.", status_code=403)
    return await call_next(request)


# Starlette applies the most recently added middleware first. Sessions must wrap
# the authentication gate so request.session is available inside it.
app.add_middleware(SessionMiddleware, secret_key=config.SECRET_KEY, same_site="lax",
                   https_only=os.getenv("COOKIE_HTTPS_ONLY", "0") == "1")


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request, error: str = ""):
    return templates.TemplateResponse(request, "login.html", {"error": error, "active": ""})


@app.post("/login")
async def login(request: Request, login: str = Form(...), password: str = Form(...)):
    with SessionLocal() as session:
        user = session.scalar(select(models.User).where(models.User.login == login.strip().lower()))
        if len(password) > 256 or not user or not _password_ok(password, user.password_hash):
            return templates.TemplateResponse(request, "login.html", {"error": "Неверный логин или пароль", "active": ""}, status_code=401)
        uid = user.id
        role = user.role
    request.session.clear()
    request.session["user_id"] = uid
    request.session["role"] = role
    return RedirectResponse("/", status_code=303)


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

# --- Подписи для шаблонов ----------------------------------------------------
_SEX = {"F": "Самка", "M": "Самец"}
_ORIGIN = {"own": "Свой приплод", "import": "Импорт", "purchase": "Покупка"}
_US = {"pregnant": "стельна", "open": "не стельна"}


def _current_tag(animal: models.Animal) -> int | None:
    """Действующий инв. № (период без даты окончания), иначе последний."""
    if not animal.tags:
        return None
    open_ = [t for t in animal.tags if t.valid_to is None]
    return (open_ or animal.tags)[-1].inv_no


templates.env.filters["fdate"] = lambda d: d.strftime("%d.%m.%Y") if d else "—"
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


def _events(s: Session, a: models.Animal) -> list[dict]:
    """Единая лента событий животного из всех таблиц (кроме контрольных доек)."""
    m, ev = models, []

    def add(model, col, kind, fmt, tone=""):
        for r in s.scalars(select(model).where(col == a.id)):
            ev.append(dict(date=r.date, kind=kind, text=fmt(r), src=r.src, tone=tone))

    add(m.Insemination, m.Insemination.animal_id, "Осеменение", lambda r: _j(
        f"бык {r.bull.name}" if r.bull else None,
        "сексированное" if r.sexed_semen else None,
        _US.get(r.ultrasound_result or "")))
    add(m.Calving, m.Calving.dam_id, "Отёл", lambda r: _j(
        f"лактация №{r.lactation_no}" if r.lactation_no else None, r.ease,
        f"телёнок {r.calf_weight_kg} кг" if r.calf_weight_kg else None))
    add(m.Treatment, m.Treatment.animal_id, "Лечение", lambda r: _j(
        r.diagnosis, r.drug, f"молоко не сдавать {r.milk_withdrawal_days} дн."
        if r.milk_withdrawal_days else None), "warn")
    add(m.VetMeasure, m.VetMeasure.animal_id, "Ветмероприятие",
        lambda r: _j(r.kind, r.drug_or_method, r.result))
    add(m.Movement, m.Movement.animal_id, "Перемещение", lambda r: _j(
        f"{r.from_group.name if r.from_group else '—'} → "
        f"{r.to_group.name if r.to_group else '—'}", r.reason))
    add(m.Disposal, m.Disposal.animal_id, "Выбытие",
        lambda r: _j(r.kind, r.reason, f"{r.live_weight_kg} кг" if r.live_weight_kg else None),
        "warn")
    return sorted(ev, key=lambda e: e["date"], reverse=True)


# --- Страницы ----------------------------------------------------------------
@app.get("/", response_class=HTMLResponse)
def index(request: Request, session: Session = Depends(get_session)):
    user = request.state.user
    is_admin = user["role"] == "admin"
    counts = []
    for title, model, href in _TABLES:
        if not is_admin and model is models.ImportIssue:
            continue
        count_stmt = select(func.count()).select_from(model)
        if not is_admin:
            if model is models.Animal:
                count_stmt = count_stmt.where(models.Animal.owner_id == user["id"])
            else:
                animal_fk = models.Calving.dam_id if model is models.Calving else model.animal_id
                count_stmt = count_stmt.join(models.Animal, animal_fk == models.Animal.id).where(
                    models.Animal.owner_id == user["id"])
        counts.append((title, session.scalar(count_stmt) or 0, href))
    status_stmt = select(models.Animal.status, func.count()).group_by(models.Animal.status)
    if not is_admin:
        status_stmt = status_stmt.where(models.Animal.owner_id == user["id"])
    by_status = dict(session.execute(status_stmt).all())
    return templates.TemplateResponse(request, "index.html", {
        "active": "home", "counts": counts, "by_status": by_status})


PER_PAGE = 50


@app.get("/insights", response_class=HTMLResponse)
def herd_insights(request: Request, session: Session = Depends(get_session)):
    """Explainable, local anomaly screening based on each cow's own milk-test history."""
    user = request.state.user
    herd_stmt = select(models.Animal).where(models.Animal.status == "in_herd")
    if user["role"] != "admin":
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
            baseline = median(r.milk_kg for r in previous_milk[-3:])
            if baseline > 0 and latest.date - previous_milk[-1].date <= timedelta(days=60):
                change = (latest.milk_kg / baseline - 1) * 100
                if change <= -20:
                    signals.append({
                        "title": "Удой заметно снизился",
                        "detail": f"{latest.milk_kg:.1f} кг против медианы {baseline:.1f} кг по трём предыдущим контрольным дойкам (−{abs(change):.0f}%).",
                        "tone": "warning",
                    })

        previous_scc = [r for r in rows[:-1] if r.scc is not None and r.scc > 0]
        if latest.scc is not None and len(previous_scc) >= 3:
            baseline_scc = median(r.scc for r in previous_scc[-3:])
            if baseline_scc > 0 and latest.date - previous_scc[-1].date <= timedelta(days=60):
                ratio = latest.scc / baseline_scc
                if ratio >= 2:
                    signals.append({
                        "title": "СКК вырос относительно обычного уровня",
                        "detail": f"{latest.scc:,} тыс./мл — примерно в {ratio:.1f} раза выше медианы трёх предыдущих измерений ({baseline_scc:,.0f} тыс./мл). Проверьте исходную запись и обсудите результат с ветврачом.",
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


@app.get("/animals", response_class=HTMLResponse)
def animals(request: Request, q: str = "", status: str = "", page: int = 1,
            session: Session = Depends(get_session)):
    q = q.strip()
    page = max(page, 1)
    stmt = select(models.Animal)
    if request.state.user["role"] != "admin":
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
    total = session.scalar(select(func.count()).select_from(stmt.subquery()))
    rows = session.scalars(
        stmt.options(selectinload(models.Animal.tags), selectinload(models.Animal.group))
        .order_by(models.Animal.status != "in_herd", models.Animal.id)
        .limit(PER_PAGE).offset((page - 1) * PER_PAGE)).all()
    pages = max((total + PER_PAGE - 1) // PER_PAGE, 1)
    return templates.TemplateResponse(request, "animals.html", {
        "active": "animals", "rows": rows, "q": q, "status": status,
        "total": total, "page": page, "pages": pages})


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
    return templates.TemplateResponse(request, "animals_new.html", _new_form_ctx(session))


@app.post("/animals/new", response_class=HTMLResponse)
async def animal_create(request: Request, session: Session = Depends(get_session)):
    values = {k: str(v) for k, v in (await request.form()).items()}
    try:
        a = services.create_animal(session, values, owner_id=request.state.user["id"])
    except services.ValidationError as e:
        return templates.TemplateResponse(
            request, "animals_new.html", _new_form_ctx(session, values, e.errors, e.existing_id), status_code=422)
    return RedirectResponse(f"/animals/{a.id}?created=1", status_code=303)


@app.get("/animals/{animal_id}", response_class=HTMLResponse)
def animal_card(request: Request, animal_id: int, session: Session = Depends(get_session)):
    a = session.get(models.Animal, animal_id)
    if not a or (request.state.user["role"] != "admin" and a.owner_id != request.state.user["id"]):
        raise HTTPException(404, "Животное не найдено")
    milk = session.scalars(select(models.MilkTest)
                           .where(models.MilkTest.animal_id == a.id)
                           .order_by(models.MilkTest.date.desc()).limit(12)).all()
    calves_stmt = select(models.Animal).where(models.Animal.dam_id == a.id)
    if request.state.user["role"] != "admin":
        calves_stmt = calves_stmt.where(models.Animal.owner_id == request.state.user["id"])
    calves = session.scalars(calves_stmt.order_by(models.Animal.birth_date)).all()
    return templates.TemplateResponse(request, "animal.html", {
        "active": "animals", "a": a, "events": _events(session, a),
        "milk": milk, "calves": calves})


@app.post("/animals/{animal_id}/photo")
async def animal_photo_upload(request: Request, animal_id: int, photo: UploadFile = File(...), session: Session = Depends(get_session)):
    a = session.get(models.Animal, animal_id)
    if not a or (request.state.user["role"] != "admin" and a.owner_id != request.state.user["id"]):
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
    a.photo_path = filename
    session.commit()
    if old_path and old_path.exists() and old_path.parent == folder:
        old_path.unlink(missing_ok=True)
    return RedirectResponse(f"/animals/{animal_id}", status_code=303)


@app.get("/animals/{animal_id}/photo")
def animal_photo(request: Request, animal_id: int, session: Session = Depends(get_session)):
    a = session.get(models.Animal, animal_id)
    if not a or not a.photo_path or (request.state.user["role"] != "admin" and a.owner_id != request.state.user["id"]):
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
    return {"status": "ok"}
