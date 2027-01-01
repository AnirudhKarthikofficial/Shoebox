import os
import sqlite3
import tempfile
import unittest
from contextlib import closing


_data_dir = tempfile.TemporaryDirectory()
_original_env = {key: os.environ.get(key) for key in ("DATA_DIR", "LIBRARY_DIR", "ALLOW_SIGNUP")}
os.environ["DATA_DIR"] = os.path.join(_data_dir.name, "data")
os.environ["LIBRARY_DIR"] = os.path.join(_data_dir.name, "library")
os.environ["ALLOW_SIGNUP"] = "0"
import app as shoebox
for _key, _value in _original_env.items():
    if _value is None:
        os.environ.pop(_key, None)
    else:
        os.environ[_key] = _value


class AdminApiTests(unittest.TestCase):
    headers = {"X-Shoebox": "1"}

    @classmethod
    def setUpClass(cls):
        shoebox.app.config.update(TESTING=True, SESSION_COOKIE_SECURE=False)

    @classmethod
    def tearDownClass(cls):
        _data_dir.cleanup()

    def setUp(self):
        with closing(sqlite3.connect(os.path.join(shoebox.DATA, "library.db"))) as connection:
            with connection:
                for table in ("album_assets", "assets", "albums", "folders", "users"):
                    connection.execute(f"DELETE FROM {table}")
                connection.execute("UPDATE settings SET value='0' WHERE key='signup_enabled'")
        self.client = shoebox.app.test_client()

    def create_owner(self):
        return self.client.post("/api/register", json={
            "name": "owner",
            "password": "owner-password",
        }, headers=self.headers)

    def test_first_account_is_admin_and_public_signup_starts_disabled(self):
        options = self.client.get("/api/auth-options").get_json()
        self.assertTrue(options["first_account"])
        self.assertFalse(options["signup_enabled"])
        self.assertEqual(self.create_owner().status_code, 200)

        options = self.client.get("/api/auth-options").get_json()
        self.assertFalse(options["first_account"])
        self.assertFalse(options["signup_enabled"])
        self.assertEqual(self.client.get("/api/me").get_json()["is_admin"], True)
        response = self.client.post("/api/register", json={
            "name": "visitor",
            "password": "visitor-password",
        }, headers=self.headers)
        self.assertEqual(response.status_code, 403)

    def test_admin_can_add_users_while_public_signup_is_disabled(self):
        self.assertEqual(self.create_owner().status_code, 200)
        response = self.client.post("/api/admin/users", json={
            "name": "  Guest  ",
            "password": "guest-password",
        }, headers=self.headers)
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.get_json()["name"], "guest")

        users = self.client.get("/api/admin/users").get_json()["users"]
        self.assertEqual([user["name"] for user in users], ["owner", "guest"])

        guest = shoebox.app.test_client()
        self.assertEqual(guest.post("/api/login", json={
            "name": "guest",
            "password": "guest-password",
        }, headers=self.headers).status_code, 200)
        self.assertFalse(guest.get("/api/me").get_json()["is_admin"])
        self.assertEqual(guest.get("/api/admin/users").status_code, 403)
        self.assertEqual(guest.get("/api/admin/settings").status_code, 403)

    def test_admin_can_toggle_public_signup_and_validation_is_enforced(self):
        self.assertEqual(self.create_owner().status_code, 200)
        response = self.client.patch("/api/admin/settings", json={
            "signup_enabled": True,
        }, headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.get_json()["signup_enabled"])

        visitor = shoebox.app.test_client()
        self.assertEqual(visitor.post("/api/register", json={
            "name": "visitor",
            "password": "visitor-password",
        }, headers=self.headers).status_code, 200)
        self.assertFalse(visitor.get("/api/me").get_json()["is_admin"])

        short_password = self.client.post("/api/admin/users", json={
            "name": "short",
            "password": "short",
        }, headers=self.headers)
        self.assertEqual(short_password.status_code, 400)
        invalid_setting = self.client.patch("/api/admin/settings", json={
            "signup_enabled": "yes",
        }, headers=self.headers)
        self.assertEqual(invalid_setting.status_code, 400)

    def test_user_can_change_only_their_own_password(self):
        self.assertEqual(self.create_owner().status_code, 200)
        response = self.client.post("/api/password", json={
            "current": "wrong-password",
            "new": "another-password",
        }, headers=self.headers)
        self.assertEqual(response.status_code, 400)

        response = self.client.post("/api/password", json={
            "current": "owner-password",
            "new": "another-password",
        }, headers=self.headers)
        self.assertEqual(response.status_code, 200)

        user = shoebox.app.test_client()
        self.assertEqual(user.post("/api/login", json={
            "name": "owner",
            "password": "another-password",
        }, headers=self.headers).status_code, 200)


if __name__ == "__main__":
    unittest.main()
