import base64, io, json, os, secrets, sqlite3, uuid, urllib.request, urllib.error, shutil, re
from pathlib import Path
from datetime import datetime, timezone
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
app.secret_key = os.environ.get("FLASK_SECRET_KEY") or secrets.token_hex(32)
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.environ.get("COOKIE_SECURE", "1") == "1",
    SESSION_COOKIE_DOMAIN=os.environ.get("SESSION_COOKIE_DOMAIN") or None,
    SESSION_COOKIE_NAME="mohammad_studio_session_v2",
    PERMANENT_SESSION_LIFETIME=__import__("datetime").timedelta(days=365),
    MAX_CONTENT_LENGTH=25*1024*1024
)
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
    """)
    cols=[r[1] for r in c.execute("PRAGMA table_info(shares)").fetchall()]
    if 'original_name' not in cols:
        c.execute("ALTER TABLE shares ADD COLUMN original_name TEXT")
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
    # The shared Runflare parent-domain cookie keeps the same visitor identity
    # when the temporary app subdomain is regenerated.
    session.permanent = True
    if not session.get("visitor_id"):
        session["visitor_id"] = secrets.token_urlsafe(32)
    return session["visitor_id"]

@app.before_request
def track():
    if request.endpoint=="home" and request.method=="GET":
        with db() as c:
            day=datetime.now(timezone.utc).date().isoformat()
            c.execute("INSERT INTO visits(day,count) VALUES(?,1) ON CONFLICT(day) DO UPDATE SET count=count+1",(day,))

@app.get("/")
def home(): return app.send_static_file("index.html")
@app.get("/api/site")
def site(): return jsonify(load_data())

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
    page = """<!doctype html><html lang="fa" dir="rtl"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{{ article.title }} | محمد استودیو</title>
<style>
body{margin:0;background:#061020;color:#eef3ff;font-family:Tahoma,Arial;line-height:2}
main{max-width:850px;margin:35px auto;padding:24px}
article{background:#0a1b33;border:1px solid #24466c;border-radius:18px;padding:clamp(20px,5vw,42px)}
a{color:#45d9ff;text-decoration:none}.tag{color:#45d9ff;font-size:13px}
h1{line-height:1.6}.excerpt{color:#aebdd6;font-size:17px}
.content{white-space:pre-wrap;overflow-wrap:anywhere;font-size:15px}
</style><main><p><a href="/#blog">← بازگشت به وبلاگ</a></p><article>
<div class="tag">{{ article.category }}</div><h1>{{ article.title }}</h1>
<p class="excerpt">{{ article.excerpt }}</p><hr>
<div class="content">{{ article.content }}</div>
</article></main></html>"""
    return render_template_string(page, article=article)

@app.get("/api/ai/conversations")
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
def ai_delete_conversation(conversation_id):
    owner = visitor()
    with db() as c:
        cur = c.execute("DELETE FROM ai_conversations WHERE id=? AND owner=?", (conversation_id, owner))
    if not cur.rowcount:
        return jsonify(error="گفتگو پیدا نشد."), 404
    return jsonify(ok=True)

@app.get("/api/ai/models")
def ai_models():
    """Return only free OpenRouter models; never expose the API key."""
    models = [{"id": "openrouter/free", "name": "انتخاب خودکار مدل رایگان"}]
    req = urllib.request.Request(
        "https://openrouter.ai/api/v1/models",
        headers={"HTTP-Referer": "https://mohammmad-jyr-mohammmad.runflare.cloud", "X-Title": "Mohammad Studio"},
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
            "HTTP-Referer": "https://mohammmad-jyr-mohammmad.runflare.cloud",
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
    req = urllib.request.Request(
        "https://openrouter.ai/api/v1/images",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Authorization": "Bearer " + api_key,
            "Content-Type": "application/json",
            "HTTP-Referer": "https://mohammmad-jyr-mohammmad.runflare.cloud",
            "X-Title": "Mohammad Studio"
        },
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
        if image_url and image_url.startswith("https://"):
            return jsonify(image=image_url, model=payload["model"])
        return jsonify(error="مدل رایگان تصویر خروجی قابل‌نمایشی برنگرداند."), 502
    except urllib.error.HTTPError as error:
        detail = error.read().decode("utf-8", "replace")
        app.logger.error("OpenRouter free image API HTTP error %s: %s", error.code, detail[:1000])
        if error.code == 402:
            return jsonify(error="این مدل رایگان دیگر در دسترس نیست یا ارائه‌دهنده برای آن هزینه می‌خواهد؛ هیچ مدل پولی جایگزین نشد."), 402
        if error.code == 429:
            return jsonify(error="محدودیت مدل رایگان تصویر فعال شده است. بعداً دوباره تلاش کن."), 429
        return jsonify(error="مدل رایگان تصویر فعلاً پاسخ نمی‌دهد؛ هیچ هزینه‌ای برای مدل پولی انجام نشد."), 502
    except (urllib.error.URLError, TimeoutError, ValueError):
        app.logger.exception("Free image generation failed")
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

@app.get("/api/status")
def status():
    items = []
    for p in load_data().get("projects", []):
        name = str(p.get("title") or "ربات").strip() or "ربات"
        url = str(p.get("url") or "").strip()
        row = {"name": name, "url": url, "status": "unknown", "label": "نامشخص", "note": "بررسی مستقیم وضعیت API تلگرام در دسترس نیست."}
        if url.startswith(("https://", "http://")):
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "MohammadStudioStatus/1.0"}, method="GET")
                with urllib.request.urlopen(req, timeout=6) as resp:
                    code = getattr(resp, "status", 200)
                if 200 <= int(code) < 400:
                    row.update({"status": "online", "label": "در دسترس", "note": "لینک سرویس قابل دسترسی است."})
                else:
                    row.update({"status": "offline", "label": "عدم دسترسی", "note": f"پاسخ ناموفق (کد {code})."})
            except Exception:
                # For Telegram public pages/network limits, keep a non-fake unknown/offline signal.
                row.update({"status": "unknown", "label": "نامشخص", "note": "عدم امکان بررسی خودکار در حال حاضر؛ لینک ثبت شده است."})
        items.append(row)
    return jsonify(items)

@app.post("/api/contact")
def contact():
    b=request.get_json(silent=True) or request.form
    name=str(b.get("name","")).strip()[:80]; kind=str(b.get("kind","پیام")).strip()[:40]; msg=str(b.get("message","")).strip()[:3000]
    if len(name)<2 or len(msg)<3: return jsonify(error="نام و متن پیام را کامل وارد کن."),400
    with db() as c: c.execute("INSERT INTO messages(name,kind,message,created_at) VALUES(?,?,?,?)",(name,kind,msg,stamp()))
    return jsonify(ok=True,message="پیام با موفقیت ذخیره شد.")

@app.route("/api/suggestions",methods=["GET","POST"])
def suggestions():
    if request.method=="POST":
        b=request.get_json(silent=True) or request.form
        title=str(b.get("title","")).strip()[:100]; desc=str(b.get("description","")).strip()[:1000]
        if len(title)<3: return jsonify(error="عنوان پیشنهاد باید حداقل ۳ نویسه باشد."),400
        with db() as c: c.execute("INSERT INTO suggestions(title,description,created_at) VALUES(?,?,?)",(title,desc,stamp()))
        return jsonify(ok=True,message="پیشنهاد ثبت شد.")
    with db() as c: rows=c.execute("SELECT id,title,description,created_at,votes FROM suggestions ORDER BY votes DESC,id DESC LIMIT 100").fetchall()
    return jsonify([dict(x) for x in rows])

@app.post("/api/suggestions/<int:item_id>/vote")
def vote(item_id):
    with db() as c:
        if not c.execute("SELECT 1 FROM suggestions WHERE id=?",(item_id,)).fetchone(): return jsonify(error="پیشنهاد پیدا نشد."),404
        try: c.execute("INSERT INTO votes(suggestion_id,visitor) VALUES(?,?)",(item_id,visitor()))
        except sqlite3.IntegrityError: return jsonify(error="قبلاً به این پیشنهاد رأی داده‌ای."),409
        c.execute("UPDATE suggestions SET votes=votes+1 WHERE id=?",(item_id,))
    return jsonify(ok=True)

@app.post("/api/shorten")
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
    page = """<!doctype html><html lang="fa" dir="rtl"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex">
<title>{{ item.title }} | محمد استودیو</title>
<style>
body{margin:0;background:#071225;color:#eef3ff;font-family:Tahoma,Arial,sans-serif;line-height:1.9}
main{max-width:920px;margin:28px auto;padding:20px}
.card{background:#0d1b35;border:1px solid #29466f;border-radius:18px;padding:clamp(18px,4vw,36px)}
a{color:#45d9ff}.muted{color:#9eaccb;font-size:12px}
img,video{max-width:100%;border-radius:12px;background:#000;display:block}
.textbox{white-space:pre-wrap;overflow-wrap:anywhere;background:#061020;border:1px solid #28466d;border-radius:12px;padding:16px;font-size:14px}
.btn{display:inline-block;background:#45d9ff;color:#061225;padding:10px 16px;border-radius:9px;text-decoration:none;font-weight:bold;margin-top:10px}
.meta{display:flex;gap:10px;flex-wrap:wrap;margin:10px 0 18px}.meta span{background:#08172d;border:1px solid #29466f;border-radius:20px;padding:4px 10px;font-size:11px;color:#b8c8e6}
</style></head><body><main>
<p><a href="/">← بازگشت به محمد استودیو</a></p>
<div class="card">
  <div class="muted">لینک اشتراک‌گذاری ساخته‌شده در محمد استودیو</div>
  <h1 style="margin:8px 0 6px">{{ item.title }}</h1>
  <div class="meta"><span>نوع: {{ item.kind }}</span><span>تاریخ: {{ item.created_at[:10] }}</span>{% if item.original_name %}<span>فایل: {{ item.original_name }}</span>{% endif %}</div>
  {% if item.content_text %}
    <h3>متن</h3>
    <div class="textbox">{{ item.content_text }}</div>
  {% endif %}
  {% if media_url %}
    {% if item.kind == 'image' %}
      <h3>تصویر</h3>
      <img src="{{ media_url }}" alt="{{ item.title }}">
    {% elif item.kind == 'video' %}
      <h3>ویدیو</h3>
      <video controls src="{{ media_url }}"></video>
    {% elif item.kind == 'audio' %}
      <h3>فایل صوتی</h3>
      <audio controls src="{{ media_url }}" style="width:100%"></audio>
    {% elif item.kind == 'pdf' %}
      <h3>فایل PDF</h3>
      <p><a class="btn" href="{{ media_url }}" target="_blank" rel="noopener">باز کردن PDF</a></p>
    {% else %}
      <h3>فایل</h3>
      <p><a class="btn" href="{{ media_url }}" download>دانلود فایل</a></p>
    {% endif %}
    <p class="muted" style="margin-top:14px">لینک مستقیم فایل: <a href="{{ media_url }}">{{ media_url }}</a></p>
  {% endif %}
</div></main></body></html>"""
    return render_template_string(page, item=item, media_url=media_url)


@app.errorhandler(413)
def request_entity_too_large(_error):
    return jsonify(error="حجم فایل بیشتر از حد مجاز ۲۵ مگابایت است."), 413

LOGIN='''<!doctype html><html lang="fa" dir="rtl"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>ورود مدیر</title><style>body{background:#071225;color:white;font-family:Tahoma;display:grid;place-items:center;min-height:100vh}.box{padding:28px;background:#0a1b33;border:1px solid #164a79;border-radius:18px;width:min(400px,85vw)}input,button{box-sizing:border-box;width:100%;padding:13px;margin-top:12px;border-radius:9px}input{background:#061020;color:white;border:1px solid #24527c}button{background:#00d8ef;font-weight:bold}</style><div class="box"><h1>ورود مدیر</h1>{% if error %}<p>{{error}}</p>{% endif %}<form method="post"><input name="password" type="password" placeholder="رمز مدیر" required><button>ورود</button></form></div></html>'''
PANEL='''<!doctype html><html lang="fa" dir="rtl"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>مدیریت محمد استودیو</title><style>body{background:#061020;color:white;font-family:Tahoma}.wrap{max-width:900px;margin:30px auto;padding:18px}.card{background:#0a1b33;border:1px solid #17436c;border-radius:15px;padding:20px;margin:15px 0}input,textarea{width:100%;box-sizing:border-box;background:#061020;color:white;border:1px solid #25547c;border-radius:8px;padding:11px;margin:8px 0}button,a{display:inline-block;background:#00d8ef;color:#031225;padding:10px 18px;border-radius:8px;text-decoration:none;border:0;margin:8px 0}</style><div class="wrap"><h1>پنل مدیریت محمد استودیو</h1><a href="/">مشاهده سایت</a><a href="/admin/blog">مدیریت وبلاگ و مطالب</a><a href="/admin/logout">خروج</a>{% if saved %}<p>ذخیره شد.</p>{% endif %}<form method="post"><div class="card"><h2>ارتباط</h2><input name="contact" value="{{data.contact}}"></div>{% for p in data.projects %}<div class="card"><h2>ربات {{loop.index}}</h2><input name="title_{{loop.index0}}" value="{{p.title}}"><textarea name="description_{{loop.index0}}">{{p.description}}</textarea><input name="url_{{loop.index0}}" value="{{p.url}}"><label><input type="checkbox" name="delete_{{loop.index0}}" value="1" style="width:auto"> حذف</label></div>{% endfor %}<div class="card"><h2>ربات جدید</h2><input name="new_title" placeholder="نام"><textarea name="new_description" placeholder="توضیحات"></textarea><input name="new_url" placeholder="https://t.me/..."></div>{% for p in data.get("portfolio",[]) %}<div class="card"><h2>پروژه سایت {{loop.index}}</h2><input name="portfolio_title_{{loop.index0}}" value="{{p.title}}" placeholder="عنوان پروژه"><textarea name="portfolio_description_{{loop.index0}}" placeholder="توضیحات">{{p.description}}</textarea><input name="portfolio_category_{{loop.index0}}" value="{{p.category}}" placeholder="دسته‌بندی؛ مثلاً پروژه وب"><input name="portfolio_url_{{loop.index0}}" value="{{p.url}}" placeholder="لینک پروژه (اختیاری)"><input name="portfolio_image_{{loop.index0}}" value="{{p.image}}" placeholder="آدرس تصویر (اختیاری)"><label><input type="checkbox" name="portfolio_delete_{{loop.index0}}" value="1" style="width:auto"> حذف پروژه</label></div>{% endfor %}<div class="card"><h2>افزودن پروژه جدید</h2><input name="portfolio_new_title" placeholder="عنوان پروژه"><textarea name="portfolio_new_description" placeholder="توضیحات پروژه"></textarea><input name="portfolio_new_category" placeholder="دسته‌بندی"><input name="portfolio_new_url" placeholder="لینک پروژه (اختیاری)"><input name="portfolio_new_image" placeholder="آدرس تصویر (اختیاری)"></div><button>ذخیره تغییرات</button></form></div>'''


BLOG_ADMIN = """<!doctype html><html lang="fa" dir="rtl"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>مدیریت وبلاگ | محمد استودیو</title><style>body{background:#071225;color:#eef3ff;font-family:Tahoma;line-height:1.9}.wrap{max-width:1050px;margin:25px auto;padding:16px}.card{background:#0d1b35;border:1px solid #28436b;border-radius:15px;padding:18px;margin:14px 0}input,textarea,select{width:100%;box-sizing:border-box;background:#061020;color:white;border:1px solid #355477;border-radius:8px;padding:11px;margin:6px 0 12px}textarea{min-height:120px}button,.btn{display:inline-block;background:#45d9ff;color:#061225;padding:10px 17px;border-radius:8px;border:0;text-decoration:none;cursor:pointer;margin:5px}.muted{color:#9eaccb;font-size:12px}.draft{color:#ffd27b}.published{color:#6ef0b1}.row{display:flex;justify-content:space-between;gap:12px;align-items:center;flex-wrap:wrap}</style><main class="wrap"><h1>مدیریت وبلاگ و مطالب</h1><p class="muted">مطالب پیش‌نویس فقط در پنل مدیریت دیده می‌شوند؛ برای نمایش عمومی، وضعیت را روی «منتشرشده» بگذار.</p><a class="btn" href="/admin">بازگشت به پنل مدیریت</a><a class="btn" href="/#blog">مشاهده وبلاگ</a><section class="card"><h2>{{ "ویرایش مطلب" if post else "نوشتن مطلب جدید" }}</h2><form method="post" action="/admin/blog/save"><input type="hidden" name="id" value="{{ post.id if post else '' }}"><label>عنوان مطلب</label><input name="title" maxlength="160" required value="{{ post.title if post else '' }}"><label>دسته‌بندی</label><input name="category" maxlength="60" required value="{{ post.category if post else 'آموزش و فناوری' }}"><label>خلاصه مطلب</label><textarea name="excerpt" maxlength="400" required>{{ post.excerpt if post else '' }}</textarea><label>متن کامل</label><textarea name="content" maxlength="30000" required>{{ post.content if post else '' }}</textarea><label>وضعیت</label><select name="status"><option value="draft" {% if not post or post.status == 'draft' %}selected{% endif %}>پیش‌نویس — فقط در پنل مدیریت</option><option value="published" {% if post and post.status == 'published' %}selected{% endif %}>منتشرشده — قابل مشاهده برای همه</option></select><button type="submit">ذخیره مطلب</button><a class="btn" href="/admin/blog">لغو</a></form></section><h2>مطالب ثبت‌شده</h2>{% for item in posts %}<section class="card"><div class="row"><b>{{ item.title }}</b><span class="{{ 'published' if item.status == 'published' else 'draft' }}">{{ 'منتشرشده' if item.status == 'published' else 'پیش‌نویس' }}</span></div><p class="muted">{{ item.category }} · آخرین ویرایش: {{ item.updated_at[:10] }}</p><a class="btn" href="/admin/blog?edit={{ item.id }}">ویرایش</a>{% if item.status == 'published' %}<a class="btn" href="/blog/{{ item.id }}" target="_blank">مشاهده مطلب</a>{% endif %}<form method="post" action="/admin/blog/delete/{{ item.id }}" style="display:inline" onsubmit="return confirm('این مطلب حذف شود؟')"><button type="submit">حذف</button></form></section>{% else %}<section class="card">هنوز مطلبی ثبت نشده است.</section>{% endfor %}</main></html>"""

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

@app.route("/admin",methods=["GET","POST"])
def admin():
    password=os.environ.get("ADMIN_PASSWORD")
    if not password: return "برای فعال‌سازی پنل، متغیر محیطی ADMIN_PASSWORD را در Runflare تنظیم کن.",503
    if not session.get("admin_ok"):
        error=None
        if request.method=="POST":
            if secrets.compare_digest(request.form.get("password",""),password): session["admin_ok"]=True; return redirect(url_for("admin"))
            error="رمز عبور نادرست است."
        return render_template_string(LOGIN,error=error),401 if error else 200
    data,saved=load_data(),False
    if request.method=="POST":
        contact_url=request.form.get("contact","").strip()
        if not contact_url.startswith("https://t.me/"): abort(400)
        data["contact"]=contact_url; updated=[]
        for i,p in enumerate(data["projects"]):
            if request.form.get(f"delete_{i}")=="1": continue
            title=request.form.get(f"title_{i}",p["title"]).strip()[:100]; desc=request.form.get(f"description_{i}",p.get("description","")).strip()[:500]; url=request.form.get(f"url_{i}",p["url"]).strip()
            if not title or not url.startswith("https://t.me/"): abort(400)
            updated.append({"title":title,"description":desc,"url":url})
        nt=request.form.get("new_title","").strip()[:100]; nd=request.form.get("new_description","").strip()[:500]; nu=request.form.get("new_url","").strip()
        if nt or nu:
            if not nt or not nu.startswith("https://t.me/"): abort(400)
            updated.append({"title":nt,"description":nd,"url":nu})
        data["projects"]=updated
        portfolio=[]
        for i,p in enumerate(data.get("portfolio",[])):
            if request.form.get(f"portfolio_delete_{i}")=="1": continue
            title=request.form.get(f"portfolio_title_{i}","").strip()[:100]
            desc=request.form.get(f"portfolio_description_{i}","").strip()[:1000]
            category=request.form.get(f"portfolio_category_{i}","").strip()[:60] or "پروژه"
            url=request.form.get(f"portfolio_url_{i}","").strip()[:500]
            image=request.form.get(f"portfolio_image_{i}","").strip()[:500]
            if not title: abort(400)
            if url and not url.startswith(("https://","http://")): abort(400)
            if image and not (image.startswith(("https://","http://","/"))): abort(400)
            portfolio.append({"title":title,"description":desc,"category":category,"url":url,"image":image})
        nt=request.form.get("portfolio_new_title","").strip()[:100]
        nd=request.form.get("portfolio_new_description","").strip()[:1000]
        nc=request.form.get("portfolio_new_category","").strip()[:60] or "پروژه"
        nu=request.form.get("portfolio_new_url","").strip()[:500]
        ni=request.form.get("portfolio_new_image","").strip()[:500]
        if nt or nd or nu or ni:
            if not nt: abort(400)
            if nu and not nu.startswith(("https://","http://")): abort(400)
            if ni and not (ni.startswith(("https://","http://","/"))): abort(400)
            portfolio.append({"title":nt,"description":nd,"category":nc,"url":nu,"image":ni})
        data["portfolio"]=portfolio
        DATA_FILE.write_text(json.dumps(data,ensure_ascii=False,indent=2),encoding="utf-8"); saved=True
    return render_template_string(PANEL,data=data,saved=saved)
@app.get("/admin/logout")
def logout(): session.clear(); return redirect(url_for("admin"))
if __name__=="__main__": app.run(host="0.0.0.0",port=int(os.environ.get("PORT","3000")),debug=False)
