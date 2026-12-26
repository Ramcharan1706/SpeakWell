"""Optional one-time import of owned SpeakWell 3.x accounts/history to empty PostgreSQL."""
import argparse
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

from . import storage
from .server import DB_PATH, init_db

USER_COLUMNS = ("id","email","name","password_hash","consent","daily_goal","language","created_at","age_group","gender")
SESSION_COLUMNS = ("id","exercise_id","target","transcript","feedback","created_at","user_id")


def read_source(path):
    if not path.is_file():
        raise RuntimeError("SQLite source file not found.")
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro", uri=True)) as source:
        source.row_factory=sqlite3.Row
        source.execute("BEGIN")
        tables={r["name"] for r in source.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {"users","sessions"} <= tables:
            raise RuntimeError("No account-owned SpeakWell 3.x database found. Legacy anonymous history is never imported.")
        try:
            present={r["name"] for r in source.execute("PRAGMA table_info(users)")}
            optional={"age_group","gender"}-present  # older databases lack these
            selected=",".join("'' AS "+c if c in optional else c for c in USER_COLUMNS)
            users=[tuple(r) for r in source.execute("SELECT "+selected+" FROM users")]
            sessions=[tuple(r) for r in source.execute("SELECT "+",".join("s."+col for col in SESSION_COLUMNS)+" FROM sessions s JOIN users u ON s.user_id=u.id")]
            unowned=source.execute("SELECT COUNT(*) AS n FROM sessions").fetchone()["n"]-len(sessions)
        except sqlite3.Error:
            raise RuntimeError("Source schema is not a compatible SpeakWell 3.x database.") from None
    return users,sessions,unowned


def import_data(users,sessions):
    if not storage.database_url():
        raise RuntimeError("Set DATABASE_URL to the target PostgreSQL database.")
    if not storage.migration_url():
        raise RuntimeError("Configure PostgreSQL before importing.")
    init_db()
    with storage.connect(DB_PATH,migration=True) as destination:
        # Exclusive transaction-level table locks prevent concurrent app writes
        # during the emptiness check and import. Stop your app before importing.
        destination.execute("LOCK TABLE users, sessions IN SHARE ROW EXCLUSIVE MODE")
        if destination.execute("SELECT COUNT(*) AS n FROM users").fetchone()["n"] or destination.execute("SELECT COUNT(*) AS n FROM sessions").fetchone()["n"]:
            raise RuntimeError("Target already contains accounts or sessions; refusing to overwrite or merge.")
        for row in users:
            destination.execute("INSERT INTO users("+",".join(USER_COLUMNS)+") VALUES (?,?,?,?,?,?,?,?,?,?)",row)
        for row in sessions:
            destination.execute("INSERT INTO sessions("+",".join(SESSION_COLUMNS)+") VALUES (?,?,?,?,?,?,?)",row)


def main():
    parser=argparse.ArgumentParser(description="Safely import owned local SpeakWell data to a new empty PostgreSQL database.")
    parser.add_argument("--source",required=True,type=Path,help="Path to backed-up local SQLite database")
    parser.add_argument("--apply",action="store_true",help="Actually import (default: read-only source preview)")
    args=parser.parse_args()
    try:
        users,sessions,unowned=read_source(args.source)
        print(f"Accounts: {len(users)}; owned sessions: {len(sessions)}; anonymous/orphan sessions excluded: {unowned}.")
        if not args.apply:
            print("Dry run: no changes made. Shut down the app, back up your source, confirm the target is empty, then add --apply.")
            return 0
        import_data(users,sessions)
        print("Import complete. Users must sign in again. Existing login sessions and rate-limit counters were not copied.")
        return 0
    except RuntimeError as exc:
        print(f"FAIL: {exc}",file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"FAIL: import rolled back or could not be completed ({type(exc).__name__}). Check database access; do not retry if the outcome is uncertain.",file=sys.stderr)
        return 1


if __name__=="__main__":
    raise SystemExit(main())
