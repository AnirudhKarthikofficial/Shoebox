import os, sqlite3, hashlib, secrets, time, datetime as dt
from functools import wraps
from flask import Flask, request, session, jsonify, send_file, abort, g
from werkzeug.security import generate_password_hash, check_password_hash
from PIL import Image, ImageOps
from pillow_heif import register_heif_opener
register_heif_opener()

DATA = os.environ.get("DATA_DIR", "data")
for d in ("originals", "thumbs", "previews"): os.makedirs(f"{DATA}/{d}", exist_ok=True)
IMG = {"jpg","jpeg","png","gif","webp","heic","heif"}
VID = {"mp4","mov","webm","m4v"}

app = Flask(__name__)
kp = f"{DATA}/secret.key"
if not os.path.exists(kp): open(kp,"w").write(secrets.token_hex(32))
app.config.update(SECRET_KEY=open(kp).read(), SESSION_COOKIE_SAMESITE="Lax",
                  MAX_CONTENT_LENGTH=2*1024**3)

def db():
    if "db" not in g:
        g.db = sqlite3.connect(f"{DATA}/library.db", timeout=30)
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys=ON")
    return g.db

@app.teardown_appcontext
def close(_):
    if "db" in g: g.db.close()

with sqlite3.connect(f"{DATA}/library.db") as c:
    c.executescript("""
    PRAGMA journal_mode=WAL;
    CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, name TEXT UNIQUE, pw TEXT);
    CREATE TABLE IF NOT EXISTS assets(id INTEGER PRIMARY KEY, user INTEGER, hash TEXT, name TEXT,
      ext TEXT, taken TEXT, size INTEGER, fav INTEGER DEFAULT 0, trashed INTEGER, UNIQUE(user,hash));
    CREATE TABLE IF NOT EXISTS albums(id INTEGER PRIMARY KEY, user INTEGER, name TEXT);
    CREATE TABLE IF NOT EXISTS album_assets(album INTEGER REFERENCES albums(id) ON DELETE CASCADE,
      asset INTEGER REFERENCES assets(id) ON DELETE CASCADE, PRIMARY KEY(album,asset));
    """)

@app.before_request
def csrf():
    if request.method not in ("GET","HEAD") and request.headers.get("X-Shoebox") != "1": abort(403)

def auth(f):
    @wraps(f)
    def w(*a, **k):
        if "uid" not in session: abort(401)
        return f(*a, **k)
    return w

def own(i):
    r = db().execute("SELECT * FROM assets WHERE id=? AND user=?", (i, session["uid"])).fetchone()
    return r or abort(404)

@app.get("/")
def index(): return send_file("static/index.html")

@app.post("/api/<any(login,register):mode>")
def login(mode):
    j = request.get_json()
    name, pw = j.get("name","").strip().lower(), j.get("password","")
    if mode == "register":
        first = not db().execute("SELECT 1 FROM users").fetchone()
        if not first and os.environ.get("ALLOW_SIGNUP") != "1":
            return jsonify(error="Sign-up is closed. Ask the owner to enable it."), 403
        if not name or len(pw) < 8:
            return jsonify(error="Enter a username and a password of 8+ characters."), 400
        try:
            with db(): db().execute("INSERT INTO users(name,pw) VALUES(?,?)",(name,generate_password_hash(pw)))
        except sqlite3.IntegrityError: return jsonify(error="That username is taken."), 409
    u = db().execute("SELECT * FROM users WHERE name=?", (name,)).fetchone()
    if not u or not check_password_hash(u["pw"], pw):
        time.sleep(1); return jsonify(error="Wrong username or password."), 401
    session.permanent = True; session["uid"] = u["id"]
    return jsonify(ok=True)

@app.post("/api/logout")
def logout(): session.clear(); return jsonify(ok=True)

@app.post("/api/upload")
@auth
def upload():
    f = request.files["file"]
    ext = f.filename.rsplit(".",1)[-1].lower()
    if ext not in IMG | VID: return jsonify(error="Unsupported file type."), 400
    tmp = f"{DATA}/originals/.{secrets.token_hex(8)}"
    f.save(tmp)
    h = hashlib.sha256()
    with open(tmp,"rb") as fh:
        for chunk in iter(lambda: fh.read(1<<20), b""): h.update(chunk)
    h = h.hexdigest()
    if db().execute("SELECT 1 FROM assets WHERE user=? AND hash=?",(session["uid"],h)).fetchone():
        os.remove(tmp); return jsonify(duplicate=True)
    try: taken = dt.datetime.fromtimestamp(int(request.form["modified"])/1000)
    except (KeyError, ValueError, OSError): taken = dt.datetime.now()
    if ext in IMG:
        try:
            with Image.open(tmp) as im:
                ex = im.getexif()
                raw = ex.get_ifd(0x8769).get(36867) or ex.get(306)
                try: taken = dt.datetime.strptime(raw, "%Y:%m:%d %H:%M:%S")
                except (TypeError, ValueError): pass
                im = ImageOps.exif_transpose(im).convert("RGB")
                for folder, px in (("previews",2048),("thumbs",400)):
                    im.thumbnail((px,px)); im.save(f"{DATA}/{folder}/{h}.jpg", quality=85)
        except Exception:
            os.remove(tmp); return jsonify(error="That image could not be read."), 400
    os.replace(tmp, f"{DATA}/originals/{h}.{ext}")
    with db():
        db().execute("INSERT OR IGNORE INTO assets(user,hash,name,ext,taken,size) VALUES(?,?,?,?,?,?)",
          (session["uid"],h,f.filename,ext,taken.isoformat(),os.path.getsize(f"{DATA}/originals/{h}.{ext}")))
    return jsonify(ok=True)

@app.get("/api/assets")
@auth
def assets():
    a = request.args
    sql, p = "SELECT id,name,ext,taken,fav FROM assets WHERE user=?", [session["uid"]]
    sql += " AND trashed IS NOT NULL" if a.get("view")=="trash" else " AND trashed IS NULL"
    if a.get("view")=="fav": sql += " AND fav=1"
    if a.get("album"): sql += " AND id IN (SELECT asset FROM album_assets WHERE album=?)"; p.append(a["album"])
    if a.get("q"): sql += " AND (name LIKE ? OR taken LIKE ?)"; p += [f"%{a['q']}%"]*2
    return jsonify([dict(r) for r in db().execute(sql+" ORDER BY taken DESC", p)])

@app.get("/file/<any(thumb,preview,original):kind>/<int:i>")
@auth
def file(kind, i):
    r = own(i)
    if kind=="original" or r["ext"] in VID:
        return send_file(os.path.abspath(f"{DATA}/originals/{r['hash']}.{r['ext']}"),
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
            db().execute("DELETE FROM assets WHERE id=?",(i,))
    if act=="delete" and not db().execute("SELECT 1 FROM assets WHERE hash=?",(r["hash"],)).fetchone():
        for p in (f"originals/{r['hash']}.{r['ext']}", f"thumbs/{r['hash']}.jpg", f"previews/{r['hash']}.jpg"):
            if os.path.exists(f"{DATA}/{p}"): os.remove(f"{DATA}/{p}")
    return jsonify(ok=True)

@app.route("/api/albums", methods=["GET","POST"])
@auth
def albums():
    if request.method=="POST":
        with db(): db().execute("INSERT INTO albums(user,name) VALUES(?,?)",
                                (session["uid"], request.get_json()["name"][:80]))
    return jsonify([dict(r) for r in db().execute("SELECT id,name FROM albums WHERE user=? ORDER BY name",(session["uid"],))])

@app.post("/api/albums/<int:al>/add/<int:i>")
@auth
def album_add(al, i):
    own(i)
    if not db().execute("SELECT 1 FROM albums WHERE id=? AND user=?",(al,session["uid"])).fetchone(): abort(404)
    with db(): db().execute("INSERT OR IGNORE INTO album_assets VALUES(?,?)",(al,i))
    return jsonify(ok=True)
