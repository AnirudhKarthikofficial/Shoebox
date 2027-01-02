import os, threading, sqlite3, hashlib, secrets, time, datetime as dt, json, warnings, shutil, base64, ipaddress
import urllib.error, urllib.request
from functools import wraps
from urllib.parse import urlsplit
from flask import Flask, request, session, jsonify, send_file, abort, g
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.utils import secure_filename
from werkzeug.security import generate_password_hash, check_password_hash
from PIL import Image, ImageOps
from pillow_heif import register_heif_opener
register_heif_opener()

DATA = os.path.abspath(os.environ.get("DATA_DIR", "data"))
if os.name == "posix": os.umask(0o077)
os.makedirs(DATA, mode=0o700, exist_ok=True)
for d in ("originals", "thumbs", "previews", ".upload-tmp"):
    path = os.path.join(DATA, d)
    os.makedirs(path, mode=0o700, exist_ok=True)
    if os.name == "posix": os.chmod(path, 0o700)
if os.name == "posix": os.chmod(DATA, 0o700)
IMG = {"jpg","jpeg","png","gif","webp","heic","heif"}
VID = {"mp4","mov","webm","m4v"}
LIBRARY = os.path.realpath(os.environ.get("LIBRARY_DIR", "/library"))
APP_VERSION = os.environ.get("APP_VERSION", "development")
UPLOAD_LIMIT_MB = int(os.environ.get("UPLOAD_LIMIT_MB", "512"))
MAX_IMAGE_PIXELS = int(os.environ.get("MAX_IMAGE_PIXELS", "60000000"))
if UPLOAD_LIMIT_MB < 1 or MAX_IMAGE_PIXELS < 1:
    raise ValueError("UPLOAD_LIMIT_MB and MAX_IMAGE_PIXELS must be positive integers.")
Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS
UPDATE_CHECK_INTERVAL = 15 * 60
update_cache = {"checked_at": 0, "sha": None, "url": None}
update_lock = threading.Lock()
scan_lock = threading.Lock()
storage_lock = threading.RLock()
storage_state_lock = threading.Lock()
ai_index_lock = threading.Lock()
storage_state = {"running": False, "path": ".", "copied": 0, "total": 0,
                 "error": None, "warning": None}
ai_index_state = {"running": False, "user": None, "processed": 0, "total": 0,
                  "error": None, "cancelled": False}

app = Flask(__name__)
def load_secret_key():
    configured = os.environ.get("SECRET_KEY")
    if configured:
        if len(configured) < 32:
            raise ValueError("SECRET_KEY must contain at least 32 characters.")
        return configured
    key_path = os.path.join(DATA, "secret.key")
    try:
        fd = os.open(key_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        key = ""
        for _ in range(20):
            try:
                with open(key_path, "r", encoding="ascii") as key_file:
                    key = key_file.read().strip()
            except FileNotFoundError:
                pass
            if len(key) == 64 and all(char in "0123456789abcdef" for char in key):
                break
            time.sleep(.05)
        if len(key) != 64 or any(char not in "0123456789abcdef" for char in key):
            raise ValueError("DATA_DIR secret.key is invalid; restore it from backup or configure SECRET_KEY.")
        if os.name == "posix":
            os.chmod(key_path, 0o600)
        return key
    key = secrets.token_hex(32)
    try:
        with os.fdopen(fd, "w", encoding="ascii") as key_file:
            key_file.write(key)
            key_file.flush()
            os.fsync(key_file.fileno())
    except Exception:
        try:
            os.remove(key_path)
        except OSError:
            app.logger.exception("Could not remove an incomplete session secret.")
        raise
    return key

try:
    trusted_proxy_hops = int(os.environ.get("TRUSTED_PROXY_HOPS", "0"))
except ValueError as error:
    raise ValueError("TRUSTED_PROXY_HOPS must be an integer from 0 to 5.") from error
if not 0 <= trusted_proxy_hops <= 5:
    raise ValueError("TRUSTED_PROXY_HOPS must be an integer from 0 to 5.")
if trusted_proxy_hops:
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=trusted_proxy_hops,
                            x_proto=trusted_proxy_hops, x_host=trusted_proxy_hops)

secure_cookie = os.environ.get("SESSION_COOKIE_SECURE", "0").lower()
if secure_cookie not in {"0", "1", "false", "true"}:
    raise ValueError("SESSION_COOKIE_SECURE must be 0, 1, false, or true.")
app.config.update(SECRET_KEY=load_secret_key(), SESSION_COOKIE_SAMESITE="Lax",
                  SESSION_COOKIE_HTTPONLY=True,
                  SESSION_COOKIE_SECURE=secure_cookie in {"1", "true"},
                  PERMANENT_SESSION_LIFETIME=dt.timedelta(days=14),
                  SESSION_REFRESH_EACH_REQUEST=False,
                  MAX_CONTENT_LENGTH=UPLOAD_LIMIT_MB * 1024**2)
trusted_hosts = [host.strip() for host in os.environ.get("TRUSTED_HOSTS", "").split(",") if host.strip()]
if trusted_hosts:
    app.config["TRUSTED_HOSTS"] = trusted_hosts

def db():
    if "db" not in g:
        g.db = sqlite3.connect(f"{DATA}/library.db", timeout=30)
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys=ON")
    return g.db

@app.teardown_appcontext
def close(_):
    if "db" in g: g.db.close()

connection = sqlite3.connect(f"{DATA}/library.db")
try:
    with connection:
        connection.executescript("""
        PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, name TEXT UNIQUE, pw TEXT);
        CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS rate_limits(key TEXT PRIMARY KEY, window_start REAL NOT NULL, attempts INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS assets(id INTEGER PRIMARY KEY, user INTEGER, hash TEXT, name TEXT,
          ext TEXT, taken TEXT, size INTEGER, fav INTEGER DEFAULT 0, trashed INTEGER, UNIQUE(user,hash));
        CREATE TABLE IF NOT EXISTS asset_ai(asset INTEGER PRIMARY KEY REFERENCES assets(id) ON DELETE CASCADE,
          user INTEGER NOT NULL, caption TEXT NOT NULL, ocr_text TEXT NOT NULL, tags TEXT NOT NULL,
          model TEXT NOT NULL, indexed_at REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS albums(id INTEGER PRIMARY KEY, user INTEGER, name TEXT);
        CREATE TABLE IF NOT EXISTS album_assets(album INTEGER REFERENCES albums(id) ON DELETE CASCADE,
          asset INTEGER REFERENCES assets(id) ON DELETE CASCADE, PRIMARY KEY(album,asset));
        CREATE TABLE IF NOT EXISTS asset_tags(asset INTEGER REFERENCES assets(id) ON DELETE CASCADE,
          tag TEXT NOT NULL, PRIMARY KEY(asset,tag));
        CREATE TABLE IF NOT EXISTS asset_shares(asset INTEGER PRIMARY KEY REFERENCES assets(id) ON DELETE CASCADE,
          token TEXT UNIQUE NOT NULL);
        CREATE TABLE IF NOT EXISTS album_shares(album INTEGER PRIMARY KEY REFERENCES albums(id) ON DELETE CASCADE,
          token TEXT UNIQUE NOT NULL);
        CREATE TABLE IF NOT EXISTS folders(user INTEGER, path TEXT, UNIQUE(user,path));
        """)
        connection.execute("INSERT OR IGNORE INTO settings(key,value) VALUES('signup_enabled',?)",
                           ("1" if os.environ.get("ALLOW_SIGNUP") == "1" else "0",))
        connection.execute("INSERT OR IGNORE INTO settings(key,value) VALUES('storage_path','.')")
        if "path" not in [r[1] for r in connection.execute("PRAGMA table_info(assets)")]:
            connection.execute("ALTER TABLE assets ADD COLUMN path TEXT")
        user_columns = [row[1] for row in connection.execute("PRAGMA table_info(users)")]
        if "auth_version" not in user_columns:
            connection.execute("ALTER TABLE users ADD COLUMN auth_version INTEGER NOT NULL DEFAULT 1")
        if "ai_consent" not in user_columns:
            connection.execute("ALTER TABLE users ADD COLUMN ai_consent INTEGER NOT NULL DEFAULT 0")
        connection.execute("INSERT OR IGNORE INTO settings(key,value) VALUES('ai_enabled','0')")
        connection.execute("INSERT OR IGNORE INTO settings(key,value) VALUES('ai_base_url','https://api.openai.com/v1')")
        connection.execute("INSERT OR IGNORE INTO settings(key,value) VALUES('ai_model','gpt-4o-mini')")
        connection.execute("INSERT OR IGNORE INTO settings(key,value) VALUES('ai_api_key','')")
        connection.execute("CREATE INDEX IF NOT EXISTS assets_user_taken ON assets(user, taken)")
        connection.execute("CREATE INDEX IF NOT EXISTS albums_user_name ON albums(user, name)")
        connection.execute("CREATE INDEX IF NOT EXISTS rate_limits_window ON rate_limits(window_start)")
finally:
    connection.close()
if os.name == "posix": os.chmod(os.path.join(DATA, "library.db"), 0o600)

def normalize_storage_path(path):
    if not isinstance(path, str) or len(path) > 512 or "\x00" in path:
        raise ValueError("Enter a folder path relative to the data directory.")
    path = path.strip().replace("\\", "/")
    if path in ("", "."):
        return "."
    parts = path.split("/")
    if (any(part in ("", ".", "..") for part in parts) or path.startswith("/")
            or any(any(char in part for char in '<>:"|?*') or part.endswith((" ", ".")) for part in parts)):
        raise ValueError("Choose a folder inside the data directory, not an absolute path or parent folder.")
    data_root = os.path.realpath(DATA)
    destination = os.path.realpath(os.path.join(DATA, *parts))
    try:
        common = os.path.commonpath([data_root, destination])
    except ValueError as error:
        raise ValueError("Choose a folder inside the data directory.") from error
    if common != data_root:
        raise ValueError("Choose a folder inside the data directory.")
    current = data_root
    for part in parts:
        current = os.path.join(current, part)
        if os.path.islink(current):
            raise ValueError("Storage folders cannot contain symbolic links.")
    if os.path.lexists(destination) and not os.path.isdir(destination):
        raise ValueError("The selected storage path is not a folder.")
    return "/".join(parts)

def storage_root(path=None):
    if path is None:
        row = db().execute("SELECT value FROM settings WHERE key='storage_path'").fetchone()
        path = row["value"] if row else "."
    path = normalize_storage_path(path)
    return os.path.realpath(os.path.join(DATA, *([] if path == "." else path.split("/"))))

def ensure_storage_directories(root):
    for name in ("originals", "thumbs", "previews"):
        directory = os.path.join(root, name)
        os.makedirs(directory, mode=0o700, exist_ok=True)
        if os.path.islink(directory):
            raise ValueError("Storage folders cannot contain symbolic links.")
        if os.name == "posix":
            os.chmod(directory, 0o700)

def update_storage_state(**values):
    with storage_state_lock:
        storage_state.update(values)

def get_storage_state():
    with storage_state_lock:
        return dict(storage_state)

class InvalidMediaError(ValueError):
    pass

def file_digest(path):
    digest = hashlib.sha256()
    with open(path, "rb") as source:
        for chunk in iter(lambda: source.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()

def migrate_storage(new_path):
    copied = []
    committed = False
    try:
        with app.app_context(), storage_lock:
            old_path = db().execute("SELECT value FROM settings WHERE key='storage_path'").fetchone()["value"]
            old_root, new_root = storage_root(old_path), storage_root(new_path)
            ensure_storage_directories(new_root)
            assets = db().execute(
                "SELECT hash,ext,path FROM assets WHERE trashed IS NULL OR trashed=1"
            ).fetchall()
            files = set()
            for asset in assets:
                if not asset["path"]:
                    files.add(f"originals/{asset['hash']}.{asset['ext']}")
                if asset["ext"] in IMG:
                    files.add(f"thumbs/{asset['hash']}.jpg")
                    files.add(f"previews/{asset['hash']}.jpg")
            files = sorted(files)
            update_storage_state(stage="copying", copied=0, total=len(files))
            copied_count = 0
            for relative in files:
                source = os.path.join(old_root, *relative.split("/"))
                destination = os.path.join(new_root, *relative.split("/"))
                if not os.path.isfile(source) or os.path.islink(source):
                    raise OSError(f"Cannot move storage because a managed file is missing or unsafe: {relative}")
                os.makedirs(os.path.dirname(destination), mode=0o700, exist_ok=True)
                if os.path.islink(os.path.dirname(destination)):
                    raise OSError(f"Cannot move storage into a symbolic link: {relative}")
                if os.path.exists(destination):
                    if os.path.islink(destination) or file_digest(source) != file_digest(destination):
                        raise OSError(f"The destination already contains a different file: {relative}")
                else:
                    temporary = destination + "." + secrets.token_hex(8) + ".tmp"
                    try:
                        shutil.copy2(source, temporary)
                        if file_digest(source) != file_digest(temporary):
                            raise OSError(f"Storage copy verification failed: {relative}")
                        os.replace(temporary, destination)
                        copied.append(destination)
                    finally:
                        if os.path.exists(temporary):
                            os.remove(temporary)
                copied_count += 1
                update_storage_state(copied=copied_count)

            with db():
                db().execute("UPDATE settings SET value=? WHERE key='storage_path'", (new_path,))
            committed = True
            update_storage_state(stage="cleanup", path=new_path)

            cleanup_errors = []
            for relative in files:
                source = os.path.join(old_root, *relative.split("/"))
                if source != os.path.join(new_root, *relative.split("/")):
                    try:
                        os.remove(source)
                    except FileNotFoundError:
                        pass
                    except OSError as error:
                        cleanup_errors.append(str(error))
            for name in ("originals", "thumbs", "previews"):
                try:
                    os.rmdir(os.path.join(old_root, name))
                except OSError:
                    pass
            if old_root != os.path.realpath(DATA):
                try:
                    os.rmdir(old_root)
                except OSError:
                    pass
            warning = "Storage changed, but some old files could not be removed." if cleanup_errors else None
            if cleanup_errors:
                app.logger.warning("Storage migration completed with cleanup errors: %s", cleanup_errors)
            update_storage_state(running=False, stage="complete", error=None, warning=warning)
    except Exception as error:
        if not committed:
            for destination in copied:
                try:
                    os.remove(destination)
                except OSError:
                    app.logger.exception("Could not remove an incomplete storage copy: %s", destination)
        app.logger.exception("Storage migration failed.")
        update_storage_state(running=False, stage="error", error=str(error), warning=None)

@app.before_request
def csrf():
    if request.path.startswith("/api/") and request.content_length and request.content_length > 16 * 1024:
        if request.path.startswith(("/api/login", "/api/register", "/api/admin/", "/api/password")):
            abort(413)
    if request.method not in ("GET","HEAD") and request.headers.get("X-Shoebox") != "1": abort(403)
    if request.method not in ("GET", "HEAD") and request.headers.get("Origin"):
        try:
            origin = urlsplit(request.headers["Origin"])
        except ValueError:
            abort(403)
        if origin.scheme != request.scheme or origin.netloc != request.host:
            abort(403)

@app.after_request
def security_headers(response):
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    response.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; img-src 'self' data:; media-src 'self'; "
        "style-src 'self' 'unsafe-inline'; script-src 'self'; connect-src 'self'; "
        "object-src 'none'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'"
    )
    if request.is_secure:
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000")
    if request.path.startswith("/api/") or request.path.startswith("/file/") or request.path in {"/", "/healthz"}:
        response.headers["Cache-Control"] = "no-store"
    return response

@app.errorhandler(413)
def request_too_large(error):
    if request.path.startswith("/api/"):
        message = (f"Upload exceeds the {UPLOAD_LIMIT_MB} MB limit."
                   if request.path == "/api/upload" else "Request body is too large.")
        return jsonify(error=message), 413
    return error

def rate_limit_key(scope):
    address = request.remote_addr or "unknown"
    return f"{scope}:{hashlib.sha256(address.encode('utf-8')).hexdigest()}"

def reserve_rate_limit(scope, limit, window):
    now = time.time()
    key = rate_limit_key(scope)
    connection = db()
    connection.execute("BEGIN IMMEDIATE")
    try:
        row = connection.execute(
            "SELECT window_start,attempts FROM rate_limits WHERE key=?", (key,)
        ).fetchone()
        if row and now - row["window_start"] < window and row["attempts"] >= limit:
            retry_after = max(1, int(window - (now - row["window_start"])))
            connection.rollback()
            return retry_after
        if row and now - row["window_start"] < window:
            connection.execute("UPDATE rate_limits SET attempts=attempts+1 WHERE key=?", (key,))
        else:
            connection.execute(
                "INSERT INTO rate_limits(key,window_start,attempts) VALUES(?,?,1) "
                "ON CONFLICT(key) DO UPDATE SET window_start=excluded.window_start,attempts=1",
                (key, now)
            )
        connection.execute("DELETE FROM rate_limits WHERE window_start<?", (now - 3600,))
        connection.commit()
        return None
    except Exception:
        connection.rollback()
        raise

def auth(f):
    @wraps(f)
    def w(*a, **k):
        uid, version = session.get("uid"), session.get("auth_version")
        if not isinstance(uid, int) or not isinstance(version, int): abort(401)
        user = db().execute("SELECT auth_version FROM users WHERE id=?", (uid,)).fetchone()
        if not user or user["auth_version"] != version:
            session.clear()
            abort(401)
        return f(*a, **k)
    return w

def own(i):
    r = db().execute("SELECT * FROM assets WHERE id=? AND user=?", (i, session["uid"])).fetchone()
    return r or abort(404)

def signup_enabled():
    row = db().execute("SELECT value FROM settings WHERE key='signup_enabled'").fetchone()
    return row is not None and row["value"] == "1"

def get_ai_config():
    values = {row["key"]: row["value"] for row in db().execute(
        "SELECT key,value FROM settings WHERE key IN ('ai_enabled','ai_base_url','ai_model','ai_api_key')"
    )}
    return {
        "enabled": values.get("ai_enabled") == "1",
        "base_url": values.get("ai_base_url", "https://api.openai.com/v1"),
        "model": values.get("ai_model", "gpt-4o-mini"),
        "api_key": values.get("ai_api_key", ""),
    }

def normalize_ai_base_url(value):
    if not isinstance(value, str) or len(value) > 512:
        raise ValueError("Enter a valid HTTPS API base URL.")
    try:
        parsed = urlsplit(value.strip())
        host = parsed.hostname.lower().rstrip(".") if parsed.hostname else ""
        port = parsed.port
    except ValueError as error:
        raise ValueError("Enter a valid HTTPS API base URL.") from error
    if (parsed.scheme != "https" or not host or parsed.username or parsed.password
            or parsed.query or parsed.fragment or port not in (None, 443)
            or host == "localhost" or host.endswith((".localhost", ".local", ".internal"))):
        raise ValueError("Use a public HTTPS API URL without credentials, query strings, or custom ports.")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        address = None
    if address is not None and not address.is_global:
        raise ValueError("The cloud API URL cannot use a private or local IP address.")
    path = parsed.path.rstrip("/")
    if "\\" in path or any(part in {".", ".."} for part in path.split("/")) or path.endswith("/chat/completions"):
        raise ValueError("Enter the API base URL, not a completion URL.")
    return f"https://{host}{path}"

@app.get("/")
def index(): return send_file("static/index.html")

@app.get("/healthz")
def healthz():
    try:
        db().execute("SELECT 1")
    except sqlite3.Error:
        app.logger.exception("Health check database query failed.")
        return jsonify(status="unhealthy"), 503
    return jsonify(status="ok")

@app.get("/api/auth-options")
def auth_options():
    first_account = not db().execute("SELECT 1 FROM users LIMIT 1").fetchone()
    return jsonify(first_account=first_account, signup_enabled=signup_enabled())

@app.post("/api/<any(login,register):mode>")
def login(mode):
    retry_after = reserve_rate_limit("auth:" + mode, 20 if mode == "login" else 5,
                                     15 * 60 if mode == "login" else 60 * 60)
    if retry_after is not None:
        response = jsonify(error="Too many attempts. Please wait before trying again.")
        response.status_code = 429
        response.headers["Retry-After"] = str(retry_after)
        return response
    j = request.get_json(silent=True)
    if not isinstance(j, dict): j = {}
    name, pw = j.get("name"), j.get("password")
    if not isinstance(name, str) or not isinstance(pw, str):
        return jsonify(error="Enter a username and password."), 400
    name = name.strip().lower()
    if mode == "register":
        if not name or len(name) > 64 or len(pw) < 8 or len(pw) > 1024:
            return jsonify(error="Use a username of 1-64 characters and a password of 8-1024 characters."), 400
        password_hash = generate_password_hash(pw)
        try:
            connection = db()
            connection.execute("BEGIN IMMEDIATE")
            first = not connection.execute("SELECT 1 FROM users LIMIT 1").fetchone()
            if not first and not signup_enabled():
                connection.rollback()
                return jsonify(error="Account creation is disabled. Ask the library admin to add your user or enable sign-up."), 403
            connection.execute("INSERT INTO users(name,pw) VALUES(?,?)", (name, password_hash))
            connection.commit()
        except sqlite3.IntegrityError:
            db().rollback()
            return jsonify(error="That username is taken."), 409
        except Exception:
            db().rollback()
            raise
    u = db().execute("SELECT * FROM users WHERE name=?", (name,)).fetchone()
    if not u or not check_password_hash(u["pw"], pw):
        time.sleep(1); return jsonify(error="Wrong username or password."), 401
    session.clear()
    session.permanent = True
    session["uid"] = u["id"]
    session["auth_version"] = u["auth_version"]
    return jsonify(ok=True)

@app.get("/api/me")
@auth
def me():
    user = db().execute("SELECT name FROM users WHERE id=?", (session["uid"],)).fetchone()
    if not user: abort(401)
    return jsonify(name=user["name"], is_admin=session["uid"] == 1)

def latest_published_build(force=False):
    now = time.time()
    with update_lock:
        if not force and update_cache["sha"] and now - update_cache["checked_at"] < UPDATE_CHECK_INTERVAL:
            return update_cache["sha"], update_cache["url"], update_cache["checked_at"]
        request = urllib.request.Request(
            "https://api.github.com/repos/AnirudhKarthikofficial/Shoebox/actions/workflows/docker.yml/runs?branch=main&status=success&per_page=1",
            headers={"Accept": "application/vnd.github+json", "User-Agent": "Shoebox-update-check"}
        )
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                commit = json.loads(response.read())
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, UnicodeDecodeError) as error:
            app.logger.warning("GitHub update check failed: %s", error)
            raise
        if (not isinstance(commit, dict) or not isinstance(commit.get("workflow_runs"), list)
                or not commit["workflow_runs"] or not isinstance(commit["workflow_runs"][0], dict)):
            raise ValueError("GitHub did not report a successful image build.")
        sha = commit["workflow_runs"][0].get("head_sha")
        if not isinstance(sha, str) or len(sha) != 40 or any(char not in "0123456789abcdef" for char in sha.lower()):
            raise ValueError("GitHub returned an invalid commit identifier.")
        update_cache.update(checked_at=now, sha=sha, url=f"https://github.com/AnirudhKarthikofficial/Shoebox/commit/{sha}")
        return sha, update_cache["url"], now

@app.get("/api/update")
@auth
def update_status():
    try:
        latest_sha, commit_url, checked_at = latest_published_build(request.args.get("force") == "1")
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, UnicodeDecodeError, ValueError):
        return jsonify(error="Could not verify the latest published build. Check server internet access and the GitHub Actions build status."), 502
    version = APP_VERSION.lower()
    current_sha = version if len(version) == 40 and all(char in "0123456789abcdef" for char in version) else None
    return jsonify(current_sha=current_sha, latest_sha=latest_sha,
                   update_available=current_sha != latest_sha,
                   commit_url=commit_url, checked_at=int(checked_at))

@app.route("/api/admin/users", methods=["GET", "POST"])
@auth
def admin_users():
    if session["uid"] != 1: abort(403)
    if request.method == "GET":
        users = db().execute("SELECT id,name FROM users ORDER BY id").fetchall()
        return jsonify(users=[dict(user) for user in users])

    body = request.get_json(silent=True)
    if not isinstance(body, dict): body = {}
    name, password = body.get("name"), body.get("password")
    if not isinstance(name, str) or not isinstance(password, str):
        return jsonify(error="Enter a username and password."), 400
    name = name.strip().lower()
    if not name or len(name) > 64 or len(password) < 8 or len(password) > 1024:
        return jsonify(error="Use a username of 1-64 characters and a password of 8-1024 characters."), 400
    try:
        with db():
            cursor = db().execute("INSERT INTO users(name,pw) VALUES(?,?)",
                                  (name, generate_password_hash(password)))
    except sqlite3.IntegrityError:
        return jsonify(error="That username is already in use."), 409
    return jsonify(id=cursor.lastrowid, name=name), 201

@app.route("/api/admin/users/<int:user_id>", methods=["DELETE"])
@auth
def admin_delete_user(user_id):
    if session["uid"] != 1: abort(403)
    if user_id == 1: return jsonify(error="The owner account cannot be removed."), 400
    user = db().execute("SELECT id,name FROM users WHERE id=?", (user_id,)).fetchone()
    if not user: return jsonify(error="User not found."), 404
    with db():
        db().execute("DELETE FROM asset_ai WHERE user=?", (user_id,))
        db().execute("DELETE FROM assets WHERE user=?", (user_id,))
        db().execute("DELETE FROM albums WHERE user=?", (user_id,))
        db().execute("DELETE FROM folders WHERE user=?", (user_id,))
        db().execute("DELETE FROM users WHERE id=?", (user_id,))
    return jsonify(ok=True, name=user["name"])

@app.route("/api/admin/settings", methods=["GET", "PATCH"])
@auth
def admin_settings():
    if session["uid"] != 1: abort(403)
    if request.method == "PATCH":
        body = request.get_json(silent=True)
        if not isinstance(body, dict): body = {}
        enabled = body.get("signup_enabled")
        if not isinstance(enabled, bool):
            return jsonify(error="signup_enabled must be true or false."), 400
        with db():
            db().execute("UPDATE settings SET value=? WHERE key='signup_enabled'",
                         ("1" if enabled else "0",))
    return jsonify(signup_enabled=signup_enabled())

@app.route("/api/admin/storage", methods=["GET", "PATCH"])
@auth
def admin_storage():
    if session["uid"] != 1: abort(403)
    if request.method == "GET":
        row = db().execute("SELECT value FROM settings WHERE key='storage_path'").fetchone()
        return jsonify(root=DATA, path=row["value"] if row else ".",
                       absolute_path=storage_root(row["value"] if row else "."),
                       migration=get_storage_state())

    body = request.get_json(silent=True)
    try:
        new_path = normalize_storage_path(body.get("path") if isinstance(body, dict) else None)
    except ValueError as error:
        return jsonify(error=str(error)), 400
    with storage_state_lock:
        if storage_state["running"]:
            return jsonify(error="A storage change is already in progress."), 409
        current = db().execute("SELECT value FROM settings WHERE key='storage_path'").fetchone()
        current_path = current["value"] if current else "."
        if new_path == current_path:
            return jsonify(ok=True, path=current_path, migration=dict(storage_state))
        storage_state.update(running=True, stage="starting", path=current_path,
                             target_path=new_path, copied=0, total=0, error=None, warning=None)
        try:
            threading.Thread(target=migrate_storage, args=(new_path,), daemon=True).start()
        except RuntimeError:
            storage_state.update(running=False, stage="error",
                                 error="Could not start the storage change.", warning=None)
            app.logger.exception("Could not start the storage migration thread.")
            return jsonify(error="Could not start the storage change."), 500
    return jsonify(ok=True, path=current_path, target_path=new_path), 202

def analyze_image_with_cloud(preview, config):
    if len(preview) > 5 * 1024 * 1024:
        raise ValueError("The generated preview is too large to send to the AI provider.")
    image_data = base64.b64encode(preview).decode("ascii")
    prompt = (
        "Describe this photo accurately in one concise sentence. Extract clearly visible text exactly; "
        "use an empty string if there is none. Add up to 12 short, objective search tags. "
        "Do not identify people, infer sensitive traits, or guess details. "
        "Return only a JSON object with string fields caption and ocr_text and a string-array field tags."
    )
    body = json.dumps({
        "model": config["model"],
        "messages": [{
            "role": "user",
            "content": [
                {"type": "text", "text": prompt},
                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{image_data}"}},
            ],
        }],
        "temperature": 0,
        "max_tokens": 350,
    }).encode("utf-8")
    endpoint = config["base_url"] + "/chat/completions"
    req = urllib.request.Request(
        endpoint, data=body,
        headers={"Authorization": f"Bearer {config['api_key']}", "Content-Type": "application/json"},
        method="POST",
    )
    class NoRedirectHandler(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, request, file, code, message, headers, new_url):
            return None
    try:
        with urllib.request.build_opener(NoRedirectHandler).open(req, timeout=45) as response:
            raw = response.read(1_000_001)
    except urllib.error.HTTPError as error:
        raise ValueError(f"The AI provider returned HTTP {error.code}. Check the API key and model.") from None
    except (urllib.error.URLError, TimeoutError):
        raise ValueError("Could not reach the AI provider. Check the server’s internet connection.") from None
    if len(raw) > 1_000_000:
        raise ValueError("The AI provider response was too large.")
    try:
        result = json.loads(raw)
        content = result["choices"][0]["message"]["content"]
        if isinstance(content, list):
            content = "".join(part.get("text", "") for part in content if isinstance(part, dict))
        parsed = json.loads(content)
    except (ValueError, TypeError, KeyError, IndexError):
        raise ValueError("The AI provider returned an invalid response. Check the selected model.") from None
    caption = parsed.get("caption")
    ocr_text = parsed.get("ocr_text", "")
    tags = parsed.get("tags", [])
    if not isinstance(caption, str) or not caption.strip() or not isinstance(ocr_text, str) or not isinstance(tags, list):
        raise ValueError("The AI provider returned incomplete photo details.")
    tags = [tag.strip()[:80] for tag in tags if isinstance(tag, str) and tag.strip()][:12]
    return caption.strip()[:1200], ocr_text.strip()[:4000], json.dumps(tags, ensure_ascii=False)

def ai_index_worker(uid, config):
    extensions = sorted(IMG)
    placeholders = ",".join("?" for _ in extensions)
    try:
        with app.app_context():
            pending = db().execute(
                f"SELECT a.id,a.hash FROM assets a LEFT JOIN asset_ai i "
                f"ON i.asset=a.id AND i.model=? WHERE a.user=? AND a.trashed IS NULL "
                f"AND a.ext IN ({placeholders}) AND i.asset IS NULL ORDER BY a.taken DESC",
                (config["model"], uid, *extensions),
            ).fetchall()
            for row in pending:
                with ai_index_lock:
                    if ai_index_state["cancelled"]:
                        break
                user = db().execute("SELECT ai_consent FROM users WHERE id=?", (uid,)).fetchone()
                if not user or not user["ai_consent"]:
                    break
                try:
                    with storage_lock:
                        preview_path = os.path.join(storage_root(), "previews", f"{row['hash']}.jpg")
                        with open(preview_path, "rb") as image_file:
                            preview = image_file.read(5 * 1024 * 1024 + 1)
                    caption, ocr_text, tags = analyze_image_with_cloud(preview, config)
                    with ai_index_lock:
                        if ai_index_state["cancelled"]:
                            break
                    if not db().execute(
                        "SELECT 1 FROM users WHERE id=? AND ai_consent=1", (uid,)
                    ).fetchone():
                        break
                    with db():
                        db().execute(
                            "INSERT INTO asset_ai(asset,user,caption,ocr_text,tags,model,indexed_at) "
                            "SELECT id,?,?,?,?,?,? FROM assets WHERE id=? AND user=? AND trashed IS NULL "
                            "ON CONFLICT(asset) DO UPDATE SET user=excluded.user,caption=excluded.caption,"
                            "ocr_text=excluded.ocr_text,tags=excluded.tags,model=excluded.model,indexed_at=excluded.indexed_at",
                            (uid, caption, ocr_text, tags, config["model"], time.time(), row["id"], uid),
                        )
                except (OSError, ValueError) as error:
                    app.logger.warning("Cloud AI indexing stopped: %s", error)
                    with ai_index_lock:
                        ai_index_state["error"] = str(error)
                    break
                with ai_index_lock:
                    ai_index_state["processed"] += 1
    except sqlite3.Error:
        app.logger.exception("Cloud AI indexing database operation failed.")
        with ai_index_lock:
            ai_index_state["error"] = "The AI index could not be saved. Check server storage and try again."
    finally:
        with ai_index_lock:
            ai_index_state["running"] = False
            ai_index_state["cancelled"] = False

def ai_index_counts(uid, model):
    extensions = sorted(IMG)
    placeholders = ",".join("?" for _ in extensions)
    total = db().execute(
        f"SELECT count(*) FROM assets WHERE user=? AND trashed IS NULL AND ext IN ({placeholders})",
        (uid, *extensions),
    ).fetchone()[0]
    pending = db().execute(
        f"SELECT count(*) FROM assets a LEFT JOIN asset_ai i ON i.asset=a.id AND i.model=? "
        f"WHERE a.user=? AND a.trashed IS NULL AND a.ext IN ({placeholders}) AND i.asset IS NULL",
        (model, uid, *extensions),
    ).fetchone()[0]
    return total - pending, total, pending

@app.route("/api/admin/ai", methods=["GET", "PATCH"])
@auth
def admin_ai():
    if session["uid"] != 1:
        abort(403)
    config = get_ai_config()
    if request.method == "GET":
        return jsonify(enabled=config["enabled"], configured=bool(config["api_key"]),
                       base_url=config["base_url"], model=config["model"])
    body = request.get_json(silent=True)
    if not isinstance(body, dict) or not isinstance(body.get("enabled"), bool):
        return jsonify(error="Choose whether cloud AI is enabled."), 400
    try:
        base_url = normalize_ai_base_url(body.get("base_url", config["base_url"]))
    except ValueError as error:
        return jsonify(error=str(error)), 400
    model = body.get("model", config["model"])
    api_key = body.get("api_key", "")
    clear_key = body.get("clear_api_key", False)
    if (not isinstance(model, str) or not model.strip() or len(model.strip()) > 128
            or not isinstance(api_key, str) or len(api_key) > 512
            or not isinstance(clear_key, bool)):
        return jsonify(error="Enter a valid model and API key."), 400
    api_key = api_key.strip()
    if api_key and any(not char.isprintable() for char in api_key):
        return jsonify(error="The API key contains invalid characters."), 400
    saved_key = "" if clear_key else api_key or config["api_key"]
    if body["enabled"] and not saved_key:
        return jsonify(error="Add a cloud API key before enabling AI search."), 400
    with db():
        db().executemany(
            "INSERT INTO settings(key,value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (("ai_enabled", "1" if body["enabled"] else "0"),
             ("ai_base_url", base_url), ("ai_model", model.strip()), ("ai_api_key", saved_key)),
        )
    with ai_index_lock:
        ai_index_state["cancelled"] = True
    return jsonify(enabled=body["enabled"], configured=bool(saved_key),
                   base_url=base_url, model=model.strip())

@app.get("/api/ai/status")
@auth
def ai_status():
    config = get_ai_config()
    uid = session["uid"]
    user = db().execute("SELECT ai_consent FROM users WHERE id=?", (uid,)).fetchone()
    indexed, total, pending = ai_index_counts(uid, config["model"])
    with ai_index_lock:
        job = dict(ai_index_state) if ai_index_state["user"] == uid else {
            "running": False, "processed": 0, "total": 0, "error": None,
        }
    return jsonify(available=config["enabled"] and bool(config["api_key"]),
                   consented=bool(user and user["ai_consent"]), indexed=indexed,
                   total=total, pending=pending, job=job)

@app.post("/api/ai/index")
@auth
def start_ai_index():
    body = request.get_json(silent=True)
    if not isinstance(body, dict) or body.get("consent") is not True:
        return jsonify(error="Confirm that your photo previews may be sent to the configured cloud AI provider."), 400
    config = get_ai_config()
    if not config["enabled"] or not config["api_key"]:
        return jsonify(error="Cloud AI search is not configured by the library admin."), 409
    uid = session["uid"]
    with ai_index_lock:
        if ai_index_state["running"]:
            return jsonify(error="Another AI indexing job is already running."), 409
        indexed, total, pending = ai_index_counts(uid, config["model"])
        if not pending:
            with db():
                db().execute("UPDATE users SET ai_consent=1 WHERE id=?", (uid,))
            return jsonify(ok=True, indexed=indexed, pending=0), 200
        with db():
            db().execute("UPDATE users SET ai_consent=1 WHERE id=?", (uid,))
        ai_index_state.update(running=True, user=uid, processed=0, total=pending,
                              error=None, cancelled=False)
        try:
            threading.Thread(target=ai_index_worker, args=(uid, config), daemon=True).start()
        except RuntimeError:
            ai_index_state.update(running=False, error="Could not start AI indexing.")
            app.logger.exception("Could not start the cloud AI indexing thread.")
            return jsonify(error="Could not start AI indexing."), 500
    return jsonify(ok=True, indexed=indexed, pending=pending), 202

@app.delete("/api/ai/consent")
@auth
def revoke_ai_consent():
    uid = session["uid"]
    with ai_index_lock:
        if ai_index_state["running"] and ai_index_state["user"] == uid:
            ai_index_state["cancelled"] = True
        with db():
            db().execute("UPDATE users SET ai_consent=0 WHERE id=?", (uid,))
            db().execute("DELETE FROM asset_ai WHERE user=?", (uid,))
    return jsonify(ok=True)

@app.post("/api/password")
@auth
def change_password():
    body = request.get_json(silent=True)
    if not isinstance(body, dict): body = {}
    current, new = body.get("current"), body.get("new")
    if not isinstance(current, str) or not isinstance(new, str):
        return jsonify(error="Enter your current and new password."), 400
    if len(new) < 8 or len(new) > 1024:
        return jsonify(error="Your new password must be 8-1024 characters."), 400
    if current == new:
        return jsonify(error="Choose a different password."), 400
    user = db().execute("SELECT pw FROM users WHERE id=?", (session["uid"],)).fetchone()
    if not user or not check_password_hash(user["pw"], current):
        return jsonify(error="Current password is incorrect."), 400
    with db():
        db().execute("UPDATE users SET pw=?,auth_version=auth_version+1 WHERE id=?",
                     (generate_password_hash(new), session["uid"]))
    session["auth_version"] += 1
    return jsonify(ok=True)

@app.post("/api/logout")
def logout(): session.clear(); return jsonify(ok=True)

def ingest(src, name, uid, modified, external=False):
    with storage_lock:
        return _ingest_locked(src, name, uid, modified, external)

def _ingest_locked(src, name, uid, modified, external=False):
    root = storage_root()
    ensure_storage_directories(root)
    ext = name.rsplit(".",1)[-1].lower()
    h = hashlib.sha256()
    with open(src,"rb") as fh:
        for chunk in iter(lambda: fh.read(1<<20), b""): h.update(chunk)
    h = h.hexdigest()
    old = db().execute("SELECT id,trashed FROM assets WHERE user=? AND hash=?",(uid,h)).fetchone()
    if old:
        if external or old["trashed"] != 2: return "duplicate"
        with db(): db().execute("DELETE FROM assets WHERE id=?",(old["id"],))
    taken = dt.datetime.fromtimestamp(modified)
    if ext in IMG:
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("error", Image.DecompressionBombWarning)
                with Image.open(src) as im:
                    im.verify()
                with Image.open(src) as im:
                    ex = im.getexif()
                    try:
                        raw = ex.get_ifd(0x8769).get(36867) or ex.get(306)
                    except (KeyError, TypeError, ValueError):
                        raw = ex.get(306)
                    try: taken = dt.datetime.strptime(raw, "%Y:%m:%d %H:%M:%S")
                    except (TypeError, ValueError): pass
                    im = ImageOps.exif_transpose(im).convert("RGB")
        except (OSError, ValueError, Image.DecompressionBombError, Image.DecompressionBombWarning) as error:
            raise InvalidMediaError("The uploaded image is invalid or exceeds the configured pixel limit.") from error
        for folder, px in (("previews",2048),("thumbs",400)):
            thumbnail = im.copy()
            thumbnail.thumbnail((px,px))
            thumbnail.save(os.path.join(root, folder, f"{h}.jpg"), quality=85)
    elif ext in VID:
        with open(src, "rb") as video:
            header = video.read(16)
        valid_container = (
            header.startswith(b"\x1a\x45\xdf\xa3") if ext == "webm"
            else len(header) >= 12 and header[4:8] == b"ftyp"
        )
        if not valid_container:
            raise InvalidMediaError("The uploaded file is not a supported video.")
    size = os.path.getsize(src)
    if not external: os.replace(src, os.path.join(root, "originals", f"{h}.{ext}"))
    with db():
        db().execute("INSERT OR IGNORE INTO assets(user,hash,name,ext,taken,size,path) VALUES(?,?,?,?,?,?,?)",
          (uid,h,name,ext,taken.isoformat(),size,src if external else None))
    return "ok"

@app.post("/api/upload")
@auth
def upload():
    f = request.files.get("file")
    if not f or not f.filename:
        return jsonify(error="Choose a photo or video to upload."), 400
    filename = secure_filename(f.filename.replace("\\", "/").rsplit("/", 1)[-1])
    if not filename or len(filename) > 255 or "." not in filename:
        return jsonify(error="Choose a file with a supported extension."), 400
    if filename.rsplit(".", 1)[-1].lower() not in IMG | VID:
        return jsonify(error="Unsupported file type."), 400
    tmp = os.path.join(DATA, ".upload-tmp", secrets.token_hex(8))
    try:
        f.save(tmp)
        modified = int(request.form.get("modified", time.time()*1000))/1000
        return jsonify(result=ingest(tmp, filename, session["uid"], modified))
    except (InvalidMediaError, ValueError, OverflowError, TypeError) as error:
        return jsonify(error=str(error) or "That file could not be read."), 400
    except (sqlite3.Error, OSError):
        app.logger.exception("Upload storage failed.")
        return jsonify(error="Shoebox could not save that file. Check available storage and try again."), 500
    except Exception:
        app.logger.exception("Unexpected upload failure.")
        return jsonify(error="Shoebox could not complete the upload."), 500
    finally:
        if os.path.exists(tmp): os.remove(tmp)

scan_state = {"running": False, "added": 0, "failed": 0}

def inside(p):
    try:
        return os.path.commonpath([LIBRARY, os.path.realpath(p)]) == LIBRARY
    except ValueError:
        return False

def scan(uid):
    with app.app_context():
        try:
            for row in db().execute("SELECT path FROM folders WHERE user=?",(uid,)).fetchall():
                for root, _, names in os.walk(row["path"]):
                    for n in names:
                        p = os.path.join(root, n)
                        if n.rsplit(".",1)[-1].lower() not in IMG | VID or not inside(p): continue
                        if db().execute("SELECT 1 FROM assets WHERE user=? AND path=?",(uid,p)).fetchone(): continue
                        try:
                            if ingest(p, n, uid, os.path.getmtime(p), True) == "ok": scan_state["added"] += 1
                        except Exception: scan_state["failed"] += 1
        finally: scan_state["running"] = False

@app.route("/api/folders", methods=["GET","POST","DELETE"])
@auth
def folders():
    uid = session["uid"]
    if uid != 1: return jsonify(error="Only the first account can manage folders."), 403
    if request.method != "GET":
        body = request.get_json(silent=True)
        path = body.get("path") if isinstance(body, dict) else None
        if not isinstance(path, str) or not path.strip() or len(path) > 1024 or "\x00" in path:
            return jsonify(error="Enter a valid folder path inside the library."), 400
        p = os.path.realpath(os.path.join(LIBRARY, path.strip().lstrip("/")))
        if request.method == "POST":
            if not inside(p) or not os.path.isdir(p): return jsonify(error="Folder not found inside the library."), 400
            with db(): db().execute("INSERT OR IGNORE INTO folders VALUES(?,?)",(uid,p))
        else:
            with db(): db().execute("DELETE FROM folders WHERE user=? AND path=?",(uid,p))
    return jsonify(root=LIBRARY, scan=scan_state,
                   folders=[r["path"] for r in db().execute("SELECT path FROM folders WHERE user=?",(uid,))])

@app.post("/api/scan")
@auth
def start_scan():
    if session["uid"] != 1: abort(403)
    with scan_lock:
        if not scan_state["running"]:
            scan_state.update(running=True, added=0, failed=0)
            threading.Thread(target=scan, args=(1,), daemon=True).start()
    return jsonify(ok=True)

@app.get("/api/assets")
@auth
def assets():
    a = request.args
    sql, p = ("SELECT assets.id,assets.name,assets.ext,assets.taken,assets.fav,"
              "(SELECT group_concat(tag, ',') FROM asset_tags WHERE asset=assets.id) AS tags "
              "FROM assets WHERE assets.user=?"), [session["uid"]]
    sql += " AND trashed=1" if a.get("view")=="trash" else " AND trashed IS NULL"
    if a.get("view")=="fav": sql += " AND fav=1"
    if a.get("album"): sql += " AND id IN (SELECT asset FROM album_assets WHERE album=?)"; p.append(a["album"])
    if a.get("q"):
        pattern = f"%{a['q']}%"
        consent = db().execute("SELECT ai_consent FROM users WHERE id=?", (session["uid"],)).fetchone()
        sql += " AND (assets.name LIKE ? OR assets.taken LIKE ?"
        p += [pattern, pattern]
        sql += " OR assets.id IN (SELECT asset FROM asset_tags WHERE tag LIKE ?)"
        p += [pattern]
        if consent and consent["ai_consent"]:
            sql += " OR id IN (SELECT asset FROM asset_ai WHERE user=? AND "
            sql += "(caption LIKE ? OR ocr_text LIKE ? OR tags LIKE ?))"
            p += [session["uid"], pattern, pattern, pattern]
        sql += ")"
    return jsonify([dict(r) for r in db().execute(sql+" ORDER BY taken DESC", p)])

@app.get("/file/<any(thumb,preview,original):kind>/<int:i>")
@auth
def file(kind, i):
    with storage_lock:
        r = own(i)
        root = storage_root()
        if kind=="original" or r["ext"] in VID:
            return send_file(r["path"] or os.path.join(root, "originals", f"{r['hash']}.{r['ext']}"),
                             download_name=r["name"], as_attachment=request.args.get("dl")=="1", conditional=True)
        return send_file(os.path.join(root, f"{kind}s", f"{r['hash']}.jpg"), max_age=86400)

@app.post("/api/assets/<int:i>/<any(fav,trash,restore,delete):act>")
@auth
def action(i, act):
    with storage_lock:
        r = own(i)
        with db():
            if act=="fav": db().execute("UPDATE assets SET fav=1-fav WHERE id=?",(i,))
            elif act=="trash": db().execute("UPDATE assets SET trashed=1 WHERE id=?",(i,))
            elif act=="restore": db().execute("UPDATE assets SET trashed=NULL WHERE id=?",(i,))
            else:
                if not r["trashed"]: abort(400)
                if r["path"]: db().execute("UPDATE assets SET trashed=2 WHERE id=?",(i,))
                else: db().execute("DELETE FROM assets WHERE id=?",(i,))
        if act=="delete" and not db().execute("SELECT 1 FROM assets WHERE hash=?",(r["hash"],)).fetchone():
            root = storage_root()
            for p in (f"originals/{r['hash']}.{r['ext']}", f"thumbs/{r['hash']}.jpg", f"previews/{r['hash']}.jpg"):
                path = os.path.join(root, *p.split("/"))
                if os.path.exists(path): os.remove(path)
    return jsonify(ok=True)

@app.route("/api/assets/<int:i>/tags", methods=["GET","PUT"])
@auth
def asset_tags(i):
    own(i)
    if request.method == "PUT":
        body = request.get_json(silent=True)
        tags = body.get("tags") if isinstance(body, dict) else None
        if not isinstance(tags, list) or len(tags) > 50:
            return jsonify(error="Provide up to 50 tags."), 400
        clean = []
        for tag in tags:
            if not isinstance(tag, str): continue
            tag = " ".join(tag.strip().lower().split())
            if tag and len(tag) <= 40 and tag not in clean:
                clean.append(tag)
        with db():
            db().execute("DELETE FROM asset_tags WHERE asset=?", (i,))
            db().executemany("INSERT INTO asset_tags(asset,tag) VALUES(?,?)",
                             [(i, tag) for tag in clean])
        return jsonify(tags=clean)
    rows = db().execute("SELECT tag FROM asset_tags WHERE asset=? ORDER BY tag",(i,)).fetchall()
    return jsonify(tags=[row["tag"] for row in rows])

@app.post("/api/assets/bulk")
@auth
def bulk_asset_action():
    body = request.get_json(silent=True)
    ids, act = (body.get("ids"), body.get("action")) if isinstance(body, dict) else (None, None)
    if not isinstance(ids, list) or not ids or not all(isinstance(i, int) for i in ids):
        return jsonify(error="Choose at least one asset."), 400
    if act not in {"fav","trash","restore"}:
        return jsonify(error="Unsupported bulk action."), 400
    changed = 0
    with storage_lock, db():
        for asset_id in set(ids):
            row = db().execute("SELECT id FROM assets WHERE id=? AND user=?", (asset_id, session["uid"])).fetchone()
            if not row: continue
            if act == "fav":
                db().execute("UPDATE assets SET fav=1-fav WHERE id=?", (asset_id,))
            else:
                db().execute("UPDATE assets SET trashed=? WHERE id=?",
                             (1 if act == "trash" else None, asset_id))
            changed += 1
    return jsonify(ok=True, changed=changed)

@app.route("/api/albums", methods=["GET","POST"])
@auth
def albums():
    if request.method=="POST":
        body = request.get_json(silent=True)
        name = body.get("name") if isinstance(body, dict) else None
        if not isinstance(name, str) or not name.strip():
            return jsonify(error="Enter an album name."), 400
        with db(): db().execute("INSERT INTO albums(user,name) VALUES(?,?)",
                                (session["uid"], name.strip()[:80]))
    return jsonify([dict(r) for r in db().execute("SELECT id,name FROM albums WHERE user=? ORDER BY name",(session["uid"],))])

@app.route("/api/albums/<int:al>", methods=["PATCH","DELETE"])
@auth
def album_manage(al):
    album = db().execute("SELECT id,name FROM albums WHERE id=? AND user=?",(al,session["uid"])).fetchone()
    if not album: abort(404)
    if request.method == "DELETE":
        with db(): db().execute("DELETE FROM albums WHERE id=?", (al,))
        return jsonify(ok=True)
    body = request.get_json(silent=True)
    name = body.get("name") if isinstance(body, dict) else None
    if not isinstance(name,str) or not name.strip():
        return jsonify(error="Enter an album name."),400
    name = name.strip()[:80]
    with db(): db().execute("UPDATE albums SET name=? WHERE id=?",(name,al))
    return jsonify(id=al,name=name)

@app.post("/api/albums/<int:al>/add/<int:i>")
@auth
def album_add(al, i):
    own(i)
    if not db().execute("SELECT 1 FROM albums WHERE id=? AND user=?",(al,session["uid"])).fetchone(): abort(404)
    with db(): db().execute("INSERT OR IGNORE INTO album_assets VALUES(?,?)",(al,i))
    return jsonify(ok=True)

@app.route("/api/albums/<int:al>/remove/<int:i>", methods=["DELETE"])
@auth
def album_remove(al, i):
    own(i)
    if not db().execute("SELECT 1 FROM albums WHERE id=? AND user=?",(al,session["uid"])).fetchone(): abort(404)
    with db(): db().execute("DELETE FROM album_assets WHERE album=? AND asset=?",(al,i))
    return jsonify(ok=True)

@app.route("/api/assets/<int:i>/share", methods=["GET","POST","DELETE"])
@auth
def asset_share(i):
    own(i)
    if request.method == "DELETE":
        with db(): db().execute("DELETE FROM asset_shares WHERE asset=?", (i,))
        return jsonify(shared=False)
    row = db().execute("SELECT token FROM asset_shares WHERE asset=?", (i,)).fetchone()
    if request.method == "POST" or not row:
        token = secrets.token_urlsafe(24)
        with db():
            db().execute("INSERT INTO asset_shares(asset,token) VALUES(?,?) "
                         "ON CONFLICT(asset) DO UPDATE SET token=excluded.token", (i,token))
        row = db().execute("SELECT token FROM asset_shares WHERE asset=?", (i,)).fetchone()
    return jsonify(shared=True, token=row["token"], url=f"/share/{row['token']}")

@app.route("/api/albums/<int:al>/share", methods=["GET","POST","DELETE"])
@auth
def album_share(al):
    album = db().execute("SELECT id,name FROM albums WHERE id=? AND user=?", (al,session["uid"])).fetchone()
    if not album: abort(404)
    if request.method == "DELETE":
        with db(): db().execute("DELETE FROM album_shares WHERE album=?", (al,))
        return jsonify(shared=False)
    row = db().execute("SELECT token FROM album_shares WHERE album=?", (al,)).fetchone()
    if request.method == "POST" or not row:
        token = secrets.token_urlsafe(24)
        with db():
            db().execute("INSERT INTO album_shares(album,token) VALUES(?,?) "
                         "ON CONFLICT(album) DO UPDATE SET token=excluded.token", (al,token))
        row = db().execute("SELECT token FROM album_shares WHERE album=?", (al,)).fetchone()
    return jsonify(shared=True, token=row["token"], url=f"/share/{row['token']}",
                   name=album["name"])

@app.get("/share/<token>")
def shared_page(token):
    public = db().execute("SELECT 1 FROM asset_shares WHERE token=? "
                          "UNION ALL SELECT 1 FROM album_shares WHERE token=?",(token,token)).fetchone()
    if not public: abort(404)
    return """<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Shared from Shoebox</title><link rel="stylesheet" href="/static/style.css"></head>
<body><main class="shared-page"><h1 id="title">Shared from Shoebox</h1><div id="grid" class="grid"></div></main>
<script>
fetch("/api/public/share/"+location.pathname.split("/").pop()).then(r=>{if(!r.ok)throw Error("This share link is no longer available.");return r.json()}).then(data=>{
 document.getElementById("title").textContent=data.name||"Shared from Shoebox";
 const grid=document.getElementById("grid");
 data.assets.forEach(asset=>{
  const a=document.createElement("a");a.href="/public/share/"+location.pathname.split("/").pop()+"/file/original/"+asset.id;
  a.className="shared-tile";const img=document.createElement("img");img.src="/public/share/"+location.pathname.split("/").pop()+"/file/thumb/"+asset.id;img.alt=asset.name;a.append(img);grid.append(a);
 });
}).catch(error=>{document.getElementById("title").textContent=error.message});
</script></body></html>"""

@app.get("/api/public/share/<token>")
def public_share(token):
    asset = db().execute("SELECT assets.id,assets.name,assets.ext,assets.taken "
                         "FROM asset_shares JOIN assets ON assets.id=asset_shares.asset "
                         "WHERE asset_shares.token=?", (token,)).fetchone()
    if asset:
        return jsonify(type="asset", name=asset["name"],
                       assets=[dict(asset)])
    album = db().execute("SELECT albums.id,albums.name FROM album_shares "
                         "JOIN albums ON albums.id=album_shares.album "
                         "WHERE album_shares.token=?", (token,)).fetchone()
    if not album:
        abort(404)
    assets = db().execute("SELECT assets.id,assets.name,assets.ext,assets.taken "
                           "FROM album_assets JOIN assets ON assets.id=album_assets.asset "
                           "WHERE album_assets.album=? AND assets.trashed IS NULL "
                           "ORDER BY assets.taken DESC",(album["id"],)).fetchall()
    return jsonify(type="album", name=album["name"],
                   assets=[dict(asset) for asset in assets])

@app.get("/public/share/<token>/file/<any(thumb,preview,original):kind>/<int:i>")
def public_share_file(token, kind, i):
    asset = db().execute("SELECT assets.* FROM asset_shares JOIN assets ON assets.id=asset_shares.asset "
                         "WHERE asset_shares.token=? AND assets.id=?", (token,i)).fetchone()
    if not asset:
        album = db().execute("SELECT albums.id FROM album_shares JOIN albums ON albums.id=album_shares.album "
                             "WHERE album_shares.token=?", (token,)).fetchone()
        if album:
            asset = db().execute("SELECT assets.* FROM album_assets JOIN assets ON assets.id=album_assets.asset "
                                 "WHERE album_assets.album=? AND assets.id=?",(album["id"],i)).fetchone()
    if not asset: abort(404)
    with storage_lock:
        root = storage_root()
        if kind == "original" or asset["ext"] in VID:
            return send_file(asset["path"] or os.path.join(root, "originals", f"{asset['hash']}.{asset['ext']}"),
                             download_name=asset["name"], as_attachment=request.args.get("dl")=="1", conditional=True)
        return send_file(os.path.join(root, f"{kind}s", f"{asset['hash']}.jpg"), max_age=3600)
