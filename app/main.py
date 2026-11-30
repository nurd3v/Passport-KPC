"""Точка входа приложения."""
from datetime import date
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, selectinload

from . import models, services
from .db import Base, engine, get_session

APP_DIR = Path(__file__).parent

app = FastAPI(title="Цифровой паспорт КРС")
app.mount("/static", StaticFiles(directory=str(APP_DIR / "static")), name="static")
templates = Jinja2Templates(directory=str(APP_DIR / "templates"))

# Создаём таблицы при старте (для хакатона достаточно, миграции - потом).
Base.metadata.create_all(engine)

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
    counts = [
        (title, session.scalar(select(func.count()).select_from(model)), href)
        for title, model, href in _TABLES
    ]
    by_status = dict(session.execute(
        select(models.Animal.status, func.count()).group_by(models.Animal.status)).all())
    return templates.TemplateResponse(request, "index.html", {
        "active": "home", "counts": counts, "by_status": by_status})


PER_PAGE = 50


@app.get("/animals", response_class=HTMLResponse)
def animals(request: Request, q: str = "", status: str = "", page: int = 1,
            session: Session = Depends(get_session)):
    q = q.strip()
    page = max(page, 1)
    stmt = select(models.Animal)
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
    return templates.TemplateResponse(request, "animal_new.html", _new_form_ctx(session))


@app.post("/animals/new", response_class=HTMLResponse)
async def animal_create(request: Request, session: Session = Depends(get_session)):
    values = {k: str(v) for k, v in (await request.form()).items()}
    try:
        a = services.create_animal(session, values)
    except services.ValidationError as e:
        return templates.TemplateResponse(
            request, "animal_new.html", _new_form_ctx(session, values, e.errors, e.existing_id), status_code=422)
    return RedirectResponse(f"/animals/{a.id}?created=1", status_code=303)


@app.get("/animals/{animal_id}", response_class=HTMLResponse)
def animal_card(request: Request, animal_id: int, session: Session = Depends(get_session)):
    a = session.get(models.Animal, animal_id)
    if not a:
        raise HTTPException(404, "Животное не найдено")
    milk = session.scalars(select(models.MilkTest)
                           .where(models.MilkTest.animal_id == a.id)
                           .order_by(models.MilkTest.date.desc()).limit(12)).all()
    calves = session.scalars(select(models.Animal)
                             .where(models.Animal.dam_id == a.id)
                             .order_by(models.Animal.birth_date)).all()
    return templates.TemplateResponse(request, "animal.html", {
        "active": "animals", "a": a, "events": _events(session, a),
        "milk": milk, "calves": calves})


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