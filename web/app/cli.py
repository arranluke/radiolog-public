"""Command-line user management, for when you can't log in.

  docker exec -it radiolog-web python -m app.cli create-user sam --owner
  docker exec -it radiolog-web python -m app.cli reset-password sam
  docker exec -it radiolog-web python -m app.cli set-role sam owner
"""

import argparse
import getpass
import sys

from . import db
from .security import hash_password, password_problem


def _ask_password() -> str:
    while True:
        pw = getpass.getpass("Password: ")
        problem = password_problem(pw)
        if problem:
            print(problem)
            continue
        if getpass.getpass("Again: ") != pw:
            print("Passwords don't match.")
            continue
        return pw


def main() -> int:
    ap = argparse.ArgumentParser(prog="python -m app.cli")
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("create-user")
    c.add_argument("username")
    c.add_argument("--admin", action="store_true")
    c.add_argument("--owner", action="store_true")
    r = sub.add_parser("reset-password")
    r.add_argument("username")
    sr = sub.add_parser("set-role", help="change a role (the way to add/remove owners from the server)")
    sr.add_argument("username")
    sr.add_argument("role", choices=["owner", "admin", "viewer"])
    args = ap.parse_args()

    db.apply_schema()
    username = args.username.strip().lower()
    if args.cmd == "create-user":
        if db.one("SELECT 1 FROM users WHERE username = %s", (username,)):
            print(f"User {username} already exists.")
            return 1
        role = "owner" if args.owner else "admin" if args.admin else "viewer"
        db.ex("INSERT INTO users (username, password_hash, role) VALUES (%s, %s, %s)",
              (username, hash_password(_ask_password()), role))
        print(f"Created {role} {username}.")
    elif args.cmd == "set-role":
        n = db.ex("UPDATE users SET role = %s WHERE username = %s", (args.role, username))
        if n:
            db.audit(None, "user.role.cli", {"username": username, "role": args.role})
        print(f"{username} is now {'an' if args.role in ('owner', 'admin') else 'a'} {args.role}." if n
              else f"No user {username}.")
        return 0 if n else 1
    else:
        n = db.ex("UPDATE users SET password_hash = %s, active = true WHERE username = %s",
                  (hash_password(_ask_password()), username))
        print("Password reset." if n else f"No user {username}.")
        return 0 if n else 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
