import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
from app import server, security

PASSWORD = "strong-test-password"

class AccountTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_path = server.DB_PATH
        self.env = patch.dict(os.environ, {"AUTH_SECRET": "test-secret-key-not-for-production-12345678", "DATABASE_URL": "", "COOKIE_SECURE": "false"})
        self.env.start()
        server.DB_PATH = Path(self.tmp.name) / "accounts.sqlite3"
        server.init_db()
        server.EVENT_HISTORY.clear()
        self.a = TestClient(server.app)
        self.b = TestClient(server.app)
        self.guest = TestClient(server.app)
        self.user_a = self.register(self.a, "one@example.com")
        self.user_b = self.register(self.b, "two@example.com")

    def tearDown(self):
        for client in (self.a,self.b,self.guest):
            client.close()
        server.DB_PATH = self.old_path
        self.env.stop()
        self.tmp.cleanup()

    def register(self, client, email):
        r = client.post("/api/auth/register",json={"name":"Learner","email":email,"password":PASSWORD,"age_confirmed":True,"consent":False})
        self.assertEqual(r.status_code,201,r.text)
        self.assertIn("httponly",r.headers["set-cookie"].lower())
        client.headers["X-CSRF-Token"] = r.json()["csrf"]
        return r.json()["user"]

    def create(self, client, transcript="Please, speak slowly and clearly."):
        r = client.post("/api/practice/feedback", json={"exercise_id":"clear-speech","transcript":transcript})
        self.assertEqual(r.status_code,201,r.text)
        return r.json()

    def consent(self,client):
        r=client.put("/api/me",json={"name":"Learner","daily_goal":2,"language":"te-IN","consent":True})
        self.assertEqual(r.status_code,200,r.text)

    def test_guest_cannot_read_or_write_history_or_call_provider(self):
        for endpoint in ("/api/sessions","/api/progress","/api/sessions/export","/api/events","/api/me"):
            self.assertEqual(self.guest.get(endpoint).status_code,401)
        self.assertEqual(self.guest.post("/api/practice/feedback",json={}).status_code,401)
        self.assertEqual(self.guest.post("/api/gemini/reply",json={}).status_code,401)
        with self.assertRaises(WebSocketDisconnect):
            with self.guest.websocket_connect("/ws/prisma"):
                pass

    def test_style_preferences_are_private_and_reach_the_model(self):
        profile={"name":"Learner","daily_goal":1,"language":"hi-IN","consent":True}
        r=self.a.put("/api/me",json={**profile,"age_group":"18-24","gender":"female"})
        self.assertEqual(r.status_code,200,r.text)
        self.a.put("/api/me",json=profile)  # omitted fields are kept
        self.assertEqual(self.a.get("/api/me").json()["user"]["gender"],"female")
        self.assertEqual(self.b.get("/api/me").json()["user"]["gender"],"")
        self.assertEqual(self.a.put("/api/me",json={**profile,"age_group":"12-17"}).status_code,422)
        with patch.object(server.gemini,"reply_with_model",return_value=("Hi","m")) as reply:
            r=self.a.post("/api/gemini/reply",json={"action":"start","scenario":"open-conversation","language":"hi-IN"})
        self.assertEqual(r.status_code,200,r.text)
        self.assertEqual(reply.call_args.kwargs,{"age_group":"18-24","gender":"female"})

    def test_password_is_hashed_and_duplicate_blocked(self):
        with server.db() as c:
            row=c.execute("SELECT password_hash FROM users WHERE id=?",(self.user_a["id"],)).fetchone()
        self.assertNotIn(PASSWORD,row["password_hash"])
        self.assertTrue(security.verify_password(PASSWORD,row["password_hash"]))
        r=self.guest.post("/api/auth/register",json={"email":"ONE@example.com","name":"Other","password":PASSWORD,"age_confirmed":True})
        self.assertEqual(r.status_code,409)

    def test_session_isolation_export_and_delete(self):
        a=self.create(self.a,"Private transcript, user A")
        self.create(self.b,"Private transcript, user B")
        self.assertEqual(len(self.a.get("/api/sessions").json()["sessions"]),1)
        self.assertNotIn("Private transcript, user A",self.b.get("/api/sessions/export").text)
        self.assertEqual(self.b.delete("/api/sessions/"+a["session_id"]).status_code,404)
        self.assertEqual(self.a.delete("/api/sessions/"+a["session_id"]).status_code,200)
        self.assertEqual(self.a.get("/api/progress").json()["total"],0)
        self.assertEqual(self.b.get("/api/progress").json()["total"],1)

    def test_csrf_and_cross_origin(self):
        response=self.a.post("/api/practice/feedback",headers={"X-CSRF-Token":"wrong"},json={})
        self.assertEqual(response.status_code,403)
        self.assertEqual(self.a.post("/api/practice/feedback",headers={"Origin":"https://evil.example"},json={}).status_code,403)

    def test_login_and_logout_revoke_token(self):
        self.assertEqual(self.guest.post("/api/auth/login",json={"email":"one@example.com","password":"wrong","age_confirmed":True}).status_code,401)
        r=self.guest.post("/api/auth/login",json={"email":"ONE@example.com","password":PASSWORD,"age_confirmed":True})
        self.assertEqual(r.status_code,200)
        self.guest.headers["X-CSRF-Token"]=r.json()["csrf"]
        old_token=self.guest.cookies.get(security.COOKIE_NAME)
        self.assertEqual(self.guest.post("/api/auth/logout").status_code,200)
        self.guest.cookies.set(security.COOKIE_NAME,old_token)
        self.assertEqual(self.guest.get("/api/me").status_code,401)

    def test_consent_and_review(self):
        self.assertEqual(self.a.post("/api/gemini/review",json={"text":"I has a book"}).status_code,403)
        self.consent(self.a)
        review={"corrected_text":"I have a book.","grammar_tips":["Use have with I."],"vocabulary":["novel"],"next_step":"Use have in another sentence."}
        with patch.object(server.gemini,"review_text",return_value=review):
            r=self.a.post("/api/gemini/review",json={"text":"I has a book","language":"en-IN"})
        self.assertEqual(r.status_code,200)
        self.assertEqual(r.json()["review"],review)

    def test_daily_goal_and_progress(self):
        self.consent(self.a)
        self.create(self.a)
        r=self.a.get("/api/progress").json()
        self.assertEqual((r["total"],r["today"],r["daily_goal"],r["streak"],r["average_overlap"]),(1,1,2,1,100))
        self.assertEqual(len(r["recent_days"]),7)

    def test_csv_formula_neutralized(self):
        self.create(self.a,"=SUM(1,2)")
        self.assertIn("'=SUM",self.a.get("/api/sessions/export").text)

    def test_delete_account_cascades(self):
        self.create(self.a)
        r=self.a.post("/api/me/delete",json={"password":PASSWORD,"age_confirmed":True})
        self.assertEqual(r.status_code,200)
        with server.db() as con:
            self.assertIsNone(con.execute("SELECT id FROM users WHERE id=?",(self.user_a["id"],)).fetchone())
            self.assertIsNone(con.execute("SELECT id FROM sessions WHERE user_id=?",(self.user_a["id"],)).fetchone())

    def test_provider_rate_limit(self):
        self.consent(self.a)
        with patch.object(server.gemini,"review_text",return_value={}):
            for i in range(20):
                self.assertEqual(self.a.post("/api/gemini/review",json={"text":"Sample text"}).status_code,200)
            self.assertEqual(self.a.post("/api/gemini/review",json={"text":"Sample text"}).status_code,429)

    def test_legacy_records_not_assigned(self):
        with server.db() as con:
            con.execute("INSERT INTO sessions(id,exercise_id,target,transcript,feedback,created_at) VALUES (?,?,?,?,?,?)",
                ("legacy","clear-speech","Old prompt","Private legacy text","{}","2026-01-01"))
        self.assertEqual(self.a.get("/api/sessions").json()["sessions"],[])
        self.assertEqual(self.b.get("/api/sessions").json()["sessions"],[])

    def test_custom_scenario_and_interview(self):
        from app.services import GeminiConversationClient
        client=GeminiConversationClient(api_key="test")
        payload=client._build_payload("job-interview","en-IN",[],True)
        self.assertIn("interview",payload["systemInstruction"]["parts"][0]["text"])
        payload=client._build_payload("custom","en-IN",[],True,"Ask for directions")
        self.assertIn("Ask for directions",payload["systemInstruction"]["parts"][0]["text"])
        with self.assertRaises(ValueError):
            client._build_payload("custom","en-IN",[],True,"")

    def test_large_request_is_rejected(self):
        response = self.a.post("/api/practice/feedback", json={"exercise_id":"clear-speech","transcript":"x"*70000})
        self.assertEqual(response.status_code,413)

    def test_tampered_auth_token_rejected(self):
        token=self.a.cookies.get(security.COOKIE_NAME)
        header,payload,signature=token.split(".")
        new_signature=("A" if signature[0]!="A" else "B")+signature[1:]
        self.guest.cookies.set(security.COOKIE_NAME,".".join((header,payload,new_signature)))
        self.assertEqual(self.guest.get("/api/me").status_code,401)

    def test_usage_counts_are_personal(self):
        self.consent(self.a)
        with patch.object(server.gemini,"review_text",return_value={}):
            self.assertEqual(self.a.post("/api/gemini/review",json={"text":"Sample"}).status_code,200)
        self.assertEqual(self.a.get("/api/usage").json()["remaining"],119)
        self.assertEqual(self.b.get("/api/usage").json()["remaining"],120)

    def test_custom_conversation_saved(self):
        history=[{"role":"user","text":"Let's practise."},{"role":"model","text":"Hello!"},
                 {"role":"user","text":"Could you help me?"},{"role":"model","text":"Of course."}]
        r=self.a.post("/api/gemini/save",json={"scenario":"custom","custom_context":"Ask for directions","history":history})
        self.assertEqual(r.status_code,201,r.text)
        self.assertEqual(self.a.get("/api/sessions").json()["sessions"][0]["target"],"AI conversation · Ask for directions")

    def test_review_validates_provider_json(self):
        from unittest.mock import MagicMock
        from app.services import GeminiConversationClient
        client=GeminiConversationClient(api_key="test")
        response=MagicMock()
        response.__enter__.return_value=response
        response.status_code=200
        review={"corrected_text":"I have a book.","grammar_tips":["Use have with I"],"vocabulary":["novel"],"next_step":"Write a new sentence"}
        response.json.return_value={"candidates":[{"content":{"parts":[{"text":json.dumps(review)}]}}]}
        with patch("requests.post",return_value=response) as post:
            self.assertEqual(client.review_text("I has a book","en-IN"),review)
            self.assertEqual(post.call_args.kwargs["json"]["generationConfig"]["responseMimeType"],"application/json")
            response.json.return_value={"candidates":[{"content":{"parts":[{"text":"{}"}]}}]}
            with self.assertRaises(RuntimeError):client.review_text("I has a book","en-IN")
