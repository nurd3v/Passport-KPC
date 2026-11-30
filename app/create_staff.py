"""Create a staff login interactively from PowerShell."""
import getpass
import hashlib
import re
import secrets

from sqlalchemy import select

from . import models
from .db import Base, SessionLocal, engine, upgrade_schema


def _hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 310_000)
    return f"pbkdf2_sha256${salt.hex()}${digest.hex()}"


def main():
    print("Создание аккаунта сотрудника Compas")
    print("Доступные роли:")
    roles = list(models.ROLES.items())
    for number, (_, label) in enumerate(roles, 1):
        print(f"  {number}. {label}")

    role_number = input("Номер роли: ").strip()
    if not role_number.isdigit() or not 1 <= int(role_number) <= len(roles):
        raise SystemExit("Выберите номер роли из списка.")
    role = roles[int(role_number) - 1][0]

    login = input("Логин (латиница, 3–40 символов): ").strip().lower()
    if not re.fullmatch(r"[a-z0-9_.-]{3,40}", login):
        raise SystemExit("Логин: 3–40 символов — латиница, цифры, точка, дефис или _. ")
    full_name = input("Имя сотрудника: ").strip()
    if not full_name or len(full_name) > 80:
        raise SystemExit("Введите имя длиной до 80 символов.")

    password = getpass.getpass("Пароль сотрудника (не менее 10 символов): ")
    confirmation = getpass.getpass("Повторите пароль: ")
    if not 10 <= len(password) <= 256:
        raise SystemExit("Пароль должен содержать от 10 до 256 символов.")
    if password != confirmation:
        raise SystemExit("Пароли не совпадают.")

    Base.metadata.create_all(engine)
    upgrade_schema()
    with SessionLocal() as session:
        if session.scalar(select(models.User.id).where(models.User.login == login)):
            raise SystemExit(f"Логин {login} уже занят. Выберите другой.")
        session.add(models.User(
            login=login, full_name=full_name, role=role,
            password_hash=_hash_password(password)))
        session.commit()
    print(f"Аккаунт создан. Сотрудник: {full_name}; роль: {models.ROLES[role]}; логин: {login}.")


if __name__ == "__main__":
    main()
