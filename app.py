import os
import json
import hmac
import hashlib
import sqlite3
import asyncio
import urllib.parse
from pathlib import Path
from datetime import datetime, timezone, date
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field
from aiogram import Bot, Dispatcher
from aiogram.filters import Command
from aiogram.types import Message, MenuButtonWebApp, WebAppInfo

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
INDEX_FILE = STATIC_DIR / "index.html"

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))
WEBAPP_URL = os.getenv("WEBAPP_URL", "https://lucky-box-tart.onrender.com").strip()
CHANNEL = os.getenv("CHANNEL", "@giftneon").strip()
DB_PATH = os.getenv("DB_PATH", str(BASE_DIR / "lucky_box.db"))

CATALOG = {
    "heart": ("Сердце с бантиком 💝", 150),
    "bear": ("Мишка 🧸", 150),
    "rose": ("Роза 🌹", 250),
    "gift": ("Подарок 🎁", 300),
    "cake": ("Торт 🎂", 450),
    "bouquet": ("Букет 💐", 500),
    "rocket": ("Ракета 🚀", 600),
    "trophy": ("Кубок 🏆", 1000),
    "ring": ("Кольцо 💍", 1200),
    "diamond": ("Алмаз 💎", 1500),
}

def db():
    con = sqlite3.connect(DB_PATH, timeout=20)
    con.row_factory = sqlite3.Row
    return con

def init_db():
    with db() as con:
        con.executescript("""
        CREATE TABLE IF NOT EXISTS users(
            user_id INTEGER PRIMARY KEY,
            name TEXT NOT NULL DEFAULT 'Игрок',
            points INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            notifications_enabled INTEGER NOT NULL DEFAULT 0,
            last_notification_date TEXT
        );
        CREATE TABLE IF NOT EXISTS inventory(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            sku TEXT NOT NULL,
            name TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS daily_claims(
            user_id INTEGER NOT NULL,
            claim_date TEXT NOT NULL,
            PRIMARY KEY(user_id, claim_date)
        );
        CREATE TABLE IF NOT EXISTS promo_codes(
            code TEXT PRIMARY KEY,
            points INTEGER NOT NULL,
            max_uses INTEGER NOT NULL,
            uses INTEGER NOT NULL DEFAULT 0,
            active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS promo_uses(
            code TEXT NOT NULL,
            user_id INTEGER NOT NULL,
            used_at TEXT NOT NULL,
            PRIMARY KEY(code, user_id)
        );
        CREATE INDEX IF NOT EXISTS idx_inventory_user ON inventory(user_id);
        """)
        # Upgrade databases created by earlier versions.
        cols = {r["name"] for r in con.execute("PRAGMA table_info(users)").fetchall()}
        if "notifications_enabled" not in cols:
            con.execute("ALTER TABLE users ADD COLUMN notifications_enabled INTEGER NOT NULL DEFAULT 0")
        if "last_notification_date" not in cols:
            con.execute("ALTER TABLE users ADD COLUMN last_notification_date TEXT")

def now_iso():
    return datetime.now(timezone.utc).isoformat()

def ensure_user(user_id: int, name: str):
    clean_name = (name or "Игрок")[:80]
    with db() as con:
        con.execute(
            """INSERT INTO users(user_id,name,points,created_at)
               VALUES(?,?,0,?) ON CONFLICT(user_id) DO UPDATE SET name=excluded.name""",
            (user_id, clean_name, now_iso())
        )

def user_row(user_id: int):
    with db() as con:
        row = con.execute("SELECT * FROM users WHERE user_id=?", (user_id,)).fetchone()
        return dict(row) if row else None

def add_points(user_id: int, amount: int):
    if amount <= 0:
        raise ValueError("Сумма должна быть положительной")
    with db() as con:
        con.execute("UPDATE users SET points=points+? WHERE user_id=?", (amount, user_id))

def validate_init_data(init_data: str):
    if not BOT_TOKEN or not init_data:
        raise HTTPException(401, "Открой Mini App через Telegram")
    try:
        parsed = dict(urllib.parse.parse_qsl(init_data, keep_blank_values=True))
        received_hash = parsed.pop("hash", "")
        if not received_hash:
            raise ValueError("missing hash")
        data_check = "\n".join(f"{k}={v}" for k, v in sorted(parsed.items()))
        secret_key = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
        calculated = hmac.new(secret_key, data_check.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(calculated, received_hash):
            raise ValueError("bad hash")
        auth_date = int(parsed.get("auth_date", "0"))
        if abs(datetime.now(timezone.utc).timestamp() - auth_date) > 86400:
            raise ValueError("expired")
        user = json.loads(parsed.get("user", "{}"))
        user_id = int(user["id"])
        first = user.get("first_name", "")
        last = user.get("last_name", "")
        username = user.get("username", "")
        name = (first + (" " + last if last else "")).strip() or (f"@{username}" if username else "Игрок")
        return user_id, name
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(401, "Не удалось подтвердить вход Telegram")

async def identity(request: Request):
    raw = request.headers.get("X-Telegram-Init-Data", "")
    user_id, name = validate_init_data(raw)
    ensure_user(user_id, name)
    return user_id, name

async def is_channel_member(user_id: int):
    if not BOT_TOKEN:
        return False
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/getChatMember"
    try:
        async with httpx.AsyncClient(timeout=8) as client:
            response = await client.get(url, params={"chat_id": CHANNEL, "user_id": user_id})
            data = response.json()
        if not data.get("ok"):
            return False
        status = data["result"].get("status")
        return status in ("creator", "administrator", "member") or (
            status == "restricted" and data["result"].get("is_member") is True
        )
    except Exception:
        return False

def admin_only(user_id: int):
    if not ADMIN_ID or user_id != ADMIN_ID:
        raise HTTPException(403, "Доступ только для администратора")

class PromoCreate(BaseModel):
    code: str = Field(min_length=3, max_length=24)
    points: int = Field(gt=0, le=100000)
    max_uses: int = Field(gt=0, le=100000)

class PointsChange(BaseModel):
    user_id: int
    amount: int = Field(gt=0, le=1000000)

class PromoRedeem(BaseModel):
    code: str = Field(min_length=3, max_length=24)

async def notify_loop(bot: Bot):
    messages = [
        "❄️ В LUCKY BOX заглянуло немного зимнего настроения. Забери ежедневный бонус!",
        "🎁 Маленькое напоминание: твой ежедневный бонус уже ждёт в LUCKY BOX.",
        "✨ Новая попытка побить личный рекорд? Загляни в LUCKY BOX!",
        "🧸 Пусть день будет уютным! Загляни за бонусом и пополни коллекцию."
    ]
    index = 0
    while True:
        today = date.today().isoformat()
        with db() as con:
            rows = con.execute(
                "SELECT user_id FROM users WHERE notifications_enabled=1 AND (last_notification_date IS NULL OR last_notification_date<>?)",
                (today,)
            ).fetchall()
        for row in rows:
            uid = int(row["user_id"])
            try:
                await bot.send_message(uid, messages[index % len(messages)], reply_markup=None)
                with db() as con:
                    con.execute("UPDATE users SET last_notification_date=? WHERE user_id=?", (today, uid))
            except Exception:
                # A user may have blocked the bot; do not repeatedly retry that user today.
                with db() as con:
                    con.execute("UPDATE users SET last_notification_date=? WHERE user_id=?", (today, uid))
        index += 1
        await asyncio.sleep(3600)

bot_instance = None
polling_task = None
notify_task = None
dp = Dispatcher()

@dp.message(Command("start"))
async def start_cmd(message: Message):
    if message.from_user:
        ensure_user(message.from_user.id, message.from_user.full_name or "Игрок")
    await message.answer(
        "✨ Добро пожаловать в LUCKY BOX!\n\n"
        "Открой игровое приложение кнопкой ниже. Здесь тебя ждут бесплатные мини-игры, "
        "ежедневные бонусы и коллекция виртуальных подарков.",
        reply_markup=None
    )

@dp.message(Command("notify_on"))
async def notify_on_cmd(message: Message):
    if message.from_user:
        ensure_user(message.from_user.id, message.from_user.full_name or "Игрок")
        with db() as con:
            con.execute("UPDATE users SET notifications_enabled=1 WHERE user_id=?", (message.from_user.id,))
    await message.answer("🔔 Напоминания включены. Их можно отключить командой /notify_off.")

@dp.message(Command("notify_off"))
async def notify_off_cmd(message: Message):
    if message.from_user:
        with db() as con:
            con.execute("UPDATE users SET notifications_enabled=0 WHERE user_id=?", (message.from_user.id,))
    await message.answer("🔕 Напоминания отключены.")

@asynccontextmanager
async def lifespan(app: FastAPI):
    global bot_instance, polling_task, notify_task
    init_db()
    if BOT_TOKEN:
        bot_instance = Bot(BOT_TOKEN)
        try:
            await bot_instance.set_chat_menu_button(
                menu_button=MenuButtonWebApp(text="Открыть LUCKY BOX", web_app=WebAppInfo(url=WEBAPP_URL))
            )
        except Exception:
            pass
        polling_task = asyncio.create_task(dp.start_polling(bot_instance, handle_signals=False))
        notify_task = asyncio.create_task(notify_loop(bot_instance))
    yield
    for task in (polling_task, notify_task):
        if task:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
    if bot_instance:
        await bot_instance.session.close()

app = FastAPI(title="LUCKY BOX", lifespan=lifespan)

@app.middleware("http")
async def subscription_protection(request: Request, call_next):
    # Every API endpoint except the access check requires a valid Telegram session
    # and an active channel subscription. The static app remains reachable so
    # users can see the subscription gate.
    if request.url.path.startswith("/api/") and request.url.path != "/api/access":
        try:
            user_id, _ = await identity(request)
            if not await is_channel_member(user_id):
                return JSONResponse(
                    status_code=403,
                    content={"detail": "Сначала подпишись на канал @giftneon"}
                )
        except HTTPException as exc:
            return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})
    return await call_next(request)

@app.get("/")
async def home():
    if not INDEX_FILE.exists():
        return JSONResponse(
            status_code=500,
            content={"error": "Не найден static/index.html. Проверь точное имя файла без точки в конце."}
        )
    return FileResponse(INDEX_FILE)

@app.get("/health")
async def health():
    return {"ok": True}

@app.get("/api/access")
async def access(request: Request):
    user_id, name = await identity(request)
    subscribed = await is_channel_member(user_id)
    if subscribed:
        with db() as con:
            con.execute("INSERT OR IGNORE INTO users(user_id,name,points,created_at) VALUES(?,?,0,?)",
                        (user_id, name, now_iso()))
    return {"subscribed": subscribed, "channel": CHANNEL, "is_admin": bool(ADMIN_ID and user_id == ADMIN_ID)}

@app.get("/api/profile")
async def profile(request: Request):
    user_id, _ = await identity(request)
    row = user_row(user_id)
    with db() as con:
        items = con.execute(
            "SELECT id,sku,name,created_at FROM inventory WHERE user_id=? ORDER BY id DESC",
            (user_id,)
        ).fetchall()
    return {
        "id": user_id, "name": row["name"], "points": row["points"],
        "items": [dict(x) for x in items],
        "is_admin": bool(ADMIN_ID and user_id == ADMIN_ID),
        "notifications_enabled": bool(row["notifications_enabled"])
    }

@app.post("/api/daily")
async def daily(request: Request):
    user_id, _ = await identity(request)
    today = date.today().isoformat()
    with db() as con:
        try:
            con.execute("INSERT INTO daily_claims(user_id,claim_date) VALUES(?,?)", (user_id, today))
        except sqlite3.IntegrityError:
            return {"ok": False, "message": "Сегодня бонус уже получен", "points": user_row(user_id)["points"]}
        con.execute("UPDATE users SET points=points+25 WHERE user_id=?", (user_id,))
    return {"ok": True, "earned": 25, "points": user_row(user_id)["points"]}

@app.post("/api/buy/{sku}")
async def buy(sku: str, request: Request):
    user_id, _ = await identity(request)
    if sku not in CATALOG:
        raise HTTPException(404, "Такого подарка нет")
    name, price = CATALOG[sku]
    with db() as con:
        row = con.execute("SELECT points FROM users WHERE user_id=?", (user_id,)).fetchone()
        if not row or row["points"] < price:
            raise HTTPException(400, "Недостаточно кристаллов")
        con.execute("UPDATE users SET points=points-? WHERE user_id=?", (price, user_id))
        con.execute("INSERT INTO inventory(user_id,sku,name,created_at) VALUES(?,?,?,?)",
                    (user_id, sku, name, now_iso()))
    return {"ok": True, "points": user_row(user_id)["points"], "item": name}

@app.post("/api/promo/redeem")
async def redeem_promo(body: PromoRedeem, request: Request):
    user_id, _ = await identity(request)
    code = body.code.strip().upper()
    with db() as con:
        promo = con.execute("SELECT * FROM promo_codes WHERE code=?", (code,)).fetchone()
        if not promo or not promo["active"] or promo["uses"] >= promo["max_uses"]:
            raise HTTPException(400, "Промокод недействителен или закончились активации")
        try:
            con.execute("INSERT INTO promo_uses(code,user_id,used_at) VALUES(?,?,?)", (code, user_id, now_iso()))
        except sqlite3.IntegrityError:
            raise HTTPException(400, "Ты уже использовал этот промокод")
        con.execute("UPDATE promo_codes SET uses=uses+1 WHERE code=?", (code,))
        con.execute("UPDATE users SET points=points+? WHERE user_id=?", (promo["points"], user_id))
    return {"ok": True, "earned": promo["points"], "points": user_row(user_id)["points"]}

@app.get("/api/leaderboard")
async def leaderboard(request: Request):
    user_id, _ = await identity(request)
    with db() as con:
        rows = con.execute(
            "SELECT user_id,name,points FROM users ORDER BY points DESC, user_id ASC LIMIT 50"
        ).fetchall()
    leaders = [{"id": r["user_id"], "name": r["name"], "points": r["points"]} for r in rows]
    for i, row in enumerate(leaders, 1):
        row["rank"] = i
        row["is_me"] = row["id"] == user_id
    return {"leaders": leaders}

@app.post("/api/notifications")
async def notifications(request: Request):
    user_id, _ = await identity(request)
    body = await request.json()
    enabled = bool(body.get("enabled", False))
    with db() as con:
        con.execute("UPDATE users SET notifications_enabled=? WHERE user_id=?", (1 if enabled else 0, user_id))
    return {"ok": True, "enabled": enabled}

@app.get("/api/admin/summary")
async def admin_summary(request: Request):
    user_id, _ = await identity(request)
    admin_only(user_id)
    with db() as con:
        users = con.execute("SELECT COUNT(*) n, COALESCE(SUM(points),0) p FROM users").fetchone()
        items = con.execute("SELECT COUNT(*) n FROM inventory").fetchone()["n"]
        promos = con.execute("SELECT COUNT(*) n FROM promo_codes WHERE active=1").fetchone()["n"]
    return {"users": users["n"], "points": users["p"], "items": items, "active_promos": promos}

@app.get("/api/admin/users")
async def admin_users(request: Request):
    user_id, _ = await identity(request)
    admin_only(user_id)
    with db() as con:
        rows = con.execute(
            """SELECT u.user_id,u.name,u.points,COUNT(i.id) AS items
               FROM users u LEFT JOIN inventory i ON i.user_id=u.user_id
               GROUP BY u.user_id ORDER BY u.points DESC LIMIT 100"""
        ).fetchall()
    return {"users": [{"id": r["user_id"], "name": r["name"], "points": r["points"], "items": r["items"]} for r in rows]}

@app.post("/api/admin/points")
async def admin_points(body: PointsChange, request: Request):
    user_id, _ = await identity(request)
    admin_only(user_id)
    with db() as con:
        exists = con.execute("SELECT 1 FROM users WHERE user_id=?", (body.user_id,)).fetchone()
        if not exists:
            raise HTTPException(404, "Игрок не найден")
        con.execute("UPDATE users SET points=points+? WHERE user_id=?", (body.amount, body.user_id))
    return {"ok": True}

@app.get("/api/admin/promos")
async def admin_promos(request: Request):
    user_id, _ = await identity(request)
    admin_only(user_id)
    with db() as con:
        rows = con.execute("SELECT code,points,max_uses,uses,active FROM promo_codes ORDER BY created_at DESC").fetchall()
    return {"promos": [dict(r) for r in rows]}

@app.post("/api/admin/promos")
async def create_promo(body: PromoCreate, request: Request):
    user_id, _ = await identity(request)
    admin_only(user_id)
    code = body.code.strip().upper()
    try:
        with db() as con:
            con.execute(
                "INSERT INTO promo_codes(code,points,max_uses,created_at) VALUES(?,?,?,?)",
                (code, body.points, body.max_uses, now_iso())
            )
    except sqlite3.IntegrityError:
        raise HTTPException(400, "Такой промокод уже существует")
    return {"ok": True, "code": code}

@app.post("/api/admin/promos/{code}/disable")
async def disable_promo(code: str, request: Request):
    user_id, _ = await identity(request)
    admin_only(user_id)
    with db() as con:
        con.execute("UPDATE promo_codes SET active=0 WHERE code=?", (code.upper(),))
    return {"ok": True}

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("app:app", host="0.0.0.0", port=int(os.getenv("PORT", "10000")), workers=1)
