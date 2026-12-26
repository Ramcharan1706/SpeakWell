"""Optional PostgreSQL integration test; use only an isolated test database."""
import os
import uuid
import unittest
from unittest.mock import patch
from fastapi.testclient import TestClient
from app import server, security

@unittest.skipUnless(os.getenv("TEST_DATABASE_URL"), "Dedicated PostgreSQL test database not configured")
class PostgreSQLTests(unittest.TestCase):
    def test_account_history_roundtrip(self):
        with patch.dict(os.environ, {
            "DATABASE_URL": os.environ["TEST_DATABASE_URL"],
            "DATABASE_DIRECT_URL": os.getenv("TEST_DATABASE_DIRECT_URL", ""),
            "APP_ENV": "development",
            "REGISTRATION_CODE": "",
            "AUTH_SECRET": "test-secret-for-isolated-postgres-test-only",
            "COOKIE_SECURE": "false",
        }):
            server.init_db()
            with TestClient(server.app) as client:
                email = f"pg-{uuid.uuid4().hex}@example.test"
                password = "test-postgres-password-123"
                r = client.post("/api/auth/register", json={"email":email,"name":"PG test","password":password,"age_confirmed":True})
                self.assertEqual(r.status_code,201,r.text)
                client.headers["X-CSRF-Token"]=r.json()["csrf"]
                try:
                    r=client.post("/api/practice/feedback",json={"exercise_id":"clear-speech","transcript":"Please speak slowly and clearly."})
                    self.assertEqual(r.status_code,201,r.text)
                    sessions=client.get("/api/sessions").json()["sessions"]
                    self.assertEqual(len(sessions),1)
                    self.assertEqual(client.get("/api/progress").json()["total"],1)
                finally:
                    self.assertEqual(client.post("/api/me/delete",json={"password":password,"age_confirmed":True}).status_code,200)
