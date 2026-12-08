import os
import hmac
import json
import hashlib
import sqlite3
import asyncio
from datetime import datetime, date, timezone
from urllib.parse import parse_qsl
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from aiogram import Bot, Dispatcher, Router
from aiogram.filters import Command
from aiogram.types import Message, InlineKeyboardMarkup, InlineKeyboardButton, WebAppInfo

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
ADMIN_ID = int(os.getenv("ADMIN_ID", "8371121671"))
WEBAPP_URL = os.getenv("WEBAPP_URL", "https://lucky-box-tart.onrender.com")
CHANNEL = os.getenv("CHANNEL", "@giftneon")
DB = "lucky_box.db"

if not BOT_TOKEN:
    raise RuntimeError("Не задан BOT_TOKEN в Render Environment")

bot = Bot(BOT_TOKEN)
dp = Dispatcher()
router = Router()
dp.include_router(router)


def now():
    return datetime.now(timezone.utc).isoformat()


def today():
    return date.today().isoformat()


def connect():
    c = sqlite3.connect(DB, timeout=20)
    c.row_factory = sqlite3.Row
    return c


def init_db():
    with connect() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS users(
            id INTEGER PRIMARY KEY,
            name TEXT DEFAULT '',
            username TEXT DEFAULT '',
            points INTEGER DEFAULT 0,
            blocked INTEGER DEFAULT 0,
            notifications INTEGER DEFAULT 0,
            joined TEXT DEFAULT '',
            last_seen TEXT DEFAULT ''
        );

        CREATE TABLE IF NOT EXISTS inventory(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            item TEXT,
            created TEXT
        );

        CREATE TABLE IF NOT EXISTS daily_claims(
            user_id INTEGER,
            day TEXT,
            PRIMARY KEY(user_id,day)
        );

        CREATE TABLE IF NOT EXISTS daily_boxes(
            user_id INTEGER,
            day TEXT,
            PRIMARY KEY(user_id,day)
        );

        CREATE TABLE IF NOT EXISTS game_claims(
            user_id INTEGER,
            game TEXT,
            day TEXT,
            score INTEGER DEFAULT 0,
            reward INTEGER DEFAULT 0,
            PRIMARY KEY(user_id,game,day)
        );

        CREATE TABLE IF NOT EXISTS promos(
            code TEXT PRIMARY KEY,
            amount INTEGER,
            uses_left INTEGER,
            active INTEGER DEFAULT 1
        );

        CREATE TABLE IF NOT EXISTS promo_uses(
            user_id INTEGER,
            code TEXT,
            PRIMARY KEY(user_id,code)
        );

        CREATE TABLE IF NOT EXISTS activity(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            action TEXT,
            details TEXT,
            created TEXT
        );

        CREATE TABLE IF NOT EXISTS support(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            message TEXT,
            answer TEXT DEFAULT '',
            status TEXT DEFAULT 'open',
            created TEXT
        );
        """)


def log(uid, action, details=""):
    with connect() as c:
        c.execute(
            "INSERT INTO activity(user_id,action,details,created) VALUES(?,?,?,?)",
            (uid, action, str(details)[:1000], now())
        )


def save_user(uid, name="", username=""):
    with connect() as c:
        c.execute("""
        INSERT INTO users(id,name,username,points,joined,last_seen)
        VALUES(?,?,?,25,?,?)
        ON CONFLICT(id) DO UPDATE SET
            name=excluded.name,
            username=excluded.username,
            last_seen=excluded.last_seen
        """, (uid, name, username, now(), now()))


def verify_init_data(raw):
    if not raw:
        return None
    try:
        data = dict(parse_qsl(raw, keep_blank_values=True))
        received = data.pop("hash", None)
        if not received:
            return None
        check = "\n".join(f"{k}={v}" for k, v in sorted(data.items()))
        secret = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
        calculated = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(calculated, received):
            return None
        user = json.loads(data.get("user", "{}"))
        return user if user.get("id") else None
    except Exception:
        return None


async def get_user(request):
    user = verify_init_data(request.headers.get("X-Telegram-Init-Data", ""))
    if not user:
        raise HTTPException(401, "Открой приложение через Telegram")
    uid = int(user["id"])
    save_user(uid, user.get("first_name", ""), user.get("username", ""))
    with connect() as c:
        row = c.execute("SELECT blocked FROM users WHERE id=?", (uid,)).fetchone()
    if row and row["blocked"]:
        raise HTTPException(403, "Аккаунт ограничен администратором")
    return user


async def admin_user(request):
    user = await get_user(request)
    if int(user["id"]) != ADMIN_ID:
        raise HTTPException(403, "Нет доступа")
    return user


async def subscribed(uid):
    try:
        member = await bot.get_chat_member(CHANNEL, uid)
        return member.status in ("member", "administrator", "creator")
    except Exception:
        return False


CATALOG = {
    "heart": {"name": "Сердце с лентой", "price": 10, "icon": "heart"},
    "rose": {"name": "Алая роза", "price": 25, "icon": "rose"},
    "bear": {"name": "Плюшевый мишка", "price": 35, "icon": "bear"},
    "cake": {"name": "Праздничный торт", "price": 50, "icon": "cake"},
    "bouquet": {"name": "Букет цветов", "price": 75, "icon": "bouquet"},
    "rocket": {"name": "Космическая ракета", "price": 100, "icon": "rocket"},
    "trophy": {"name": "Золотой кубок", "price": 150, "icon": "trophy"},
    "diamond": {"name": "Сияющий алмаз", "price": 200, "icon": "diamond"}
}

# Покупатель заранее видит точную награду.
BOXES = {
    "heartbox": {"name": "Розовый бокс", "price": 5, "item": "heart"},
    "rosebox": {"name": "Цветочный бокс", "price": 10, "item": "rose"},
    "royalbox": {"name": "Королевский бокс", "price": 15, "item": "diamond"}
}

GAME_REWARDS = {
    "memory": 3,
    "reaction": 3,
    "quiz": 3,
    "focus": 3
}


def profile_data(uid):
    with connect() as c:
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
    task = asyncio.create_task(dp.start_polling(bot))
    try:
        yield
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        await bot.session.close()


app = FastAPI(lifespan=lifespan)
app.mount("/static", StaticFiles(directory="static"), name="static")


@app.get("/")
async def home():
    with open("static/index.html", encoding="utf-8") as f:
        return HTMLResponse(f.read())


@app.get("/api/access")
async def access(request: Request):
    user = verify_init_data(request.headers.get("X-Telegram-Init-Data", ""))
    if not user:
        return {"ok": False, "error": "Открой приложение через Telegram"}
    uid = int(user["id"])
    save_user(uid, user.get("first_name", ""), user.get("username", ""))
    with connect() as c:
        row = c.execute("SELECT blocked FROM users WHERE id=?", (uid,)).fetchone()
    if row and row["blocked"]:
        return {"ok": False, "blocked": True}
    return {
        "ok": True,
        "subscribed": await subscribed(uid),
        "is_admin": uid == ADMIN_ID,
        "user": user
    }


@app.get("/api/profile")
async def profile(request: Request):
    user = await get_user(request)
    uid = int(user["id"])
    if not await subscribed(uid):
        raise HTTPException(403, "Подпишись на канал @giftneon")
    return {"user": profile_data(uid), "is_admin": uid == ADMIN_ID}


@app.post("/api/daily")
async def daily(request: Request):
    user = await get_user(request)
    uid = int(user["id"])
    if not await subscribed(uid):
        raise HTTPException(403, "Нет подписки на канал")
    with connect() as c:
        try:
            c.execute("INSERT INTO daily_claims(user_id,day) VALUES(?,?)", (uid, today()))
        except sqlite3.IntegrityError:
            return {"ok": False, "message": "Ежедневный бонус уже получен"}
        c.execute("UPDATE users SET points=points+25 WHERE id=?", (uid,))
    log(uid, "Ежедневный бонус", "+25 кристаллов")
    return {"ok": True, "amount": 25}


@app.post("/api/daily-box")
async def daily_box(request: Request):
    user = await get_user(request)
    uid = int(user["id"])
    if not await subscribed(uid):
        raise HTTPException(403, "Нет подписки")
    with connect() as c:
        try:
            c.execute("INSERT INTO daily_boxes(user_id,day) VALUES(?,?)", (uid, today()))
        except sqlite3.IntegrityError:
            return {"ok": False, "message": "Бесплатный бокс уже открыт сегодня"}
        c.execute("UPDATE users SET points=points+5 WHERE id=?", (uid,))
    log(uid, "Бесплатный ежедневный бокс", "+5 кристаллов")
    return {"ok": True, "reward": 5, "message": "Внутри +5 кристаллов"}


@app.get("/api/catalog")
async def catalog(request: Request):
    await get_user(request)
    return {"items": CATALOG, "boxes": BOXES}


@app.post("/api/buy/{sku}")
async def buy(sku: str, request: Request):
    user = await get_user(request)
    uid = int(user["id"])
    item = CATALOG.get(sku)
    if not item:
        raise HTTPException(404, "Предмет не найден")
    with connect() as c:
        row = c.execute("SELECT points FROM users WHERE id=?", (uid,)).fetchone()
        if not row or row["points"] < item["price"]:
            raise HTTPException(400, "Недостаточно кристаллов. Забери ежедневный бонус.")
        c.execute("UPDATE users SET points=points-? WHERE id=?", (item["price"], uid))
        c.execute("INSERT INTO inventory(user_id,item,created) VALUES(?,?,?)", (uid, sku, now()))
    log(uid, "Покупка предмета", item["name"])
    return {"ok": True, "item": item["name"]}


@app.post("/api/box/{box_id}")
async def open_box(box_id: str, request: Request):
    user = await get_user(request)
    uid = int(user["id"])
    box = BOXES.get(box_id)
    if not box:
        raise HTTPException(404, "Бокс не найден")
    item_id = box["item"]
    with connect() as c:
        row = c.execute("SELECT points FROM users WHERE id=?", (uid,)).fetchone()
        if not row or row["points"] < box["price"]:
            raise HTTPException(400, "Недостаточно кристаллов. Забери ежедневный бонус.")
        c.execute("UPDATE users SET points=points-? WHERE id=?", (box["price"], uid))
        c.execute("INSERT INTO inventory(user_id,item,created) VALUES(?,?,?)", (uid, item_id, now()))
    log(uid, "Открытие бокса", f"{box['name']} — {CATALOG[item_id]['name']}")
    return {"ok": True, "box": box["name"], "item_id": item_id, "item": CATALOG[item_id]["name"]}


@app.post("/api/game/claim")
async def game_claim(request: Request):
    user = await get_user(request)
    uid = int(user["id"])
    data = await request.json()
    game = str(data.get("game", ""))
    score = max(0, min(int(data.get("score", 0)), 100000))
    if game not in GAME_REWARDS:
        raise HTTPException(400, "Неизвестная игра")
    reward = GAME_REWARDS[game]
    with connect() as c:
        try:
            c.execute(
                "INSERT INTO game_claims(user_id,game,day,score,reward) VALUES(?,?,?,?,?)",
                (uid, game, today(), score, reward)
            )
        except sqlite3.IntegrityError:
            return {"ok": False, "message": "Награда за эту игру сегодня уже получена"}
        c.execute("UPDATE users SET points=points+? WHERE id=?", (reward, uid))
    log(uid, "Награда за игру", f"{game}, результат {score}, +{reward}")
    return {"ok": True, "reward": reward, "score": score}


@app.get("/api/leaderboard")
async def leaderboard(request: Request):
    await get_user(request)
    with connect() as c:
        rows = c.execute(
            "SELECT id,name,username,points FROM users ORDER BY points DESC LIMIT 20"
        ).fetchall()
    return {"users": [dict(x) for x in rows]}


@app.post("/api/promo/redeem")
async def redeem(request: Request):
    user = await get_user(request)
    uid = int(user["id"])
    data = await request.json()
    code = str(data.get("code", "")).strip().upper()
    with connect() as c:
        promo = c.execute(
            "SELECT * FROM promos WHERE code=? AND active=1", (code,)
        ).fetchone()
        used = c.execute(
            "SELECT 1 FROM promo_uses WHERE user_id=? AND code=?", (uid, code)
        ).fetchone()
        if not promo or promo["uses_left"] <= 0:
            raise HTTPException(400, "Промокод не найден или закончился")
        if used:
            raise HTTPException(400, "Ты уже использовал этот промокод")
        c.execute("INSERT INTO promo_uses(user_id,code) VALUES(?,?)", (uid, code))
        c.execute("UPDATE promos SET uses_left=uses_left-1 WHERE code=?", (code,))
        c.execute("UPDATE users SET points=points+? WHERE id=?", (promo["amount"], uid))
    log(uid, "Промокод", code)
    return {"ok": True, "amount": promo["amount"]}


@app.post("/api/notifications")
async def notifications(request: Request):
    user = await get_user(request)
    enabled = 1 if (await request.json()).get("enabled") else 0
    with connect() as c:
        c.execute("UPDATE users SET notifications=? WHERE id=?", (enabled, int(user["id"])))
    return {"ok": True, "enabled": bool(enabled)}


@app.post("/api/support")
async def support(request: Request):
    user = await get_user(request)
    uid = int(user["id"])
    message = str((await request.json()).get("message", "")).strip()[:1500]
    if len(message) < 2:
        raise HTTPException(400, "Напиши сообщение")
    with connect() as c:
        cur = c.execute(
            "INSERT INTO support(user_id,message,created) VALUES(?,?,?)",
            (uid, message, now())
        )
        ticket_id = cur.lastrowid
    log(uid, "Обращение в поддержку", f"Заявка #{ticket_id}")
    try:
        await bot.send_message(
            ADMIN_ID,
            f"📩 LUCKY BOX — обращение #{ticket_id}\n"
            f"Пользователь: {uid}\n\n{message}"
        )
    except Exception:
        pass
    return {"ok": True, "ticket": ticket_id}


@app.get("/api/admin/summary")
async def admin_summary(request: Request):
    await admin_user(request)
    with connect() as c:
        return {
            "users": c.execute("SELECT COUNT(*) n FROM users").fetchone()["n"],
            "points": c.execute("SELECT COALESCE(SUM(points),0) n FROM users").fetchone()["n"],
            "blocked": c.execute("SELECT COUNT(*) n FROM users WHERE blocked=1").fetchone()["n"],
            "tickets": c.execute("SELECT COUNT(*) n FROM support WHERE status='open'").fetchone()["n"]
        }


@app.get("/api/admin/users")
async def admin_users(request: Request, q: str = ""):
    await admin_user(request)
    with connect() as c:
        if q.strip().isdigit():
            rows = c.execute("SELECT * FROM users WHERE id=?", (int(q),)).fetchall()
        elif q.strip():
            rows = c.execute(
                "SELECT * FROM users WHERE name LIKE ? OR username LIKE ? LIMIT 50",
                (f"%{q}%", f"%{q}%")
            ).fetchall()
        else:
            rows = c.execute("SELECT * FROM users ORDER BY last_seen DESC LIMIT 50").fetchall()
    return {"users": [dict(x) for x in rows]}


@app.get("/api/admin/user/{uid}")
async def admin_user_details(uid: int, request: Request):
    await admin_user(request)
    data = profile_data(uid)
    if not data:
        raise HTTPException(404, "Пользователь не найден")
    with connect() as c:
        data["activity"] = [dict(x) for x in c.execute(
            "SELECT * FROM activity WHERE user_id=? ORDER BY id DESC LIMIT 100", (uid,)
        ).fetchall()]
        data["tickets"] = [dict(x) for x in c.execute(
            "SELECT * FROM support WHERE user_id=? ORDER BY id DESC LIMIT 30", (uid,)
        ).fetchall()]
    return data


@app.post("/api/admin/points")
async def admin_points(request: Request):
    await admin_user(request)
    d = await request.json()
    uid, amount = int(d.get("user_id", 0)), int(d.get("amount", 0))
    reason = str(d.get("reason", "Изменение администратора"))[:200]
    if not uid or not amount or abs(amount) > 100000:
        raise HTTPException(400, "Проверь ID и сумму")
    with connect() as c:
        row = c.execute("SELECT points FROM users WHERE id=?", (uid,)).fetchone()
        if not row:
            raise HTTPException(404, "Пользователь не найден")
        if row["points"] + amount < 0:
            raise HTTPException(400, "Баланс не может быть отрицательным")
        c.execute("UPDATE users SET points=points+? WHERE id=?", (amount, uid))
    log(uid, "Изменение баланса администратором", f"{amount}: {reason}")
    return {"ok": True}


@app.post("/api/admin/block")
async def admin_block(request: Request):
    await admin_user(request)
    d = await request.json()
    uid = int(d.get("user_id", 0))
    blocked = 1 if d.get("blocked") else 0
    if uid == ADMIN_ID:
        raise HTTPException(400, "Нельзя блокировать администратора")
    with connect() as c:
        cur = c.execute("UPDATE users SET blocked=? WHERE id=?", (blocked, uid))
        if not cur.rowcount:
            raise HTTPException(404, "Пользователь не найден")
    log(uid, "Изменение статуса", "Блокировка" if blocked else "Разблокировка")
    return {"ok": True}


@app.post("/api/admin/message")
async def admin_message(request: Request):
    await admin_user(request)
    d = await request.json()
    uid = int(d.get("user_id", 0))
    message = str(d.get("message", "")).strip()[:3000]
    if not uid or not message:
        raise HTTPException(400, "Заполни ID и текст")
    await bot.send_message(uid, "💌 Сообщение от LUCKY BOX:\n\n" + message)
    log(uid, "Сообщение администратора", message[:200])
    return {"ok": True}


@app.post("/api/admin/broadcast")
async def broadcast(request: Request):
    await admin_user(request)
    message = str((await request.json()).get("message", "")).strip()[:3000]
    if not message:
        raise HTTPException(400, "Пустой текст")
    with connect() as c:
        users = c.execute("SELECT id FROM users WHERE blocked=0 AND notifications=1").fetchall()
    sent = 0
    for row in users:
        try:
            await bot.send_message(row["id"], message)
            sent += 1
            await asyncio.sleep(.05)
        except Exception:
            pass
    return {"ok": True, "sent": sent}


@app.get("/api/admin/support")
async def admin_support(request: Request):
    await admin_user(request)
    with connect() as c:
        rows = c.execute("SELECT * FROM support ORDER BY id DESC LIMIT 100").fetchall()
    return {"tickets": [dict(x) for x in rows]}


@app.post("/api/admin/reply")
async def admin_reply(request: Request):
    await admin_user(request)
    d = await request.json()
    ticket_id = int(d.get("ticket_id", 0))
    answer = str(d.get("answer", "")).strip()[:2000]
    with connect() as c:
        ticket = c.execute("SELECT * FROM support WHERE id=?", (ticket_id,)).fetchone()
        if not ticket:
            raise HTTPException(404, "Обращение не найдено")
        c.execute(
            "UPDATE support SET answer=?,status='answered' WHERE id=?",
            (answer, ticket_id)
        )
    await bot.send_message(ticket["user_id"], "💬 Ответ поддержки:\n\n" + answer)
    log(ticket["user_id"], "Ответ поддержки", f"Заявка #{ticket_id}")
    return {"ok": True}


@app.post("/api/admin/promo")
async def admin_promo(request: Request):
    await admin_user(request)
    d = await request.json()
    code = str(d.get("code", "")).strip().upper()
    amount, uses = int(d.get("amount", 0)), int(d.get("uses", 0))
    if not code or not 1 <= amount <= 100000 or uses < 1:
        raise HTTPException(400, "Проверь код, награду и число активаций")
    with connect() as c:
        try:
            c.execute(
                "INSERT INTO promos(code,amount,uses_left,active) VALUES(?,?,?,1)",
                (code, amount, uses)
            )
        except sqlite3.IntegrityError:
            raise HTTPException(400, "Промокод уже существует")
    return {"ok": True}


@router.message(Command("start"))
async def start(message: Message):
    save_user(
        message.from_user.id,
        message.from_user.first_name or "",
        message.from_user.username or ""
    )
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✨ Открыть LUCKY BOX", web_app=WebAppInfo(url=WEBAPP_URL))],
        [InlineKeyboardButton(text="🔔 Включить уведомления", callback_data="notify_on")],
        [InlineKeyboardButton(text="🔕 Выключить уведомления", callback_data="notify_off")]
    ])
    await message.answer(
        "✨ Добро пожаловать в LUCKY BOX!\n\n"
        "Играй, собирай коллекцию, открывай ежедневные подарки и поднимайся в рейтинге.\n\n"
        "Нажми кнопку ниже, чтобы начать!",
        reply_markup=keyboard
    )


@router.callback_query(lambda q: q.data in ("notify_on", "notify_off"))
async def notification_toggle(callback):
    enabled = 1 if callback.data == "notify_on" else 0
    with connect() as c:
        c.execute("UPDATE users SET notifications=? WHERE id=?", (enabled, callback.from_user.id))
    await callback.answer("Уведомления включены" if enabled else "Уведомления выключены", show_alert=True)


@router.message()
async def other_messages(message: Message):
    save_user(
        message.from_user.id,
        message.from_user.first_name or "",
        message.from_user.username or ""
    )
    await message.answer(
        "Привет! Я помощник LUCKY BOX 🤖\n"
        "Нажми /start, чтобы открыть приложение, или перейди в раздел «Поддержка»."
    )


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("PORT", "10000")), workers=1)
