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


def _migration_1_animal_account_fields(conn):
    cols = {c["name"] for c in inspect(conn).get_columns("animals")}
    if "owner_id" not in cols:
        conn.execute(text("ALTER TABLE animals ADD COLUMN owner_id INTEGER REFERENCES users(id)"))
    if "photo_path" not in cols:
        conn.execute(text("ALTER TABLE animals ADD COLUMN photo_path VARCHAR(255)"))
    if "share_token" not in cols:
        conn.execute(text("ALTER TABLE animals ADD COLUMN share_token VARCHAR(64)"))
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_animals_owner_id ON animals(owner_id)"))
    conn.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS ix_animals_share_token ON animals(share_token)"))


def _migration_2_facility_problem_registry(conn):
    from . import models
    models.FacilityProblem.__table__.create(bind=conn, checkfirst=True)
    models.FacilityProblemActivity.__table__.create(bind=conn, checkfirst=True)


def _migration_3_shift_handover(conn):
    from . import models
    models.ShiftHandover.__table__.create(bind=conn, checkfirst=True)
    models.ShiftHandoverActivity.__table__.create(bind=conn, checkfirst=True)


_SCHEMA_MIGRATIONS = (
    (1, _migration_1_animal_account_fields),
    (2, _migration_2_facility_problem_registry),
    (3, _migration_3_shift_handover),
)


def upgrade_schema(bind=None):
    """Apply unapplied additive schema revisions to the active database."""
    bind = bind or engine
    if not inspect(bind).has_table("animals"):
        return
    with bind.begin() as conn:
        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS schema_migrations (
                version INTEGER PRIMARY KEY,
                applied_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """))
        current = conn.execute(text("SELECT COALESCE(MAX(version), 0) FROM schema_migrations")).scalar_one()
        for version, migrate in _SCHEMA_MIGRATIONS:
            if version <= current:
                continue
            migrate(conn)
            conn.execute(text("INSERT INTO schema_migrations (version) VALUES (:version)"),
                          {"version": version})


def get_session():
    """Зависимость FastAPI: одна сессия на запрос."""
    with SessionLocal() as session:
        yield session
