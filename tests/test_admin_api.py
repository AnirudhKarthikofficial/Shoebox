import os
import json
import io
import base64
import sqlite3
import tempfile
import time
import shutil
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
                for table in ("asset_ai", "album_assets", "assets", "albums", "folders", "rate_limits", "users"):
                    connection.execute(f"DELETE FROM {table}")
                connection.execute("UPDATE settings SET value='0' WHERE key='signup_enabled'")
                connection.execute("UPDATE settings SET value='.' WHERE key='storage_path'")
                connection.execute("UPDATE settings SET value='0' WHERE key='ai_enabled'")
                connection.execute("UPDATE settings SET value='' WHERE key='ai_api_key'")
                connection.execute("UPDATE settings SET value='https://api.openai.com/v1' WHERE key='ai_base_url'")
                connection.execute("UPDATE settings SET value='gpt-4o-mini' WHERE key='ai_model'")
        with shoebox.storage_state_lock:
            shoebox.storage_state.update(
                running=False, stage="idle", path=".", target_path=None,
                copied=0, total=0, error=None, warning=None,
            )
        shoebox.scan_state.update(running=False, added=0, failed=0)
        with shoebox.ai_index_lock:
            shoebox.ai_index_state.update(
                running=False, user=None, processed=0, total=0, error=None, cancelled=False,
            )
        self.client = shoebox.app.test_client()

    def create_owner(self):
        return self.client.post("/api/register", json={
            "name": "owner",
            "password": "owner-password",
        }, headers=self.headers)

    def fetch_file(self, path, client=None):
        response = (client or self.client).get(path)
        try:
            return response.status_code, response.data
        finally:
            response.close()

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
        secure_response = self.client.get("/healthz", base_url="https://localhost")
        self.assertIn("max-age=31536000", secure_response.headers["Strict-Transport-Security"])

    def test_api_routes_require_authentication_and_mutations_require_header(self):
        for path in ("/api/me", "/api/assets", "/api/albums", "/api/update",
                     "/api/admin/users", "/api/admin/settings", "/api/admin/storage"):
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path).status_code, 401)
        self.assertEqual(self.client.post("/api/login", json={
            "name": "owner", "password": "owner-password",
        }).status_code, 403)
        login = self.create_owner()
        self.assertIn("HttpOnly", login.headers["Set-Cookie"])
        self.assertIn("SameSite=Lax", login.headers["Set-Cookie"])
        self.assertEqual(self.client.post("/api/logout", headers=self.headers).status_code, 200)
        self.assertEqual(self.client.get("/api/me").status_code, 401)

    def test_registration_rate_limit_is_enforced(self):
        with shoebox.app.test_request_context("/", environ_base={"REMOTE_ADDR": "198.51.100.41"}):
            for _ in range(5):
                self.assertIsNone(shoebox.reserve_rate_limit("auth:register", 5, 3600))
            retry_after = shoebox.reserve_rate_limit("auth:register", 5, 3600)
        self.assertGreater(retry_after, 0)
        client = shoebox.app.test_client()
        client.environ_base["REMOTE_ADDR"] = "198.51.100.41"
        response = client.post("/api/register", json={
            "name": "blocked", "password": "long-enough-password",
        }, headers=self.headers)
        self.assertEqual(response.status_code, 429)
        self.assertGreater(int(response.headers["Retry-After"]), 0)

    def test_cloud_ai_index_requires_consent_and_extends_private_search(self):
        from PIL import Image

        self.assertEqual(self.create_owner().status_code, 200)
        self.assertFalse(self.client.get(
            "/api/ai/status", headers=self.headers
        ).get_json()["available"])
        self.assertEqual(self.client.post("/api/ai/index", json={
            "consent": True,
        }, headers=self.headers).status_code, 409)
        image_bytes = io.BytesIO()
        Image.new("RGB", (4, 3), "orange").save(image_bytes, format="PNG")
        self.assertEqual(self.client.post("/api/upload", data={
            "file": (io.BytesIO(image_bytes.getvalue()), "memory.png"),
        }, headers=self.headers, content_type="multipart/form-data").status_code, 200)

        settings = self.client.patch("/api/admin/ai", json={
            "enabled": True,
            "base_url": "https://api.example/v1",
            "model": "test-model",
            "api_key": "test-secret-key",
        }, headers=self.headers)
        self.assertEqual(settings.status_code, 200)
        self.assertNotIn("test-secret-key", settings.get_data(as_text=True))
        self.assertNotIn("api_key", self.client.get(
            "/api/admin/ai", headers=self.headers
        ).get_json())

        with patch.object(shoebox, "analyze_image_with_cloud", return_value=(
            "A fox in a garden", "Garden sign", '["fox","garden"]',
        )):
            denied = self.client.post("/api/ai/index", json={}, headers=self.headers)
            self.assertEqual(denied.status_code, 400)
            accepted = self.client.post("/api/ai/index", json={
                "consent": True,
            }, headers=self.headers)
            self.assertEqual(accepted.status_code, 202)

            deadline = time.time() + 3
            status = self.client.get("/api/ai/status", headers=self.headers).get_json()
            while status["job"]["running"] and time.time() < deadline:
                time.sleep(0.01)
                status = self.client.get("/api/ai/status", headers=self.headers).get_json()
            self.assertFalse(status["job"]["running"])
            self.assertIsNone(status["job"]["error"])
            self.assertEqual(status["indexed"], 1)
            self.assertEqual(len(self.client.get(
                "/api/assets?q=fox", headers=self.headers
            ).get_json()), 1)

        self.assertEqual(self.client.post("/api/admin/users", json={
            "name": "guest", "password": "guest-password",
        }, headers=self.headers).status_code, 201)
        guest = shoebox.app.test_client()
        self.assertEqual(guest.post("/api/login", json={
            "name": "guest", "password": "guest-password",
        }, headers=self.headers).status_code, 200)
        self.assertEqual(guest.get("/api/assets?q=fox").get_json(), [])
        self.assertEqual(guest.get("/api/admin/ai", headers=self.headers).status_code, 403)

        self.assertEqual(self.client.delete(
            "/api/ai/consent", headers=self.headers
        ).status_code, 200)
        self.assertEqual(self.client.get(
            "/api/assets?q=fox", headers=self.headers
        ).get_json(), [])

    def test_cloud_ai_provider_parses_response_and_sends_only_preview(self):
        preview = b"generated preview bytes"
        provider_payload = {
            "choices": [{
                "message": {
                    "content": json.dumps({
                        "caption": "A fox in a garden",
                        "ocr_text": "Garden sign",
                        "tags": ["fox", "garden"],
                    }),
                },
            }],
        }
        response = MagicMock()
        response.__enter__.return_value = response
        response.read.return_value = json.dumps(provider_payload).encode("utf-8")
        opener = MagicMock()
        opener.open.return_value = response
        config = {
            "base_url": "https://api.example/v1",
            "model": "test-model",
            "api_key": "provider-secret",
        }

        with patch.object(shoebox.urllib.request, "build_opener", return_value=opener):
            result = shoebox.analyze_image_with_cloud(preview, config)

        request = opener.open.call_args.args[0]
        request_payload = json.loads(request.data)
        image_url = request_payload["messages"][0]["content"][1]["image_url"]["url"]
        self.assertEqual(result, (
            "A fox in a garden", "Garden sign", json.dumps(["fox", "garden"]),
        ))
        self.assertEqual(request.full_url, "https://api.example/v1/chat/completions")
        self.assertEqual(request.get_header("Authorization"), "Bearer provider-secret")
        self.assertEqual(
            image_url, f"data:image/jpeg;base64,{base64.b64encode(preview).decode('ascii')}"
        )

    def test_cloud_ai_base_url_rejects_nonpublic_and_unsafe_targets(self):
        for url in (
            "http://api.example/v1",
            "https://localhost./v1",
            "https://127.0.0.1/v1",
            "https://api.example/v1/chat/completions",
        ):
            with self.subTest(url=url), self.assertRaises(ValueError):
                shoebox.normalize_ai_base_url(url)

    def test_album_media_lifecycle_and_user_isolation(self):
        from PIL import Image

        self.assertEqual(self.create_owner().status_code, 200)
        image_bytes = io.BytesIO()
        Image.new("RGB", (4, 3), "orange").save(image_bytes, format="PNG")
        original = image_bytes.getvalue()
        upload = self.client.post("/api/upload", data={
            "file": (io.BytesIO(original), "memory.png"),
        }, headers=self.headers, content_type="multipart/form-data")
        self.assertEqual(upload.status_code, 200)
        asset = self.client.get("/api/assets").get_json()[0]
        asset_id = asset["id"]
        self.assertEqual(self.fetch_file(f"/file/original/{asset_id}"), (200, original))
        self.assertEqual(self.fetch_file(f"/file/thumb/{asset_id}")[0], 200)
        self.assertEqual(self.fetch_file(f"/file/preview/{asset_id}")[0], 200)

        album = self.client.post("/api/albums", json={"name": "Trip"}, headers=self.headers)
        self.assertEqual(album.status_code, 200)
        album_id = self.client.get("/api/albums").get_json()[0]["id"]
        self.assertEqual(self.client.post(
            f"/api/albums/{album_id}/add/{asset_id}", headers=self.headers
        ).status_code, 200)
        self.assertEqual(len(self.client.get(f"/api/assets?album={album_id}").get_json()), 1)

        self.assertEqual(self.client.post(
            f"/api/assets/{asset_id}/fav", headers=self.headers
        ).status_code, 200)
        self.assertEqual(len(self.client.get("/api/assets?view=fav").get_json()), 1)
        self.assertEqual(self.client.post(
            f"/api/assets/{asset_id}/trash", headers=self.headers
        ).status_code, 200)
        self.assertEqual(len(self.client.get("/api/assets?view=trash").get_json()), 1)
        self.assertEqual(self.client.post(
            f"/api/assets/{asset_id}/restore", headers=self.headers
        ).status_code, 200)

        self.assertEqual(self.client.post("/api/admin/users", json={
            "name": "guest", "password": "guest-password",
        }, headers=self.headers).status_code, 201)
        guest = shoebox.app.test_client()
        self.assertEqual(guest.post("/api/login", json={
            "name": "guest", "password": "guest-password",
        }, headers=self.headers).status_code, 200)
        self.assertEqual(guest.get("/api/assets").get_json(), [])
        self.assertEqual(self.fetch_file(f"/file/original/{asset_id}", guest)[0], 404)
        self.assertEqual(guest.get("/api/admin/storage").status_code, 403)
        self.assertEqual(guest.post(
            f"/api/albums/{album_id}/add/{asset_id}", headers=self.headers
        ).status_code, 404)

        self.assertEqual(self.client.post(
            f"/api/assets/{asset_id}/trash", headers=self.headers
        ).status_code, 200)
        self.assertEqual(self.client.post(
            f"/api/assets/{asset_id}/delete", headers=self.headers
        ).status_code, 200)
        self.assertEqual(self.fetch_file(f"/file/original/{asset_id}")[0], 404)

    def test_upload_rejects_malformed_media_and_returns_json_for_size_limits(self):
        from PIL import Image

        self.assertEqual(self.create_owner().status_code, 200)
        invalid_image = self.client.post("/api/upload", data={
            "file": (io.BytesIO(b"not an image"), "invalid.png"),
        }, headers=self.headers, content_type="multipart/form-data")
        self.assertEqual(invalid_image.status_code, 400)
        self.assertIn("invalid", invalid_image.get_json()["error"].lower())

        invalid_video = self.client.post("/api/upload", data={
            "file": (io.BytesIO(b"not a video"), "invalid.mp4"),
        }, headers=self.headers, content_type="multipart/form-data")
        self.assertEqual(invalid_video.status_code, 400)
        self.assertIn("video", invalid_video.get_json()["error"].lower())

        image_bytes = io.BytesIO()
        Image.new("RGB", (3, 3), "red").save(image_bytes, format="PNG")
        original_pixel_limit = Image.MAX_IMAGE_PIXELS
        try:
            Image.MAX_IMAGE_PIXELS = 4
            oversized_image = self.client.post("/api/upload", data={
                "file": (io.BytesIO(image_bytes.getvalue()), "too-many-pixels.png"),
            }, headers=self.headers, content_type="multipart/form-data")
        finally:
            Image.MAX_IMAGE_PIXELS = original_pixel_limit
        self.assertEqual(oversized_image.status_code, 400)
        self.assertIn("pixel limit", oversized_image.get_json()["error"])

        oversized_auth = self.client.post(
            "/api/login", data="x" * (16 * 1024 + 1), headers=self.headers,
            content_type="application/json",
        )
        self.assertEqual(oversized_auth.status_code, 413)
        self.assertEqual(oversized_auth.get_json()["error"], "Request body is too large.")

        original_limit = shoebox.app.config["MAX_CONTENT_LENGTH"]
        try:
            shoebox.app.config["MAX_CONTENT_LENGTH"] = 128
            oversized = self.client.post("/api/upload", data={
                "file": (io.BytesIO(b"x" * 256), "large.png"),
            }, headers=self.headers, content_type="multipart/form-data")
        finally:
            shoebox.app.config["MAX_CONTENT_LENGTH"] = original_limit
        self.assertEqual(oversized.status_code, 413)
        self.assertEqual(oversized.mimetype, "application/json")

    def test_storage_setting_is_owner_only_and_rejects_paths_outside_data(self):
        self.assertEqual(self.client.get("/api/admin/storage").status_code, 401)
        self.assertEqual(self.create_owner().status_code, 200)
        current = self.client.get("/api/admin/storage").get_json()
        self.assertEqual(current["path"], ".")
        self.assertEqual(current["absolute_path"], shoebox.DATA)
        for path in ("../outside", os.path.join(shoebox.DATA, "absolute"), "one/../two"):
            with self.subTest(path=path):
                response = self.client.patch("/api/admin/storage", json={"path": path},
                                             headers=self.headers)
                self.assertEqual(response.status_code, 400)

    def test_library_folder_scan_is_read_only_and_blocks_path_escape(self):
        from PIL import Image

        self.assertEqual(self.create_owner().status_code, 200)
        outside = self.client.post("/api/folders", json={"path": "../outside"},
                                   headers=self.headers)
        self.assertEqual(outside.status_code, 400)

        folder_name = "scan-test-" + shoebox.secrets.token_hex(4)
        folder_path = os.path.join(shoebox.LIBRARY, folder_name)
        os.makedirs(folder_path)
        self.addCleanup(shutil.rmtree, folder_path, True)
        original_path = os.path.join(folder_path, "server-library.png")
        Image.new("RGB", (4, 4), "teal").save(original_path, format="PNG")

        added = self.client.post("/api/folders", json={"path": folder_name},
                                 headers=self.headers)
        self.assertEqual(added.status_code, 200)
        self.assertEqual(self.client.post("/api/scan", headers=self.headers).status_code, 200)
        deadline = time.time() + 10
        while time.time() < deadline:
            scan = self.client.get("/api/folders").get_json()["scan"]
            if not scan["running"]:
                break
            time.sleep(.02)
        self.assertEqual(scan["added"], 1)
        asset = self.client.get("/api/assets").get_json()[0]
        with open(original_path, "rb") as original:
            original_bytes = original.read()
        self.assertEqual(self.fetch_file(f"/file/original/{asset['id']}"),
                         (200, original_bytes))
        self.assertEqual(self.client.post(
            "/api/folders", json={"path": folder_name}, headers=self.headers
        ).status_code, 200)

    def test_storage_change_moves_and_verifies_uploaded_media(self):
        from PIL import Image

        self.assertEqual(self.create_owner().status_code, 200)
        image_bytes = io.BytesIO()
        Image.new("RGB", (8, 5), "purple").save(image_bytes, format="PNG")
        original = image_bytes.getvalue()
        uploaded = self.client.post("/api/upload", data={
            "file": (io.BytesIO(original), "storage.png"),
        }, headers=self.headers, content_type="multipart/form-data")
        self.assertEqual(uploaded.status_code, 200)
        library_folder = "storage-library-" + shoebox.secrets.token_hex(4)
        library_path = os.path.join(shoebox.LIBRARY, library_folder)
        os.makedirs(library_path)
        self.addCleanup(shutil.rmtree, library_path, True)
        external_path = os.path.join(library_path, "external.png")
        external_image = io.BytesIO()
        Image.new("RGB", (5, 5), "yellow").save(external_image, format="PNG")
        with open(external_path, "wb") as external_file:
            external_file.write(external_image.getvalue())
        self.assertEqual(self.client.post(
            "/api/folders", json={"path": library_folder}, headers=self.headers
        ).status_code, 200)
        self.assertEqual(self.client.post("/api/scan", headers=self.headers).status_code, 200)
        deadline = time.time() + 10
        while time.time() < deadline:
            scan = self.client.get("/api/folders").get_json()["scan"]
            if not scan["running"]:
                break
            time.sleep(.02)
        self.assertEqual(scan["added"], 1)
        assets = self.client.get("/api/assets").get_json()
        asset_id = next(asset["id"] for asset in assets if asset["name"] == "storage.png")
        external_id = next(asset["id"] for asset in assets if asset["name"] == "external.png")
        with closing(sqlite3.connect(os.path.join(shoebox.DATA, "library.db"))) as connection:
            image_hash = connection.execute("SELECT hash FROM assets WHERE id=?", (asset_id,)).fetchone()[0]
        target = "storage-test-" + shoebox.secrets.token_hex(4)
        target_root = os.path.join(shoebox.DATA, target)
        self.addCleanup(shutil.rmtree, target_root, True)

        response = self.client.patch("/api/admin/storage", json={"path": target}, headers=self.headers)
        self.assertEqual(response.status_code, 202)
        deadline = time.time() + 10
        while time.time() < deadline:
            migration = self.client.get("/api/admin/storage").get_json()["migration"]
            if not migration["running"]:
                break
            time.sleep(.02)
        self.assertEqual(migration["stage"], "complete", migration.get("error"))
        self.assertEqual(self.client.get("/api/admin/storage").get_json()["path"], target)
        self.assertFalse(os.path.exists(os.path.join(shoebox.DATA, "originals", f"{image_hash}.png")))
        for folder, filename in (
            ("originals", f"{image_hash}.png"),
            ("thumbs", f"{image_hash}.jpg"),
            ("previews", f"{image_hash}.jpg"),
        ):
            self.assertTrue(os.path.isfile(os.path.join(target_root, folder, filename)))
        self.assertEqual(self.fetch_file(f"/file/original/{asset_id}"), (200, original))
        self.assertEqual(self.fetch_file(f"/file/thumb/{asset_id}")[0], 200)
        with open(external_path, "rb") as external_file:
            external_bytes = external_file.read()
        self.assertEqual(self.fetch_file(f"/file/original/{external_id}"),
                         (200, external_bytes))

        response = self.client.patch("/api/admin/storage", json={"path": "."}, headers=self.headers)
        self.assertEqual(response.status_code, 202)
        deadline = time.time() + 10
        while time.time() < deadline:
            migration = self.client.get("/api/admin/storage").get_json()["migration"]
            if not migration["running"]:
                break
            time.sleep(.02)
        self.assertEqual(migration["stage"], "complete", migration.get("error"))
        self.assertEqual(self.fetch_file(f"/file/original/{asset_id}"), (200, original))
        self.assertFalse(os.path.exists(os.path.join(target_root, "originals", f"{image_hash}.png")))

    def test_storage_migration_failure_keeps_original_location_intact(self):
        from PIL import Image

        self.assertEqual(self.create_owner().status_code, 200)
        image_bytes = io.BytesIO()
        Image.new("RGB", (3, 3), "blue").save(image_bytes, format="PNG")
        image_bytes.seek(0)
        self.assertEqual(self.client.post("/api/upload", data={
            "file": (image_bytes, "migration-failure.png"),
        }, headers=self.headers, content_type="multipart/form-data").status_code, 200)
        with closing(sqlite3.connect(os.path.join(shoebox.DATA, "library.db"))) as connection:
            image_hash = connection.execute("SELECT hash FROM assets").fetchone()[0]
        source = os.path.join(shoebox.DATA, "previews", f"{image_hash}.jpg")
        os.remove(source)
        target = "failed-storage-test-" + shoebox.secrets.token_hex(4)
        target_root = os.path.join(shoebox.DATA, target)
        self.addCleanup(shutil.rmtree, target_root, True)

        response = self.client.patch("/api/admin/storage", json={"path": target}, headers=self.headers)
        self.assertEqual(response.status_code, 202)
        deadline = time.time() + 10
        while time.time() < deadline:
            migration = self.client.get("/api/admin/storage").get_json()["migration"]
            if not migration["running"]:
                break
            time.sleep(.02)
        self.assertEqual(migration["stage"], "error")
        self.assertEqual(self.client.get("/api/admin/storage").get_json()["path"], ".")
        self.assertTrue(os.path.isfile(os.path.join(shoebox.DATA, "originals", f"{image_hash}.png")))
        self.assertFalse(os.path.exists(os.path.join(target_root, "originals", f"{image_hash}.png")))

    def test_custom_tags_bulk_actions_album_sharing_and_user_removal(self):
        from PIL import Image

        self.assertEqual(self.create_owner().status_code, 200)
        image_bytes = io.BytesIO()
        Image.new("RGB", (5, 5), "navy").save(image_bytes, format="PNG")
        self.assertEqual(self.client.post("/api/upload", data={
            "file": (io.BytesIO(image_bytes.getvalue()), "tagged.png"),
        }, headers=self.headers, content_type="multipart/form-data").status_code, 200)
        asset = self.client.get("/api/assets").get_json()[0]
        asset_id = asset["id"]

        tagged = self.client.put(f"/api/assets/{asset_id}/tags", json={
            "tags": ["Family", "Trip", " family ", ""],
        }, headers=self.headers)
        self.assertEqual(tagged.status_code, 200)
        self.assertEqual(tagged.get_json()["tags"], ["family", "trip"])
        self.assertEqual(len(self.client.get("/api/assets?q=family").get_json()), 1)

        album = self.client.post("/api/albums", json={"name": "Family Album"},
                                 headers=self.headers)
        self.assertEqual(album.status_code, 200)
        album_id = self.client.get("/api/albums").get_json()[0]["id"]
        self.assertEqual(self.client.post(
            f"/api/albums/{album_id}/add/{asset_id}", headers=self.headers
        ).status_code, 200)
        shared = self.client.post(f"/api/albums/{album_id}/share", headers=self.headers)
        self.assertEqual(shared.status_code, 200)
        token = shared.get_json()["token"]
        public = self.client.get(f"/api/public/share/{token}")
        self.assertEqual(public.status_code, 200)
        self.assertEqual(public.get_json()["type"], "album")
        self.assertEqual(len(public.get_json()["assets"]), 1)
        self.assertEqual(self.client.get(f"/share/{token}").status_code, 200)

        bulk = self.client.post("/api/assets/bulk", json={
            "ids": [asset_id], "action": "trash",
        }, headers=self.headers)
        self.assertEqual(bulk.status_code, 200)
        self.assertEqual(bulk.get_json()["changed"], 1)
        self.assertEqual(len(self.client.get("/api/assets?view=trash").get_json()), 1)

        renamed = self.client.patch(f"/api/albums/{album_id}", json={
            "name": "Renamed Album",
        }, headers=self.headers)
        self.assertEqual(renamed.status_code, 200)
        self.assertEqual(renamed.get_json()["name"], "Renamed Album")

        guest_create = self.client.post("/api/admin/users", json={
            "name": "guest-remove", "password": "guest-password",
        }, headers=self.headers)
        self.assertEqual(guest_create.status_code, 201)
        guest_id = guest_create.get_json()["id"]
        removed = self.client.delete(f"/api/admin/users/{guest_id}", headers=self.headers)
        self.assertEqual(removed.status_code, 200)
        self.assertEqual(self.client.delete("/api/admin/users/1", headers=self.headers).status_code, 400)
        self.assertFalse(any(user["name"] == "guest-remove"
                             for user in self.client.get("/api/admin/users").get_json()["users"]))

    def test_asset_share_is_public_but_other_users_cannot_access_it(self):
        from PIL import Image

        self.assertEqual(self.create_owner().status_code, 200)
        image_bytes = io.BytesIO()
        Image.new("RGB", (4, 4), "gold").save(image_bytes, format="PNG")
        self.assertEqual(self.client.post("/api/upload", data={
            "file": (io.BytesIO(image_bytes.getvalue()), "shared.png"),
        }, headers=self.headers, content_type="multipart/form-data").status_code, 200)
        asset_id = self.client.get("/api/assets").get_json()[0]["id"]
        shared = self.client.post(f"/api/assets/{asset_id}/share", headers=self.headers)
        self.assertEqual(shared.status_code, 200)
        token = shared.get_json()["token"]
        public = shoebox.app.test_client()
        self.assertEqual(public.get(f"/api/public/share/{token}").status_code, 200)
        self.assertEqual(public.get(
            f"/public/share/{token}/file/original/{asset_id}"
        ).status_code, 200)
        self.assertEqual(public.get("/api/public/share/not-a-real-token").status_code, 404)

    def test_favicon_is_the_provided_png_asset(self):
        from PIL import Image

        response = self.client.get("/static/favicon.png")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.mimetype, "image/png")
        self.assertGreater(len(response.data), 0)
        with Image.open(io.BytesIO(response.data)) as icon:
            icon = icon.convert("RGBA")
            self.assertEqual(icon.getpixel((0, 0))[3], 0)
            self.assertEqual(icon.getpixel((icon.width // 2, icon.height // 10))[3], 0)
            self.assertEqual(icon.getpixel((icon.width // 2, icon.height // 2))[3], 255)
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
