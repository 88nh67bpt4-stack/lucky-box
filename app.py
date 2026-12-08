
import os
import json
import hmac
import hashlib
import sqlite3
import asyncio
import logging
import secrets
import string
from pathlib import Path
from datetime import datetime, timezone, date
from urllib.parse import parse_qsl
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field
from aiogram import Bot, Dispatcher
from aiogram.filters import CommandStart
from aiogram.types import (
    Message,
    WebAppInfo,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
)

# =========================================================
# CONFIG
# =========================================================

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("lucky-box")

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_ID = int(os.getenv("ADMIN_ID", "0") or "0")
MODERATOR_IDS = {5377572209}
CHANNEL = os.getenv("CHANNEL", "@giftneon").strip()
WEBAPP_URL = os.getenv(
    "WEBAPP_URL",
    "https://lucky-box-tart.onrender.com"
).strip()

DB_PATH = os.getenv("DB_PATH", "lucky_box.db")
BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
INDEX_FILE = STATIC_DIR / "index.html"

SPECIAL_USER_ID = 5377572209
SPECIAL_NAME = "Мухалёва Перданастасия Жиробасовна"

bot = Bot(BOT_TOKEN) if BOT_TOKEN else None
dp = Dispatcher() if BOT_TOKEN else None
polling_task = None

# =========================================================
# DATABASE
# =========================================================

def db():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def now_text():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def today():
    return date.today().isoformat()


def init_db():
    with db() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS users(
            id INTEGER PRIMARY KEY,
            name TEXT DEFAULT '',
            username TEXT DEFAULT '',
            points INTEGER DEFAULT 0,
            blocked INTEGER DEFAULT 0,
            notifications INTEGER DEFAULT 0,
            created_at TEXT DEFAULT '',
            last_seen TEXT DEFAULT ''
        );

        CREATE TABLE IF NOT EXISTS inventory(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            item TEXT NOT NULL,
            created_at TEXT DEFAULT ''
        );

        CREATE TABLE IF NOT EXISTS activity(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            action TEXT NOT NULL,
            details TEXT DEFAULT '',
            created_at TEXT DEFAULT ''
        );

        CREATE TABLE IF NOT EXISTS daily_bonus_claims(
            user_id INTEGER NOT NULL,
            day TEXT NOT NULL,
            PRIMARY KEY(user_id, day)
        );

        CREATE TABLE IF NOT EXISTS daily_box_claims(
            user_id INTEGER NOT NULL,
            day TEXT NOT NULL,
            PRIMARY KEY(user_id, day)
        );

        CREATE TABLE IF NOT EXISTS game_claims(
            user_id INTEGER NOT NULL,
            game TEXT NOT NULL,
            day TEXT NOT NULL,
            score TEXT DEFAULT '',
            PRIMARY KEY(user_id, game, day)
        );

        CREATE TABLE IF NOT EXISTS promo_codes(
            code TEXT PRIMARY KEY,
            amount INTEGER NOT NULL,
            max_uses INTEGER NOT NULL,
            used_count INTEGER DEFAULT 0,
            active INTEGER DEFAULT 1,
            created_at TEXT DEFAULT ''
        );

        CREATE TABLE IF NOT EXISTS promo_uses(
            code TEXT NOT NULL,
            user_id INTEGER NOT NULL,
            created_at TEXT DEFAULT '',
            PRIMARY KEY(code, user_id)
        );

        CREATE TABLE IF NOT EXISTS support_tickets(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            message TEXT NOT NULL,
            status TEXT DEFAULT 'Открыто',
            answer TEXT DEFAULT '',
            created_at TEXT DEFAULT ''
        );
        """)

        # Migration for older databases
        cols = {
            row["name"]
            for row in c.execute("PRAGMA table_info(users)").fetchall()
        }
        migrations = {
            "name": "TEXT DEFAULT ''",
            "username": "TEXT DEFAULT ''",
            "points": "INTEGER DEFAULT 0",
            "blocked": "INTEGER DEFAULT 0",
            "notifications": "INTEGER DEFAULT 0",
            "created_at": "TEXT DEFAULT ''",
            "last_seen": "TEXT DEFAULT ''",
        }
        for name, definition in migrations.items():
            if name not in cols:
                c.execute(f"ALTER TABLE users ADD COLUMN {name} {definition}")

        c.commit()


def log_activity(user_id, action, details=""):
    with db() as c:
        c.execute(
            "INSERT INTO activity(user_id,action,details,created_at) VALUES(?,?,?,?)",
            (user_id, action, str(details)[:500], now_text())
        )


def get_user(user_id):
    with db() as c:
        return c.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()


def add_points(user_id, amount, action, details=""):
    with db() as c:
        row = c.execute(
            "SELECT points FROM users WHERE id=?", (user_id,)
        ).fetchone()
        if not row:
            raise HTTPException(404, "Пользователь не найден")
        new_balance = max(0, int(row["points"]) + int(amount))
        c.execute("UPDATE users SET points=? WHERE id=?", (new_balance, user_id))
        c.execute(
            "INSERT INTO activity(user_id,action,details,created_at) VALUES(?,?,?,?)",
            (user_id, action, details, now_text())
        )
        return new_balance


def ensure_user(tg_user):
    uid = int(tg_user["id"])
    first = str(tg_user.get("first_name") or "")
    last = str(tg_user.get("last_name") or "")
    username = str(tg_user.get("username") or "")
    name = (first + " " + last).strip()

    if uid == SPECIAL_USER_ID:
        name = SPECIAL_NAME

    with db() as c:
        old = c.execute("SELECT id FROM users WHERE id=?", (uid,)).fetchone()
        if old:
            c.execute("""
                UPDATE users
                SET name=?, username=?, last_seen=?
                WHERE id=?
            """, (name, username, now_text(), uid))
        else:
            c.execute("""
                INSERT INTO users
                (id,name,username,points,created_at,last_seen)
                VALUES(?,?,?,?,?,?)
            """, (uid, name, username, 25, now_text(), now_text()))
            c.execute("""
                INSERT INTO activity(user_id,action,details,created_at)
                VALUES(?,?,?,?)
            """, (uid, "Регистрация", "Получено 25 стартовых кристаллов", now_text()))
        c.commit()

    return get_user(uid)


# =========================================================
# TELEGRAM WEB APP AUTH
# =========================================================

def validate_init_data(init_data):
    if not BOT_TOKEN or not init_data:
        return None

    try:
        pairs = dict(parse_qsl(init_data, keep_blank_values=True))
        received_hash = pairs.pop("hash", None)
        if not received_hash:
            return None

        auth_date = int(pairs.get("auth_date", "0"))
        current = int(datetime.now(timezone.utc).timestamp())
        if auth_date <= 0 or current - auth_date > 86400 or auth_date > current + 60:
            return None

        data_check = "\n".join(
            f"{key}={value}" for key, value in sorted(pairs.items())
        )
        secret = hmac.new(
            b"WebAppData",
            BOT_TOKEN.encode(),
            hashlib.sha256
        ).digest()
        expected = hmac.new(
            secret,
            data_check.encode(),
            hashlib.sha256
        ).hexdigest()

        if not hmac.compare_digest(expected, received_hash):
            return None

        user_data = json.loads(pairs.get("user", "{}"))
        if not user_data.get("id"):
            return None
        return user_data
    except Exception:
        return None


async def get_session(request: Request, allow_blocked=False):
    raw = request.headers.get("X-Telegram-Init-Data", "")
    tg_user = validate_init_data(raw)
    if not tg_user:
        raise HTTPException(401, "Открой LUCKY BOX через Telegram")

    user = ensure_user(tg_user)
    if user["blocked"] and not allow_blocked:
        raise HTTPException(403, "Доступ к аккаунту ограничен")
    return user


def is_admin_id(uid):
    return uid == ADMIN_ID or uid in MODERATOR_IDS


async def require_admin(request: Request):
    user = await get_session(request)
    if not is_admin_id(int(user["id"])):
        raise HTTPException(403, "Недостаточно прав")
    return user


async def check_subscription(user_id):
    if not bot:
        return False
    try:
        member = await bot.get_chat_member(CHANNEL, user_id)
        return member.status in ("member", "administrator", "creator")
    except Exception as e:
        log.warning("Subscription check failed: %s", e)
        return False


# =========================================================
# TELEGRAM BOT
# =========================================================

if dp:
    @dp.message(CommandStart())
    async def start_command(message: Message):
        u = message.from_user
        if not u:
            return

        tg_user = {
            "id": u.id,
            "first_name": u.first_name,
            "last_name": u.last_name or "",
            "username": u.username or "",
        }
        ensure_user(tg_user)

        greeting = (
            f"Добрый день, {SPECIAL_NAME}!"
            if u.id == SPECIAL_USER_ID
            else f"Привет, {u.first_name}!"
        )

        keyboard = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(
                text="🎄 Открыть LUCKY BOX",
                web_app=WebAppInfo(url=WEBAPP_URL)
            )
        ]])

        await message.answer(
            f"{greeting}\n\n"
            "Добро пожаловать в LUCKY BOX!\n"
            "Играй в мини-игры, собирай достижения, "
            "получай кристаллы и пополняй свою коллекцию.\n\n"
            "Нажми кнопку ниже, чтобы начать приключение.",
            reply_markup=keyboard
        )


# =========================================================
# CATALOG
# =========================================================

ITEMS = {
    "heart": {"name": "Сияющее сердце", "price": 10},
    "rose": {"name": "Розовый бутон", "price": 15},
    "bear": {"name": "Плюшевый мишка", "price": 20},
    "cake": {"name": "Праздничный тортик", "price": 25},
    "bouquet": {"name": "Зимний букет", "price": 30},
    "rocket": {"name": "Космическая ракета", "price": 35},
    "trophy": {"name": "Кубок победителя", "price": 50},
    "diamond": {"name": "Ледяной кристалл", "price": 60},
}

# Одна коробка за 50 кристаллов.
# Содержимое объявляется заранее: платного случайного выпадения нет.
BOXES = {
    "winter_box": {
        "name": "Новогодняя коробка",
        "price": 50,
        "item": "bear",
        "description": "Внутри: плюшевый мишка"
    }
}


# =========================================================
# REQUEST MODELS
# =========================================================

class PromoRedeem(BaseModel):
    code: str


class NotificationBody(BaseModel):
    enabled: bool


class SupportBody(BaseModel):
    message: str = Field(min_length=2, max_length=1500)


class GameClaim(BaseModel):
    game: str
    score: str | int | float = ""


class AdminPoints(BaseModel):
    user_id: int
    amount: int
    reason: str = ""


class AdminBlock(BaseModel):
    user_id: int
    blocked: bool


class AdminMessage(BaseModel):
    user_id: int
    message: str = Field(min_length=1, max_length=3500)


class BroadcastBody(BaseModel):
    message: str = Field(min_length=1, max_length=3500)


class AdminPromo(BaseModel):
    code: str = ""
    amount: int = 50
    uses: int = 3


class AdminReply(BaseModel):
    ticket_id: int
    answer: str = Field(min_length=1, max_length=3000)


# =========================================================
# APP LIFECYCLE
# =========================================================

@asynccontextmanager
async def lifespan(app: FastAPI):
    global polling_task
    init_db()

    if bot and dp:
        async def polling():
            try:
                await dp.start_polling(
                    bot,
                    handle_signals=False,
                    close_bot_session=False
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Telegram polling stopped")

        polling_task = asyncio.create_task(polling())

    yield

    if polling_task:
        polling_task.cancel()
        try:
            await polling_task
        except asyncio.CancelledError:
            pass

    if bot:
        await bot.session.close()


app = FastAPI(title="LUCKY BOX", lifespan=lifespan)


@app.get("/")
async def index():
    if not INDEX_FILE.exists():
        return JSONResponse(
            {"error": "Не найден static/index.html"},
            status_code=404
        )
    return FileResponse(INDEX_FILE)


@app.get("/health")
async def health():
    return {"ok": True, "service": "LUCKY BOX"}


# =========================================================
# ACCESS AND PROFILE
# =========================================================

@app.get("/api/access")
async def access(request: Request):
    try:
        user = await get_session(request, allow_blocked=True)
    except HTTPException as e:
        return JSONResponse({"ok": False, "error": e.detail}, status_code=e.status_code)

    if user["blocked"]:
        return {"ok": False, "blocked": True, "error": "Аккаунт ограничен"}

    subscribed = await check_subscription(int(user["id"]))
    return {
        "ok": True,
        "subscribed": subscribed,
        "blocked": False,
        "is_admin": is_admin_id(int(user["id"])),
        "user": {
            "id": int(user["id"]),
            "name": user["name"],
            "username": user["username"],
        }
    }


@app.get("/api/profile")
async def profile(request: Request):
    user = await get_session(request)
    with db() as c:
        items = c.execute(
            "SELECT item FROM inventory WHERE user_id=? ORDER BY id DESC",
            (user["id"],)
        ).fetchall()
    return {
        "user": {
            "id": int(user["id"]),
            "name": user["name"],
            "username": user["username"],
            "points": int(user["points"]),
            "blocked": bool(user["blocked"]),
            "items": [dict(x) for x in items],
        }
    }


# =========================================================
# DAILY REWARDS
# =========================================================

@app.post("/api/daily")
async def daily(request: Request):
    user = await get_session(request)
    uid = int(user["id"])
    day = today()

    with db() as c:
        exists = c.execute(
            "SELECT 1 FROM daily_bonus_claims WHERE user_id=? AND day=?",
            (uid, day)
        ).fetchone()
        if exists:
            return {"ok": False, "message": "Ежедневный бонус уже получен сегодня"}

        c.execute(
            "INSERT INTO daily_bonus_claims(user_id,day) VALUES(?,?)",
            (uid, day)
        )
        c.execute("UPDATE users SET points=points+25 WHERE id=?", (uid,))
        c.execute(
            "INSERT INTO activity(user_id,action,details,created_at) VALUES(?,?,?,?)",
            (uid, "Ежедневный бонус", "+25 кристаллов", now_text())
        )
        c.commit()

    return {"ok": True, "amount": 25}


@app.post("/api/daily-box")
async def daily_box(request: Request):
    user = await get_session(request)
    uid = int(user["id"])
    day = today()

    with db() as c:
        exists = c.execute(
            "SELECT 1 FROM daily_box_claims WHERE user_id=? AND day=?",
            (uid, day)
        ).fetchone()
        if exists:
            return {"ok": False, "message": "Бесплатный подарок уже получен сегодня"}

        c.execute(
            "INSERT INTO daily_box_claims(user_id,day) VALUES(?,?)",
            (uid, day)
        )
        c.execute("UPDATE users SET points=points+5 WHERE id=?", (uid,))
        c.execute(
            "INSERT INTO activity(user_id,action,details,created_at) VALUES(?,?,?,?)",
            (uid, "Бесплатный подарок", "+5 кристаллов", now_text())
        )
        c.commit()

    return {"ok": True, "reward": 5}


# =========================================================
# GAMES
# =========================================================

ALLOWED_GAMES = {"memory", "reaction", "quiz", "focus", "flies", "snowball", "puzzle"}


@app.post("/api/game/claim")
async def game_claim(body: GameClaim, request: Request):
    user = await get_session(request)
    uid = int(user["id"])
    game = body.game.strip().lower()

    if game not in ALLOWED_GAMES:
        raise HTTPException(400, "Неизвестная игра")

    day = today()
    with db() as c:
        exists = c.execute(
            "SELECT 1 FROM game_claims WHERE user_id=? AND game=? AND day=?",
            (uid, game, day)
        ).fetchone()
        if exists:
            return {"ok": False, "message": "Награда за эту игру уже получена сегодня"}

        c.execute(
            "INSERT INTO game_claims(user_id,game,day,score) VALUES(?,?,?,?)",
            (uid, game, day, str(body.score)[:100])
        )
        c.execute("UPDATE users SET points=points+3 WHERE id=?", (uid,))
        c.execute(
            "INSERT INTO activity(user_id,action,details,created_at) VALUES(?,?,?,?)",
            (uid, "Награда за игру", f"{game}; результат: {body.score}; +3", now_text())
        )
        c.commit()

    return {"ok": True, "reward": 3}


# =========================================================
# CATALOG / SHOP / BOX
# =========================================================

@app.get("/api/catalog")
async def catalog(request: Request):
    await get_session(request)
    return {"items": ITEMS, "boxes": BOXES}


@app.post("/api/buy/{sku}")
async def buy_item(sku: str, request: Request):
    user = await get_session(request)
    if sku not in ITEMS:
        raise HTTPException(404, "Такого предмета нет")

    price = ITEMS[sku]["price"]
    uid = int(user["id"])

    with db() as c:
        row = c.execute("SELECT points FROM users WHERE id=?", (uid,)).fetchone()
        if int(row["points"]) < price:
            raise HTTPException(400, "Недостаточно кристаллов")

        c.execute("UPDATE users SET points=points-? WHERE id=?", (price, uid))
        c.execute(
            "INSERT INTO inventory(user_id,item,created_at) VALUES(?,?,?)",
            (uid, sku, now_text())
        )
        c.execute(
            "INSERT INTO activity(user_id,action,details,created_at) VALUES(?,?,?,?)",
            (uid, "Покупка предмета", f"{sku}; цена {price}", now_text())
        )
        c.commit()

    return {"ok": True, "item": ITEMS[sku]["name"]}


@app.post("/api/box/{box_id}")
async def open_box(box_id: str, request: Request):
    user = await get_session(request)
    if box_id not in BOXES:
        raise HTTPException(404, "Коробка не найдена")

    box = BOXES[box_id]
    uid = int(user["id"])
    price = box["price"]
    item_id = box["item"]

    with db() as c:
        row = c.execute("SELECT points FROM users WHERE id=?", (uid,)).fetchone()
        if int(row["points"]) < price:
            raise HTTPException(400, "Нужно 50 кристаллов для открытия коробки")

        c.execute("UPDATE users SET points=points-? WHERE id=?", (price, uid))
        c.execute(
            "INSERT INTO inventory(user_id,item,created_at) VALUES(?,?,?)",
            (uid, item_id, now_text())
        )
        c.execute(
            "INSERT INTO activity(user_id,action,details,created_at) VALUES(?,?,?,?)",
            (uid, "Открытие коробки", f"{box['name']}; предмет {item_id}", now_text())
        )
        c.commit()

    return {
        "ok": True,
        "box": box["name"],
        "item_id": item_id,
        "item": ITEMS[item_id]["name"]
    }


# =========================================================
# LEADERBOARD
# =========================================================

@app.get("/api/leaderboard")
async def leaderboard(request: Request):
    await get_session(request)
    with db() as c:
        rows = c.execute("""
            SELECT name,username,points
            FROM users
            WHERE blocked=0
            ORDER BY points DESC
            LIMIT 30
        """).fetchall()
    return {"users": [dict(x) for x in rows]}


# =========================================================
# PROMO CODES
# =========================================================

def generate_promo_code():
    alphabet = string.ascii_uppercase + string.digits
    return "GIFT-" + "".join(secrets.choice(alphabet) for _ in range(8))


async def publish_promo(code, amount, uses):
    if not bot:
        log.warning("Promo not published: BOT_TOKEN is missing")
        return False

    text = (
        "🎄✨ <b>НОВЫЙ ПРОМОКОД LUCKY BOX</b> ✨🎄\n\n"
        "Праздничный подарок уже ждёт тебя!\n\n"
        f"🎁 Код: <code>{code}</code>\n"
        f"💎 Награда: <b>+{amount} кристаллов</b>\n"
        f"👥 Количество активаций: <b>{uses}</b>\n\n"
        "Успей активировать код в профиле LUCKY BOX!\n"
        "🎮 Играй, собирай подарки и возвращайся за новыми сюрпризами.\n\n"
        "💜 <b>LUCKY BOX • @giftneon</b>"
    )
    try:
        await bot.send_message(
            CHANNEL,
            text,
            parse_mode="HTML",
            disable_web_page_preview=True
        )
        return True
    except Exception:
        log.exception("Could not publish promo")
        return False


@app.post("/api/promo/redeem")
async def redeem_promo(body: PromoRedeem, request: Request):
    user = await get_session(request)
    uid = int(user["id"])
    code = body.code.strip().upper()

    if not code:
        raise HTTPException(400, "Введи промокод")

    with db() as c:
        promo = c.execute(
            "SELECT * FROM promo_codes WHERE code=? AND active=1",
            (code,)
        ).fetchone()

        if not promo:
            raise HTTPException(400, "Промокод не найден или отключён")
        if promo["used_count"] >= promo["max_uses"]:
            raise HTTPException(400, "Все активации этого промокода уже использованы")

        used = c.execute(
            "SELECT 1 FROM promo_uses WHERE code=? AND user_id=?",
            (code, uid)
        ).fetchone()
        if used:
            raise HTTPException(400, "Ты уже активировал этот промокод")

        c.execute(
            "INSERT INTO promo_uses(code,user_id,created_at) VALUES(?,?,?)",
            (code, uid, now_text())
        )
        c.execute(
            "UPDATE promo_codes SET used_count=used_count+1 WHERE code=?",
            (code,)
        )
        c.execute(
            "UPDATE users SET points=points+? WHERE id=?",
            (promo["amount"], uid)
        )
        c.execute(
            "INSERT INTO activity(user_id,action,details,created_at) VALUES(?,?,?,?)",
            (uid, "Активация промокода", f"{code}; +{promo['amount']}", now_text())
        )
        c.commit()

    return {"ok": True, "amount": int(promo["amount"])}


# =========================================================
# NOTIFICATIONS / SUPPORT
# =========================================================

@app.post("/api/notifications")
async def notifications(body: NotificationBody, request: Request):
    user = await get_session(request)
    with db() as c:
        c.execute(
            "UPDATE users SET notifications=? WHERE id=?",
            (1 if body.enabled else 0, user["id"])
        )
        c.commit()
    return {"ok": True, "enabled": body.enabled}


@app.post("/api/support")
async def support(body: SupportBody, request: Request):
    user = await get_session(request)
    uid = int(user["id"])

    with db() as c:
        cur = c.execute(
            "INSERT INTO support_tickets(user_id,message,status,created_at) VALUES(?,?,?,?)",
            (uid, body.message, "Открыто", now_text())
        )
        ticket_id = cur.lastrowid
        c.execute(
            "INSERT INTO activity(user_id,action,details,created_at) VALUES(?,?,?,?)",
            (uid, "Обращение в поддержку", f"Заявка #{ticket_id}", now_text())
        )
        c.commit()

    if bot and ADMIN_ID:
        try:
            await bot.send_message(
                ADMIN_ID,
                f"📩 Новое обращение LUCKY BOX\n"
                f"Заявка: #{ticket_id}\n"
                f"Пользователь: {uid}\n\n{body.message}"
            )
        except Exception:
            log.warning("Could not notify owner about support ticket")

    return {"ok": True, "ticket": ticket_id}


# =========================================================
# ADMIN API
# =========================================================

@app.get("/api/admin/summary")
async def admin_summary(request: Request):
    await require_admin(request)
    with db() as c:
        users = c.execute("SELECT COUNT(*) n FROM users").fetchone()["n"]
        points = c.execute("SELECT COALESCE(SUM(points),0) n FROM users").fetchone()["n"]
        tickets = c.execute(
            "SELECT COUNT(*) n FROM support_tickets WHERE status='Открыто'"
        ).fetchone()["n"]
    return {"users": users, "points": points, "tickets": tickets}


@app.get("/api/admin/users")
async def admin_users(request: Request, q: str = ""):
    await require_admin(request)
    term = f"%{q.strip()}%"
    with db() as c:
        rows = c.execute("""
            SELECT id,name,username,points,blocked
            FROM users
            WHERE CAST(id AS TEXT) LIKE ? OR name LIKE ? OR username LIKE ?
            ORDER BY last_seen DESC LIMIT 50
        """, (term, term, term)).fetchall()
    return {"users": [dict(x) for x in rows]}


@app.get("/api/admin/user/{user_id}")
async def admin_user(user_id: int, request: Request):
    await require_admin(request)
    with db() as c:
        u = c.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
        if not u:
            raise HTTPException(404, "Пользователь не найден")
        items = c.execute(
            "SELECT item FROM inventory WHERE user_id=? ORDER BY id DESC",
            (user_id,)
        ).fetchall()
        activity = c.execute("""
            SELECT action,details,created_at AS created
            FROM activity WHERE user_id=?
            ORDER BY id DESC LIMIT 30
        """, (user_id,)).fetchall()

    return {
        "id": int(u["id"]),
        "name": u["name"],
        "username": u["username"],
        "points": int(u["points"]),
        "joined": u["created_at"],
        "last_seen": u["last_seen"],
        "blocked": bool(u["blocked"]),
        "items": [dict(x) for x in items],
        "activity": [dict(x) for x in activity],
    }


@app.post("/api/admin/points")
async def admin_points(body: AdminPoints, request: Request):
    admin = await require_admin(request)
    if body.amount == 0 or abs(body.amount) > 100000:
        raise HTTPException(400, "Недопустимое изменение баланса")

    new_balance = add_points(
        body.user_id,
        body.amount,
        "Изменение баланса администратором",
        f"{body.amount}; {body.reason}; admin {admin['id']}"
    )
    return {"ok": True, "points": new_balance}


@app.post("/api/admin/block")
async def admin_block(body: AdminBlock, request: Request):
    await require_admin(request)
    if body.user_id == ADMIN_ID or body.user_id in MODERATOR_IDS:
        raise HTTPException(400, "Нельзя блокировать администратора")

    with db() as c:
        c.execute(
            "UPDATE users SET blocked=? WHERE id=?",
            (1 if body.blocked else 0, body.user_id)
        )
        c.commit()
    log_activity(body.user_id, "Изменение статуса", "Заблокирован" if body.blocked else "Разблокирован")
    return {"ok": True}


@app.post("/api/admin/message")
async def admin_message(body: AdminMessage, request: Request):
    await require_admin(request)
    if not bot:
        raise HTTPException(503, "Telegram-бот не настроен")
    try:
        await bot.send_message(body.user_id, body.message)
    except Exception:
        raise HTTPException(400, "Не удалось отправить сообщение. Возможно, пользователь не запускал бота.")
    return {"ok": True}


@app.post("/api/admin/broadcast")
async def admin_broadcast(body: BroadcastBody, request: Request):
    await require_admin(request)
    if not bot:
        raise HTTPException(503, "Telegram-бот не настроен")

    with db() as c:
        rows = c.execute(
            "SELECT id FROM users WHERE notifications=1 AND blocked=0"
        ).fetchall()

    sent = 0
    for row in rows:
        try:
            await bot.send_message(int(row["id"]), body.message)
            sent += 1
            await asyncio.sleep(0.05)
        except Exception:
            continue

    return {"ok": True, "sent": sent, "total": len(rows)}


@app.post("/api/admin/promo")
async def admin_create_promo(body: AdminPromo, request: Request):
    await require_admin(request)

    amount = int(body.amount)
    uses = int(body.uses)

    # Promo rewards are fixed at 50 crystals.
    if amount != 50:
        raise HTTPException(400, "Для автоматических промокодов доступна награда 50 кристаллов")
    if uses not in (3, 5):
        raise HTTPException(400, "Количество активаций должно быть 3 или 5")

    code = body.code.strip().upper()
    if not code:
        code = generate_promo_code()
    if len(code) < 4 or len(code) > 32:
        raise HTTPException(400, "Длина промокода должна быть от 4 до 32 символов")

    with db() as c:
        try:
            c.execute("""
                INSERT INTO promo_codes(code,amount,max_uses,used_count,active,created_at)
                VALUES(?,?,?,0,1,?)
            """, (code, amount, uses, now_text()))
            c.commit()
        except sqlite3.IntegrityError:
            raise HTTPException(409, "Такой промокод уже существует")

    published = await publish_promo(code, amount, uses)
    return {
        "ok": True,
        "code": code,
        "amount": amount,
        "uses": uses,
        "published": published,
        "message": "Промокод создан" if published else "Создан, но публикация не удалась"
    }


@app.get("/api/admin/support")
async def admin_support(request: Request):
    await require_admin(request)
    with db() as c:
        rows = c.execute("""
            SELECT id,user_id,message,status,created_at AS created
            FROM support_tickets ORDER BY id DESC LIMIT 50
        """).fetchall()
    return {"tickets": [dict(x) for x in rows]}


@app.post("/api/admin/reply")
async def admin_reply(body: AdminReply, request: Request):
    await require_admin(request)
    with db() as c:
        ticket = c.execute(
            "SELECT * FROM support_tickets WHERE id=?",
            (body.ticket_id,)
        ).fetchone()
        if not ticket:
            raise HTTPException(404, "Обращение не найдено")

        c.execute(
            "UPDATE support_tickets SET status='Отвечено',answer=? WHERE id=?",
            (body.answer, body.ticket_id)
        )
        c.commit()

    if bot:
        try:
            await bot.send_message(
                int(ticket["user_id"]),
                "💌 Ответ поддержки LUCKY BOX:\n\n" + body.answer
            )
        except Exception:
            raise HTTPException(400, "Ответ сохранён, но сообщение отправить не удалось")

    return {"ok": True}


# =========================================================
# RUN
# =========================================================

if __name__ == "__main__":
    import uvicorn
    port = int(os.getenv("PORT", "10000"))
    uvicorn.run("app:app", host="0.0.0.0", port=port)
