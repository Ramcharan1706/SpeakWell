from app.reset_password import reset_password
from tests import test_accounts as accounts
from tests.test_accounts import PASSWORD


class PasswordTests(accounts.unittest.TestCase):
    setUp = accounts.AccountTests.setUp
    tearDown = accounts.AccountTests.tearDown
    register = accounts.AccountTests.register

    def login(self, password):
        return self.guest.post("/api/auth/login", json={"email": "one@example.com", "password": password}).status_code

    def test_change_and_owner_reset(self):
        url = "/api/me/password"
        self.assertEqual(self.a.post(url, json={"current_password": "wrong", "new_password": "x" * 12}).status_code, 403)
        r = self.a.post(url, json={"current_password": PASSWORD, "new_password": "changed-password-1"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.a.get("/api/me").status_code, 200)
        self.assertEqual((self.login(PASSWORD), self.login("changed-password-1")), (401, 200))
        reset_password("one@example.com", "reset-password-22")
        self.assertEqual(self.a.get("/api/me").status_code, 401)
        self.assertEqual(self.login("reset-password-22"), 200)

    def test_signup_requires_age_confirmation(self):
        r = self.guest.post("/api/auth/register", json={"email": "new@example.com", "name": "N", "password": PASSWORD})
        self.assertEqual(r.status_code, 400)
