import base64, io, json, os, secrets, sqlite3, uuid, urllib.request, urllib.error, urllib.parse, shutil, re, hmac
from pathlib import Path
from datetime import datetime, timezone
from markupsafe import Markup
from flask import Flask, abort, redirect, render_template_string, request, session, url_for, jsonify, send_from_directory

BASE_DIR = Path(__file__).resolve().parent
DB_FILE = Path(os.environ.get("DATA_DB_PATH", str(BASE_DIR / "mohammad_studio.sqlite3"))).resolve()
PERSISTENT_DIR = DB_FILE.parent
PERSISTENT_DIR.mkdir(parents=True, exist_ok=True)

# Keep editable site content and uploaded media beside the SQLite database.
# In production DATA_DB_PATH points to /data, which is the persistent Runflare disk.
DATA_FILE = Path(os.environ.get("SITE_DATA_FILE", str(PERSISTENT_DIR / "site_data.json"))).resolve()
LEGACY_DATA_FILE = BASE_DIR / "site_data.json"
if not DATA_FILE.exists() and LEGACY_DATA_FILE.exists() and DATA_FILE != LEGACY_DATA_FILE:
    shutil.copy2(LEGACY_DATA_FILE, DATA_FILE)

def ensure_seed_sections():
    """Fill empty content sections from the bundled seed file without overwriting saved data."""
    if not LEGACY_DATA_FILE.exists() or DATA_FILE == LEGACY_DATA_FILE:
        return
    try:
        saved = json.loads(DATA_FILE.read_text(encoding="utf-8")) if DATA_FILE.exists() else {}
        seed = json.loads(LEGACY_DATA_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if not isinstance(saved, dict) or not isinstance(seed, dict):
        return
    changed = False
    for key in ("portfolio", "downloads", "awards", "projects"):
        if not saved.get(key) and isinstance(seed.get(key), list) and seed[key]:
            saved[key] = seed[key]
            changed = True
    if changed:
        try:
            DATA_FILE.write_text(json.dumps(saved, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError:
            pass

ensure_seed_sections()

app = Flask(__name__, static_folder=str(BASE_DIR), static_url_path="")
def _load_secret_key():
    env_key = (os.environ.get("FLASK_SECRET_KEY") or "").strip()
    if env_key:
        return env_key
    key_file = PERSISTENT_DIR / ".flask_secret_key"
    try:
        if key_file.exists():
            saved_key = key_file.read_text(encoding="utf-8").strip()
            if len(saved_key) >= 32:
                return saved_key
        generated_key = secrets.token_hex(32)
        key_file.write_text(generated_key, encoding="utf-8")
        return generated_key
    except OSError:
        return secrets.token_hex(32)

app.secret_key = _load_secret_key()
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.environ.get("COOKIE_SECURE", "1") == "1",
    SESSION_COOKIE_DOMAIN=None,
    SESSION_COOKIE_NAME="mohammad_studio_session_v3",
    PERMANENT_SESSION_LIFETIME=__import__("datetime").timedelta(days=365),
    MAX_CONTENT_LENGTH=25*1024*1024
)
from werkzeug.middleware.proxy_fix import ProxyFix
from flask.sessions import SecureCookieSessionInterface

app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

LEGACY_SESSION_COOKIE = "mohammad_studio_session_v2"

class ResilientSessionInterface(SecureCookieSessionInterface):
    """Never let a stale/corrupted duplicate cookie shadow a valid signed session cookie."""
    def open_session(self, app, request):
        name = self.get_cookie_name(app)
        values = []
        if hasattr(request.cookies, "getlist"):
            values = list(request.cookies.getlist(name) or [])
        if not values:
            single = request.cookies.get(name)
            if single:
                values = [single]
        if not values:
            return self.session_class()
        serializer = self.get_signing_serializer(app)
        if serializer is None:
            return self.session_class()
        for val in values:
            try:
                data = serializer.loads(val)
            except Exception:
                continue
            if isinstance(data, dict):
                return self.session_class(data)
        return self.session_class()

app.session_interface = ResilientSessionInterface()

@app.before_request
def force_https_public():
    # Public Runflare hostnames must always be HTTPS so Secure session cookies are stored.
    if request.method not in ("GET", "HEAD", "POST"):
        return None
    proto = (request.headers.get("X-Forwarded-Proto") or request.scheme or "").split(",")[0].strip().lower()
    host = request.host or ""
    bare_host = host.split(":")[0].lower()
    if proto == "http" and "." in bare_host and not bare_host.startswith("127.") and bare_host != "localhost":
        target = "https://" + host + request.full_path
        if target.endswith("?"):
            target = target[:-1]
        return redirect(target, code=302)
    return None

UPLOAD_DIR = Path(os.environ.get("MEDIA_UPLOAD_DIR", str(PERSISTENT_DIR / "uploads"))).resolve()
LEGACY_UPLOAD_DIR = BASE_DIR / "uploads"
if not UPLOAD_DIR.exists() and LEGACY_UPLOAD_DIR.exists() and UPLOAD_DIR != LEGACY_UPLOAD_DIR:
    shutil.copytree(LEGACY_UPLOAD_DIR, UPLOAD_DIR)
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
_default_generated = PERSISTENT_DIR / "generated_files"
GENERATED_DIR = Path(os.environ.get("GENERATED_FILES_DIR", str(_default_generated))).resolve()
if GENERATED_DIR == BASE_DIR or BASE_DIR in GENERATED_DIR.parents:
    # Fallback for local/default runs where data dir is the app dir.
    GENERATED_DIR = (Path(os.environ.get("TEMP") or os.environ.get("TMP") or "/tmp") / "mohammad_studio_generated").resolve()
GENERATED_DIR.mkdir(parents=True, exist_ok=True)
QR_IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif"}
QR_MEDIA_EXTENSIONS = QR_IMAGE_EXTENSIONS | {".mp4", ".webm", ".mov", ".m4v"}

def make_qr_data(value):
    import qrcode
    from qrcode.constants import ERROR_CORRECT_M
    image = qrcode.make(value, error_correction=ERROR_CORRECT_M, box_size=8, border=4)
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")
DEFAULT_DATA = {
    "contact": "https://t.me/mohammad52766",
    "projects": [],
    "portfolio": [],
    "downloads": [],
    "awards": []
}

def load_data():
    try:
        d = json.loads(DATA_FILE.read_text(encoding="utf-8"))
        if isinstance(d, dict):
            out = json.loads(json.dumps(DEFAULT_DATA))
            out.update(d)
            for key in ("projects", "portfolio", "downloads", "awards"):
                if not isinstance(out.get(key), list):
                    out[key] = []
            if not isinstance(out.get("contact"), str) or not out["contact"].startswith("https://t.me/"):
                out["contact"] = DEFAULT_DATA["contact"]
            return out
    except (OSError, ValueError):
        pass
    return json.loads(json.dumps(DEFAULT_DATA))

def db():
    c=sqlite3.connect(DB_FILE); c.row_factory=sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL")
    c.executescript("""
    CREATE TABLE IF NOT EXISTS messages(id INTEGER PRIMARY KEY AUTOINCREMENT,name TEXT NOT NULL,kind TEXT NOT NULL,message TEXT NOT NULL,created_at TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS suggestions(id INTEGER PRIMARY KEY AUTOINCREMENT,title TEXT NOT NULL,description TEXT NOT NULL,created_at TEXT NOT NULL,votes INTEGER NOT NULL DEFAULT 0);
    CREATE TABLE IF NOT EXISTS votes(suggestion_id INTEGER NOT NULL,visitor TEXT NOT NULL,PRIMARY KEY(suggestion_id,visitor));
    CREATE TABLE IF NOT EXISTS visits(day TEXT PRIMARY KEY,count INTEGER NOT NULL DEFAULT 0);
    CREATE TABLE IF NOT EXISTS shortlinks(code TEXT PRIMARY KEY,target TEXT NOT NULL,created_at TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS blog_posts(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        title TEXT NOT NULL, category TEXT NOT NULL, excerpt TEXT NOT NULL,
        content TEXT NOT NULL, status TEXT NOT NULL CHECK(status IN ('draft','published')),
        created_at TEXT NOT NULL, updated_at TEXT NOT NULL, published_at TEXT
    );
    CREATE INDEX IF NOT EXISTS idx_blog_posts_status_published
        ON blog_posts(status, published_at DESC, id DESC);
    CREATE TABLE IF NOT EXISTS ai_conversations(
        id TEXT PRIMARY KEY, owner TEXT NOT NULL, title TEXT NOT NULL,
        model TEXT NOT NULL, messages_json TEXT NOT NULL, updated_at TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_ai_conversations_owner_updated
        ON ai_conversations(owner, updated_at DESC);
    CREATE TABLE IF NOT EXISTS shares(
        code TEXT PRIMARY KEY,
        kind TEXT NOT NULL,
        title TEXT NOT NULL,
        content_text TEXT,
        filename TEXT,
        mime TEXT,
        created_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS guest_access(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        label TEXT NOT NULL,
        code TEXT NOT NULL UNIQUE,
        permissions_json TEXT NOT NULL,
        created_at TEXT NOT NULL
    );
    """)
    cols=[r[1] for r in c.execute("PRAGMA table_info(shares)").fetchall()]
    if 'original_name' not in cols:
        c.execute("ALTER TABLE shares ADD COLUMN original_name TEXT")
    gcols=[r[1] for r in c.execute("PRAGMA table_info(guest_access)").fetchall()]
    if 'active' not in gcols:
        c.execute("ALTER TABLE guest_access ADD COLUMN active INTEGER NOT NULL DEFAULT 1")
    return c

def stamp(): return datetime.now(timezone.utc).isoformat()

def ensure_blog_seed():
    now = stamp()
    seeds = [
        ("به محمد استودیو خوش آمدید", "معرفی محمد استودیو",
         "در این مطلب با هدف و بخش‌های مختلف محمد استودیو آشنا می‌شوید.",
         "محمد استودیو فضایی برای معرفی پروژه‌ها، ابزارها و تجربه‌های آموزشی است.\n\n"
         "در بخش وبلاگ و مطالب، آموزش‌ها و نوشته‌های مرتبط با فناوری، برنامه‌نویسی و ابزارهای کاربردی منتشر خواهند شد.\n\n"
         "از طریق بخش ابزارها می‌توانید QR بسازید، لینک کوتاه کنید، رمز امن تولید کنید، فایل/متن را به لینک تبدیل کنید و از دستیار هوشمند استفاده کنید."),
        ("چطور از ابزار تبدیل فایل به لینک استفاده کنیم؟", "آموزش ابزارها",
         "راهنمای سریع برای ساخت لینک اشتراک‌گذاری از متن، عکس، ویدیو یا فایل.",
         "۱) وارد بخش «ابزارهای آنلاین» شوید.\n"
         "۲) در کارت «تبدیل متن/فایل به لینک»، متن خود را بنویسید یا فایل را انتخاب کنید.\n"
         "۳) روی «ساخت لینک» بزنید.\n"
         "۴) لینک ساخته‌شده را کپی و برای دیگران بفرستید.\n\n"
         "وقتی کسی لینک را باز کند، همان متن یا فایل برایش نمایش داده می‌شود. برای فایل‌های تصویری و ویدیویی، پیش‌نمایش هم نمایش داده می‌شود."),
        ("معرفی ربات‌های محمد استودیو", "ربات‌های تلگرام",
         "مروری کوتاه روی ربات‌های تلگرامی محمد استودیو و کاربرد هرکدام.",
         "در محمد استودیو چند ربات تلگرامی برای کاربردهای سرگرمی و روزمره ساخته شده است:\n\n"
         "• بازی جنگی تفننی: برای سرگرمی و تجربه یک بازی ساده تلگرامی.\n"
         "• ربات قیمت دلار: برای مشاهده قیمت دلار.\n"
         "• ربات ساعت و زمان: ابزار کاربردی مرتبط با زمان.\n"
         "• فال حافظ: دریافت فال حافظ با فضای فارسی و دلنشین.\n"
         "• تخمین سن با هوش مصنوعی: تجربه سرگرم‌کننده تخمین سن.\n\n"
         "برای استفاده کافی است روی کارت هر ربات کلیک کنید تا در تلگرام باز شود.")
    ]
    with db() as c:
        exists = c.execute("SELECT 1 FROM blog_posts LIMIT 1").fetchone()
        if not exists:
            for title, category, excerpt, content in seeds:
                c.execute(
                    "INSERT INTO blog_posts(title,category,excerpt,content,status,created_at,updated_at,published_at) "
                    "VALUES(?,?,?,?,?,?,?,?)",
                    (title, category, excerpt, content, "published", now, now, now)
                )
        else:
            # If only the old default draft exists, publish it so blog section is not empty.
            row = c.execute("SELECT id,title,status FROM blog_posts ORDER BY id ASC LIMIT 2").fetchall()
            published = c.execute("SELECT COUNT(*) n FROM blog_posts WHERE status='published'").fetchone()["n"]
            if published == 0 and len(row) == 1 and row[0]["title"] == "به محمد استودیو خوش آمدید" and row[0]["status"] == "draft":
                c.execute("UPDATE blog_posts SET status='published', published_at=COALESCE(published_at,?), updated_at=? WHERE id=?", (now, now, row[0]["id"]))
            # Add missing seed posts (safe, no duplicates by title)
            for title, category, excerpt, content in seeds:
                has = c.execute("SELECT 1 FROM blog_posts WHERE title=?", (title,)).fetchone()
                if not has:
                    c.execute(
                        "INSERT INTO blog_posts(title,category,excerpt,content,status,created_at,updated_at,published_at) "
                        "VALUES(?,?,?,?,?,?,?,?)",
                        (title, category, excerpt, content, "published", now, now, now)
                    )

ensure_blog_seed()
def visitor():
    # Visitor identity lives in the host-only session cookie (never shared across *.runflare.cloud).
    session.permanent = True
    if not session.get("visitor_id"):
        session["visitor_id"] = secrets.token_urlsafe(32)
    return session["visitor_id"]

PERMISSION_ITEMS = (
    ("ai_chat", "دستیار هوش مصنوعی (گفتگو)", "گفتگو با مدل رایگان، تاریخچه ذخیره‌شده، پیوست PDF/تصویر و خروجی PDF و Word"),
    ("ai_image", "ساخت تصویر با هوش مصنوعی", "ساخت تصویر فقط با مدل رایگان (بدون جایگزین پولی)"),
    ("games", "بازی‌ها", "بازی‌های کوتاه داخل صفحه"),
    ("contact", "ارسال پیام", "فرم ارتباط با محمد (ارسال پیام به مدیر)"),
    ("suggestions", "پیشنهاد و رأی", "ثبت پیشنهاد و رأی‌دادن به پیشنهادها"),
    ("share", "تبدیل متن یا فایل به لینک", "ساخت لینک اشتراک‌گذاری برای متن یا فایل"),
    ("shortlinks", "کوتاه‌کردن لینک", "ساخت لینک کوتاه"),
    ("qr_upload", "QR از عکس یا ویدیو", "بارگذاری فایل روی سرور و ساخت QR از آن"),
    ("qr_decode", "خواندن تصویر QR", "خواندن محتوای تصویر QR (نیازمند پکیج تصویر روی سرور)"),
)
PERMISSION_KEYS = tuple(key for key, _, _ in PERMISSION_ITEMS)
PERMISSION_SCHEMA = 2
DEFAULT_PERMISSIONS = {
    "ai_chat": True,
    "ai_image": True,
    "games": True,
    "contact": True,
    "suggestions": True,
    "share": True,
    "shortlinks": True,
    "qr_upload": True,
    "qr_decode": False,
}
PERMISSION_LINKS = {
    "ai_chat": "/#ai", "ai_image": "/#ai", "games": "/#games",
    "contact": "/#contact", "suggestions": "/#ideas",
    "share": "/#tools", "shortlinks": "/#tools",
    "qr_upload": "/#tools", "qr_decode": "/#tools",
}

def write_permissions(perms):
    data = load_data()
    data["permissions"] = {key: bool(perms.get(key, DEFAULT_PERMISSIONS[key])) for key in PERMISSION_KEYS}
    data["permissions_version"] = PERMISSION_SCHEMA
    DATA_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

def get_permissions():
    out = dict(DEFAULT_PERMISSIONS)
    try:
        data = load_data()
        saved = data.get("permissions")
        if data.get("permissions_version") == PERMISSION_SCHEMA and isinstance(saved, dict):
            for key in PERMISSION_KEYS:
                if key in saved:
                    out[key] = bool(saved[key])
        else:
            # Migrate legacy permission sets (which disabled AI) once to the restored defaults.
            try:
                write_permissions(out)
            except OSError:
                pass
    except (OSError, ValueError):
        pass
    return out

def guest_session_info():
    gid = session.get("guest_id")
    if not gid:
        return None
    with db() as c:
        row = c.execute(
            "SELECT id,label,code,permissions_json,active,created_at FROM guest_access WHERE id=? AND active=1",
            (gid,)
        ).fetchone()
    return dict(row) if row else None

def guest_permissions():
    info = guest_session_info()
    if not info:
        return set()
    try:
        flags = json.loads(info["permissions_json"])
    except (TypeError, ValueError):
        flags = []
    if not isinstance(flags, list):
        flags = []
    return {k for k in flags if k in PERMISSION_KEYS}

def can(flag):
    if session.get("admin_ok"):
        return True
    if flag in guest_permissions():
        return True
    return bool(get_permissions().get(flag, False))

def require_flag(flag):
    def deco(fn):
        from functools import wraps
        @wraps(fn)
        def wrapper(*args, **kwargs):
            if not can(flag):
                return jsonify(error="این قابلیت توسط مدیریت فعال نشده است."), 403
            return fn(*args, **kwargs)
        return wrapper
    return deco

def csrf_token():
    tok = session.get("_csrf")
    if not tok:
        tok = secrets.token_urlsafe(24)
        session["_csrf"] = tok
    return tok

def csrf_field():
    return Markup('<input type="hidden" name="_csrf" value="%s">' % csrf_token())

@app.context_processor
def inject_csrf():
    return {"csrf_field": csrf_field}

LOGIN_FAILS = {}
LOGIN_TICKETS = {}

def normalize_digits(text):
    trans = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
    return (text or "").translate(trans).strip()

def make_login_ticket():
    import time
    now = time.time()
    for k in list(LOGIN_TICKETS.keys()):
        exp, _ = LOGIN_TICKETS[k]
        if exp < now:
            LOGIN_TICKETS.pop(k, None)
    ticket = secrets.token_urlsafe(32)
    LOGIN_TICKETS[ticket] = (now + 120, session.get("visitor_id"))
    return ticket

def login_throttled(bucket, key, limit=12, window_sec=300):
    import time
    now = time.time()
    attempts = [t for t in LOGIN_FAILS.get((bucket, key), []) if now - t < window_sec]
    LOGIN_FAILS[(bucket, key)] = attempts
    return len(attempts) >= limit

def login_failed(bucket, key):
    import time
    LOGIN_FAILS.setdefault((bucket, key), []).append(time.time())

def login_succeeded(bucket, key):
    LOGIN_FAILS.pop((bucket, key), None)

def simple_notice_page(title, text, back_href="/", back_label="بازگشت"):
    page = """<!doctype html><html lang="fa" dir="rtl"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{{ title }} | محمد استودیو</title>
<style>
body{margin:0;background:#f7f4ee;color:#1f1b16;font-family:Tahoma,sans-serif;display:grid;place-items:center;min-height:100vh;padding:20px;box-sizing:border-box}
.card{max-width:460px;background:#fdfbf7;border:1px solid #ddd7ca;border-radius:14px;padding:28px;line-height:1.9}
h1{font-size:20px;margin:0 0 10px}p{color:#5e554a;font-size:14px;margin:0 0 18px}a{display:inline-block;background:#1f1b16;color:#fdfbf7;text-decoration:none;padding:9px 16px;border-radius:8px;font-size:14px}
</style></head><body><div class="card"><h1>{{ title }}</h1><p>{{ text }}</p><a href="{{ back_href }}">{{ back_label }}</a></div></body></html>"""
    return render_template_string(page, title=title, text=text, back_href=back_href, back_label=back_label)

@app.get("/api/permissions")
def api_permissions():
    info = None if session.get("admin_ok") else guest_session_info()
    role = "admin" if session.get("admin_ok") else ("user" if info else "public")
    return jsonify(
        role=role,
        admin=bool(session.get("admin_ok")),
        guestLabel=info["label"] if info else "",
        guest=sorted(guest_permissions()),
        features={key: can(key) for key in PERMISSION_KEYS},
        csrf=csrf_token(),
    )

@app.before_request
def migrate_legacy_visitor_cookie():
    # Keep visitor_id (AI conversations) for returning visitors, verified by signature only.
    # Never migrate admin_ok or guest privileges from legacy cookies.
    vals = list(request.cookies.getlist(LEGACY_SESSION_COOKIE) or []) if hasattr(request.cookies, "getlist") else []
    if not vals and request.cookies.get(LEGACY_SESSION_COOKIE):
        vals = [request.cookies.get(LEGACY_SESSION_COOKIE)]
    if vals and not session.get("visitor_id"):
        ser = app.session_interface.get_signing_serializer(app)
        if ser is not None:
            for val in vals:
                try:
                    data = ser.loads(val)
                except Exception:
                    continue
                vid = data.get("visitor_id") if isinstance(data, dict) else None
                if isinstance(vid, str) and 8 <= len(vid) <= 128 and all(c.isalnum() or c in "-_" for c in vid):
                    session["visitor_id"] = vid
                    break
    session.permanent = True
    return None

@app.after_request
def clear_legacy_session_cookie(resp):
    # Remove the poisoned parent-domain/host-only cookie with the old name once and for all.
    if request.cookies.get(LEGACY_SESSION_COOKIE):
        resp.delete_cookie(LEGACY_SESSION_COOKIE, path="/")
        resp.delete_cookie(LEGACY_SESSION_COOKIE, path="/", domain=".runflare.cloud")
    return resp

@app.before_request
def track():
    if request.endpoint=="home" and request.method=="GET":
        with db() as c:
            day=datetime.now(timezone.utc).date().isoformat()
            c.execute("INSERT INTO visits(day,count) VALUES(?,1) ON CONFLICT(day) DO UPDATE SET count=count+1",(day,))

def same_origin_request():
    host = (request.host or "").lower().split(":")[0]
    if not host:
        return False
    for hdr in ("Origin", "Referer"):
        val = (request.headers.get(hdr) or "").strip()
        if val:
            try:
                netloc = (urllib.parse.urlsplit(val).netloc or "").lower().split(":")[0]
            except ValueError:
                return False
            if netloc and netloc != host:
                return False
    return True

@app.before_request
def protect_form_posts():
    if request.method != "POST":
        return None
    path = request.path or ""
    protected = path == "/admin" or path.startswith("/admin/") or path in ("/user/login", "/user/logout", "/guest-login")
    if protected:
        token = session.get("_csrf", "")
        sent = request.form.get("_csrf", "")
        csrf_ok = bool(token and sent and hmac.compare_digest(token, sent))
        # Origin/Referer check lets real browser logins succeed even if cookies were stale or blocked.
        if not csrf_ok and not same_origin_request():
            page = simple_notice_page(
                "درخواست از نشست دیگری ارسال شده است",
                "این فرم از یک صفحه خارجی فراخوانی شده است. لطفاً مستقیم صفحه را باز کنید و دوباره تلاش کنید.",
                back_href="/admin" if path.startswith("/admin") else "/",
                back_label="رفتن به صفحه ورود"
            )
            return page, 403
    return None

@app.after_request
def private_no_store(resp):
    path = request.path or ""
    if path.startswith("/admin") or path.startswith("/user") or path == "/guest-login":
        resp.headers["Cache-Control"] = "no-store"
        resp.headers["X-Robots-Tag"] = "noindex, nofollow"
    return resp

@app.get("/")
def home():
    resp = app.send_static_file("index.html")
    resp.headers["Cache-Control"] = "no-cache"
    return resp
@app.get("/api/site")
def site():
    resp = jsonify(load_data())
    resp.headers["Cache-Control"] = "no-store"
    return resp

@app.get("/api/blog")
def blog_list():
    with db() as c:
        rows = c.execute(
            "SELECT id,title,category,excerpt,published_at FROM blog_posts "
            "WHERE status='published' ORDER BY published_at DESC,id DESC"
        ).fetchall()
    return jsonify(posts=[dict(row) for row in rows])

@app.get("/blog/<int:post_id>")
def blog_article(post_id):
    with db() as c:
        row = c.execute(
            "SELECT id,title,category,excerpt,content,published_at FROM blog_posts "
            "WHERE id=? AND status='published'", (post_id,)
        ).fetchone()
    if not row:
        abort(404)
    article = dict(row)
    page = """<!doctype html><html lang="fa" dir="rtl"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{{ article.title }} | محمد استودیو</title>
<link rel="preconnect" href="https://fonts.googleapis.com"><link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Vazirmatn:wght@400;500;600&display=swap" rel="stylesheet">
<style>
:root{--paper:#f7f4ee;--surface:#fdfbf7;--ink:#1f1b16;--soft:#5e554a;--muted:#7b7266;--line:#ddd7ca;--accent:#95462c}
*{box-sizing:border-box}body{margin:0;background:var(--paper);color:var(--ink);font-family:Vazirmatn,Tahoma,sans-serif;font-size:16px;line-height:1.9}
main{max-width:760px;margin:0 auto;padding:32px 24px 64px}
.back{font-size:13px;color:var(--soft);text-decoration:none}.back:hover{color:var(--accent)}
article{margin-top:20px;background:var(--surface);border:1px solid var(--line);border-radius:12px;padding:clamp(20px,4vw,44px)}
.tag{font-size:12px;color:var(--muted)}h1{font-size:28px;line-height:1.45;font-weight:500;margin:10px 0 16px}
.excerpt{color:var(--soft);font-size:16px;margin:0 0 20px;padding-bottom:20px;border-bottom:1px solid var(--line)}
.content{white-space:pre-wrap;overflow-wrap:anywhere;font-size:15px;color:var(--ink)}
</style></head><body><main><a class="back" href="/#blog">بازگشت به وبلاگ</a><article>
<div class="tag">{{ article.category }}</div><h1>{{ article.title }}</h1>
<p class="excerpt">{{ article.excerpt }}</p>
<div class="content">{{ article.content }}</div>
</article></main></body></html>"""
    return render_template_string(page, article=article)

@app.get("/api/ai/conversations")
@require_flag("ai_chat")
def ai_list_conversations():
    owner = visitor()
    with db() as c:
        rows = c.execute(
            "SELECT id,title,model,messages_json,updated_at FROM ai_conversations WHERE owner=? ORDER BY updated_at DESC LIMIT 30",
            (owner,)
        ).fetchall()
    result = []
    for row in rows:
        try:
            messages = json.loads(row["messages_json"])
            if not isinstance(messages, list):
                messages = []
        except (TypeError, ValueError):
            messages = []
        result.append({
            "id": row["id"], "title": row["title"], "model": row["model"],
            "messages": messages, "updatedAt": row["updated_at"]
        })
    return jsonify(conversations=result)

@app.put("/api/ai/conversations/<conversation_id>")
@require_flag("ai_chat")
def ai_save_conversation(conversation_id):
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,80}", conversation_id):
        return jsonify(error="شناسه گفتگو معتبر نیست."), 400
    body = request.get_json(silent=True) or {}
    title = str(body.get("title") or "گفتگوی جدید").strip()[:60] or "گفتگوی جدید"
    model = str(body.get("model") or "openrouter/free").strip()
    if model != "openrouter/free" and (not model.endswith(":free") or len(model) > 200):
        return jsonify(error="فقط مدل‌های رایگان قابل ذخیره هستند."), 400
    messages = body.get("messages")
    if not isinstance(messages, list) or len(messages) > 40:
        return jsonify(error="ساختار تاریخچه گفتگو معتبر نیست."), 400
    safe_messages = []
    for item in messages:
        if not isinstance(item, dict) or item.get("role") not in ("user", "assistant"):
            return jsonify(error="ساختار پیام گفتگو معتبر نیست."), 400
        content = item.get("content")
        if not isinstance(content, str) or len(content) > 6000:
            return jsonify(error="متن یکی از پیام‌ها معتبر نیست."), 400
        safe_messages.append({"role": item["role"], "content": content})
    owner = visitor()
    updated = stamp()
    with db() as c:
        existing = c.execute("SELECT owner FROM ai_conversations WHERE id=?", (conversation_id,)).fetchone()
        if existing and existing["owner"] != owner:
            return jsonify(error="به این گفتگو دسترسی نداری."), 404
        c.execute(
            """INSERT INTO ai_conversations(id,owner,title,model,messages_json,updated_at)
               VALUES(?,?,?,?,?,?)
               ON CONFLICT(id) DO UPDATE SET title=excluded.title,model=excluded.model,
               messages_json=excluded.messages_json,updated_at=excluded.updated_at
               WHERE ai_conversations.owner=excluded.owner""",
            (conversation_id, owner, title, model, json.dumps(safe_messages, ensure_ascii=False), updated)
        )
        c.execute(
            """DELETE FROM ai_conversations WHERE owner=? AND id NOT IN
               (SELECT id FROM ai_conversations WHERE owner=? ORDER BY updated_at DESC LIMIT 30)""",
            (owner, owner)
        )
    return jsonify(ok=True, updatedAt=updated)

@app.delete("/api/ai/conversations/<conversation_id>")
@require_flag("ai_chat")
def ai_delete_conversation(conversation_id):
    owner = visitor()
    with db() as c:
        cur = c.execute("DELETE FROM ai_conversations WHERE id=? AND owner=?", (conversation_id, owner))
    if not cur.rowcount:
        return jsonify(error="گفتگو پیدا نشد."), 404
    return jsonify(ok=True)

@app.get("/api/ai/models")
@require_flag("ai_chat")
def ai_models():
    """Return only free OpenRouter models; never expose the API key."""
    models = [{"id": "openrouter/free", "name": "انتخاب خودکار مدل رایگان"}]
    req = urllib.request.Request(
        "https://openrouter.ai/api/v1/models",
        headers={"HTTP-Referer": "https://mohammmad-we0-mohammmad.runflare.cloud", "X-Title": "Mohammad Studio"},
        method="GET"
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as response:
            result = json.loads(response.read().decode("utf-8"))
        for item in result.get("data", []):
            if not isinstance(item, dict):
                continue
            model_id = item.get("id")
            pricing = item.get("pricing") or {}
            try:
                free = float(pricing.get("prompt", -1)) == 0 and float(pricing.get("completion", -1)) == 0
            except (TypeError, ValueError):
                free = False
            if isinstance(model_id, str) and model_id.endswith(":free") and free:
                modalities = (item.get("architecture") or {}).get("input_modalities") or []
                models.append({"id": model_id, "name": str(item.get("name") or model_id), "vision": "image" in modalities})
        # Keep the selector compact and deterministic.
        models = models[:101]
    except (urllib.error.URLError, TimeoutError, ValueError):
        app.logger.exception("Could not load OpenRouter model catalog")
    return jsonify(models=models, source="openrouter")


@app.post("/api/ai/chat")
@require_flag("ai_chat")
def ai_chat():
    api_key = os.environ.get("OPENROUTER_API_KEY", "").strip()
    if not api_key:
        return jsonify(error="دستیار هوشمند هنوز به OpenRouter متصل نشده است. مدیر سایت باید OPENROUTER_API_KEY را در تنظیمات محیطی سرور ثبت کند."), 503

    body = request.get_json(silent=True) or {}
    selected_model = str(body.get("model") or "openrouter/free").strip()
    if selected_model != "openrouter/free" and (not selected_model.endswith(":free") or len(selected_model) > 200):
        return jsonify(error="فقط مدل‌های رایگان فهرست‌شده قابل انتخاب هستند."), 400
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        return jsonify(error="پیام خود را وارد کن."), 400
    if len(messages) > 20:
        messages = messages[-20:]

    attachment = body.get("attachment")
    attachment_context = None
    image_part = None
    if attachment:
        if not isinstance(attachment, dict):
            return jsonify(error="فایل پیوست معتبر نیست."), 400
        filename = str(attachment.get("name") or "file").strip()[:120]
        mime = str(attachment.get("type") or "").lower()
        data_url = attachment.get("data")
        if not isinstance(data_url, str) or "," not in data_url or len(data_url) > 14 * 1024 * 1024:
            return jsonify(error="حجم یا محتوای فایل معتبر نیست؛ حداکثر حجم فایل ۱۰ مگابایت است."), 400
        try:
            encoded = data_url.split(",", 1)[1]
            raw_file = base64.b64decode(encoded, validate=True)
        except (ValueError, TypeError):
            return jsonify(error="خواندن فایل پیوست ممکن نشد."), 400
        if len(raw_file) > 10 * 1024 * 1024:
            return jsonify(error="حجم فایل بیشتر از ۱۰ مگابایت است."), 413
        if mime == "application/pdf" or filename.lower().endswith(".pdf"):
            try:
                from pypdf import PdfReader
                reader = PdfReader(io.BytesIO(raw_file))
                extracted = "\n".join((page.extract_text() or "") for page in reader.pages[:30])
                extracted = extracted.strip()
                if not extracted:
                    return jsonify(error="از این PDF متنی استخراج نشد؛ احتمالاً اسکن تصویری است. لطفاً نسخه متنی یا تصویر صفحه را ارسال کن."), 422
                attachment_context = "محتوای استخراج‌شده از فایل PDF با نام " + filename + ":\n" + extracted[:18000]
            except Exception:
                app.logger.exception("PDF text extraction failed")
                return jsonify(error="خواندن PDF ممکن نشد. فایل سالم و غیررمزگذاری‌شده‌ای ارسال کن."), 422
        elif mime in ("image/png", "image/jpeg", "image/webp", "image/gif"):
            if not data_url.startswith("data:" + mime + ";base64,"):
                return jsonify(error="فرمت تصویر معتبر نیست."), 400
            image_part = {"type": "image_url", "image_url": {"url": data_url}}
        else:
            return jsonify(error="فعلاً فقط فایل PDF و تصویر PNG/JPG/WEBP/GIF پشتیبانی می‌شود."), 400

    safe_messages = []
    total_chars = 0
    for item in messages:
        if not isinstance(item, dict):
            continue
        role = item.get("role")
        text = item.get("content")
        if role not in ("user", "assistant") or not isinstance(text, str):
            continue
        text = text.strip()
        if not text:
            continue
        if len(text) > 6000:
            return jsonify(error="هر پیام حداکثر می‌تواند ۶۰۰۰ نویسه باشد."), 400
        total_chars += len(text)
        safe_messages.append({"role": role, "content": text})
    if not safe_messages or safe_messages[-1]["role"] != "user":
        return jsonify(error="آخرین پیام باید پیام شما باشد."), 400
    if total_chars > 18000:
        return jsonify(error="گفتگو بیش از حد طولانی است. یک گفتگوی جدید شروع کن."), 400
    if attachment_context:
        safe_messages[-1]["content"] += "\n\n" + attachment_context
    if image_part:
        safe_messages[-1]["content"] = [
            {"type": "text", "text": safe_messages[-1]["content"]},
            image_part
        ]

    payload = {
        "model": selected_model,
        "messages": [
            {
                "role": "system",
                "content": (
                    "تو دستیار هوش مصنوعی رسمی محمد استودیو هستی. به زبان فارسی روان، محترمانه، دقیق و کاربردی پاسخ بده؛ "
                    "اگر کاربر به زبان دیگری نوشت، به همان زبان پاسخ بده. اگر پاسخ را نمی‌دانی، صادقانه بگو. "
                    "برای موضوعات فنی مراحل را روشن و ایمن توضیح بده. اطلاعات یا دسترسی‌ای را که نداری ادعا نکن. "
                    "اگر فایلی پیوست شده، محتوای آن را با دقت بررسی کن و فقط بر اساس محتوای قابل مشاهده یا استخراج‌شده پاسخ بده. "
                    "اگر کاربر ساخت فایل Word یا DOCX خواست، محتوای کامل و آماده سند را تولید کن؛ هرگز نگو امکان ساخت فایل نداری و از کاربر نخواه خودش متن را در Word کپی کند."
                )
            },
            *safe_messages
        ],
        "max_tokens": 3000
    }
    req = urllib.request.Request(
        "https://openrouter.ai/api/v1/chat/completions",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Authorization": "Bearer " + api_key,
            "Content-Type": "application/json",
            "HTTP-Referer": "https://mohammmad-we0-mohammmad.runflare.cloud",
            "X-Title": "Mohammad Studio"
        },
        method="POST"
    )
    try:
        with urllib.request.urlopen(req, timeout=50) as response:
            result = json.loads(response.read().decode("utf-8"))
        choices = result.get("choices") or []
        message = choices[0].get("message", {}) if choices else {}
        answer = message.get("content", "")
        if isinstance(answer, list):
            answer = "".join(
                part.get("text", "") for part in answer
                if isinstance(part, dict) and part.get("type") == "text"
            )
        if not isinstance(answer, str) or not answer.strip():
            app.logger.error("OpenRouter returned no text; response id=%s", result.get("id"))
            return jsonify(error="پاسخ قابل‌نمایشی از سرویس هوش مصنوعی دریافت نشد. دوباره تلاش کن."), 502
        answer = answer.strip()
        latest_prompt = safe_messages[-1]["content"]
        wants_docx = bool(re.search(
            r"(?:فایل\s*(?:word|ورد|docx)|(?:word|ورد|docx)\s*(?:بساز|تهیه|آماده|تبدیل)|به\s*صورت\s*فایل\s*(?:word|ورد)|سند\s*word)",
            latest_prompt,
            re.IGNORECASE
        ))
        file_info = None
        if wants_docx:
            try:
                from docx import Document
                from docx.shared import Pt
                from docx.oxml import OxmlElement
                from docx.oxml.ns import qn

                title = "سند محمد استودیو"
                title_match = re.search(r"موضوع[\s:«\"]+([^»\"\n]{3,100})", latest_prompt)
                if title_match:
                    title = title_match.group(1).strip()
                token = uuid.uuid4().hex
                output_path = GENERATED_DIR / (token + ".docx")
                now = datetime.now(timezone.utc).timestamp()
                for old_file in GENERATED_DIR.glob("*.docx"):
                    try:
                        if now - old_file.stat().st_mtime > 86400:
                            old_file.unlink(missing_ok=True)
                    except OSError:
                        pass

                document = Document()
                document.add_heading(title, 0)
                for line in answer.splitlines():
                    clean_line = line.strip()
                    if not clean_line:
                        continue
                    if clean_line.startswith("# "):
                        paragraph = document.add_heading(clean_line[2:], level=1)
                    elif clean_line.startswith("## "):
                        paragraph = document.add_heading(clean_line[3:], level=2)
                    elif clean_line.startswith(("- ", "* ")):
                        paragraph = document.add_paragraph(clean_line[2:], style="List Bullet")
                    else:
                        paragraph = document.add_paragraph(clean_line)
                    paragraph.alignment = 2
                    p_pr = paragraph._p.get_or_add_pPr()
                    bidi = OxmlElement("w:bidi")
                    bidi.set(qn("w:val"), "1")
                    p_pr.append(bidi)
                    for run in paragraph.runs:
                        run.font.name = "Tahoma"
                        run.font.size = Pt(11)
                        r_pr = run._element.get_or_add_rPr()
                        rtl = OxmlElement("w:rtl")
                        rtl.set(qn("w:val"), "1")
                        r_pr.append(rtl)
                document.save(str(output_path))
                file_info = {
                    "format": "docx",
                    "filename": title + ".docx",
                    "url": url_for("ai_download_file", token=token, extension="docx")
                }
            except Exception:
                app.logger.exception("Automatic DOCX generation failed")
                return jsonify(error="متن آماده شد، اما ساخت فایل Word ناموفق بود. مدیر سایت باید نصب python-docx را بررسی کند."), 500
        return jsonify(reply=answer, file=file_info)
    except urllib.error.HTTPError as error:
        detail = error.read().decode("utf-8", "replace")
        app.logger.error("OpenRouter API HTTP error %s: %s", error.code, detail[:1200])
        if error.code == 401:
            return jsonify(error="کلید اتصال OpenRouter معتبر نیست. مدیر سایت باید تنظیمات API را بررسی کند."), 502
        if error.code == 402:
            return jsonify(error="مدل انتخاب‌شده رایگان نیست یا اعتبار حساب کافی نیست. مدل رایگان را بررسی کن."), 502
        if error.code == 429:
            return jsonify(error="محدودیت درخواست مدل رایگان فعال شده است. کمی بعد دوباره تلاش کن."), 429
        return jsonify(error="ارتباط با OpenRouter ناموفق بود. تنظیمات سرویس را بررسی کن."), 502
    except (urllib.error.URLError, TimeoutError):
        app.logger.exception("OpenRouter connection failed")
        return jsonify(error="اتصال به سرویس هوش مصنوعی برقرار نشد. کمی بعد دوباره تلاش کن."), 504
    except (ValueError, KeyError, TypeError):
        app.logger.exception("OpenRouter response parsing failed")
        return jsonify(error="پاسخ سرویس هوش مصنوعی قابل پردازش نبود."), 502


@app.get("/api/ai/download/<token>.<extension>")
def ai_download_file(token, extension):
    if not token.isalnum() or extension != "docx":
        abort(404)
    filename = token + ".docx"
    path = GENERATED_DIR / filename
    if not path.is_file():
        abort(404)
    try:
        if datetime.now(timezone.utc).timestamp() - path.stat().st_mtime > 86400:
            path.unlink(missing_ok=True)
            abort(404)
    except OSError:
        abort(404)
    return send_from_directory(GENERATED_DIR, filename, as_attachment=True, download_name="Mohammad-Studio.docx")


@app.post("/api/ai/image")
@require_flag("ai_image")
def ai_generate_image():
    """Generate images only with the explicitly free OpenRouter image model."""
    api_key = os.environ.get("OPENROUTER_API_KEY", "").strip()
    if not api_key:
        return jsonify(error="کلید OpenRouter روی سرور تنظیم نشده است."), 503
    body = request.get_json(silent=True) or {}
    prompt = str(body.get("prompt") or "").strip()
    if len(prompt) < 3:
        return jsonify(error="توضیح تصویر را کامل وارد کن."), 400
    if len(prompt) > 1800:
        return jsonify(error="توضیح تصویر حداکثر ۱۸۰۰ نویسه باشد."), 400

    # Never fall back to a paid model. This free endpoint may be withdrawn by its provider.
    payload = {
        "model": "recraft/recraft-v4.1-flash-v2:free",
        "prompt": prompt
    }
    headers = {
        "Authorization": "Bearer " + api_key,
        "Content-Type": "application/json",
        "HTTP-Referer": "https://mohammmad-zcq-mohammmad.runflare.cloud",
        "X-Title": "Mohammad Studio"
    }
    last_error = None
    for endpoint in ("https://openrouter.ai/api/v1/images/generations", "https://openrouter.ai/api/v1/images"):
        req = urllib.request.Request(
            endpoint,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers=headers,
            method="POST"
        )
        try:
            with urllib.request.urlopen(req, timeout=100) as response:
                result = json.loads(response.read().decode("utf-8"))
            items = result.get("data") or []
            image = items[0] if items else {}
            encoded = image.get("b64_json")
            if encoded:
                media_type = image.get("media_type") or "image/png"
                return jsonify(image="data:" + media_type + ";base64," + encoded, model=payload["model"])
            image_url = image.get("url")
            if image_url and str(image_url).startswith("https://"):
                return jsonify(image=image_url, model=payload["model"])
            nested = image.get("image_url") if isinstance(image.get("image_url"), dict) else None
            if nested and str(nested.get("url", "")).startswith(("https://", "data:image/")):
                return jsonify(image=nested.get("url"), model=payload["model"])
            return jsonify(error="مدل رایگان تصویر خروجی قابل‌نمایشی برنگرداند."), 502
        except urllib.error.HTTPError as error:
            detail = error.read().decode("utf-8", "replace")
            app.logger.error("OpenRouter free image API HTTP error %s (%s): %s", error.code, endpoint, detail[:1000])
            last_error = error
            # Try the alternate endpoint only for path/compatibility errors.
            if error.code in (404, 405):
                continue
            if error.code == 402:
                return jsonify(error="این مدل رایگان دیگر در دسترس نیست یا ارائه‌دهنده برای آن هزینه می‌خواهد؛ هیچ مدل پولی جایگزین نشد."), 402
            if error.code == 429:
                return jsonify(error="محدودیت مدل رایگان تصویر فعال شده است. بعداً دوباره تلاش کن."), 429
            return jsonify(error="مدل رایگان تصویر فعلاً پاسخ نمی‌دهد؛ هیچ هزینه‌ای برای مدل پولی انجام نشد."), 502
        except (urllib.error.URLError, TimeoutError, ValueError):
            app.logger.exception("Free image generation failed (%s)", endpoint)
            return jsonify(error="ارتباط با مدل رایگان تصویر برقرار نشد."), 504
    if last_error is not None:
        return jsonify(error="مدل رایگان تصویر فعلاً پاسخ نمی‌دهد؛ هیچ هزینه‌ای برای مدل پولی انجام نشد."), 502
    return jsonify(error="ارتباط با مدل رایگان تصویر برقرار نشد."), 504

@app.get("/api/stats")
def stats():
    d = load_data()
    with db() as c:
        visits = c.execute("SELECT COALESCE(SUM(count),0) n FROM visits").fetchone()["n"]
        suggestions = c.execute("SELECT COUNT(*) n FROM suggestions").fetchone()["n"]
        messages = c.execute("SELECT COUNT(*) n FROM messages").fetchone()["n"]
        blog_posts = c.execute("SELECT COUNT(*) n FROM blog_posts WHERE status='published'").fetchone()["n"]
    downloads = [x for x in d.get("downloads", []) if isinstance(x, dict) and str(x.get("url", "")).strip()]
    return jsonify(
        bots=len(d.get("projects", [])),
        projects=len(d.get("portfolio", [])),
        visits=visits,
        suggestions=suggestions,
        messages=messages,
        blogPosts=blog_posts,
        downloads=len(downloads)
    )

STATUS_OVERRIDES = {
    "active": ("online", "فعال", "وضعیت این ربات توسط مدیریت تأیید شده است."),
    "down": ("offline", "در دسترس نیست", "این سرویس فعلاً توسط مدیریت غیرفعال اعلام شده است."),
    "maintenance": ("maintenance", "در حال بروزرسانی", "کار بروزرسانی روی این ربات در جریان است."),
}

@app.get("/api/status")
def status():
    items = []
    for p in load_data().get("projects", []):
        name = str(p.get("title") or "ربات").strip() or "ربات"
        url = str(p.get("url") or "").strip()
        override = str(p.get("status") or "auto").strip()
        if override in STATUS_OVERRIDES:
            state, label, note = STATUS_OVERRIDES[override]
            items.append({"name": name, "url": url, "status": state, "label": label, "note": note, "source": "admin"})
            continue
        row = {"name": name, "url": url, "status": "registered", "label": "لینک ثبت‌شده", "note": "لینک ربات در سایت ثبت است؛ بررسی زنده از سمت سرور در این شبکه ممکن نشد.", "source": "record"}
        if url.startswith(("https://", "http://")):
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "MohammadStudioStatus/1.0"}, method="GET")
                with urllib.request.urlopen(req, timeout=4) as resp:
                    code = getattr(resp, "status", 200)
                if 200 <= int(code) < 400:
                    row.update({"status": "online", "label": "فعال", "note": "لینک ربات در حال حاضر پاسخ می‌دهد.", "source": "check"})
                else:
                    row.update({"status": "offline", "label": "پاسخ ناموفق", "note": f"سرور پاسخ {code} برگرداند.", "source": "check"})
            except urllib.error.HTTPError as exc:
                if exc.code in (404, 410):
                    row.update({"status": "offline", "label": "لینک یافت نشد", "note": "آدرس ثبت‌شده ارتباطی به ربات ندارد.", "source": "check"})
            except Exception:
                pass
        items.append(row)
    return jsonify(items)

@app.post("/api/contact")
@require_flag("contact")
def contact():
    b=request.get_json(silent=True) or request.form
    name=str(b.get("name","")).strip()[:80]; kind=str(b.get("kind","پیام")).strip()[:40]; msg=str(b.get("message","")).strip()[:3000]
    if len(name)<2 or len(msg)<3: return jsonify(error="نام و متن پیام را کامل وارد کن."),400
    with db() as c: c.execute("INSERT INTO messages(name,kind,message,created_at) VALUES(?,?,?,?)",(name,kind,msg,stamp()))
    return jsonify(ok=True,message="پیام با موفقیت ذخیره شد.")

@app.route("/api/suggestions",methods=["GET","POST"])
def suggestions():
    if request.method=="POST" and not can("suggestions"):
        return jsonify(error="این قابلیت توسط مدیریت فعال نشده است."),403
    if request.method=="POST":
        b=request.get_json(silent=True) or request.form
        title=str(b.get("title","")).strip()[:100]; desc=str(b.get("description","")).strip()[:1000]
        if len(title)<3: return jsonify(error="عنوان پیشنهاد باید حداقل ۳ نویسه باشد."),400
        with db() as c: c.execute("INSERT INTO suggestions(title,description,created_at) VALUES(?,?,?)",(title,desc,stamp()))
        return jsonify(ok=True,message="پیشنهاد ثبت شد.")
    with db() as c: rows=c.execute("SELECT id,title,description,created_at,votes FROM suggestions ORDER BY votes DESC,id DESC LIMIT 100").fetchall()
    return jsonify([dict(x) for x in rows])

@app.post("/api/suggestions/<int:item_id>/vote")
@require_flag("suggestions")
def vote(item_id):
    with db() as c:
        if not c.execute("SELECT 1 FROM suggestions WHERE id=?",(item_id,)).fetchone(): return jsonify(error="پیشنهاد پیدا نشد."),404
        try: c.execute("INSERT INTO votes(suggestion_id,visitor) VALUES(?,?)",(item_id,visitor()))
        except sqlite3.IntegrityError: return jsonify(error="قبلاً به این پیشنهاد رأی داده‌ای."),409
        c.execute("UPDATE suggestions SET votes=votes+1 WHERE id=?",(item_id,))
    return jsonify(ok=True)

@app.post("/api/shorten")
@require_flag("shortlinks")
def shorten():
    b=request.get_json(silent=True) or {}; target=str(b.get("url","")).strip()
    if not (target.startswith("https://") or target.startswith("http://")): return jsonify(error="لینک معتبر با http یا https وارد کن."),400
    code=secrets.token_urlsafe(6).replace("-","").replace("_","")[:8]
    with db() as c: c.execute("INSERT INTO shortlinks(code,target,created_at) VALUES(?,?,?)",(code,target,stamp()))
    return jsonify(url=request.host_url.rstrip("/")+"/s/"+code)
@app.get("/s/<code>")
def shortlink(code):
    with db() as c: row=c.execute("SELECT target FROM shortlinks WHERE code=?",(code,)).fetchone()
    if not row: abort(404)
    return redirect(row["target"],code=302)


@app.post("/api/qr/generate")
def qr_generate():
    body = request.get_json(silent=True) or {}
    value = str(body.get("text", "")).strip()
    if not value:
        return jsonify(error="متن یا لینک را وارد کن."), 400
    if len(value.encode("utf-8")) > 2800:
        return jsonify(error="متن برای ساخت QR بیش از حد طولانی است."), 400
    try:
        return jsonify(qr=make_qr_data(value), content=value)
    except Exception:
        app.logger.exception("QR generation failed")
        return jsonify(error="ساخت QR انجام نشد؛ متن کوتاه‌تری امتحان کن."), 500

@app.post("/api/qr/upload")
@require_flag("qr_upload")
def qr_upload():
    uploaded = request.files.get("file")
    if not uploaded or not uploaded.filename:
        return jsonify(error="ابتدا یک عکس یا ویدیو انتخاب کن."), 400
    extension = Path(uploaded.filename).suffix.lower()
    if extension not in QR_MEDIA_EXTENSIONS:
        return jsonify(error="فرمت فایل پشتیبانی نمی‌شود. عکس PNG/JPG/WEBP/GIF یا ویدیوی MP4/WEBM/MOV انتخاب کن."), 400
    filename = uuid.uuid4().hex + extension
    destination = UPLOAD_DIR / filename
    uploaded.save(destination)
    public_url = request.url_root.rstrip("/") + url_for("uploaded_media", filename=filename)
    try:
        qr = make_qr_data(public_url)
    except Exception:
        destination.unlink(missing_ok=True)
        app.logger.exception("QR generation for uploaded media failed")
        return jsonify(error="فایل ذخیره شد اما ساخت QR ناموفق بود."), 500
    return jsonify(url=public_url, qr=qr, filename=filename)

@app.get("/media/<path:filename>")
def uploaded_media(filename):
    return send_from_directory(UPLOAD_DIR, filename, as_attachment=False, conditional=True)

@app.post("/api/qr/decode")
@require_flag("qr_decode")
def qr_decode():
    uploaded = request.files.get("file")
    if not uploaded or not uploaded.filename:
        return jsonify(error="تصویر حاوی QR را انتخاب کن."), 400
    extension = Path(uploaded.filename).suffix.lower()
    if extension not in QR_IMAGE_EXTENSIONS:
        return jsonify(error="برای خواندن QR فقط تصویر PNG/JPG/WEBP/BMP/GIF بفرست."), 400
    try:
        import cv2
        import numpy as np
    except Exception:
        return jsonify(error="خواندن QR روی این سرور فعال نیست (پکیج پردازش تصویر نصب نشده)."), 503
    try:
        raw = uploaded.read()
        if not raw:
            return jsonify(error="فایل تصویر خالی بود."), 400
        image = cv2.imdecode(np.frombuffer(raw, dtype=np.uint8), cv2.IMREAD_COLOR)
        if image is None:
            return jsonify(error="تصویر قابل خواندن نبود."), 400
        detector = cv2.QRCodeDetector()
        decoded = []
        multi = detector.detectAndDecodeMulti(image)
        if multi and multi[0]:
            decoded = [item for item in multi[1] if item]
        if not decoded:
            value, points, _ = detector.detectAndDecode(image)
            if value:
                decoded = [value]
        if not decoded:
            return jsonify(error="هیچ QR معتبری در این تصویر پیدا نشد."), 422
        return jsonify(contents=decoded, content=decoded[0], count=len(decoded))
    except Exception:
        app.logger.exception("QR decoding failed")
        return jsonify(error="خواندن QR در این لحظه ممکن نشد."), 500

@app.post("/api/share/create")
@require_flag("share")
def share_create():
    text = str(request.form.get("text", "")).strip()
    uploaded = request.files.get("file")
    title = str(request.form.get("title", "")).strip()[:120] or "اشتراک‌گذاری محمد استودیو"
    if not text and (not uploaded or not uploaded.filename):
        return jsonify(error="یک متن بنویس یا یک فایل انتخاب کن."), 400
    if len(text) > 20000:
        return jsonify(error="متن خیلی طولانی است (حداکثر ۲۰۰۰۰ نویسه)."), 400
    code = secrets.token_urlsafe(8).replace("-", "").replace("_", "")[:10]
    filename = mime = kind = original_name = None
    content_text = text if text else None
    if uploaded and uploaded.filename:
        original_name = Path(uploaded.filename).name[:120]
        extension = Path(original_name).suffix.lower()
        if not extension or len(extension) > 15 or not re.fullmatch(r"\.[a-z0-9]+", extension):
            extension = ".bin"
        stored = "share_" + uuid.uuid4().hex + extension
        dest = UPLOAD_DIR / stored
        uploaded.save(dest)
        filename = stored
        mime = (uploaded.mimetype or "application/octet-stream")[:120]
        if mime.startswith("image/") or extension in {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}:
            kind = "image"
        elif mime.startswith("video/") or extension in {".mp4", ".webm", ".mov", ".m4v"}:
            kind = "video"
        elif mime.startswith("audio/") or extension in {".mp3", ".wav", ".ogg", ".m4a"}:
            kind = "audio"
        elif mime == "application/pdf" or extension == ".pdf":
            kind = "pdf"
        elif mime.startswith("text/") or extension in {".txt", ".md", ".csv", ".json", ".xml"}:
            kind = "textfile"
        else:
            kind = "file"
    else:
        kind = "text"
        if not title or title == "اشتراک‌گذاری محمد استودیو":
            title = (text[:40] + ("..." if len(text) > 40 else "")) or title
    with db() as c:
        c.execute(
            "INSERT INTO shares(code,kind,title,content_text,filename,mime,created_at,original_name) VALUES(?,?,?,?,?,?,?,?)",
            (code, kind, title, content_text, filename, mime, stamp(), original_name)
        )
    proto = request.headers.get("X-Forwarded-Proto") or ("https" if request.host.endswith((".runflare.cloud", ".runflare.run")) else request.scheme)
    share_url = proto.split(",")[0].strip() + "://" + request.host + "/view/" + code
    return jsonify(url=share_url, code=code, view=share_url)


@app.get("/view/<code>")
def share_view(code):
    if not re.fullmatch(r"[A-Za-z0-9_-]{6,40}", code or ""):
        abort(404)
    with db() as c:
        row = c.execute("SELECT * FROM shares WHERE code=?", (code,)).fetchone()
    if not row:
        abort(404)
    item = dict(row)
    media_url = url_for("uploaded_media", filename=item["filename"]) if item.get("filename") else None
    page = """<!doctype html><html lang="fa" dir="rtl"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{{ item.title }} | محمد استودیو</title>
<link rel="preconnect" href="https://fonts.googleapis.com"><link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Vazirmatn:wght@400;500;600&display=swap" rel="stylesheet">
<style>
:root{--paper:#f7f4ee;--surface:#fdfbf7;--ink:#1f1b16;--soft:#5e554a;--muted:#7b7266;--line:#ddd7ca;--accent:#95462c}
*{box-sizing:border-box}body{margin:0;background:var(--paper);color:var(--ink);font-family:Vazirmatn,Tahoma,sans-serif;line-height:1.9}
main{max-width:860px;margin:0 auto;padding:32px 24px 64px}
.card{background:var(--surface);border:1px solid var(--line);border-radius:12px;padding:22px;margin-top:16px}
a{color:var(--accent);text-decoration:none}a:hover{text-decoration:underline}
.back{font-size:13px;color:var(--soft)}.muted{color:var(--muted);font-size:12px}
h1{font-size:24px;font-weight:500;margin:0 0 4px;line-height:1.45}
.textbox{white-space:pre-wrap;overflow-wrap:anywhere;background:var(--paper);border:1px solid var(--line);border-radius:10px;padding:16px;font-size:14px}
.btn{display:inline-block;background:var(--ink);color:#fdfbf7;padding:9px 16px;border-radius:8px;text-decoration:none;font-size:13px;font-weight:500;margin-top:10px}
.btn:hover{background:#332d26;text-decoration:none}
img,video{max-width:100%;border-radius:10px;border:1px solid var(--line);background:#fff}
pre{white-space:pre-wrap;overflow-wrap:anywhere;background:var(--paper);padding:14px;border:1px solid var(--line);border-radius:10px;font-size:13px}
</style></head><body><main>
<a class="back" href="/">بازگشت به محمد استودیو</a>
<div class="card">
  <p class="muted">محتوای اشتراک‌گذاری‌شده</p>
  <h1>{{ item.title }}</h1>
  {% if item.content_text %}
    <div class="textbox">{{ item.content_text }}</div>
  {% endif %}
  {% if media_url %}
    {% if item.kind == 'image' %}
      <img src="{{ media_url }}" alt="{{ item.title }}">
    {% elif item.kind == 'video' %}
      <video controls src="{{ media_url }}"></video>
    {% elif item.kind == 'audio' %}
      <audio controls src="{{ media_url }}" style="width:100%"></audio>
    {% else %}
      <p class="muted">فایل: {{ item.filename }}</p>
    {% endif %}
    <p><a class="btn" href="{{ media_url }}" download>دانلود فایل</a></p>
  {% endif %}
</div></main></body></html>"""
    return render_template_string(page, item=item, media_url=media_url)


@app.errorhandler(413)
def request_entity_too_large(_error):
    return jsonify(error="حجم فایل بیشتر از حد مجاز ۲۵ مگابایت است."), 413

LOGIN = r'''<!doctype html><html lang="fa" dir="rtl"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta name="robots" content="noindex,nofollow"><title>ورود مدیر | محمد استودیو</title>
<link rel="preconnect" href="https://fonts.googleapis.com"><link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Vazirmatn:wght@400;500;600&display=swap" rel="stylesheet">
<style>
:root{--paper:#f7f4ee;--surface:#fffdf8;--ink:#1e2428;--soft:#4b555a;--muted:#737c80;--line:#ddd7ca;--accent:#95462c;--sage:#366852;--warn:#8c621c;--bad:#9f3d3d}
*{box-sizing:border-box}
body{margin:0;background:var(--paper);color:var(--ink);font-family:Vazirmatn,Tahoma,sans-serif;font-size:15px;line-height:1.8}
a{color:var(--accent);text-decoration:none}a:hover{text-decoration:underline}
.wrap{max-width:960px;margin:0 auto;padding:28px 24px 64px}
.top{display:flex;align-items:baseline;justify-content:space-between;gap:16px;flex-wrap:wrap;padding-bottom:16px;border-bottom:1px solid var(--line);margin-bottom:24px}
.top h1{font-size:22px;font-weight:600;margin:0}
.top nav{display:flex;gap:14px;align-items:center;flex-wrap:wrap;font-size:13px}
h2{font-size:17px;font-weight:600;margin:0 0 4px}
h3{font-size:15px;font-weight:600;margin:0 0 8px}
.card{background:var(--surface);border:1px solid var(--line);border-radius:12px;padding:20px 22px;margin:0 0 16px}
.card>p,.muted{color:var(--muted);font-size:13px;margin:0 0 12px}
label{display:block;font-size:13px;color:var(--soft);margin:0 0 4px}
input,textarea,select{width:100%;font:inherit;font-size:14px;color:var(--ink);background:var(--surface);border:1px solid var(--line);border-radius:8px;padding:9px 11px;margin:0 0 12px}
input:focus,textarea:focus,select:focus{outline:2px solid rgba(149,70,44,.25);outline-offset:1px;border-color:var(--accent)}
textarea{min-height:70px;resize:vertical}
input[type=checkbox]{width:auto;margin:0 8px 0 0;accent-color:var(--accent)}
button,.btn{display:inline-block;font:inherit;font-size:13px;background:var(--accent);color:#fff;border:1px solid var(--accent);border-radius:8px;padding:8px 15px;cursor:pointer;text-decoration:none;margin:4px 6px 4px 0}
button:hover,.btn:hover{background:#7d3a24;text-decoration:none}
.btn.secondary,button.secondary{background:transparent;color:var(--ink);border-color:var(--line)}
.btn.secondary:hover,button.secondary:hover{background:#efeae0}
.btn.small,button.small{padding:5px 10px;font-size:12px}
.grid2{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:0 16px}
.perm-list{display:grid;gap:10px;margin:0 0 12px}
.perm-row{display:flex;align-items:flex-start;gap:10px;padding:10px 12px;border:1px solid var(--line);border-radius:8px;background:var(--paper)}
.perm-row strong{font-weight:500;font-size:14px;display:block}
.perm-row small{color:var(--muted);font-size:12px}
.item{border-top:1px solid var(--line);padding:16px 0 4px}.item:first-of-type{border-top:0}
.row{display:flex;justify-content:space-between;gap:12px;align-items:center;flex-wrap:wrap}
.notice{padding:10px 14px;border:1px solid rgba(54,104,82,.35);background:rgba(54,104,82,.08);color:var(--sage);border-radius:8px;margin:0 0 16px;font-size:13px}
.error{padding:10px 14px;border:1px solid rgba(159,61,61,.35);background:rgba(159,61,61,.08);color:var(--bad);border-radius:8px;margin:0 0 16px;font-size:13px}
.badge{display:inline-block;font-size:12px;padding:2px 9px;border-radius:99px;background:rgba(54,104,82,.12);color:var(--sage)}
.badge.off{background:rgba(159,61,61,.1);color:var(--bad)}
code{font-family:ui-monospace,Consolas,monospace;font-size:13px;background:#efeae0;padding:2px 6px;border-radius:5px;direction:ltr;display:inline-block}
.login-box{max-width:430px;margin:9vh auto 0;background:var(--surface);border:1px solid var(--line);border-radius:14px;padding:28px}
.login-box h1{font-size:20px;font-weight:600;margin:0 0 8px}
form.inline{display:inline;margin:0}
@media(max-width:640px){.grid2{grid-template-columns:1fr}.wrap{padding:20px 14px 48px}}
</style></head><body>
<main class="login-box">
<h1>ورود مدیر</h1>
<p class="muted">برای مدیریت و کنترل محتوای سایت، رمز مدیر را وارد کن. اگر رمز را نداری، وارد پنل نمی‌شوی و کاربران عادی توانایی تغییر سایت را ندارند.</p>
{% if error %}<p class="error">{{ error }}</p>{% endif %}
<form method="post" action="/admin">
{{ csrf_field() }}
<label for="password">رمز مدیر</label>
<input id="password" name="password" type="password" required autocomplete="current-password" autocapitalize="off" autocorrect="off" spellcheck="false" dir="ltr" style="direction:ltr;text-align:left;font-family:ui-monospace,Consolas,monospace;font-size:17px;letter-spacing:1px" autofocus>
<label style="display:flex;align-items:center;gap:8px;font-size:13px;cursor:pointer;margin:0 0 14px"><input type="checkbox" id="showPw" style="width:auto;margin:0"> نمایش رمز برای اطمینان</label>
<button type="submit" id="loginBtn" style="width:100%;padding:11px 16px;font-size:15px">ورود به پنل مدیریت</button>
</form>
<p class="muted" style="font-size:12px;margin:12px 0 0">نکته: کیبورد را روی «انگلیسی» بگذارید. رمز به بزرگی و کوچکی حساس است (<code>A</code> آخر بزرگ و <code>a</code> وسط کوچک است). برای دیدن کاراکترهای تایپ‌شده، «نمایش رمز» را تیک بزنید.</p>
<div id="cookieWarn" style="display:none" class="error">مرورگر شما کوکی (Cookie) را مسدود کرده است و به همین دلیل ورود ذخیره نمی‌شود. لطفاً از مرورگر اصلی کروم/فایرفاکس/سافاری و حالت عادی (غیر ناشناس) وارد شوید یا کوکی سایت را فعال کنید.</div>
<p class="muted" style="margin:18px 0 0"><a href="/">بازگشت به سایت اصلی</a></p>
<script>
(function(){
  var pw = document.getElementById("password");
  var cb = document.getElementById("showPw");
  if (cb && pw) cb.addEventListener("change", function(){ pw.type = cb.checked ? "text" : "password"; });
  var form = document.querySelector("form");
  if (form && pw) form.addEventListener("submit", function(){
    var map = {"۰":"0","۱":"1","۲":"2","۳":"3","۴":"4","۵":"5","۶":"6","۷":"7","۸":"8","۹":"9","٠":"0","١":"1","٢":"2","٣":"3","٤":"4","٥":"5","٦":"6","٧":"7","٨":"8","٩":"9"};
    pw.value = pw.value.replace(/[۰-۹٠-٩]/g, function(ch){ return map[ch] || ch; }).trim();
    var btn = document.getElementById("loginBtn");
    if (btn) { btn.textContent = "در حال ورود..."; btn.disabled = true; }
  });
  try {
    document.cookie = "ms_cookie_test=1; Path=/; SameSite=Lax";
    if (document.cookie.indexOf("ms_cookie_test=1") === -1) {
      document.getElementById("cookieWarn").style.display = "block";
    }
  } catch(e) {}
})();
</script>
</main></body></html>'''

USER_LOGIN = r'''<!doctype html><html lang="fa" dir="rtl"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta name="robots" content="noindex,nofollow">
<title>ورود کاربر | محمد استودیو</title>
<link rel="preconnect" href="https://fonts.googleapis.com"><link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Vazirmatn:wght@400;500;600&display=swap" rel="stylesheet">
<style>
:root{--paper:#f7f4ee;--surface:#fffdf8;--ink:#1e2428;--soft:#4b555a;--muted:#737c80;--line:#ddd7ca;--accent:#95462c;--sage:#366852;--warn:#8c621c;--bad:#9f3d3d}
*{box-sizing:border-box}
body{margin:0;background:var(--paper);color:var(--ink);font-family:Vazirmatn,Tahoma,sans-serif;font-size:15px;line-height:1.8}
a{color:var(--accent);text-decoration:none}a:hover{text-decoration:underline}
.wrap{max-width:960px;margin:0 auto;padding:28px 24px 64px}
.top{display:flex;align-items:baseline;justify-content:space-between;gap:16px;flex-wrap:wrap;padding-bottom:16px;border-bottom:1px solid var(--line);margin-bottom:24px}
.top h1{font-size:22px;font-weight:600;margin:0}
.top nav{display:flex;gap:14px;align-items:center;flex-wrap:wrap;font-size:13px}
h2{font-size:17px;font-weight:600;margin:0 0 4px}
h3{font-size:15px;font-weight:600;margin:0 0 8px}
.card{background:var(--surface);border:1px solid var(--line);border-radius:12px;padding:20px 22px;margin:0 0 16px}
.card>p,.muted{color:var(--muted);font-size:13px;margin:0 0 12px}
label{display:block;font-size:13px;color:var(--soft);margin:0 0 4px}
input,textarea,select{width:100%;font:inherit;font-size:14px;color:var(--ink);background:var(--surface);border:1px solid var(--line);border-radius:8px;padding:9px 11px;margin:0 0 12px}
input:focus,textarea:focus,select:focus{outline:2px solid rgba(149,70,44,.25);outline-offset:1px;border-color:var(--accent)}
textarea{min-height:70px;resize:vertical}
input[type=checkbox]{width:auto;margin:0 8px 0 0;accent-color:var(--accent)}
button,.btn{display:inline-block;font:inherit;font-size:13px;background:var(--accent);color:#fff;border:1px solid var(--accent);border-radius:8px;padding:8px 15px;cursor:pointer;text-decoration:none;margin:4px 6px 4px 0}
button:hover,.btn:hover{background:#7d3a24;text-decoration:none}
.btn.secondary,button.secondary{background:transparent;color:var(--ink);border-color:var(--line)}
.btn.secondary:hover,button.secondary:hover{background:#efeae0}
.btn.small,button.small{padding:5px 10px;font-size:12px}
.grid2{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:0 16px}
.perm-list{display:grid;gap:10px;margin:0 0 12px}
.perm-row{display:flex;align-items:flex-start;gap:10px;padding:10px 12px;border:1px solid var(--line);border-radius:8px;background:var(--paper)}
.perm-row strong{font-weight:500;font-size:14px;display:block}
.perm-row small{color:var(--muted);font-size:12px}
.item{border-top:1px solid var(--line);padding:16px 0 4px}.item:first-of-type{border-top:0}
.row{display:flex;justify-content:space-between;gap:12px;align-items:center;flex-wrap:wrap}
.notice{padding:10px 14px;border:1px solid rgba(54,104,82,.35);background:rgba(54,104,82,.08);color:var(--sage);border-radius:8px;margin:0 0 16px;font-size:13px}
.error{padding:10px 14px;border:1px solid rgba(159,61,61,.35);background:rgba(159,61,61,.08);color:var(--bad);border-radius:8px;margin:0 0 16px;font-size:13px}
.badge{display:inline-block;font-size:12px;padding:2px 9px;border-radius:99px;background:rgba(54,104,82,.12);color:var(--sage)}
.badge.off{background:rgba(159,61,61,.1);color:var(--bad)}
code{font-family:ui-monospace,Consolas,monospace;font-size:13px;background:#efeae0;padding:2px 6px;border-radius:5px;direction:ltr;display:inline-block}
.login-box{max-width:430px;margin:9vh auto 0;background:var(--surface);border:1px solid var(--line);border-radius:14px;padding:28px}
.login-box h1{font-size:20px;font-weight:600;margin:0 0 8px}
form.inline{display:inline;margin:0}
@media(max-width:640px){.grid2{grid-template-columns:1fr}.wrap{padding:20px 14px 48px}}
</style></head><body>
<main class="login-box">
<h1>ورود کاربر</h1>
<p class="muted">کد دسترسی را <b>فقط مدیر سایت</b> در پنل مدیریت می‌سازد و به شخص موردنظر می‌دهد. اگر کد نداری، نیازی به این صفحه نیست و می‌توانی مستقیم وارد سایت شوی.</p>
{% if current %}
<div class="notice">تو هم‌اکنون با حساب «{{ current.label }}» وارد شده‌ای. <a href="/user">مشاهده حساب کاربر</a></div>
{% endif %}
{% if error %}<p class="error">{{ error }}</p>{% endif %}
<form method="post">
{{ csrf_field() }}
<label for="code">کد دسترسی کاربری</label>
<input id="code" name="code" dir="ltr" required placeholder="MS-..." autocomplete="off" autofocus>
<button type="submit">ورود به حساب کاربر</button>
</form>
<p class="muted" style="margin:16px 0 0">برای استفاده از امکانات عمومی سایت نیازی به کد نیست. <a href="/">ورود به سایت بدون کد</a> · <a href="/admin">ورود مدیر</a></p>
</main></body></html>'''


USER_PANEL = r'''<!doctype html><html lang="fa" dir="rtl"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta name="robots" content="noindex,nofollow">
<title>حساب کاربر | محمد استودیو</title>
<link rel="preconnect" href="https://fonts.googleapis.com"><link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Vazirmatn:wght@400;500;600&display=swap" rel="stylesheet">
<style>
:root{--paper:#f7f4ee;--surface:#fffdf8;--ink:#1e2428;--soft:#4b555a;--muted:#737c80;--line:#ddd7ca;--accent:#95462c;--sage:#366852;--warn:#8c621c;--bad:#9f3d3d}
*{box-sizing:border-box}
body{margin:0;background:var(--paper);color:var(--ink);font-family:Vazirmatn,Tahoma,sans-serif;font-size:15px;line-height:1.8}
a{color:var(--accent);text-decoration:none}a:hover{text-decoration:underline}
.wrap{max-width:960px;margin:0 auto;padding:28px 24px 64px}
.top{display:flex;align-items:baseline;justify-content:space-between;gap:16px;flex-wrap:wrap;padding-bottom:16px;border-bottom:1px solid var(--line);margin-bottom:24px}
.top h1{font-size:22px;font-weight:600;margin:0}
.top nav{display:flex;gap:14px;align-items:center;flex-wrap:wrap;font-size:13px}
h2{font-size:17px;font-weight:600;margin:0 0 4px}
h3{font-size:15px;font-weight:600;margin:0 0 8px}
.card{background:var(--surface);border:1px solid var(--line);border-radius:12px;padding:20px 22px;margin:0 0 16px}
.card>p,.muted{color:var(--muted);font-size:13px;margin:0 0 12px}
label{display:block;font-size:13px;color:var(--soft);margin:0 0 4px}
input,textarea,select{width:100%;font:inherit;font-size:14px;color:var(--ink);background:var(--surface);border:1px solid var(--line);border-radius:8px;padding:9px 11px;margin:0 0 12px}
input:focus,textarea:focus,select:focus{outline:2px solid rgba(149,70,44,.25);outline-offset:1px;border-color:var(--accent)}
textarea{min-height:70px;resize:vertical}
input[type=checkbox]{width:auto;margin:0 8px 0 0;accent-color:var(--accent)}
button,.btn{display:inline-block;font:inherit;font-size:13px;background:var(--accent);color:#fff;border:1px solid var(--accent);border-radius:8px;padding:8px 15px;cursor:pointer;text-decoration:none;margin:4px 6px 4px 0}
button:hover,.btn:hover{background:#7d3a24;text-decoration:none}
.btn.secondary,button.secondary{background:transparent;color:var(--ink);border-color:var(--line)}
.btn.secondary:hover,button.secondary:hover{background:#efeae0}
.btn.small,button.small{padding:5px 10px;font-size:12px}
.grid2{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:0 16px}
.perm-list{display:grid;gap:10px;margin:0 0 12px}
.perm-row{display:flex;align-items:flex-start;gap:10px;padding:10px 12px;border:1px solid var(--line);border-radius:8px;background:var(--paper)}
.perm-row strong{font-weight:500;font-size:14px;display:block}
.perm-row small{color:var(--muted);font-size:12px}
.item{border-top:1px solid var(--line);padding:16px 0 4px}.item:first-of-type{border-top:0}
.row{display:flex;justify-content:space-between;gap:12px;align-items:center;flex-wrap:wrap}
.notice{padding:10px 14px;border:1px solid rgba(54,104,82,.35);background:rgba(54,104,82,.08);color:var(--sage);border-radius:8px;margin:0 0 16px;font-size:13px}
.error{padding:10px 14px;border:1px solid rgba(159,61,61,.35);background:rgba(159,61,61,.08);color:var(--bad);border-radius:8px;margin:0 0 16px;font-size:13px}
.badge{display:inline-block;font-size:12px;padding:2px 9px;border-radius:99px;background:rgba(54,104,82,.12);color:var(--sage)}
.badge.off{background:rgba(159,61,61,.1);color:var(--bad)}
code{font-family:ui-monospace,Consolas,monospace;font-size:13px;background:#efeae0;padding:2px 6px;border-radius:5px;direction:ltr;display:inline-block}
.login-box{max-width:430px;margin:9vh auto 0;background:var(--surface);border:1px solid var(--line);border-radius:14px;padding:28px}
.login-box h1{font-size:20px;font-weight:600;margin:0 0 8px}
form.inline{display:inline;margin:0}
@media(max-width:640px){.grid2{grid-template-columns:1fr}.wrap{padding:20px 14px 48px}}
</style></head><body>
<main class="wrap">
<div class="top"><h1>حساب کاربر</h1><nav><a href="/">رفتن به سایت اصلی</a></nav></div>
{% if info %}
<section class="card">
<h2>{{ info.label }}</h2>
<p>وضعیت حساب: <span class="badge">فعال</span> · نوع دسترسی: <b>کاربر (غیرمدیر)</b></p>
<p class="muted">این حساب به پنل مدیریت سایت دسترسی ندارد و فقط به امکانات زیر که مدیر برایت فعال کرده است، دسترسی داری:</p>
{% if perms %}
<div class="perm-list">
{% for item in perms %}
<div class="perm-row"><div style="flex:1"><strong>{{ item.label }}</strong></div><a class="btn secondary small" href="{{ item.url }}">رفتن به بخش</a></div>
{% endfor %}
</div>
{% else %}<p class="muted">هنوز هیچ امکان خاصی برای این کد انتخاب نشده است.</p>{% endif %}
<div class="row" style="margin-top:16px">
<form method="post" action="/user/logout" class="inline">{{ csrf_field() }}<button type="submit" class="secondary">خروج از حساب کاربری</button></form>
<a class="btn secondary" href="/">مشاهده سایت</a>
</div>
</section>
{% elif is_admin %}
<section class="card">
<h2>تو با حساب مدیر وارد شده‌ای</h2>
<p class="muted">برای جلوگیری از قاطی شدن بخش مدیر و کاربر، حساب مدیریت جدا از حساب کاربری است. می‌توانی به پنل مدیریت بروی یا از حساب مدیر خارج شوی.</p>
<a class="btn" href="/admin">رفتن به پنل مدیریت</a>
<form method="post" action="/admin/logout" class="inline">{{ csrf_field() }}<button type="submit" class="secondary">خروج از حساب مدیر</button></form>
</section>
{% else %}
<section class="card">
<h2>وارد حساب کاربری نشده‌ای</h2>
<p class="muted">برای ورود با کد دسترسی کاربری، به صفحه ورود کاربر برو. اگر کد نداری، می‌توانی مستقیم از امکانات عمومی سایت استفاده کنی.</p>
<a class="btn" href="/user/login">ورود با کد کاربری</a>
<a class="btn secondary" href="/">رفتن به سایت</a>
</section>
{% endif %}
</main></body></html>'''

PANEL='''<!doctype html><html lang="fa" dir="rtl"><head><title>مدیریت | محمد استودیو</title><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<link rel="preconnect" href="https://fonts.googleapis.com"><link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Vazirmatn:wght@400;500;600&display=swap" rel="stylesheet">
<style>
:root{--paper:#f7f4ee;--surface:#fffdf8;--ink:#1e2428;--soft:#4b555a;--muted:#737c80;--line:#ddd7ca;--accent:#95462c;--sage:#366852;--warn:#8c621c;--bad:#9f3d3d}
*{box-sizing:border-box}
body{margin:0;background:var(--paper);color:var(--ink);font-family:Vazirmatn,Tahoma,sans-serif;font-size:15px;line-height:1.8}
a{color:var(--accent);text-decoration:none}a:hover{text-decoration:underline}
.wrap{max-width:960px;margin:0 auto;padding:28px 24px 64px}
.top{display:flex;align-items:baseline;justify-content:space-between;gap:16px;flex-wrap:wrap;padding-bottom:16px;border-bottom:1px solid var(--line);margin-bottom:24px}
.top h1{font-size:22px;font-weight:600;margin:0}
.top nav{display:flex;gap:16px;flex-wrap:wrap;font-size:13px}
h2{font-size:17px;font-weight:600;margin:0 0 4px}
h3{font-size:15px;font-weight:600;margin:0 0 8px}
.card{background:var(--surface);border:1px solid var(--line);border-radius:12px;padding:20px 22px;margin:0 0 16px}
.card>p,.muted{color:var(--muted);font-size:13px;margin:0 0 12px}
label{display:block;font-size:13px;color:var(--soft);margin:0 0 4px}
input,textarea,select{width:100%;font:inherit;font-size:14px;color:var(--ink);background:var(--surface);border:1px solid var(--line);border-radius:8px;padding:9px 11px;margin:0 0 12px}
input:focus,textarea:focus,select:focus{outline:2px solid rgba(149,70,44,.25);outline-offset:1px;border-color:var(--accent)}
textarea{min-height:70px;resize:vertical}
input[type=checkbox]{width:auto;margin:0 8px 0 0;accent-color:var(--accent)}
button,.btn{display:inline-block;font:inherit;font-size:13px;background:var(--accent);color:#fff;border:1px solid var(--accent);border-radius:8px;padding:8px 15px;cursor:pointer;text-decoration:none;margin:4px 6px 4px 0}
button:hover,.btn:hover{background:#7d3a24;text-decoration:none}
.btn.secondary{background:transparent;color:var(--ink);border-color:var(--line)}
.btn.secondary:hover{background:#efeae0}
.btn.small{padding:5px 10px;font-size:12px}
.grid2{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:0 16px}
.perm-list{display:grid;gap:10px;margin:0 0 12px}
.perm-row{display:flex;align-items:flex-start;gap:10px;padding:10px 12px;border:1px solid var(--line);border-radius:8px;background:var(--paper)}
.perm-row strong{font-weight:500;font-size:14px;display:block}
.perm-row small{color:var(--muted);font-size:12px}
.item{border-top:1px solid var(--line);padding:16px 0 4px}.item:first-of-type{border-top:0}
.row{display:flex;justify-content:space-between;gap:12px;align-items:center;flex-wrap:wrap}
.notice{padding:10px 14px;border:1px solid rgba(54,104,82,.35);background:rgba(54,104,82,.08);color:var(--sage);border-radius:8px;margin:0 0 16px;font-size:13px}
.error{padding:10px 14px;border:1px solid rgba(159,61,61,.35);background:rgba(159,61,61,.08);color:var(--bad);border-radius:8px;margin:0 0 16px;font-size:13px}
code{font-family:ui-monospace,Consolas,monospace;font-size:13px;background:#efeae0;padding:2px 6px;border-radius:5px;direction:ltr;display:inline-block}
.login-box{max-width:420px;margin:9vh auto 0;background:var(--surface);border:1px solid var(--line);border-radius:14px;padding:28px}
.login-box h1{font-size:19px;font-weight:600;margin:0 0 6px}
.divider{display:flex;align-items:center;gap:12px;color:var(--muted);font-size:12px;margin:20px 0}
.divider:before,.divider:after{content:"";flex:1;height:1px;background:var(--line)}
@media(max-width:640px){.grid2{grid-template-columns:1fr}.wrap{padding:20px 14px 48px}}
</style></head><body>
<main class="wrap">
<div class="top"><h1>مدیریت محمد استودیو</h1><nav><a href="/">مشاهده سایت (نمای کاربر)</a><a href="/admin/blog">وبلاگ</a><form method="post" action="/admin/logout" class="inline">{{ csrf_field() }}<button type="submit" class="btn secondary small">خروج از حساب مدیر</button></form></nav></div>
<p class="muted" style="margin-bottom:16px">این پنل فقط با رمز مدیر باز می‌شود و از لینک «بخش مدیر» در سایت به آن می‌رسی. برای دادن امکانات محدود به دیگران، از بخش «کدهای دسترسی کاربران» همین صفحه کد بساز؛ کد کاربری هرگز به این پنل دسترسی نمی‌دهد.</p>
{% if saved %}<p class="notice">تغییرات ذخیره شد.</p>{% endif %}

<section class="card"><h2>دسترسی بازدیدکنندگان</h2><p>هر قابلیت که یا فعال نشود، برای بازدیدکنندگان معمولی بسته است و از سمت سرور جلوگیری می‌شود.</p>
<form method="post" action="/admin/permissions">{{ csrf_field() }}<div class="perm-list">
{% for key,label,desc in permission_items %}
<label class="perm-row"><input type="checkbox" name="perm_{{ key }}" value="1" {% if permissions.get(key) %}checked{% endif %}><span><strong>{{ label }}</strong><small>{{ desc }}</small></span></label>
{% endfor %}
</div><button type="submit">ذخیره دسترسی‌ها</button></form></section>

<section class="card" id="guest-codes"><h2>کدهای دسترسی کاربران</h2>
<div class="notice">روش ساخت و دادن کد دسترسی:<br>
۱) در همین بخش نام فرد و امکاناتی که می‌خواهی داشته باشد را تیک بزن و دکمه «ساخت کد دسترسی کاربری» را بزن.<br>
۲) کد ساخته‌شده (مثلاً <code>MS-XXXXXXXX</code>) به فهرست پایین اضافه می‌شود. آن کد + لینک ورود کاربر <a href="{{ user_login_path }}" target="_blank" rel="noopener"><code>{{ user_login_path }}</code></a> را برایش بفرست.<br>
۳) کد دسترسی <b>فقط همان امکانات تیک‌خورده</b> را می‌دهد و هرگز دسترسی ورود به پنل مدیریت یا تغییر محتوای سایت نمی‌دهد. برای خودت به کد نیاز نیست؛ تو از «ورود مدیر» با رمز مدیر وارد می‌شوی.</div>
<form method="post" action="/admin/guest">{{ csrf_field() }}<label>نام یا توضیح</label><input name="label" maxlength="80" placeholder="مثلاً: همکار طراحی" required>
<div class="perm-list" style="margin-top:8px">{% for key,label,desc in permission_items %}<label class="perm-row"><input type="checkbox" name="guest_{{ key }}" value="1" {% if key in ('ai_chat','ai_image') %}checked{% endif %}><span><strong>{{ label }}</strong></span></label>{% endfor %}</div>
<button type="submit">ساخت کد دسترسی کاربری</button></form>
{% if guests %}<h3 style="margin-top:20px">کدهای ساخته‌شده</h3>{% for g in guests %}<div class="item row"><div><b>{{ g.label }}</b> {% if g.active %}<span class="badge">فعال</span>{% else %}<span class="badge off">غیرفعال</span>{% endif %}<br><code>{{ g.code }}</code><br><small class="muted">{{ g.permission_labels }}</small></div>
<div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center">
<form method="post" action="/admin/guest/toggle/{{ g.id }}" class="inline">{{ csrf_field() }}<button type="submit" class="btn secondary small">{{ 'غیرفعال کردن' if g.active else 'فعال کردن' }}</button></form>
<form method="post" action="/admin/guest/delete/{{ g.id }}" class="inline" onsubmit="return confirm('این کد حذف شود؟')">{{ csrf_field() }}<button type="submit" class="btn secondary small">حذف کد</button></form>
</div></div>{% endfor %}{% endif %}</section>

<section class="card"><h2>پیام‌های دریافتی</h2><p>پیام‌های ارسالی از فرم ارتباط با محمد</p>
{% for m in messages %}<div class="item row"><div><b>{{ m.name }}</b> <span class="muted">{{ m.kind }} · {{ m.created_at[:10] }}</span><p style="margin:4px 0;white-space:pre-wrap">{{ m.message }}</p></div>
<form method="post" action="/admin/messages/delete/{{ m.id }}" onsubmit="return confirm('این پیام حذف شود؟')">{{ csrf_field() }}<button type="submit" class="btn secondary small">حذف</button></form></div>
{% else %}<p class="muted">پیامی ثبت نشده است.</p>{% endfor %}</section>

<section class="card"><h2>پیشنهادها</h2>
{% for s in suggestions %}<div class="item row"><div><b>{{ s.title }}</b> <span class="muted">{{ s.votes }} رأی · {{ s.created_at[:10] }}</span><p style="margin:4px 0">{{ s.description }}</p></div>
<form method="post" action="/admin/suggestions/delete/{{ s.id }}" onsubmit="return confirm('این پیشنهاد حذف شود؟')">{{ csrf_field() }}<button type="submit" class="btn secondary small">حذف</button></form></div>
{% else %}<p class="muted">پیشنهادی ثبت نشده است.</p>{% endfor %}</section>

<section class="card"><h2>محتوا و وضعیت سرویس‌ها</h2><p>تغییرات این فرم مستقیم روی سایت عمومی اعمال می‌شود.</p>
<form method="post">{{ csrf_field() }}
<h3>لینک تلگرام</h3><input name="contact" value="{{ data.contact }}" required dir="ltr">
<h3>ربات‌ها و وضعیت هر ربات</h3>
{% for p in data.projects %}<div class="item"><div class="grid2"><div><label>نام ربات {{ loop.index }}</label><input name="title_{{ loop.index0 }}" value="{{ p.title }}" required></div><div><label>لینک ربات</label><input name="url_{{ loop.index0 }}" value="{{ p.url }}" required dir="ltr"></div></div>
<label>توضیح</label><textarea name="description_{{ loop.index0 }}">{{ p.description }}</textarea>
<div class="grid2"><div><label>وضعیت نمایشی</label><select name="status_{{ loop.index0 }}">
<option value="auto" {% if not p.get('status') or p.get('status')=='auto' %}selected{% endif %}>بررسی خودکار / لینک ثبت‌شده</option>
<option value="active" {% if p.get('status')=='active' %}selected{% endif %}>فعال (تأیید مدیر)</option>
<option value="maintenance" {% if p.get('status')=='maintenance' %}selected{% endif %}>در حال بروزرسانی</option>
<option value="down" {% if p.get('status')=='down' %}selected{% endif %}>در دسترس نیست</option></select></div>
<div><label style="margin-top:26px"><input type="checkbox" name="delete_{{ loop.index0 }}" value="1">حذف این ربات</label></div></div></div>{% endfor %}
<div class="item"><h3>افزودن ربات</h3><div class="grid2"><div><label>نام</label><input name="new_title" placeholder="نام ربات"></div><div><label>لینک تلگرام</label><input name="new_url" placeholder="https://t.me/..." dir="ltr"></div></div><label>توضیح</label><textarea name="new_description"></textarea></div>

<h3>پروژه‌های سایت</h3>
{% for p in data.get('portfolio',[]) %}<div class="item"><div class="grid2"><div><label>عنوان {{ loop.index }}</label><input name="portfolio_title_{{ loop.index0 }}" value="{{ p.title }}" required></div><div><label>دسته‌بندی</label><input name="portfolio_category_{{ loop.index0 }}" value="{{ p.category }}"></div></div>
<label>توضیح</label><textarea name="portfolio_description_{{ loop.index0 }}">{{ p.description }}</textarea>
<div class="grid2"><div><label>لینک (اختیاری)</label><input name="portfolio_url_{{ loop.index0 }}" value="{{ p.url }}" dir="ltr"></div><div><label>تصویر (اختیاری)</label><input name="portfolio_image_{{ loop.index0 }}" value="{{ p.image }}" dir="ltr"></div></div>
<label><input type="checkbox" name="portfolio_delete_{{ loop.index0 }}" value="1">حذف این پروژه</label></div>{% endfor %}
<div class="item"><h3>افزودن پروژه</h3><div class="grid2"><div><label>عنوان</label><input name="portfolio_new_title"></div><div><label>دسته‌بندی</label><input name="portfolio_new_category"></div></div><label>توضیح</label><textarea name="portfolio_new_description"></textarea><div class="grid2"><div><label>لینک</label><input name="portfolio_new_url" dir="ltr"></div><div><label>تصویر</label><input name="portfolio_new_image" dir="ltr"></div></div></div>

<h3>دانلودها</h3>
{% for p in data.get('downloads',[]) %}<div class="item"><div class="grid2"><div><label>عنوان {{ loop.index }}</label><input name="download_title_{{ loop.index0 }}" value="{{ p.title }}" required></div><div><label>لینک</label><input name="download_url_{{ loop.index0 }}" value="{{ p.url }}" dir="ltr"></div></div>
<label>توضیح</label><textarea name="download_description_{{ loop.index0 }}">{{ p.description }}</textarea>
<div class="grid2"><div><label>نوع</label><input name="download_type_{{ loop.index0 }}" value="{{ p.type }}"></div><div><label>حجم یا منبع</label><input name="download_size_{{ loop.index0 }}" value="{{ p.size }}"></div></div>
<label><input type="checkbox" name="download_delete_{{ loop.index0 }}" value="1">حذف این فایل</label></div>{% endfor %}
<div class="item"><h3>افزودن فایل</h3><div class="grid2"><div><label>عنوان</label><input name="download_new_title"></div><div><label>لینک</label><input name="download_new_url" dir="ltr"></div></div><label>توضیح</label><textarea name="download_new_description"></textarea><div class="grid2"><div><label>نوع</label><input name="download_new_type"></div><div><label>حجم یا منبع</label><input name="download_new_size"></div></div></div>

<h3>افتخارات و دستاوردها</h3>
{% for p in data.get('awards',[]) %}<div class="item"><div class="grid2"><div><label>عنوان {{ loop.index }}</label><input name="award_title_{{ loop.index0 }}" value="{{ p.title }}" required></div><div><label>تاریخ</label><input name="award_date_{{ loop.index0 }}" value="{{ p.date }}"></div></div>
<label>توضیح</label><textarea name="award_description_{{ loop.index0 }}">{{ p.description }}</textarea>
<label><input type="checkbox" name="award_delete_{{ loop.index0 }}" value="1">حذف این مورد</label></div>{% endfor %}
<div class="item"><h3>افزودن دستاورد</h3><div class="grid2"><div><label>عنوان</label><input name="award_new_title"></div><div><label>تاریخ</label><input name="award_new_date"></div></div><label>توضیح</label><textarea name="award_new_description"></textarea></div>

<button type="submit">ذخیره تغییرات</button></form></section>
</main></body></html>'''

BLOG_ADMIN = """<!doctype html><html lang="fa" dir="rtl"><head><title>وبلاگ | مدیریت محمد استودیو</title><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<link rel="preconnect" href="https://fonts.googleapis.com"><link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Vazirmatn:wght@400;500;600&display=swap" rel="stylesheet">
<style>
:root{--paper:#f7f4ee;--surface:#fffdf8;--ink:#1e2428;--soft:#4b555a;--muted:#737c80;--line:#ddd7ca;--accent:#95462c;--sage:#366852;--warn:#8c621c;--bad:#9f3d3d}
*{box-sizing:border-box}
body{margin:0;background:var(--paper);color:var(--ink);font-family:Vazirmatn,Tahoma,sans-serif;font-size:15px;line-height:1.8}
a{color:var(--accent);text-decoration:none}a:hover{text-decoration:underline}
.wrap{max-width:960px;margin:0 auto;padding:28px 24px 64px}
.top{display:flex;align-items:baseline;justify-content:space-between;gap:16px;flex-wrap:wrap;padding-bottom:16px;border-bottom:1px solid var(--line);margin-bottom:24px}
.top h1{font-size:22px;font-weight:600;margin:0}
.top nav{display:flex;gap:16px;flex-wrap:wrap;font-size:13px}
h2{font-size:17px;font-weight:600;margin:0 0 4px}
h3{font-size:15px;font-weight:600;margin:0 0 8px}
.card{background:var(--surface);border:1px solid var(--line);border-radius:12px;padding:20px 22px;margin:0 0 16px}
.card>p,.muted{color:var(--muted);font-size:13px;margin:0 0 12px}
label{display:block;font-size:13px;color:var(--soft);margin:0 0 4px}
input,textarea,select{width:100%;font:inherit;font-size:14px;color:var(--ink);background:var(--surface);border:1px solid var(--line);border-radius:8px;padding:9px 11px;margin:0 0 12px}
input:focus,textarea:focus,select:focus{outline:2px solid rgba(149,70,44,.25);outline-offset:1px;border-color:var(--accent)}
textarea{min-height:70px;resize:vertical}
input[type=checkbox]{width:auto;margin:0 8px 0 0;accent-color:var(--accent)}
button,.btn{display:inline-block;font:inherit;font-size:13px;background:var(--accent);color:#fff;border:1px solid var(--accent);border-radius:8px;padding:8px 15px;cursor:pointer;text-decoration:none;margin:4px 6px 4px 0}
button:hover,.btn:hover{background:#7d3a24;text-decoration:none}
.btn.secondary{background:transparent;color:var(--ink);border-color:var(--line)}
.btn.secondary:hover{background:#efeae0}
.btn.small{padding:5px 10px;font-size:12px}
.grid2{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:0 16px}
.perm-list{display:grid;gap:10px;margin:0 0 12px}
.perm-row{display:flex;align-items:flex-start;gap:10px;padding:10px 12px;border:1px solid var(--line);border-radius:8px;background:var(--paper)}
.perm-row strong{font-weight:500;font-size:14px;display:block}
.perm-row small{color:var(--muted);font-size:12px}
.item{border-top:1px solid var(--line);padding:16px 0 4px}.item:first-of-type{border-top:0}
.row{display:flex;justify-content:space-between;gap:12px;align-items:center;flex-wrap:wrap}
.notice{padding:10px 14px;border:1px solid rgba(54,104,82,.35);background:rgba(54,104,82,.08);color:var(--sage);border-radius:8px;margin:0 0 16px;font-size:13px}
.error{padding:10px 14px;border:1px solid rgba(159,61,61,.35);background:rgba(159,61,61,.08);color:var(--bad);border-radius:8px;margin:0 0 16px;font-size:13px}
code{font-family:ui-monospace,Consolas,monospace;font-size:13px;background:#efeae0;padding:2px 6px;border-radius:5px;direction:ltr;display:inline-block}
.login-box{max-width:420px;margin:9vh auto 0;background:var(--surface);border:1px solid var(--line);border-radius:14px;padding:28px}
.login-box h1{font-size:19px;font-weight:600;margin:0 0 6px}
.divider{display:flex;align-items:center;gap:12px;color:var(--muted);font-size:12px;margin:20px 0}
.divider:before,.divider:after{content:"";flex:1;height:1px;background:var(--line)}
@media(max-width:640px){.grid2{grid-template-columns:1fr}.wrap{padding:20px 14px 48px}}
</style></head><body>
<main class="wrap"><div class="top"><h1>مدیریت وبلاگ</h1><nav><a href="/admin">پنل مدیریت</a><a href="/#blog">مشاهده وبلاگ</a><form method="post" action="/admin/logout" class="inline">{{ csrf_field() }}<button type="submit" class="btn secondary small">خروج</button></form></nav></div>
<p class="muted">مطالب پیش‌نویس فقط در پنل مدیریت دیده می‌شوند؛ برای نمایش عمومی، وضعیت را روی «منتشرشده» بگذار.</p>
<section class="card"><h2>{{ "ویرایش مطلب" if post else "نوشتن مطلب جدید" }}</h2>
<form method="post" action="/admin/blog/save">{{ csrf_field() }}<input type="hidden" name="id" value="{{ post.id if post else '' }}">
<label>عنوان مطلب</label><input name="title" maxlength="160" required value="{{ post.title if post else '' }}">
<label>دسته‌بندی</label><input name="category" maxlength="60" required value="{{ post.category if post else 'آموزش و فناوری' }}">
<label>خلاصه مطلب</label><textarea name="excerpt" maxlength="400" required>{{ post.excerpt if post else '' }}</textarea>
<label>متن کامل</label><textarea name="content" maxlength="30000" required style="min-height:180px">{{ post.content if post else '' }}</textarea>
<label>وضعیت</label><select name="status"><option value="draft" {% if not post or post.status == 'draft' %}selected{% endif %}>پیش‌نویس</option><option value="published" {% if post and post.status == 'published' %}selected{% endif %}>منتشرشده</option></select>
<button type="submit">ذخیره مطلب</button><a class="btn secondary" href="/admin/blog">لغو</a></form></section>
<h2 style="margin:24px 0 12px">مطالب ثبت‌شده</h2>
{% for item in posts %}<section class="card"><div class="row"><b>{{ item.title }}</b><span class="muted">{{ 'منتشرشده' if item.status == 'published' else 'پیش‌نویس' }} · {{ item.category }} · {{ item.updated_at[:10] }}</span></div>
<div style="margin-top:10px"><a class="btn secondary small" href="/admin/blog?edit={{ item.id }}">ویرایش</a>{% if item.status == 'published' %}<a class="btn secondary small" href="/blog/{{ item.id }}" target="_blank">مشاهده مطلب</a>{% endif %}
<form method="post" action="/admin/blog/delete/{{ item.id }}" style="display:inline" onsubmit="return confirm('این مطلب حذف شود؟')">{{ csrf_field() }}<button type="submit" class="btn secondary small">حذف</button></form></div></section>
{% else %}<section class="card">هنوز مطلبی ثبت نشده است.</section>{% endfor %}</main></body></html>"""

def admin_required():
    if not session.get("admin_ok"):
        return redirect(url_for("admin"))
    return None

@app.get("/admin/blog")
def admin_blog():
    denied = admin_required()
    if denied: return denied
    with db() as c:
        posts = [dict(row) for row in c.execute("SELECT id,title,category,status,updated_at FROM blog_posts ORDER BY updated_at DESC,id DESC").fetchall()]
        edit_id = request.args.get("edit", type=int)
        row = c.execute("SELECT * FROM blog_posts WHERE id=?", (edit_id,)).fetchone() if edit_id else None
    return render_template_string(BLOG_ADMIN, posts=posts, post=dict(row) if row else None)

@app.post("/admin/blog/save")
def admin_blog_save():
    denied = admin_required()
    if denied: return denied
    post_id = request.form.get("id", "").strip()
    title = request.form.get("title", "").strip()[:160]
    category = request.form.get("category", "").strip()[:60]
    excerpt = request.form.get("excerpt", "").strip()[:400]
    content = request.form.get("content", "").strip()[:30000]
    status = request.form.get("status", "draft").strip()
    if not title or not category or not excerpt or not content or status not in ("draft", "published"):
        abort(400)
    now = stamp()
    with db() as c:
        if post_id:
            try: post_id = int(post_id)
            except ValueError: abort(400)
            existing = c.execute("SELECT published_at FROM blog_posts WHERE id=?", (post_id,)).fetchone()
            if not existing: abort(404)
            published_at = (existing["published_at"] or now) if status == "published" else None
            c.execute("UPDATE blog_posts SET title=?,category=?,excerpt=?,content=?,status=?,updated_at=?,published_at=? WHERE id=?",
                      (title,category,excerpt,content,status,now,published_at,post_id))
        else:
            c.execute("INSERT INTO blog_posts(title,category,excerpt,content,status,created_at,updated_at,published_at) VALUES(?,?,?,?,?,?,?,?)",
                      (title,category,excerpt,content,status,now,now,now if status == "published" else None))
    return redirect(url_for("admin_blog"))

@app.post("/admin/blog/delete/<int:post_id>")
def admin_blog_delete(post_id):
    denied = admin_required()
    if denied: return denied
    with db() as c:
        c.execute("DELETE FROM blog_posts WHERE id=?", (post_id,))
    return redirect(url_for("admin_blog"))

@app.route("/user/login", methods=["GET", "POST"])
@app.route("/guest-login", methods=["GET", "POST"])
def guest_login():
    error = None
    ip = request.headers.get("X-Forwarded-For", request.remote_addr or "?").split(",")[0].strip()
    if request.method == "POST":
        if login_throttled("guest", ip):
            error = "تلاش‌های ناموفق زیاد بود. چند دقیقه دیگر دوباره امتحان کن."
            return render_template_string(USER_LOGIN, error=error, current=guest_session_info()), 429
        code = normalize_digits(request.form.get("code", "")).upper()[:40]
        with db() as c:
            row = c.execute("SELECT id,label,permissions_json FROM guest_access WHERE code=? AND active=1", (code,)).fetchone()
        if row:
            login_succeeded("guest", ip)
            session.pop("admin_ok", None)
            session.pop("guest_permissions", None)
            session["guest_id"] = row["id"]
            session.permanent = True
            return redirect(url_for("user_panel"))
        login_failed("guest", ip)
        error = "کد دسترسی معتبر نیست یا توسط مدیر غیرفعال شده است."
    return render_template_string(USER_LOGIN, error=error, current=guest_session_info()), (401 if error else 200)

@app.get("/user")
def user_panel():
    info = guest_session_info()
    labels = {key: label for key, label, _ in PERMISSION_ITEMS}
    perms = [
        {"key": k, "label": labels.get(k, k), "url": PERMISSION_LINKS.get(k, "/")}
        for k in sorted(guest_permissions())
    ]
    return render_template_string(
        USER_PANEL, info=info, perms=perms, is_admin=bool(session.get("admin_ok"))
    )

@app.post("/user/logout")
def user_logout():
    session.pop("guest_id", None)
    session.pop("guest_permissions", None)
    return redirect(url_for("home"))

@app.post("/admin/permissions")
def admin_permissions():
    denied = admin_required()
    if denied:
        return denied
    perms = {key: request.form.get(f"perm_{key}") == "1" for key in PERMISSION_KEYS}
    write_permissions(perms)
    return redirect(url_for("admin"))

@app.post("/admin/guest")
def admin_guest_create():
    denied = admin_required()
    if denied:
        return denied
    label = request.form.get("label", "").strip()[:80]
    flags = [key for key in PERMISSION_KEYS if request.form.get(f"guest_{key}") == "1"]
    if not label or not flags:
        abort(400)
    code = "MS-" + secrets.token_urlsafe(5).upper().replace("-", "").replace("_", "")[:8]
    with db() as c:
        c.execute("INSERT INTO guest_access(label,code,permissions_json,created_at) VALUES(?,?,?,?)",
                  (label, code, json.dumps(flags), stamp()))
    return redirect(url_for("admin") + "#guest-codes")

@app.post("/admin/guest/toggle/<int:guest_id>")
def admin_guest_toggle(guest_id):
    denied = admin_required()
    if denied:
        return denied
    with db() as c:
        c.execute("UPDATE guest_access SET active = CASE WHEN active=1 THEN 0 ELSE 1 END WHERE id=?", (guest_id,))
    return redirect(url_for("admin") + "#guest-codes")

@app.post("/admin/guest/delete/<int:guest_id>")
def admin_guest_delete(guest_id):
    denied = admin_required()
    if denied:
        return denied
    with db() as c:
        c.execute("DELETE FROM guest_access WHERE id=?", (guest_id,))
    return redirect(url_for("admin"))

@app.post("/admin/messages/delete/<int:msg_id>")
def admin_message_delete(msg_id):
    denied = admin_required()
    if denied:
        return denied
    with db() as c:
        c.execute("DELETE FROM messages WHERE id=?", (msg_id,))
    return redirect(url_for("admin"))

@app.post("/admin/suggestions/delete/<int:sug_id>")
def admin_suggestion_delete(sug_id):
    denied = admin_required()
    if denied:
        return denied
    with db() as c:
        c.execute("DELETE FROM votes WHERE suggestion_id=?", (sug_id,))
        c.execute("DELETE FROM suggestions WHERE id=?", (sug_id,))
    return redirect(url_for("admin"))

@app.route("/admin", methods=["GET", "POST"])
def admin():
    password = (os.environ.get("ADMIN_PASSWORD") or "").strip() or "1234567aA"
    if request.method == "GET":
        ticket = request.args.get("login_ticket", "")
        if ticket:
            import time
            entry = LOGIN_TICKETS.pop(ticket, None)
            if entry and entry[0] >= time.time():
                session["admin_ok"] = True
                session.pop("guest_id", None)
                session.pop("guest_permissions", None)
                session["_csrf"] = secrets.token_urlsafe(24)
                session.permanent = True
            return redirect(url_for("admin") + "?just_logged_in=1")
    if not session.get("admin_ok"):
        error = None
        ip = request.headers.get("X-Forwarded-For", request.remote_addr or "?").split(",")[0].strip()
        if request.method == "POST":
            if login_throttled("admin", ip, limit=15):
                return render_template_string(LOGIN, error="تلاش‌های ناموفق زیاد بود. چند دقیقه دیگر دوباره امتحان کن."), 429
            candidate = normalize_digits(request.form.get("password", ""))
            if hmac.compare_digest(candidate.encode("utf-8"), password.encode("utf-8")):
                login_succeeded("admin", ip)
                ticket = make_login_ticket()
                # Also set session directly; ticket ensures session on GET even if browser drops POST cookies.
                session["admin_ok"] = True
                session.pop("guest_id", None)
                session.pop("guest_permissions", None)
                session["_csrf"] = secrets.token_urlsafe(24)
                session.permanent = True
                return redirect(url_for("admin") + "?login_ticket=" + ticket)
            login_failed("admin", ip)
            error = "رمز مدیر اشتباه است. کیبورد را روی انگلیسی بگذارید و برای اطمینان «نمایش رمز» را تیک بزنید (حروف A و a حساس به بزرگی/کوچکی هستند)."
        if request.args.get("just_logged_in"):
            error = "رمز صحیح بود، اما مرورگر نشست ورود را ذخیره نکرد. لطفاً آدرس را با https:// باز کنید و اگر در مرورگر داخلی تلگرام/اینستاگرام هستید، در مرورگر اصلی (کروم/سافاری) باز کنید."
        return render_template_string(LOGIN, error=error), 401 if (error and request.method == "POST") else 200

    data, saved = load_data(), False
    permissions = get_permissions()
    if request.method == "POST":
        contact_url = request.form.get("contact", "").strip()
        if not contact_url.startswith("https://t.me/"):
            abort(400)
        data["contact"] = contact_url
        updated = []
        for i, p in enumerate(data["projects"]):
            if request.form.get(f"delete_{i}") == "1":
                continue
            title = request.form.get(f"title_{i}", p["title"]).strip()[:100]
            desc = request.form.get(f"description_{i}", p.get("description", "")).strip()[:500]
            url = request.form.get(f"url_{i}", p["url"]).strip()
            status = request.form.get(f"status_{i}", "auto").strip()
            if not title or not url.startswith("https://t.me/") or status not in ("auto", "active", "maintenance", "down"):
                abort(400)
            item = {"title": title, "description": desc, "url": url}
            if status != "auto":
                item["status"] = status
            updated.append(item)
        nt = request.form.get("new_title", "").strip()[:100]
        nd = request.form.get("new_description", "").strip()[:500]
        nu = request.form.get("new_url", "").strip()
        if nt or nu:
            if not nt or not nu.startswith("https://t.me/"):
                abort(400)
            updated.append({"title": nt, "description": nd, "url": nu})
        data["projects"] = updated

        def edit_list(prefix, existing, fields, required_fields=("title",)):
            rows = []
            for i, p in enumerate(existing):
                if request.form.get(f"{prefix}_delete_{i}") == "1":
                    continue
                item = {}
                for key, limit in fields.items():
                    item[key] = request.form.get(f"{prefix}_{key}_{i}", p.get(key, "")).strip()[:limit]
                if any(not item.get(k) for k in required_fields):
                    abort(400)
                rows.append(item)
            new_item = {}
            for key, limit in fields.items():
                new_item[key] = request.form.get(f"{prefix}_new_{key}", "").strip()[:limit]
            if any(new_item.values()):
                if any(not new_item.get(k) for k in required_fields):
                    abort(400)
                rows.append(new_item)
            return rows

        data["portfolio"] = edit_list("portfolio", data.get("portfolio", []),
                                      {"title": 100, "description": 1000, "category": 60, "url": 500, "image": 500})
        data["downloads"] = edit_list("download", data.get("downloads", []),
                                      {"title": 100, "description": 1000, "type": 40, "size": 40, "url": 500})
        data["awards"] = edit_list("award", data.get("awards", []),
                                   {"title": 100, "description": 1000, "date": 40})
        DATA_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        saved = True

    with db() as c:
        messages = [dict(r) for r in c.execute("SELECT * FROM messages ORDER BY id DESC LIMIT 100").fetchall()]
        suggestions = [dict(r) for r in c.execute("SELECT * FROM suggestions ORDER BY id DESC LIMIT 100").fetchall()]
        guests = []
        labels = {key: label for key, label, _ in PERMISSION_ITEMS}
        for row in c.execute("SELECT * FROM guest_access ORDER BY id DESC").fetchall():
            item = dict(row)
            try:
                flags = json.loads(item["permissions_json"])
            except (TypeError, ValueError):
                flags = []
            item["permission_labels"] = "، ".join(labels.get(k, k) for k in flags)
            guests.append(item)
    return render_template_string(PANEL, data=data, saved=saved, permission_items=PERMISSION_ITEMS,
                                  permissions=permissions, messages=messages, suggestions=suggestions, guests=guests,
                                  user_login_path=url_for("guest_login"))

@app.route("/admin/logout", methods=["GET", "POST"])
def logout():
    session.pop("admin_ok", None)
    return redirect(url_for("admin"))

if __name__=="__main__": app.run(host="0.0.0.0",port=int(os.environ.get("PORT","3000")),debug=False)
