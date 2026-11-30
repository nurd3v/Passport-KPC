"""Create or reset an administrator account from an interactive terminal."""
import getpass
import re
import secrets
import hashlib

from sqlalchemy import select

from .db import Base, SessionLocal, engine, ensure_animal_schema
from .models import User


def main():
    login = input("Логин администратора: ").strip().lower()
    if not re.fullmatch(r"[a-z0-9_.-]{3,40}", login):
        raise SystemExit("Логин должен быть длиной 3–40 символов: латиница, цифры, точка, дефис или _.")
    password = getpass.getpass("Новый пароль (не менее 12 символов): ")
    confirmation = getpass.getpass("Повторите пароль: ")
    if len(password) < 12 or len(password) > 256:
        raise SystemExit("Пароль должен содержать от 12 до 256 символов.")
    if password != confirmation:
        raise SystemExit("Пароли не совпадают.")

    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 310_000)
    encoded = f"pbkdf2_sha256${salt.hex()}${digest.hex()}"
    Base.metadata.create_all(engine)
    ensure_animal_schema()
    with SessionLocal() as session:
        user = session.scalar(select(User).where(User.login == login))
        if user is None:
            user = User(login=login, full_name="Администратор", role="admin", password_hash=encoded)
            session.add(user)
            action = "создан"
        else:
            user.role = "admin"
            user.password_hash = encoded
            action = "обновлён и назначен администратором"
        session.commit()
    print(f"Аккаунт {login} {action}. Теперь войдите на /login.")


if __name__ == "__main__":
    main()
