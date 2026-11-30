"""Подключение к базе данных."""
from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from .config import DATABASE_URL

_is_sqlite = DATABASE_URL.startswith("sqlite")

engine = create_engine(
    DATABASE_URL,
    connect_args={"check_same_thread": False} if _is_sqlite else {},
)

if _is_sqlite:
    # В SQLite внешние ключи по умолчанию не проверяются - включаем.
    @event.listens_for(engine, "connect")
    def _fk_on(dbapi_conn, _):
        dbapi_conn.execute("PRAGMA foreign_keys=ON")

SessionLocal = sessionmaker(bind=engine, autoflush=False)


class Base(DeclarativeBase):
    pass


def ensure_animal_schema():
    """Additive compatibility migration for the existing SQLite/PostgreSQL database."""
    if not inspect(engine).has_table("animals"):
        return
    cols = {c["name"] for c in inspect(engine).get_columns("animals")}
    with engine.begin() as conn:
        if "owner_id" not in cols:
            conn.execute(text("ALTER TABLE animals ADD COLUMN owner_id INTEGER REFERENCES users(id)"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_animals_owner_id ON animals(owner_id)"))
        if "photo_path" not in cols:
            conn.execute(text("ALTER TABLE animals ADD COLUMN photo_path VARCHAR(255)"))
        if "share_token" not in cols:
            conn.execute(text("ALTER TABLE animals ADD COLUMN share_token VARCHAR(64)"))
            conn.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS ix_animals_share_token ON animals(share_token)"))


def get_session():
    """Зависимость FastAPI: одна сессия на запрос."""
    with SessionLocal() as session:
        yield session
