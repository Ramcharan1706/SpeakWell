"""Owner-only reset for a forgotten password: python -m app.reset_password user@example.com"""
import getpass
import sys

from . import security
from .server import db


def reset_password(email, password):
    if not 12 <= len(password) <= 128:
        raise ValueError("Use 12 to 128 characters.")
    with db(migration=True) as con:
        row = con.execute("SELECT id FROM users WHERE email=?", (email.strip().lower(),)).fetchone()
        if not row:
            raise ValueError("No account has that email.")
        con.execute("UPDATE users SET password_hash=? WHERE id=?", (security.hash_password(password), row["id"]))
        con.execute("DELETE FROM auth_sessions WHERE user_id=?", (row["id"],))


def main():
    if len(sys.argv) != 2:
        print("Usage: python -m app.reset_password user@example.com", file=sys.stderr)
        return 2
    try:
        reset_password(sys.argv[1], getpass.getpass("New password: "))
    except (ValueError, RuntimeError) as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        return 1
    print("Password reset. The user must sign in again.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
