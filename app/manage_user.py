# app/manage_user.py
"""
Disable or enable a user, change a role, or log a user out everywhere:

    uv run python -m app.manage_user disable worker@example.com
    uv run python -m app.manage_user enable  worker@example.com
    uv run python -m app.manage_user role    worker@example.com extension_worker
    uv run python -m app.manage_user logout  worker@example.com

Each one ends the user's sessions at once. Create an admin with app.add_admin.
"""

import argparse
import sys

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core import sync_db
from app.models import User
from app.models.user import UserRole


def _arguments(argv):
    parser = argparse.ArgumentParser(prog="python -m app.manage_user")
    commands = parser.add_subparsers(dest="command", required=True)
    for name, text in (
        ("disable", "the user can no longer log in"),
        ("enable", "the user can log in again"),
        ("role", "change what the user may do"),
        ("logout", "end the user's sessions on every device"),
    ):
        command = commands.add_parser(name, help=text)
        command.add_argument("email")
        if name == "role":
            command.add_argument("role", choices=[role.value for role in UserRole])
    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = _arguments(argv)

    with Session(sync_db.engine) as db:
        users = db.scalars(
            select(User).where(func.lower(User.email) == args.email.strip().lower())
        ).all()
        if len(users) != 1:
            print(f"Found {len(users)} users with the email {args.email}. Nothing was changed.")
            return 1

        [user] = users
        if args.command == "disable":
            user.is_active = False
        elif args.command == "enable":
            user.is_active = True
        elif args.command == "role":
            user.role = UserRole(args.role)
        # Counted in the database, so a logout at the same moment is not lost.
        user.token_version = User.token_version + 1
        db.commit()

        state = "active" if user.is_active else "disabled"
        print(f"{user.email}: {user.role.value}, {state}. Old sessions are ended.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
