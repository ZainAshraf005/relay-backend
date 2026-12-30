"""Small admin CLI for Relay account management.

Examples:
    uv run python -m relay.cli list-users
    uv run python -m relay.cli reset-password admin@relay.local newpass
"""

from __future__ import annotations

import argparse
import sys

from sqlalchemy import select

from relay.db.models import User
from relay.db.session import SessionLocal
from relay.security import hash_password


def main() -> int:
    parser = argparse.ArgumentParser(description="Relay admin CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("list-users", help="List all portal users")

    reset_p = sub.add_parser("reset-password", help="Reset a user's password")
    reset_p.add_argument("email", help="User email address")
    reset_p.add_argument("new_password", help="New password (hashed securely with scrypt)")

    args = parser.parse_args()

    with SessionLocal() as db:
        if args.command == "list-users":
            users = db.execute(select(User).order_by(User.id.asc())).scalars().all()
            for u in users:
                print(f"{u.id}\t{u.email}\t{u.role}\tactive={u.is_active}\t{u.full_name}")
            return 0

        if args.command == "reset-password":
            email = args.email.strip().lower()
            user = db.execute(select(User).where(User.email == email)).scalar_one_or_none()
            if user is None:
                print(f"User not found: {email}", file=sys.stderr)
                return 1
            user.password_hash = hash_password(args.new_password)
            db.commit()
            print(f"Password updated for {email}")
            return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
