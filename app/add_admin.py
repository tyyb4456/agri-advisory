# app/add_admin.py
"""
Create an admin account, or reset an existing one:

    uv run python -m app.add_admin
"""

import sys
from getpass import getpass

from pydantic import ValidationError
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.security import hash_password
from app.models import User
from app.models.user import UserRole
from app.schemas.user import UserCreate

sync_engine = create_engine(
    settings.DATABASE_URL.replace("postgresql+asyncpg", "postgresql+psycopg2")
)


def main() -> int:
    email = input("Admin email: ").strip()
    password = getpass("Password (at least 12 characters, not shown): ")
    if getpass("Repeat the password: ") != password:
        print("The passwords do not match.")
        return 1

    try:
        data = UserCreate(email=email, password=password, role=UserRole.admin)
    except ValidationError as exc:
        for error in exc.errors():
            print(error["msg"])
        return 1

    with Session(sync_engine) as db:
        user = db.scalar(select(User).where(User.email == data.email))
        if user:
            answer = input(
                f"{data.email} already exists. Set this password and make it an "
                f"active admin? [y/N] "
            )
            if answer.strip().lower() != "y":
                print("Nothing was changed.")
                return 1
        else:
            user = User(email=data.email)
            db.add(user)

        user.hashed_password = hash_password(data.password)
        user.role = UserRole.admin
        user.is_active = True
        db.commit()

    print(f"{data.email} is now an admin.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
