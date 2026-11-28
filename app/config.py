"""Настройки приложения. Меняются через переменные окружения."""
import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent

# Для разработки - SQLite (ничего ставить не нужно).
# Для пилота - PostgreSQL: DATABASE_URL=postgresql+psycopg://user:pass@host/db
DATABASE_URL = os.getenv("DATABASE_URL", f"sqlite:///{BASE_DIR / 'passport.db'}")

SECRET_KEY = os.getenv("SECRET_KEY", "dev-secret-change-me")
