"""SQLite for development, encrypted PostgreSQL/Neon for deployment."""
import os
import sqlite3
from contextlib import contextmanager
from urllib.parse import parse_qs, urlsplit, unquote

_pool = None


class DatabaseUnavailable(RuntimeError):
    """A temporary infrastructure outage; never include credentials in messages."""


class PostgresConnection:
    def __init__(self, connection):
        self.connection = connection

    def execute(self, sql, parameters=()):
        return self.connection.execute(sql.replace("?", "%s"), parameters)


def production():
    return os.getenv("APP_ENV", "development").strip().lower() == "production"


def database_url():
    return os.getenv("DATABASE_URL", "").strip()


def _parse_url(url):
    try:
        parsed = urlsplit(url)
        if parsed.scheme not in {"postgres", "postgresql"} or not parsed.hostname or not parsed.path.strip("/") or not parsed.username:
            raise ValueError
        if parsed.fragment or (parsed.port is not None and not 1 <= parsed.port <= 65535):
            raise ValueError
        params = parse_qs(parsed.query, keep_blank_values=True)
        # Reject alternate connection targets in query parameters, including
        # libpq service files; validation must describe the actual destination.
        if {"host", "hostaddr", "port", "dbname", "service", "servicefile"} & params.keys():
            raise ValueError
        if any(len(v) != 1 for v in params.values()):
            raise ValueError
        return parsed, {key: values[0] for key, values in params.items()}
    except (ValueError, TypeError):
        raise RuntimeError("Invalid PostgreSQL connection URL. Copy it from your database provider.") from None


def _is_neon(parsed):
    return parsed.hostname.lower().endswith(".neon.tech")


def _is_pooled(parsed):
    return _is_neon(parsed) and parsed.hostname.split(".", 1)[0].endswith("-pooler")


def connection_options(url):
    """Do not mutate or log connection strings; pass security settings as kwargs."""
    parsed, params = _parse_url(url)
    kwargs = {"connect_timeout": 8, "prepare_threshold": None, "application_name": "speakwell"}
    if _is_neon(parsed):
        mode = params.get("sslmode", "require")
        if mode not in {"require", "verify-full", "verify-ca"}:
            raise RuntimeError("Neon requires a protected TLS connection. Use the connection string from Neon.")
        kwargs["sslmode"] = mode
        if mode in {"require", "verify-ca"}:
            # Neon Console connections use SCRAM channel binding with TLS.
            if params.get("channel_binding", "require") != "require":
                raise RuntimeError("Neon TLS requires channel_binding=require or sslmode=verify-full.")
            kwargs["channel_binding"] = "require"
        else:
            kwargs["sslrootcert"] = params.get("sslrootcert", "system")
    elif production():
        mode = params.get("sslmode", "")
        if mode != "verify-full" and not (mode == "require" and params.get("channel_binding") == "require"):
            raise RuntimeError("Production PostgreSQL requires sslmode=verify-full or TLS with required channel binding.")
        if mode == "verify-full":
            kwargs["sslrootcert"] = params.get("sslrootcert", "system")
    return kwargs


def migration_url():
    runtime_url = database_url()
    direct_url = os.getenv("DATABASE_DIRECT_URL", "").strip()
    if not runtime_url:
        if production() or direct_url:
            raise RuntimeError("Set DATABASE_URL to the PostgreSQL connection string before deployment.")
        return ""
    runtime, _ = _parse_url(runtime_url)
    connection_options(runtime_url)
    if not direct_url:
        if production() and _is_pooled(runtime):
            raise RuntimeError("Set DATABASE_DIRECT_URL to Neon's non-pooled connection string for schema initialization.")
        return runtime_url
    target, _ = _parse_url(direct_url)
    connection_options(direct_url)
    if unquote(runtime.path) != unquote(target.path):
        raise RuntimeError("Runtime and migration URLs must refer to the same database.")
    if _is_pooled(target):
        raise RuntimeError("DATABASE_DIRECT_URL must be a direct, non-pooled connection.")
    if _is_neon(runtime):
        expected = runtime.hostname
        if _is_pooled(runtime):
            first, rest = expected.split(".", 1)
            expected = first.removesuffix("-pooler") + "." + rest
        if target.hostname != expected or (runtime.port or 5432) != (target.port or 5432):
            raise RuntimeError("Neon runtime and migration URLs must refer to the same endpoint/branch.")
    return direct_url


def _drivers():
    try:
        import psycopg
        from psycopg.rows import dict_row
        from psycopg_pool import ConnectionPool, PoolTimeout, TooManyRequests
    except ImportError:
        raise RuntimeError("Install requirements-postgres.txt to enable PostgreSQL/Neon.") from None
    return psycopg, dict_row, ConnectionPool, PoolTimeout, TooManyRequests


def start_pool():
    global _pool
    url = database_url()
    migration_url()  # validate both URLs before opening a connection
    if not url:
        return
    if _pool is not None:
        raise RuntimeError("Database pool already started")
    _, dict_row, ConnectionPool, _, _ = _drivers()
    _pool = ConnectionPool(
        conninfo=url, kwargs={**connection_options(url), "row_factory": dict_row},
        min_size=0, max_size=6, max_waiting=24, timeout=10,
        max_idle=45, max_lifetime=600, open=False, name="speakwell",
        check=ConnectionPool.check_connection,
    )
    try:
        _pool.open()
        with connect(None) as con:
            con.execute("SELECT 1").fetchone()
    except Exception:
        close_pool()
        raise DatabaseUnavailable("PostgreSQL startup connection failed. Check credentials, region and TLS settings.") from None


def close_pool():
    global _pool
    pool, _pool = _pool, None
    if pool is not None:
        pool.close(timeout=5)


@contextmanager
def connect(path, *, migration=False):
    url = database_url()
    if not url:
        if production():
            raise RuntimeError("Production requires DATABASE_URL; SQLite fallback is disabled.")
        con = sqlite3.connect(path, timeout=10)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA foreign_keys=ON")
        con.execute("PRAGMA busy_timeout=10000")
        try:
            yield con
            con.commit()
        except Exception:
            con.rollback()
            raise
        finally:
            con.close()
        return

    psycopg, dict_row, _, PoolTimeout, TooManyRequests = _drivers()
    try:
        if migration:
            direct_url = migration_url()
            with psycopg.connect(direct_url, row_factory=dict_row, **connection_options(direct_url)) as con:
                con.execute("SET LOCAL lock_timeout = '10s'")
                con.execute("SET LOCAL statement_timeout = '30s'")
                yield PostgresConnection(con)
        else:
            if _pool is None:
                raise DatabaseUnavailable("Database connection pool is not ready.")
            # The context manager commits or rolls back before returning the
            # connection, so no transaction survives across requests.
            with _pool.connection(timeout=10) as con:
                con.execute("SET LOCAL statement_timeout = '10s'")
                yield PostgresConnection(con)
    except (psycopg.OperationalError, PoolTimeout, TooManyRequests, psycopg.errors.QueryCanceled) as exc:
        raise DatabaseUnavailable("Database temporarily unavailable. Please retry.") from None
