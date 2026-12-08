import os
import json
import hmac
import hashlib
import sqlite3
import asyncio
from urllib.parse import parse_qsl
from datetime import datetime, date, timezone
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from aiogram import Bot, Dispatcher, Router
from aiogram.filters import Command
from aiogram.types import (
    Message, InlineKeyboardMarkup, InlineKeyboardButton,
    WebAppInfo
)

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
ADMIN_ID = int(os.getenv("ADMIN_ID", "8371121671"))
WEBAPP_URL = os.getenv("WEBAPP_URL", "https://lucky-box-tart.onrender.com")
CHANNEL = os.getenv("CHANNEL", "@giftneon")
DB = "lucky_box.db"

if not BOT_TOKEN:
    raise RuntimeError("Укажи BOT_TOKEN в переменных окружения Render")

bot = Bot(BOT_TOKEN)
dp = Dispatcher()
router = Router()
dp.include_router(router)


def now():
    return datetime.now(timezone.utc).isoformat()


def db():
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with db() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY,
            name TEXT DEFAULT '',
            username TEXT DEFAULT '',
            points INTEGER DEFAULT 0,
            blocked INTEGER DEFAULT 0,
            notifications INTEGER DEFAULT 0,
            joined TEXT DEFAULT '',
            last_seen TEXT DEFAULT ''
        );

        CREATE TABLE IF NOT EXISTS inventory (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            item TEXT,
            created TEXT
        );

        CREATE TABLE IF NOT EXISTS daily_claims (
            user_id INTEGER,
            day TEXT,
            PRIMARY KEY(user_id, day)
        );

        CREATE TABLE IF NOT EXISTS promos (
            code TEXT PRIMARY KEY,
            amount INTEGER,
            uses_left INTEGER,
            active INTEGER DEFAULT 1
        );

        CREATE TABLE IF NOT EXISTS promo_uses (
            user_id INTEGER,
            code TEXT,
            PRIMARY KEY(user_id, code)
        );

        CREATE TABLE IF NOT EXISTS activity (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            action TEXT,
            details TEXT,
            created TEXT
        );

        CREATE TABLE IF NOT EXISTS support (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            message TEXT,
            answer TEXT DEFAULT '',
            status TEXT DEFAULT 'open',
            created TEXT
        );
        """)


def log_activity(user_id, action, details=""):
    with db() as c:
        c.execute(
            "INSERT INTO activity(user_id,action,details,created) VALUES(?,?,?,?)",
            (user_id, action, details[:1000], now())
        )


def save_user(user_id, name="", username=""):
    with db() as c:
        c.execute("""
        INSERT INTO users(id,name,username,joined,last_seen)
        VALUES(?,?,?,?,?)
        ON CONFLICT(id) DO UPDATE SET
            name=excluded.name,
            username=excluded.username,
            last_seen=excluded.last_seen
        """, (user_id, name, username, now(), now()))


def verify_init_data(init_data):
    if not init_data:
        return None

    try:
        values = dict(parse_qsl(init_data, keep_blank_values=True))
        received_hash = values.pop("hash", None)
        if not received_hash:
            return None

        check_string = "\n".join(
            f"{k}={v}" for k, v in sorted(values.items())
        )

        secret = hmac.new(
            b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256
        ).digest()

        calculated = hmac.new(
            secret, check_string.encode(), hashlib.sha256
        ).hexdigest()

        if not hmac.compare_digest(calculated, received_hash):
            return None

        user = json.loads(values.get("user", "{}"))
        return user if user.get("id") else None
    except Exception:
        return None


async def current_user(request: Request):
    init_data = request.headers.get("X-Telegram-Init-Data", "")
    user = verify_init_data(init_data)
    if not user:
        raise HTTPException(401, "Открой приложение через Telegram")

    uid = int(user["id"])
    save_user(
        uid,
        user.get("first_name", ""),
        user.get("username", "")
    )

    with db() as c:
        row = c.execute(
            "SELECT blocked FROM users WHERE id=?", (uid,)
        ).fetchone()

    if row and row["blocked"]:
        raise HTTPException(403, "Доступ к аккаунту ограничен")

    return user


async def require_admin(request: Request):
    user = await current_user(request)
    if int(user["id"]) != ADMIN_ID:
        raise HTTPException(403, "Недостаточно прав")
    return user


async def is_subscribed(user_id):
    try:
        member = await bot.get_chat_member(CHANNEL, user_id)
        return member.status in ("member", "administrator", "creator")
    except Exception:
        return False


def user_profile(uid):
    with db() as c:
        u = c.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
        items = c.execute(
            "SELECT item,created FROM inventory WHERE user_id=? ORDER BY id DESC",
            (uid,)
        ).fetchall()
    if not u:
        return None
    result = dict(u)
    result["items"] = [dict(x) for x in items]
    return result


@asynccontextmanager
async def lifespan(app):
    init_db()
    polling_task = asyncio.create_task(dp.start_polling(bot))
    try:
        yield
    finally:
        polling_task.cancel()
        try:
            await polling_task
        except asyncio.CancelledError:
            pass
        await bot.session.close()


app = FastAPI(lifespan=lifespan)
app.mount("/static", StaticFiles(directory="static"), name="static")


@app.get("/")
async def home():
    return HTMLResponse(open("static/index.html", encoding="utf-8").read())


@app.get("/api/access")
async def access(request: Request):
    init_data = request.headers.get("X-Telegram-Init-Data", "")
    user = verify_init_data(init_data)
    if not user:
        return JSONResponse({"ok": False, "error": "Открой приложение через Telegram"})

    uid = int(user["id"])
    save_user(uid, user.get("first_name", ""), user.get("username", ""))

    with db() as c:
        row = c.execute("SELECT blocked FROM users WHERE id=?", (uid,)).fetchone()

    if row and row["blocked"]:
        return {"ok": False, "blocked": True}

    return {
        "ok": True,
        "subscribed": await is_subscribed(uid),
        "is_admin": uid == ADMIN_ID,
        "user": user
    }


@app.get("/api/profile")
async def profile(request: Request):
    user = await current_user(request)
    uid = int(user["id"])
    if not await is_subscribed(uid):
        raise HTTPException(403, "Сначала подпишись на канал")

    data = user_profile(uid)
    return {
        "user": data,
        "is_admin": uid == ADMIN_ID
    }


@app.post("/api/daily")
async def daily(request: Request):
    user = await current_user(request)
    uid = int(user["id"])
    if not await is_subscribed(uid):
        raise HTTPException(403, "Нет подписки")

    today = date.today().isoformat()
    with db() as c:
        exists = c.execute(
            "SELECT 1 FROM daily_claims WHERE user_id=? AND day=?",
            (uid, today)
        ).fetchone()
        if exists:
            return {"ok": False, "message": "Бонус уже получен сегодня"}

        c.execute(
            "INSERT INTO daily_claims(user_id,day) VALUES(?,?)",
            (uid, today)
        )
        c.execute("UPDATE users SET points=points+25 WHERE id=?", (uid,))

    log_activity(uid, "Ежедневный бонус", "+25 кристаллов")
    return {"ok": True, "amount": 25}


CATALOG = {
    "heart": {"name": "Сердце", "price": 10},
    "rose": {"name": "Роза", "price": 25},
    "bear": {"name": "Мишка", "price": 35},
    "cake": {"name": "Торт", "price": 50},
    "bouquet": {"name": "Букет", "price": 75},
    "rocket": {"name": "Ракета", "price": 100},
    "trophy": {"name": "Трофей", "price": 150},
    "diamond": {"name": "Алмаз", "price": 200}
}

# Награды боксов заранее определены и показываются игроку до покупки.
BOXES = {
    "mini": {"name": "Мини-бокс", "price": 5, "item": "heart"},
    "rose": {"name": "Розовый бокс", "price": 10, "item": "rose"},
    "royal": {"name": "Королевский бокс", "price": 15, "item": "diamond"}
}


@app.get("/api/catalog")
async def catalog(request: Request):
    await current_user(request)
    return {"items": CATALOG, "boxes": BOXES}


@app.post("/api/buy/{sku}")
async def buy(sku: str, request: Request):
    user = await current_user(request)
    uid = int(user["id"])
    item = CATALOG.get(sku)
    if not item:
        raise HTTPException(404, "Товар не найден")

    with db() as c:
        row = c.execute("SELECT points FROM users WHERE id=?", (uid,)).fetchone()
        if not row or row["points"] < item["price"]:
            raise HTTPException(400, "Недостаточно кристаллов")

        c.execute(
            "UPDATE users SET points=points-? WHERE id=?",
            (item["price"], uid)
        )
        c.execute(
            "INSERT INTO inventory(user_id,item,created) VALUES(?,?,?)",
            (uid, sku, now())
        )

    log_activity(uid, "Покупка", item["name"])
    return {"ok": True, "item": item["name"]}


@app.post("/api/box/{box_id}")
async def open_box(box_id: str, request: Request):
    user = await current_user(request)
    uid = int(user["id"])
    box = BOXES.get(box_id)
    if not box:
        raise HTTPException(404, "Бокс не найден")

    item_id = box["item"]
    item = CATALOG[item_id]

    with db() as c:
        row = c.execute("SELECT points FROM users WHERE id=?", (uid,)).fetchone()
        if not row or row["points"] < box["price"]:
            raise HTTPException(400, "Недостаточно кристаллов")

        c.execute(
            "UPDATE users SET points=points-? WHERE id=?",
            (box["price"], uid)
        )
        c.execute(
            "INSERT INTO inventory(user_id,item,created) VALUES(?,?,?)",
            (uid, item_id, now())
        )

    log_activity(uid, "Открытие бокса", f"{box['name']}: {item['name']}")
    return {
        "ok": True,
        "box": box["name"],
        "item_id": item_id,
        "item": item["name"]
    }


@app.post("/api/game/record")
async def game_record(request: Request):
    user = await current_user(request)
    uid = int(user["id"])
    data = await request.json()
    game = str(data.get("game", "Игра"))[:30]
    score = max(0, min(int(data.get("score", 0)), 1000000))

    log_activity(uid, "Результат игры", f"{game}: {score}")
    return {"ok": True, "score": score}


@app.get("/api/leaderboard")
async def leaderboard(request: Request):
    await current_user(request)
    with db() as c:
        rows = c.execute(
            "SELECT id,name,username,points FROM users ORDER BY points DESC LIMIT 20"
        ).fetchall()
    return {"users": [dict(x) for x in rows]}


@app.post("/api/promo/redeem")
async def redeem(request: Request):
    user = await current_user(request)
    uid = int(user["id"])
    data = await request.json()
    code = str(data.get("code", "")).strip().upper()

    with db() as c:
        promo = c.execute(
            "SELECT * FROM promos WHERE code=? AND active=1",
            (code,)
        ).fetchone()
        used = c.execute(
            "SELECT 1 FROM promo_uses WHERE user_id=? AND code=?",
            (uid, code)
        ).fetchone()

        if not promo or promo["uses_left"] <= 0:
            raise HTTPException(400, "Промокод недействителен")
        if used:
            raise HTTPException(400, "Ты уже использовал этот промокод")

        c.execute("INSERT INTO promo_uses(user_id,code) VALUES(?,?)", (uid, code))
        c.execute("UPDATE promos SET uses_left=uses_left-1 WHERE code=?", (code,))
        c.execute(
            "UPDATE users SET points=points+? WHERE id=?",
            (promo["amount"], uid)
        )

    log_activity(uid, "Промокод", code)
    return {"ok": True, "amount": promo["amount"]}


@app.post("/api/notifications")
async def notifications(request: Request):
    user = await current_user(request)
    uid = int(user["id"])
    data = await request.json()
    enabled = 1 if data.get("enabled") else 0
    with db() as c:
        c.execute(
            "UPDATE users SET notifications=? WHERE id=?",
            (enabled, uid)
        )
    log_activity(uid, "Настройки уведомлений", "Включены" if enabled else "Выключены")
    return {"ok": True, "enabled": bool(enabled)}


@app.post("/api/support")
async def support(request: Request):
    user = await current_user(request)
    uid = int(user["id"])
    data = await request.json()
    message = str(data.get("message", "")).strip()[:1500]
    if len(message) < 2:
        raise HTTPException(400, "Напиши сообщение")

    with db() as c:
        cur = c.execute(
            "INSERT INTO support(user_id,message,created) VALUES(?,?,?)",
            (uid, message, now())
        )
        ticket_id = cur.lastrowid

    log_activity(uid, "Обращение в поддержку", f"Заявка #{ticket_id}")

    try:
        await bot.send_message(
            ADMIN_ID,
            f"📩 Новое обращение #{ticket_id}\n"
            f"Пользователь: {uid}\n\n{message}\n\n"
            f"Ответь через админ-панель LUCKY BOX."
        )
    except Exception:
        pass

    return {
        "ok": True,
        "ticket": ticket_id,
        "helper": "Сообщение передано в поддержку. Мы ответим здесь, в боте."
    }


# ---------------- АДМИН-ПАНЕЛЬ ----------------

@app.get("/api/admin/summary")
async def admin_summary(request: Request):
    await require_admin(request)
    with db() as c:
        users = c.execute("SELECT COUNT(*) n FROM users").fetchone()["n"]
        points = c.execute("SELECT COALESCE(SUM(points),0) n FROM users").fetchone()["n"]
        blocked = c.execute("SELECT COUNT(*) n FROM users WHERE blocked=1").fetchone()["n"]
        tickets = c.execute("SELECT COUNT(*) n FROM support WHERE status='open'").fetchone()["n"]
    return {"users": users, "points": points, "blocked": blocked, "tickets": tickets}


@app.get("/api/admin/users")
async def admin_users(request: Request, q: str = ""):
    await require_admin(request)
    q = q.strip()
    with db() as c:
        if q.isdigit():
            rows = c.execute(
                "SELECT * FROM users WHERE id=? LIMIT 50", (int(q),)
            ).fetchall()
        elif q:
            rows = c.execute(
                "SELECT * FROM users WHERE name LIKE ? OR username LIKE ? LIMIT 50",
                (f"%{q}%", f"%{q}%")
            ).fetchall()
        else:
            rows = c.execute(
                "SELECT * FROM users ORDER BY last_seen DESC LIMIT 50"
            ).fetchall()
    return {"users": [dict(x) for x in rows]}


@app.get("/api/admin/user/{uid}")
async def admin_user(uid: int, request: Request):
    await require_admin(request)
    data = user_profile(uid)
    if not data:
        raise HTTPException(404, "Пользователь не найден")

    with db() as c:
        activity = c.execute(
            "SELECT * FROM activity WHERE user_id=? ORDER BY id DESC LIMIT 100",
            (uid,)
        ).fetchall()
        tickets = c.execute(
            "SELECT * FROM support WHERE user_id=? ORDER BY id DESC LIMIT 30",
            (uid,)
        ).fetchall()

    data["activity"] = [dict(x) for x in activity]
    data["tickets"] = [dict(x) for x in tickets]
    return data


@app.post("/api/admin/points")
async def admin_points(request: Request):
    await require_admin(request)
    data = await request.json()
    uid = int(data.get("user_id", 0))
    amount = int(data.get("amount", 0))
    reason = str(data.get("reason", "Изменение администратором"))[:200]

    if not uid or amount == 0 or abs(amount) > 100000:
        raise HTTPException(400, "Проверь ID и сумму")

    with db() as c:
        row = c.execute("SELECT points FROM users WHERE id=?", (uid,)).fetchone()
        if not row:
            raise HTTPException(404, "Пользователь не найден")
        if row["points"] + amount < 0:
            raise HTTPException(400, "Баланс не может быть отрицательным")
        c.execute("UPDATE users SET points=points+? WHERE id=?", (amount, uid))

    log_activity(uid, "Изменение баланса администратором", f"{amount}: {reason}")
    return {"ok": True}


@app.post("/api/admin/block")
async def admin_block(request: Request):
    await require_admin(request)
    data = await request.json()
    uid = int(data.get("user_id", 0))
    blocked = 1 if data.get("blocked") else 0

    if uid == ADMIN_ID:
        raise HTTPException(400, "Нельзя блокировать администратора")

    with db() as c:
        cur = c.execute("UPDATE users SET blocked=? WHERE id=?", (blocked, uid))
        if cur.rowcount == 0:
            raise HTTPException(404, "Пользователь не найден")

    log_activity(uid, "Статус аккаунта", "Заблокирован" if blocked else "Разблокирован")
    return {"ok": True}


@app.post("/api/admin/message")
async def admin_message(request: Request):
    await require_admin(request)
    data = await request.json()
    uid = int(data.get("user_id", 0))
    message = str(data.get("message", "")).strip()[:3000]
    if not uid or not message:
        raise HTTPException(400, "Укажи пользователя и текст")

    await bot.send_message(uid, f"💌 Сообщение от LUCKY BOX:\n\n{message}")
    log_activity(uid, "Личное сообщение от администратора", message[:200])
    return {"ok": True}


@app.post("/api/admin/broadcast")
async def admin_broadcast(request: Request):
    await require_admin(request)
    data = await request.json()
    message = str(data.get("message", "")).strip()[:3000]
    if not message:
        raise HTTPException(400, "Пустое сообщение")

    with db() as c:
        rows = c.execute(
            "SELECT id FROM users WHERE blocked=0 AND notifications=1"
        ).fetchall()

    sent = 0
    for row in rows:
        try:
            await bot.send_message(row["id"], message)
            sent += 1
            await asyncio.sleep(0.05)
        except Exception:
            pass

    return {"ok": True, "sent": sent}


@app.get("/api/admin/support")
async def admin_support(request: Request):
    await require_admin(request)
    with db() as c:
        rows = c.execute(
            "SELECT * FROM support ORDER BY id DESC LIMIT 100"
        ).fetchall()
    return {"tickets": [dict(x) for x in rows]}


@app.post("/api/admin/reply")
async def admin_reply(request: Request):
    await require_admin(request)
    data = await request.json()
    ticket_id = int(data.get("ticket_id", 0))
    answer = str(data.get("answer", "")).strip()[:2000]

    with db() as c:
        ticket = c.execute(
            "SELECT * FROM support WHERE id=?", (ticket_id,)
        ).fetchone()
        if not ticket:
            raise HTTPException(404, "Обращение не найдено")

        c.execute(
            "UPDATE support SET answer=?,status='answered' WHERE id=?",
            (answer, ticket_id)
        )

    await bot.send_message(
        ticket["user_id"],
        f"💬 Ответ поддержки LUCKY BOX:\n\n{answer}"
    )
    log_activity(ticket["user_id"], "Ответ поддержки", f"Заявка #{ticket_id}")
    return {"ok": True}


@app.post("/api/admin/promo")
async def admin_promo(request: Request):
    await require_admin(request)
    data = await request.json()
    code = str(data.get("code", "")).strip().upper()
    amount = int(data.get("amount", 0))
    uses = int(data.get("uses", 0))

    if not code or amount < 1 or amount > 100000 or uses < 1:
        raise HTTPException(400, "Проверь код, награду и количество активаций")

    with db() as c:
        try:
            c.execute(
                "INSERT INTO promos(code,amount,uses_left,active) VALUES(?,?,?,1)",
                (code, amount, uses)
            )
        except sqlite3.IntegrityError:
            raise HTTPException(400, "Такой промокод уже существует")

    return {"ok": True}


# ---------------- TELEGRAM BOT ----------------

@router.message(Command("start"))
async def start(message: Message):
    save_user(
        message.from_user.id,
        message.from_user.first_name or "",
        message.from_user.username or ""
    )

    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text="🎁 Открыть LUCKY BOX",
            web_app=WebAppInfo(url=WEBAPP_URL)
        )],
        [InlineKeyboardButton(
            text="🔔 Включить уведомления",
            callback_data="notify_on"
        )],
        [InlineKeyboardButton(
            text="🔕 Выключить уведомления",
            callback_data="notify_off"
        )]
    ])

    await message.answer(
        "✨ Добро пожаловать в LUCKY BOX!\n\n"
        "Играй, собирай коллекцию, получай бонусы и участвуй в рейтинге.",
        reply_markup=keyboard
    )


@router.callback_query(lambda c: c.data in ("notify_on", "notify_off"))
async def notification_toggle(callback):
    enabled = 1 if callback.data == "notify_on" else 0
    with db() as c:
        c.execute(
            "UPDATE users SET notifications=? WHERE id=?",
            (enabled, callback.from_user.id)
        )
    await callback.answer(
        "Уведомления включены" if enabled else "Уведомления выключены",
        show_alert=True
    )


@router.message()
async def fallback(message: Message):
    save_user(
        message.from_user.id,
        message.from_user.first_name or "",
        message.from_user.username or ""
    )
    text = (message.text or "").strip()

    if text:
        await message.answer(
            "Я помощник LUCKY BOX 🤖\n\n"
            "Чтобы открыть приложение, нажми /start.\n"
            "Если нужна помощь оператора, открой приложение и выбери «Поддержка»."
        )


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("PORT", "10000")), workers=1)
