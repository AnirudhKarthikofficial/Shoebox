import os, threading, sqlite3, hashlib, secrets, time, datetime as dt, json, warnings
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
for d in ("originals", "thumbs", "previews"):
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
        CREATE TABLE IF NOT EXISTS albums(id INTEGER PRIMARY KEY, user INTEGER, name TEXT);
        CREATE TABLE IF NOT EXISTS album_assets(album INTEGER REFERENCES albums(id) ON DELETE CASCADE,
          asset INTEGER REFERENCES assets(id) ON DELETE CASCADE, PRIMARY KEY(album,asset));
        CREATE TABLE IF NOT EXISTS folders(user INTEGER, path TEXT, UNIQUE(user,path));
        """)
        connection.execute("INSERT OR IGNORE INTO settings(key,value) VALUES('signup_enabled',?)",
                           ("1" if os.environ.get("ALLOW_SIGNUP") == "1" else "0",))
        if "path" not in [r[1] for r in connection.execute("PRAGMA table_info(assets)")]:
            connection.execute("ALTER TABLE assets ADD COLUMN path TEXT")
        user_columns = [row[1] for row in connection.execute("PRAGMA table_info(users)")]
        if "auth_version" not in user_columns:
            connection.execute("ALTER TABLE users ADD COLUMN auth_version INTEGER NOT NULL DEFAULT 1")
        connection.execute("CREATE INDEX IF NOT EXISTS assets_user_taken ON assets(user, taken)")
        connection.execute("CREATE INDEX IF NOT EXISTS albums_user_name ON albums(user, name)")
        connection.execute("CREATE INDEX IF NOT EXISTS rate_limits_window ON rate_limits(window_start)")
finally:
    connection.close()
if os.name == "posix": os.chmod(os.path.join(DATA, "library.db"), 0o600)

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
                for folder, px in (("previews",2048),("thumbs",400)):
                    thumbnail = im.copy()
                    thumbnail.thumbnail((px,px))
                    thumbnail.save(f"{DATA}/{folder}/{h}.jpg", quality=85)
    size = os.path.getsize(src)
    if not external: os.replace(src, f"{DATA}/originals/{h}.{ext}")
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
    tmp = f"{DATA}/originals/.{secrets.token_hex(8)}"
    f.save(tmp)
    try:
        modified = int(request.form.get("modified", time.time()*1000))/1000
        return jsonify(result=ingest(tmp, filename, session["uid"], modified))
    except Exception:
        app.logger.exception("upload failed")
        return jsonify(error="That file could not be read."), 400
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
    sql, p = "SELECT id,name,ext,taken,fav FROM assets WHERE user=?", [session["uid"]]
    sql += " AND trashed=1" if a.get("view")=="trash" else " AND trashed IS NULL"
    if a.get("view")=="fav": sql += " AND fav=1"
    if a.get("album"): sql += " AND id IN (SELECT asset FROM album_assets WHERE album=?)"; p.append(a["album"])
    if a.get("q"): sql += " AND (name LIKE ? OR taken LIKE ?)"; p += [f"%{a['q']}%"]*2
    return jsonify([dict(r) for r in db().execute(sql+" ORDER BY taken DESC", p)])

@app.get("/file/<any(thumb,preview,original):kind>/<int:i>")
@auth
def file(kind, i):
    r = own(i)
    if kind=="original" or r["ext"] in VID:
        return send_file(r["path"] or os.path.abspath(f"{DATA}/originals/{r['hash']}.{r['ext']}"),
                         download_name=r["name"], as_attachment=request.args.get("dl")=="1", conditional=True)
    return send_file(os.path.abspath(f"{DATA}/{kind}s/{r['hash']}.jpg"), max_age=86400)

@app.post("/api/assets/<int:i>/<any(fav,trash,restore,delete):act>")
@auth
def action(i, act):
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
        for p in (f"originals/{r['hash']}.{r['ext']}", f"thumbs/{r['hash']}.jpg", f"previews/{r['hash']}.jpg"):
            if os.path.exists(f"{DATA}/{p}"): os.remove(f"{DATA}/{p}")
    return jsonify(ok=True)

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

@app.post("/api/albums/<int:al>/add/<int:i>")
@auth
def album_add(al, i):
    own(i)
    if not db().execute("SELECT 1 FROM albums WHERE id=? AND user=?",(al,session["uid"])).fetchone(): abort(404)
    with db(): db().execute("INSERT OR IGNORE INTO album_assets VALUES(?,?)",(al,i))
    return jsonify(ok=True)
