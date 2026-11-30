"""Настройки приложения. Меняются через переменные окружения."""
import os
import secrets
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent

# Для разработки - SQLite (ничего ставить не нужно).
# Для пилота - PostgreSQL: DATABASE_URL=postgresql+psycopg://user:pass@host/db
DATABASE_URL = os.getenv("DATABASE_URL", f"sqlite:///{BASE_DIR / 'passport.db'}")

SECRET_KEY = os.getenv("SECRET_KEY", secrets.token_urlsafe(32))
ADMIN_LOGIN = os.getenv("ADMIN_LOGIN", "").strip().lower()
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "")
ADMIN_NAME = os.getenv("ADMIN_NAME", "Администратор")
PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", "").rstrip("/")
