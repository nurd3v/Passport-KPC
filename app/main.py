"""Точка входа приложения."""
from pathlib import Path

from fastapi import Depends, FastAPI, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import models
from .db import Base, engine, get_session

app = FastAPI(title="Цифровой паспорт КРС")
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))

# Создаём таблицы при старте (для хакатона достаточно, миграции - потом).
Base.metadata.create_all(engine)

# Какие таблицы показывать на главной
_TABLES = [
    ("Животные", models.Animal),
    ("Осеменения", models.Insemination),
    ("Отёлы", models.Calving),
    ("Контрольные дойки", models.MilkTest),
    ("Лечения", models.Treatment),
    ("Ветмероприятия", models.VetMeasure),
    ("Перемещения", models.Movement),
    ("Выбытия", models.Disposal),
    ("На ручной разбор", models.ImportIssue),
]


@app.get("/", response_class=HTMLResponse)
def index(request: Request, session: Session = Depends(get_session)):
    counts = [
        (title, session.scalar(select(func.count()).select_from(model)))
        for title, model in _TABLES
    ]
    return templates.TemplateResponse(request, "index.html", {"counts": counts})


@app.get("/health")
def health():
    return {"status": "ok"}