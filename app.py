
import os
import json
import sqlite3
import asyncio
import zipfile
import re

from pathlib import Path
from contextlib import closing
from datetime import date

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse

from aiogram import Bot, Dispatcher
from aiogram.filters import Command
from aiogram.types import Message, MenuButtonWebApp, WebAppInfo

import uvicorn


# =====================================
# НАСТРОЙКИ
# =====================================

TOKEN = os.environ["BOT_TOKEN"]

# ТВОЙ TELEGRAM ID — АДМИНИСТРАТОР
ADMIN_ID = int(os.environ.get("ADMIN_ID", "8371121671"))

WEBAPP_URL = os.environ.get(
    "WEBAPP_URL",
    "https://lucky-box-tart.onrender.com"
)

DB = os.environ.get("DB_PATH", "luckybox.db")

bot = Bot(TOKEN)
dp = Dispatcher()
app = FastAPI(title="LUCKY BOX")


# =====================================
# БАЗА ДАННЫХ
# =====================================

def connect():
    return sqlite3.connect(DB, timeout=20)


def init_db():
    with closing(connect()) as con:

        con.execute("""
            CREATE TABLE IF NOT EXISTS users(
                id INTEGER PRIMARY KEY,
                name TEXT,
                points INTEGER NOT NULL DEFAULT 100
            )
        """)

        con.execute("""
            CREATE TABLE IF NOT EXISTS inventory(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                item TEXT
            )
        """)

        con.execute("""
            CREATE TABLE IF NOT EXISTS bonuses(
                user_id INTEGER PRIMARY KEY,
                day TEXT
            )
        """)

        con.execute("""
            CREATE TABLE IF NOT EXISTS promo_codes(
                code TEXT PRIMARY KEY,
                points INTEGER NOT NULL,
                max_uses INTEGER NOT NULL,
                uses INTEGER NOT NULL DEFAULT 0,
                active INTEGER NOT NULL DEFAULT 1
            )
        """)

        con.execute("""
            CREATE TABLE IF NOT EXISTS promo_uses(
                code TEXT NOT NULL,
                user_id INTEGER NOT NULL,
                PRIMARY KEY(code, user_id)
            )
        """)

        con.commit()


def user(uid, name):
    with closing(connect()) as con:

        con.execute(
            "INSERT OR IGNORE INTO users(id,name) VALUES(?,?)",
            (uid, name)
        )

        con.execute(
            "UPDATE users SET name=? WHERE id=?",
            (name, uid)
        )

        row = con.execute(
            "SELECT points FROM users WHERE id=?",
            (uid,)
        ).fetchone()

        con.commit()

        return row[0]


# =====================================
# TELEGRAM-АВТОРИЗАЦИЯ
# =====================================

def get_identity(request: Request):

    init_data = request.headers.get(
        "X-Telegram-Init-Data",
        ""
    )

    if not init_data:
        return None

    try:
        from telegram_auth import validate_init_data

        data = validate_init_data(init_data, TOKEN)

        if not data:
            return None

        tg_user = json.loads(data.get("user", "{}"))

        if not tg_user.get("id"):
            return None

        return {
            "id": int(tg_user["id"]),
            "name": tg_user.get("first_name", "Игрок")
        }

    except Exception:
        return None


def auth_error():
    return JSONResponse(
        {"error": "Открой приложение через Telegram."},
        status_code=401
    )


def admin_error():
    return JSONResponse(
        {"error": "Доступ только для администратора."},
        status_code=403
    )


def is_admin(identity):
    return identity and identity["id"] == ADMIN_ID


# =====================================
# TELEGRAM: ПРИВЕТСТВИЕ
# =====================================

@dp.message(Command("start"))
async def start(message: Message):

    user(
        message.from_user.id,
        message.from_user.first_name or "Игрок"
    )

    await bot.set_chat_menu_button(
        chat_id=message.chat.id,
        menu_button=MenuButtonWebApp(
            text="Открыть Lucky Box",
            web_app=WebAppInfo(url=WEBAPP_URL)
        )
    )

    await message.answer(
        "🎁 ДОБРО ПОЖАЛОВАТЬ В LUCKY BOX!\n\n"
        "✨ Твой мир игровых звёзд, коллекций и наград!\n\n"
        "⭐ Зарабатывай игровые баллы.\n"
        "🎁 Получай ежедневные бонусы.\n"
        "🛍️ Обменивай баллы на предметы.\n"
        "💎 Собирай собственную коллекцию.\n"
        "🎟️ Используй промокоды.\n\n"
        "Заходи каждый день и пополняй свою коллекцию!\n\n"
        "🚀 Нажимай «Открыть Lucky Box»!"
    )


# =====================================
# TELEGRAM: КОМАНДЫ АДМИНИСТРАТОРА
# =====================================

@dp.message(Command("admin"))
async def admin_command(message: Message):

    if message.from_user.id != ADMIN_ID:
        return

    await message.answer(
        "👑 LUCKY BOX — АДМИНИСТРАТОР\n\n"
        "Начислить баллы:\n"
        "/give USER_ID POINTS\n\n"
        "Например:\n"
        "/give 123456789 500\n\n"
        "Управление промокодами доступно "
        "в админ-панели приложения."
    )


@dp.message(Command("give"))
async def give_command(message: Message):

    if message.from_user.id != ADMIN_ID:
        return

    try:
        _, uid, amount = message.text.split()

        uid = int(uid)
        amount = int(amount)

        if amount <= 0 or amount > 100000:
            raise ValueError

        with closing(connect()) as con:

            cur = con.execute(
                "UPDATE users SET points=points+? WHERE id=?",
                (amount, uid)
            )

            con.commit()

        if cur.rowcount:
            await message.answer(
                f"✅ Начислено {amount} игровых баллов."
            )
        else:
            await message.answer(
                "❌ Пользователь ещё не зарегистрирован."
            )

    except Exception:
        await message.answer(
            "Формат команды:\n/give USER_ID POINTS"
        )


# =====================================
# ГЛАВНАЯ СТРАНИЦА MINI APP
# =====================================

@app.get("/", response_class=HTMLResponse)
async def index():

    base = Path(__file__).resolve().parent

    candidates = [
        base / "static" / "index.html",
        base / "index.html"
    ]

    for file in candidates:

        if file.is_file():
            return HTMLResponse(
                file.read_text(encoding="utf-8")
            )

    for file in base.rglob("index.html"):

        if ".venv" in file.parts or ".git" in file.parts:
            continue

        if file.is_file():
            return HTMLResponse(
                file.read_text(encoding="utf-8")
            )

    archives = list(base.glob("*.zip"))

    for archive in archives:

        try:
            with zipfile.ZipFile(archive) as z:

                for name in z.namelist():

                    if name.replace("\\", "/").endswith("index.html"):

                        html = z.read(name).decode("utf-8")

                        return HTMLResponse(html)

        except Exception:
            continue

    return HTMLResponse(
        "Не найден static/index.html",
        status_code=500
    )


@app.get("/health")
async def health():
    return {"status": "ok"}


# =====================================
# ПРОФИЛЬ
# =====================================

@app.get("/api/profile")
async def profile(request: Request):

    identity = get_identity(request)

    if not identity:
        return auth_error()

    uid = identity["id"]
    name = identity["name"]

    points = user(uid, name)

    with closing(connect()) as con:

        items = con.execute(
            """
            SELECT item FROM inventory
            WHERE user_id=?
            ORDER BY id DESC
            """,
            (uid,)
        ).fetchall()

    return {
        "id": uid,
        "name": name,
        "points": points,
        "items": [x[0] for x in items],
        "is_admin": uid == ADMIN_ID
    }


# =====================================
# ЕЖЕДНЕВНЫЙ БОНУС
# =====================================

@app.post("/api/daily")
async def daily(request: Request):

    identity = get_identity(request)

    if not identity:
        return auth_error()

    uid = identity["id"]

    user(uid, identity["name"])

    today = date.today().isoformat()

    with closing(connect()) as con:

        row = con.execute(
            "SELECT day FROM bonuses WHERE user_id=?",
            (uid,)
        ).fetchone()

        if row and row[0] == today:
            return {
                "ok": False,
                "message": "Бонус уже получен сегодня."
            }

        con.execute(
            """
            INSERT OR REPLACE INTO bonuses(user_id,day)
            VALUES(?,?)
            """,
            (uid, today)
        )

        con.execute(
            "UPDATE users SET points=points+25 WHERE id=?",
            (uid,)
        )

        con.commit()

    return {
        "ok": True,
        "message": "+25 ⭐"
    }


# =====================================
# МАГАЗИН
# =====================================

@app.post("/api/buy/{sku}")
async def buy(sku: str, request: Request):

    identity = get_identity(request)

    if not identity:
        return auth_error()

    uid = identity["id"]

    user(uid, identity["name"])

    catalog = {
        "bear": ("Мишка 🧸", 50),
        "ring": ("Кольцо 💍", 100),
        "star": ("Звезда 🌟", 150),
        "gift": ("Подарок 🎁", 200)
    }

    if sku not in catalog:
        return JSONResponse(
            {"error": "Нет такого товара."},
            status_code=404
        )

    item, price = catalog[sku]

    with closing(connect()) as con:

        con.execute("BEGIN IMMEDIATE")

        row = con.execute(
            "SELECT points FROM users WHERE id=?",
            (uid,)
        ).fetchone()

        if not row or row[0] < price:
            con.rollback()

            return JSONResponse(
                {"error": "Недостаточно баллов."},
                status_code=400
            )

        con.execute(
            "UPDATE users SET points=points-? WHERE id=?",
            (price, uid)
        )

        con.execute(
            "INSERT INTO inventory(user_id,item) VALUES(?,?)",
            (uid, item)
        )

        con.commit()

    return {
        "ok": True,
        "message": f"Получено: {item}"
    }


# =====================================
# АКТИВАЦИЯ ПРОМОКОДА
# =====================================

@app.post("/api/promo/redeem")
async def redeem_promo(request: Request):

    identity = get_identity(request)

    if not identity:
        return auth_error()

    try:
        body = await request.json()
        code = str(body.get("code", "")).strip().upper()

    except Exception:
        return JSONResponse(
            {"error": "Неверный запрос."},
            status_code=400
        )

    if not re.fullmatch(r"[A-Z0-9_-]{3,32}", code):
        return JSONResponse(
            {"error": "Проверь промокод."},
            status_code=400
        )

    uid = identity["id"]

    user(uid, identity["name"])

    with closing(connect()) as con:

        con.execute("BEGIN IMMEDIATE")

        promo = con.execute(
            """
            SELECT points, max_uses, uses, active
            FROM promo_codes
            WHERE code=?
            """,
            (code,)
        ).fetchone()

        if not promo:
            con.rollback()

            return JSONResponse(
                {"error": "Промокод не найден."},
                status_code=404
            )

        points, max_uses, uses, active = promo

        if not active:
            con.rollback()

            return JSONResponse(
                {"error": "Промокод отключён."},
                status_code=400
            )

        if uses >= max_uses:
            con.rollback()

            return JSONResponse(
                {"error": "Лимит активаций исчерпан."},
                status_code=400
            )

        already_used = con.execute(
            """
            SELECT 1 FROM promo_uses
            WHERE code=? AND user_id=?
            """,
            (code, uid)
        ).fetchone()

        if already_used:
            con.rollback()

            return JSONResponse(
                {"error": "Ты уже использовал этот промокод."},
                status_code=400
            )

        con.execute(
            "INSERT INTO promo_uses(code,user_id) VALUES(?,?)",
            (code, uid)
        )

        con.execute(
            "UPDATE promo_codes SET uses=uses+1 WHERE code=?",
            (code,)
        )

        con.execute(
            "UPDATE users SET points=points+? WHERE id=?",
            (points, uid)
        )

        con.commit()

    return {
        "ok": True,
        "message": f"Промокод активирован! +{points} ⭐",
        "points": points
    }


# =====================================
# АДМИН: СТАТИСТИКА
# =====================================

@app.get("/api/admin/summary")
async def admin_summary(request: Request):

    identity = get_identity(request)

    if not identity:
        return auth_error()

    if not is_admin(identity):
        return admin_error()

    with closing(connect()) as con:

        users_count = con.execute(
            "SELECT COUNT(*) FROM users"
        ).fetchone()[0]

        points_count = con.execute(
            "SELECT COALESCE(SUM(points),0) FROM users"
        ).fetchone()[0]

        promo_count = con.execute(
            "SELECT COUNT(*) FROM promo_codes WHERE active=1"
        ).fetchone()[0]

        item_count = con.execute(
            "SELECT COUNT(*) FROM inventory"
        ).fetchone()[0]

    return {
        "users": users_count,
        "points": points_count,
        "active_promos": promo_count,
        "items": item_count
    }


# =====================================
# АДМИН: СПИСОК ИГРОКОВ
# =====================================

@app.get("/api/admin/users")
async def admin_users(request: Request):

    identity = get_identity(request)

    if not identity:
        return auth_error()

    if not is_admin(identity):
        return admin_error()

    with closing(connect()) as con:

        rows = con.execute(
            """
            SELECT id, name, points
            FROM users
            ORDER BY id DESC
            LIMIT 100
            """
        ).fetchall()

    return {
        "users": [
            {
                "id": row[0],
                "name": row[1],
                "points": row[2]
            }
            for row in rows
        ]
    }


# =====================================
# АДМИН: ВЫДАЧА БАЛЛОВ
# =====================================

@app.post("/api/admin/points")
async def admin_points(request: Request):

    identity = get_identity(request)

    if not identity:
        return auth_error()

    if not is_admin(identity):
        return admin_error()

    try:
        body = await request.json()

        uid = int(body.get("user_id"))
        amount = int(body.get("amount"))

    except Exception:
        return JSONResponse(
            {"error": "Проверь ID и количество баллов."},
            status_code=400
        )

    if amount == 0 or abs(amount) > 100000:
        return JSONResponse(
            {"error": "Недопустимое количество баллов."},
            status_code=400
        )

    with closing(connect()) as con:

        cur = con.execute(
            "UPDATE users SET points=points+? WHERE id=?",
            (amount, uid)
        )

        con.commit()

    if not cur.rowcount:
        return JSONResponse(
            {"error": "Пользователь не найден."},
            status_code=404
        )

    return {
        "ok": True,
        "message": "Баланс изменён."
    }


# =====================================
# АДМИН: СОЗДАНИЕ ПРОМОКОДА
# =====================================

@app.post("/api/admin/promos")
async def create_promo(request: Request):

    identity = get_identity(request)

    if not identity:
        return auth_error()

    if not is_admin(identity):
        return admin_error()

    try:
        body = await request.json()

        code = str(body.get("code", "")).strip().upper()
        points = int(body.get("points"))
        max_uses = int(body.get("max_uses"))

    except Exception:
        return JSONResponse(
            {"error": "Проверь данные промокода."},
            status_code=400
        )

    if not re.fullmatch(r"[A-Z0-9_-]{3,32}", code):
        return JSONResponse(
            {"error": "Код: от 3 до 32 символов, только латиница и цифры."},
            status_code=400
        )

    if not 1 <= points <= 100000:
        return JSONResponse(
            {"error": "Количество баллов должно быть от 1 до 100000."},
            status_code=400
        )

    if not 1 <= max_uses <= 100000:
        return JSONResponse(
            {"error": "Лимит должен быть от 1 до 100000."},
            status_code=400
        )

    try:

        with closing(connect()) as con:

            con.execute(
                """
                INSERT INTO promo_codes(code,points,max_uses)
                VALUES(?,?,?)
                """,
                (code, points, max_uses)
            )

            con.commit()

    except sqlite3.IntegrityError:

        return JSONResponse(
            {"error": "Такой промокод уже существует."},
            status_code=409
        )

    return {
        "ok": True,
        "message": "Промокод создан.",
        "code": code
    }


# =====================================
# АДМИН: СПИСОК ПРОМОКОДОВ
# =====================================

@app.get("/api/admin/promos")
async def admin_promos(request: Request):

    identity = get_identity(request)

    if not identity:
        return auth_error()

    if not is_admin(identity):
        return admin_error()

    with closing(connect()) as con:

        rows = con.execute(
            """
            SELECT code, points, max_uses, uses, active
            FROM promo_codes
            ORDER BY code
            """
        ).fetchall()

    return {
        "promos": [
            {
                "code": row[0],
                "points": row[1],
                "max_uses": row[2],
                "uses": row[3],
                "active": bool(row[4])
            }
            for row in rows
        ]
    }


# =====================================
# АДМИН: ОТКЛЮЧЕНИЕ ПРОМОКОДА
# =====================================

@app.post("/api/admin/promos/{code}/disable")
async def disable_promo(code: str, request: Request):

    identity = get_identity(request)

    if not identity:
        return auth_error()

    if not is_admin(identity):
        return admin_error()

    with closing(connect()) as con:

        cur = con.execute(
            "UPDATE promo_codes SET active=0 WHERE code=?",
            (code.upper(),)
        )

        con.commit()

    if not cur.rowcount:
        return JSONResponse(
            {"error": "Промокод не найден."},
            status_code=404
        )

    return {
        "ok": True,
        "message": "Промокод отключён."
    }


# =====================================
# ЗАПУСК
# =====================================

async def run_bot():
    await dp.start_polling(bot)


if __name__ == "__main__":

    init_db()

    async def serve():

        config = uvicorn.Config(
            app,
            host="0.0.0.0",
            port=int(os.environ.get("PORT", "8000"))
        )

        server = uvicorn.Server(config)

        await asyncio.gather(
            server.serve(),
            run_bot()
        )

    asyncio.run(serve())
