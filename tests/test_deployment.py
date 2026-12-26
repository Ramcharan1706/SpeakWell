"""Credential-free tests for Neon deployment configuration and safety gates."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient
from app import server, storage

POOL_URL = "postgresql://test:fake%40pass@ep-demo-pooler.ap-southeast-1.aws.neon.tech/neondb?sslmode=require&channel_binding=require"
DIRECT_URL = "postgresql://test:fake%40pass@ep-demo.ap-southeast-1.aws.neon.tech/neondb?sslmode=require&channel_binding=require"


class DatabaseConfigTests(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, {"APP_ENV":"development","DATABASE_URL":"","DATABASE_DIRECT_URL":""})
        self.env.start()

    def tearDown(self):
        storage.close_pool()
        self.env.stop()

    def test_neon_console_url_enforces_tls_and_channel_binding(self):
        options = storage.connection_options(POOL_URL)
        self.assertEqual(options["sslmode"], "require")
        self.assertEqual(options["channel_binding"], "require")
        self.assertIsNone(options["prepare_threshold"])
        self.assertNotIn("fake", str(options))

    def test_neon_adds_protection_if_ssl_options_absent(self):
        options = storage.connection_options(POOL_URL.split("?")[0])
        self.assertEqual(options["channel_binding"], "require")
        self.assertEqual(options["sslmode"], "require")

    def test_neon_rejects_plaintext_url(self):
        with self.assertRaisesRegex(RuntimeError, "TLS"):
            storage.connection_options(POOL_URL.split("?")[0]+"?sslmode=disable")

    def test_neon_rejects_insecure_channel_binding(self):
        with self.assertRaisesRegex(RuntimeError,"channel_binding"):
            storage.connection_options(POOL_URL.replace("channel_binding=require","channel_binding=disable"))

    def test_verify_full_uses_system_ca(self):
        options=storage.connection_options(POOL_URL.split("?")[0]+"?sslmode=verify-full")
        self.assertEqual(options["sslrootcert"],"system")
        self.assertEqual(options["sslmode"],"verify-full")

    def test_production_requires_postgres(self):
        with patch.dict(os.environ,{"APP_ENV":"production"}):
            with self.assertRaisesRegex(RuntimeError,"DATABASE_URL"):
                storage.migration_url()
            with self.assertRaisesRegex(RuntimeError,"SQLite fallback"):
                with storage.connect(None):
                    pass

    def test_production_neon_pool_requires_direct_url(self):
        with patch.dict(os.environ, {"APP_ENV":"production","DATABASE_URL":POOL_URL}):
            with self.assertRaisesRegex(RuntimeError,"DATABASE_DIRECT_URL"):
                storage.migration_url()

    def test_matching_direct_url(self):
        with patch.dict(os.environ, {"APP_ENV":"production","DATABASE_URL":POOL_URL,"DATABASE_DIRECT_URL":DIRECT_URL}):
            self.assertEqual(storage.migration_url(),DIRECT_URL)

    def test_rejects_wrong_branch_and_wrong_database(self):
        for bad in (DIRECT_URL.replace("ep-demo.","ep-other."), DIRECT_URL.replace("/neondb?","/another?"), POOL_URL):
            with patch.dict(os.environ, {"DATABASE_URL":POOL_URL,"DATABASE_DIRECT_URL":bad}):
                with self.assertRaises(RuntimeError):
                    storage.migration_url()

    def test_rejects_url_parameter_overriding_hostname(self):
        with self.assertRaisesRegex(RuntimeError,"Invalid PostgreSQL"):
            storage.connection_options(POOL_URL+"&host=other.example")

    def test_migration_direct_connection_and_pool_lifecycle(self):
        # Exercise the driver interface without a real database or credentials.
        fake_module=MagicMock()
        class OperationalError(Exception): pass
        class QueryCanceled(Exception): pass
        class PoolTimeout(Exception): pass
        class TooManyRequests(Exception): pass
        fake_module.OperationalError=OperationalError
        fake_module.errors.QueryCanceled=QueryCanceled
        fake_pool_class=MagicMock()
        fake_pool=fake_pool_class.return_value
        fake_direct=fake_module.connect.return_value.__enter__.return_value
        fake_runtime=fake_pool.connection.return_value.__enter__.return_value
        with patch.dict(os.environ, {"DATABASE_URL":POOL_URL,"DATABASE_DIRECT_URL":DIRECT_URL}):
            with patch.object(storage,"_drivers",return_value=(fake_module,"dict_row",fake_pool_class,PoolTimeout,TooManyRequests)):
                with storage.connect(None,migration=True) as con:
                    con.execute("SELECT id FROM users WHERE id=?",("abc",))
                self.assertEqual(fake_module.connect.call_args.args[0],DIRECT_URL)
                fake_direct.execute.assert_any_call("SELECT id FROM users WHERE id=%s",("abc",))
                storage.start_pool()
                self.assertEqual(fake_pool_class.call_args.kwargs["conninfo"],POOL_URL)
                self.assertEqual(fake_pool_class.call_args.kwargs["max_size"],6)
                fake_pool.open.assert_called_once()
                with storage.connect(None) as con:
                    con.execute("SELECT 1")
                fake_runtime.execute.assert_any_call("SELECT 1",())
                storage.close_pool()
                fake_pool.close.assert_called_once()

    def test_database_failure_does_not_expose_credentials(self):
        fake_db=MagicMock()
        class OperationalError(Exception): pass
        class QueryCanceled(Exception): pass
        class PoolTimeout(Exception): pass
        class TooManyRequests(Exception): pass
        fake_db.OperationalError=OperationalError
        fake_db.errors.QueryCanceled=QueryCanceled
        fake_db.connect.side_effect=OperationalError("password=secret")
        with patch.dict(os.environ,{"DATABASE_URL":DIRECT_URL}):
            with patch.object(storage,"_drivers",return_value=(fake_db,None,None,PoolTimeout,TooManyRequests)):
                with self.assertRaises(storage.DatabaseUnavailable) as raised:
                    with storage.connect(None,migration=True):
                        pass
                self.assertNotIn("secret",str(raised.exception))


class SignupAndReadinessTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.old=server.DB_PATH
        server.DB_PATH=Path(self.tmp.name)/"deploy.sqlite3"
        self.env=patch.dict(os.environ, {"APP_ENV":"development","DATABASE_URL":"","DATABASE_DIRECT_URL":"",
            "AUTH_SECRET":"deployment-tests-fake-secret-1234567890","COOKIE_SECURE":"false","REGISTRATION_CODE":"demo-only-code"})
        self.env.start()
        server.init_db()
        self.client=TestClient(server.app)

    def tearDown(self):
        self.client.close()
        server.DB_PATH=self.old
        self.env.stop()
        self.tmp.cleanup()

    def test_invitation_required_but_not_exposed(self):
        config=self.client.get("/api/auth/config")
        self.assertEqual(config.json(),{"invite_required":True})
        self.assertNotIn("demo-only-code",config.text)
        data={"name":"Demo","email":"d@example.test","password":"strong-demo-password","age_confirmed":True}
        self.assertEqual(self.client.post("/api/auth/register",json=data).status_code,403)
        data["invite_code"]="demo-only-code"
        self.assertEqual(self.client.post("/api/auth/register",json=data).status_code,201)

    def test_health_returns_sanitized_503(self):
        with patch.object(server,"db",side_effect=storage.DatabaseUnavailable("private connection string")):
            res=self.client.get("/api/health")
        self.assertEqual(res.status_code,503)
        self.assertNotIn("private",res.text)

    def test_auth_middleware_returns_503_for_database_failure(self):
        with patch.object(server,"rate_allowed",side_effect=storage.DatabaseUnavailable("private connection string")):
            res=self.client.post("/api/auth/login",json={"email":"test@example.test","password":"bad","age_confirmed":True})
        self.assertEqual(res.status_code,503)
        self.assertNotIn("private",res.text)

    def test_schema_version_is_idempotent(self):
        server.init_db()
        with server.db() as con:
            count=con.execute("SELECT COUNT(*) AS count FROM schema_migrations").fetchone()["count"]
        self.assertEqual(count,1)

    def test_migration_preview_excludes_unowned_history(self):
        from app.migrate_sqlite import read_source
        r=self.client.post("/api/auth/register",json={"name":"Demo","email":"migrate@example.test","password":"strong-demo-password","age_confirmed":True,"invite_code":"demo-only-code"})
        self.assertEqual(r.status_code,201,r.text)
        self.client.headers["X-CSRF-Token"]=r.json()["csrf"]
        self.assertEqual(self.client.post("/api/practice/feedback",json={"exercise_id":"clear-speech","transcript":"Please speak slowly and clearly."}).status_code,201)
        with server.db() as con:
            con.execute("INSERT INTO sessions(id,exercise_id,target,transcript,feedback,created_at) VALUES (?,?,?,?,?,?)",("old","old","old","old","{}","2026-01-01"))
        users,sessions,unowned=read_source(server.DB_PATH)
        self.assertEqual((len(users),len(sessions),unowned),(1,1,1))
        self.assertEqual(sessions[0][-1],users[0][0])
