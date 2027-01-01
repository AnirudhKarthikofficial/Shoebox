import os
import json
import io
import sqlite3
import tempfile
import unittest
from contextlib import closing
from unittest.mock import MagicMock, patch
from urllib.error import URLError


_data_dir = tempfile.TemporaryDirectory()
_original_env = {key: os.environ.get(key) for key in ("DATA_DIR", "LIBRARY_DIR", "ALLOW_SIGNUP", "APP_VERSION")}
os.environ["DATA_DIR"] = os.path.join(_data_dir.name, "data")
os.environ["LIBRARY_DIR"] = os.path.join(_data_dir.name, "library")
os.environ["ALLOW_SIGNUP"] = "0"
os.environ["APP_VERSION"] = "a" * 40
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
        shoebox.update_cache.update(checked_at=0, sha=None, url=None)
        with closing(sqlite3.connect(os.path.join(shoebox.DATA, "library.db"))) as connection:
            with connection:
                for table in ("album_assets", "assets", "albums", "folders", "rate_limits", "users"):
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

    def test_update_check_compares_installed_build_to_cached_github_main(self):
        self.assertEqual(self.create_owner().status_code, 200)
        latest_sha = "a" * 40
        response = MagicMock()
        response.__enter__.return_value.read.return_value = json.dumps({
            "workflow_runs": [{"head_sha": latest_sha}]
        }).encode()
        with patch("app.urllib.request.urlopen", return_value=response) as urlopen:
            current = self.client.get("/api/update")
            cached = self.client.get("/api/update")
        self.assertFalse(current.get_json()["update_available"])
        self.assertFalse(cached.get_json()["update_available"])
        self.assertEqual(urlopen.call_count, 1)

        newer = MagicMock()
        newer.__enter__.return_value.read.return_value = json.dumps({
            "workflow_runs": [{"head_sha": "b" * 40}]
        }).encode()
        with patch("app.urllib.request.urlopen", return_value=newer):
            update = self.client.get("/api/update?force=1")
        self.assertTrue(update.get_json()["update_available"])
        self.assertIn("/commit/" + "b" * 40, update.get_json()["commit_url"])

    def test_update_check_reports_github_connection_errors(self):
        self.assertEqual(self.create_owner().status_code, 200)
        with patch("app.urllib.request.urlopen", side_effect=URLError("offline")):
            response = self.client.get("/api/update")
        self.assertEqual(response.status_code, 502)
        self.assertIn("internet access", response.get_json()["error"])

    def test_api_security_headers_and_cross_origin_posts(self):
        response = self.client.get("/healthz")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(response.headers["X-Frame-Options"], "DENY")
        self.assertIn("frame-ancestors 'none'", response.headers["Content-Security-Policy"])
        self.assertEqual(response.headers["Cache-Control"], "no-store")

        rejected = self.client.post("/api/login", json={
            "name": "owner",
            "password": "owner-password",
        }, headers={**self.headers, "Origin": "https://attacker.example"})
        self.assertEqual(rejected.status_code, 403)

    def test_favicon_is_the_provided_png_asset(self):
        response = self.client.get("/static/favicon.png")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.mimetype, "image/png")
        self.assertGreater(len(response.data), 0)
        response.close()

    @unittest.skipUnless(os.name == "posix", "POSIX file permissions are not available")
    def test_database_and_signing_key_permissions_are_private(self):
        database = os.path.join(shoebox.DATA, "library.db")
        secret = os.path.join(shoebox.DATA, "secret.key")
        self.assertEqual(os.stat(shoebox.DATA).st_mode & 0o777, 0o700)
        self.assertEqual(os.stat(database).st_mode & 0o777, 0o600)
        self.assertEqual(os.stat(secret).st_mode & 0o777, 0o600)

    def test_login_rate_limit_is_persistent_and_returns_retry_after(self):
        with shoebox.app.test_request_context("/", environ_base={"REMOTE_ADDR": "198.51.100.40"}):
            for _ in range(20):
                self.assertIsNone(shoebox.reserve_rate_limit("auth:login", 20, 900))
            retry_after = shoebox.reserve_rate_limit("auth:login", 20, 900)
        self.assertIsNotNone(retry_after)
        self.assertGreater(retry_after, 0)
        limited_client = shoebox.app.test_client()
        limited_client.environ_base["REMOTE_ADDR"] = "198.51.100.40"
        response = limited_client.post("/api/login", json={
            "name": "owner",
            "password": "owner-password",
        }, headers=self.headers)
        self.assertEqual(response.status_code, 429)
        self.assertGreater(int(response.headers["Retry-After"]), 0)

    def test_password_change_invalidates_other_sessions(self):
        self.assertEqual(self.create_owner().status_code, 200)
        second_session = shoebox.app.test_client()
        self.assertEqual(second_session.post("/api/login", json={
            "name": "owner",
            "password": "owner-password",
        }, headers=self.headers).status_code, 200)

        response = self.client.post("/api/password", json={
            "current": "owner-password",
            "new": "another-password",
        }, headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.client.get("/api/me").status_code, 200)
        self.assertEqual(second_session.get("/api/me").status_code, 401)

    def test_upload_sanitizes_filename_and_rejects_invalid_image(self):
        from PIL import Image

        self.assertEqual(self.create_owner().status_code, 200)
        image_bytes = io.BytesIO()
        Image.new("RGB", (2, 2), "green").save(image_bytes, format="PNG")
        image_bytes.seek(0)
        upload = self.client.post("/api/upload", data={
            "file": (image_bytes, "../../unsafe.png"),
            "modified": "1700000000000",
        }, headers=self.headers, content_type="multipart/form-data")
        self.assertEqual(upload.status_code, 200)
        with closing(sqlite3.connect(os.path.join(shoebox.DATA, "library.db"))) as connection:
            name = connection.execute("SELECT name FROM assets").fetchone()[0]
        self.assertEqual(name, "unsafe.png")

        invalid = self.client.post("/api/upload", data={
            "file": (io.BytesIO(b"not an image"), "invalid.png"),
            "modified": "1700000000000",
        }, headers=self.headers, content_type="multipart/form-data")
        self.assertEqual(invalid.status_code, 400)


if __name__ == "__main__":
    unittest.main()
