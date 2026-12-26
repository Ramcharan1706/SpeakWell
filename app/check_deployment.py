"""Redacted configuration and optional live connectivity checks."""
import argparse
import sys
from . import storage, security
from .server import DB_PATH, init_db, registration_code, public_signup


def main():
    parser = argparse.ArgumentParser(description="Check deployment configuration without printing secrets.")
    parser.add_argument("--check-db", action="store_true", help="Check actual database connections (read-only).")
    parser.add_argument("--initialize", action="store_true", help="Initialize the configured database schema.")
    args = parser.parse_args()
    try:
        security.secret_key()
        storage.migration_url()
        if len(registration_code()) > 256:
            raise RuntimeError("REGISTRATION_CODE must be at most 256 characters.")
        if storage.production() and not registration_code() and not public_signup():
            raise RuntimeError("Set REGISTRATION_CODE or explicitly enable ALLOW_PUBLIC_SIGNUP.")
        print("OK: configuration and session signing settings")
        print("Database:", "PostgreSQL" if storage.database_url() else "SQLite (local only)")
        if args.check_db or args.initialize:
            if not storage.database_url():
                raise RuntimeError("Set DATABASE_URL for the remote PostgreSQL connectivity check.")
            with storage.connect(DB_PATH, migration=True) as con:
                con.execute("SELECT 1").fetchone()
            print("OK: direct database connection")
            if args.initialize:
                init_db()
                print("OK: schema initialized")
            storage.start_pool()
            print("OK: pooled runtime database connection")
        else:
            print("Connection not tested. Run with --check-db to verify.")
        return 0
    except RuntimeError as exc:
        # Application errors contain only fixed sanitized messages.
        print(f"FAIL: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"FAIL: database or environment check failed ({type(exc).__name__}). Check private configuration.", file=sys.stderr)
        return 1
    finally:
        storage.close_pool()


if __name__ == "__main__":
    raise SystemExit(main())
