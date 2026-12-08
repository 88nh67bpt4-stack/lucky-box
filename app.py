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

from aiogram import Bot, Dispatcher, Router
from aiogram.filters import Command
from aiogram.types import (
    Message,
    MenuButtonWebApp,
    WebAppInfo,
)

# =========================================================
# НАСТРОЙКИ
# =========================================================

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_ID = int(os.getenv("ADMIN_ID", "8371121671"))
WEBAPP_URL = os.getenv(
    "WEBAPP_URL",
    "https://lucky-box-tart.onrender.com"
).strip()

CHANNEL = "@giftneon"
DB_PATH = os.getenv("DB_PATH", "lucky_box.db")

# =========================================================
# МАГАЗИН: ТОЛЬКО ВИРТУАЛЬНЫЕ ПРЕДМЕТЫ
# =========================================================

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

# =========================================================
# БАЗА ДАННЫХ
# =========================================================

def db():
    connection = sqlite3.connect(DB_PATH)
    connection.row_factory = sqlite3.Row
    return connection


def init_db():
    with db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                name TEXT NOT NULL DEFAULT 'Игрок',
                points INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS inventory (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                sku TEXT NOT NULL,
                name TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS daily_claims (
                user_id INTEGER NOT NULL,
                claim_date TEXT NOT NULL,
                PRIMARY KEY (user_id, claim_date)
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS promo_codes (
                code TEXT PRIMARY KEY,
                points INTEGER NOT NULL,
                max_uses INTEGER NOT NULL,
                uses INTEGER NOT NULL DEFAULT 0,
                active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS promo_uses (
                code TEXT NOT NULL,
                user_id INTEGER NOT NULL,
                used_at TEXT NOT NULL,
                PRIMARY KEY (code, user_id)
            )
        """)

        conn.commit()


init_db()


def ensure_user(user_id: int, name: str):
    clean_name = (name or "Игрок").strip()[:80] or "Игрок"

    with db() as conn:
        conn.execute("""
            INSERT INTO users (user_id, name, points, created_at)
            VALUES (?, ?, 0, ?)
            ON CONFLICT(user_id)
            DO UPDATE SET name = excluded.name
        """, (
            user_id,
            clean_name,
            datetime.now(timezone.utc).isoformat()
        ))
        conn.commit()


def add_points(user_id: int, amount: int):
    with db() as conn:
        conn.execute("""
            UPDATE users
            SET points = points + ?
            WHERE user_id = ?
        """, (amount, user_id))
        conn.commit()


# =========================================================
# ПРОВЕРКА TELEGRAM INIT DATA
# =========================================================

def validate_telegram_data(init_data: str):
    if not BOT_TOKEN:
        raise HTTPException(
            status_code=503,
            detail="BOT_TOKEN не настроен на сервере"
        )

    if not init_data:
        raise HTTPException(
            status_code=401,
            detail="Открой приложение через Telegram"
        )

    try:
        parsed = dict(
            urllib.parse.parse_qsl(
                init_data,
                keep_blank_values=True
            )
        )

        received_hash = parsed.pop("hash", None)
        parsed.pop("signature", None)

        if not received_hash:
            raise ValueError("Нет hash")

        data_check_string = "\n".join(
            f"{key}={value}"
            for key, value in sorted(parsed.items())
        )

        secret_key = hmac.new(
            b"WebAppData",
            BOT_TOKEN.encode(),
            hashlib.sha256
        ).digest()

        calculated_hash = hmac.new(
            secret_key,
            data_check_string.encode(),
            hashlib.sha256
        ).hexdigest()

        if not hmac.compare_digest(
            calculated_hash,
            received_hash
        ):
            raise ValueError("Неверная подпись")

        auth_date = int(parsed.get("auth_date", "0"))
        now = int(datetime.now(timezone.utc).timestamp())

        if auth_date <= 0 or now - auth_date > 86400:
            raise ValueError("Данные устарели")

        user_data = json.loads(parsed["user"])

        user_id = int(user_data["id"])

        first_name = user_data.get("first_name", "Игрок")
        last_name = user_data.get("last_name", "")
        username = user_data.get("username", "")

        display_name = (
            f"{first_name} {last_name}".strip()
            if last_name
            else first_name
        )

        if username:
            display_name = first_name or username

        return {
            "id": user_id,
            "name": display_name[:80] or "Игрок",
        }

    except HTTPException:
        raise
    except Exception:
        raise HTTPException(
            status_code=401,
            detail="Не удалось проверить Telegram. Перезапусти приложение."
        )


def get_identity(request: Request):
    init_data = request.headers.get(
        "X-Telegram-Init-Data",
        ""
    )

    identity = validate_telegram_data(init_data)

    ensure_user(
        identity["id"],
        identity["name"]
    )

    return identity


def require_admin(request: Request):
    identity = get_identity(request)

    if identity["id"] != ADMIN_ID:
        raise HTTPException(
            status_code=403,
            detail="Доступ запрещён"
        )

    return identity


# =========================================================
# ПРОВЕРКА ПОДПИСКИ НА КАНАЛ
# =========================================================

async def is_channel_member(user_id: int):
    if not BOT_TOKEN:
        return False

    url = (
        f"https://api.telegram.org/bot{BOT_TOKEN}"
        f"/getChatMember"
    )

    try:
        async with httpx.AsyncClient(timeout=10) as client:
            response = await client.get(
                url,
                params={
                    "chat_id": CHANNEL,
                    "user_id": user_id
                }
            )

        data = response.json()

        if not data.get("ok"):
            return False

        status = data["result"].get("status")

        if status in ("creator", "administrator", "member"):
            return True

        if status == "restricted":
            return bool(data["result"].get("is_member"))

        return False

    except Exception:
        return False


# =========================================================
# TELEGRAM-БОТ
# =========================================================

router = Router()
dp = Dispatcher()
dp.include_router(router)


@router.message(Command("start"))
async def start_command(message: Message):
    try:
        await message.answer(
            "🎁 Добро пожаловать в LUCKY BOX!\n\n"
            "Открой приложение через кнопку меню Telegram "
            "и получай бесплатные игровые баллы."
        )

        await message.bot.set_chat_menu_button(
            chat_id=message.from_user.id,
            menu_button=MenuButtonWebApp(
                text="Открыть LUCKY BOX",
                web_app=WebAppInfo(url=WEBAPP_URL)
            )
        )

    except Exception:
        pass


@router.message(Command("admin"))
async def admin_command(message: Message):
    if not message.from_user or message.from_user.id != ADMIN_ID:
        return

    await message.answer(
        "🛠 Администратор LUCKY BOX\n\n"
        "Управление доступно в админ-панели Mini App.\n"
        "Команда для начисления баллов:\n"
        "/give ID КОЛИЧЕСТВО"
    )


@router.message(Command("give"))
async def give_command(message: Message):
    if not message.from_user or message.from_user.id != ADMIN_ID:
        return

    parts = (message.text or "").split()

    if len(parts) != 3:
        await message.answer(
            "Формат команды:\n/give ID КОЛИЧЕСТВО"
        )
        return

    try:
        target_id = int(parts[1])
        amount = int(parts[2])

        if amount <= 0 or amount > 1000000:
            raise ValueError()

        ensure_user(target_id, "Игрок")
        add_points(target_id, amount)

        await message.answer(
            f"✅ Начислено {amount} баллов игроку {target_id}."
        )

    except Exception:
        await message.answer(
            "Не получилось выполнить команду. "
            "Проверь ID и количество баллов."
        )


# =========================================================
# ЗАПУСК ПРИЛОЖЕНИЯ И БОТА
# =========================================================

bot_task = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    global bot_task

    if BOT_TOKEN:
        bot = Bot(token=BOT_TOKEN)

        bot_task = asyncio.create_task(
            dp.start_polling(bot)
        )

        app.state.bot = bot
    else:
        app.state.bot = None

    yield

    if bot_task:
        bot_task.cancel()

        try:
            await bot_task
        except asyncio.CancelledError:
            pass

    if getattr(app.state, "bot", None):
        await app.state.bot.session.close()


app = FastAPI(lifespan=lifespan)


# =========================================================
# ГЛАВНАЯ СТРАНИЦА
# =========================================================

@app.get("/")
async def index():
    possible_paths = [
        Path("static/index.html"),
        Path("index.html"),
        Path("/opt/render/project/src/static/index.html"),
    ]

    for file_path in possible_paths:
        if file_path.is_file():
            return FileResponse(file_path)

    raise HTTPException(
        status_code=404,
        detail="Не найден static/index.html"
    )


@app.get("/health")
async def health():
    return {"status": "ok"}


# =========================================================
# ДОСТУП И ПОДПИСКА
# =========================================================

@app.get("/api/access")
async def access(request: Request):
    identity = get_identity(request)

    subscribed = await is_channel_member(
        identity["id"]
    )

    return {
        "subscribed": subscribed
    }


# =========================================================
# ПРОФИЛЬ И БАЛАНС
# =========================================================

@app.get("/api/profile")
async def profile(request: Request):
    identity = get_identity(request)

    with db() as conn:
        user = conn.execute("""
            SELECT user_id, name, points
            FROM users
            WHERE user_id = ?
        """, (identity["id"],)).fetchone()

        items = conn.execute("""
            SELECT sku, name, created_at
            FROM inventory
            WHERE user_id = ?
            ORDER BY id DESC
        """, (identity["id"],)).fetchall()

    return {
        "id": user["user_id"],
        "name": user["name"],
        "points": user["points"],
        "items": [
            {
                "sku": item["sku"],
                "name": item["name"],
                "created_at": item["created_at"]
            }
            for item in items
        ],
        "is_admin": identity["id"] == ADMIN_ID
    }


# =========================================================
# ЕЖЕДНЕВНЫЙ БЕСПЛАТНЫЙ БОНУС
# =========================================================

@app.post("/api/daily")
async def daily_bonus(request: Request):
    identity = get_identity(request)

    user_id = identity["id"]
    today = datetime.now(timezone.utc).date().isoformat()

    with db() as conn:
        already_claimed = conn.execute("""
            SELECT 1
            FROM daily_claims
            WHERE user_id = ? AND claim_date = ?
        """, (user_id, today)).fetchone()

        if already_claimed:
            return JSONResponse(
                status_code=400,
                content={
                    "ok": False,
                    "message": "Сегодня бонус уже получен"
                }
            )

        conn.execute("""
            INSERT INTO daily_claims (user_id, claim_date)
            VALUES (?, ?)
        """, (user_id, today))

        conn.execute("""
            UPDATE users
            SET points = points + 25
            WHERE user_id = ?
        """, (user_id,))

        conn.commit()

        user = conn.execute("""
            SELECT points FROM users WHERE user_id = ?
        """, (user_id,)).fetchone()

    return {
        "ok": True,
        "added": 25,
        "points": user["points"]
    }


# =========================================================
# ПОКУПКА ВИРТУАЛЬНЫХ ПРЕДМЕТОВ
# =========================================================

@app.post("/api/buy/{sku}")
async def buy_item(sku: str, request: Request):
    identity = get_identity(request)

    if sku not in CATALOG:
        raise HTTPException(
            status_code=404,
            detail="Такого предмета нет в магазине"
        )

    name, price = CATALOG[sku]
    user_id = identity["id"]

    with db() as conn:
        user = conn.execute("""
            SELECT points FROM users WHERE user_id = ?
        """, (user_id,)).fetchone()

        if not user or user["points"] < price:
            raise HTTPException(
                status_code=400,
                detail="Недостаточно баллов"
            )

        conn.execute("""
            UPDATE users
            SET points = points - ?
            WHERE user_id = ?
        """, (price, user_id))

        conn.execute("""
            INSERT INTO inventory
            (user_id, sku, name, created_at)
            VALUES (?, ?, ?, ?)
        """, (
            user_id,
            sku,
            name,
            datetime.now(timezone.utc).isoformat()
        ))

        conn.commit()

        updated_user = conn.execute("""
            SELECT points FROM users WHERE user_id = ?
        """, (user_id,)).fetchone()

    return {
        "ok": True,
        "message": "Предмет добавлен в коллекцию",
        "item": {
            "sku": sku,
            "name": name
        },
        "points": updated_user["points"]
    }


# =========================================================
# ПРОМОКОДЫ: ИГРОК
# =========================================================

class PromoRedeem(BaseModel):
    code: str = Field(min_length=1, max_length=40)


@app.post("/api/promo/redeem")
async def redeem_promo(
    body: PromoRedeem,
    request: Request
):
    identity = get_identity(request)

    user_id = identity["id"]
    code = body.code.strip().upper()

    with db() as conn:
        promo = conn.execute("""
            SELECT code, points, max_uses, uses, active
            FROM promo_codes
            WHERE code = ?
        """, (code,)).fetchone()

        if not promo or not promo["active"]:
            raise HTTPException(
                status_code=400,
                detail="Промокод не найден или отключён"
            )

        if promo["uses"] >= promo["max_uses"]:
            raise HTTPException(
                status_code=400,
                detail="Лимит использований промокода закончился"
            )

        used = conn.execute("""
            SELECT 1
            FROM promo_uses
            WHERE code = ? AND user_id = ?
        """, (code, user_id)).fetchone()

        if used:
            raise HTTPException(
                status_code=400,
                detail="Ты уже использовал этот промокод"
            )

        conn.execute("""
            INSERT INTO promo_uses (code, user_id, used_at)
            VALUES (?, ?, ?)
        """, (
            code,
            user_id,
            datetime.now(timezone.utc).isoformat()
        ))

        conn.execute("""
            UPDATE promo_codes
            SET uses = uses + 1
            WHERE code = ?
        """, (code,))

        conn.execute("""
            UPDATE users
            SET points = points + ?
            WHERE user_id = ?
        """, (promo["points"], user_id))

        conn.commit()

        user = conn.execute("""
            SELECT points FROM users WHERE user_id = ?
        """, (user_id,)).fetchone()

    return {
        "ok": True,
        "added": promo["points"],
        "points": user["points"],
        "message": f"Промокод активирован! +{promo['points']} баллов"
    }


# =========================================================
# ТАБЛИЦА ЛИДЕРОВ
# =========================================================

@app.get("/api/leaderboard")
async def leaderboard(request: Request):
    get_identity(request)

    with db() as conn:
        rows = conn.execute("""
            SELECT user_id, name, points
            FROM users
            ORDER BY points DESC, user_id ASC
            LIMIT 50
        """).fetchall()

    leaders = [
        {
            "id": row["user_id"],
            "name": row["name"],
            "points": row["points"]
        }
        for row in rows
    ]

    return {
        "leaders": leaders,
        "players": leaders,
        "users": leaders
    }


# =========================================================
# АДМИН-ПАНЕЛЬ: СТАТИСТИКА
# =========================================================

@app.get("/api/admin/summary")
async def admin_summary(request: Request):
    require_admin(request)

    with db() as conn:
        users_count = conn.execute("""
            SELECT COUNT(*) AS total FROM users
        """).fetchone()["total"]

        total_points = conn.execute("""
            SELECT COALESCE(SUM(points), 0) AS total FROM users
        """).fetchone()["total"]

        items_count = conn.execute("""
            SELECT COUNT(*) AS total FROM inventory
        """).fetchone()["total"]

        promos_count = conn.execute("""
            SELECT COUNT(*) AS total FROM promo_codes
        """).fetchone()["total"]

    return {
        "users": users_count,
        "total_users": users_count,
        "total_points": total_points,
        "items": items_count,
        "total_items": items_count,
        "promos": promos_count
    }


# =========================================================
# АДМИН-ПАНЕЛЬ: СПИСОК ИГРОКОВ
# =========================================================

@app.get("/api/admin/users")
async def admin_users(request: Request):
    require_admin(request)

    with db() as conn:
        rows = conn.execute("""
            SELECT
                users.user_id,
                users.name,
                users.points,
                COUNT(inventory.id) AS items_count
            FROM users
            LEFT JOIN inventory
                ON inventory.user_id = users.user_id
            GROUP BY users.user_id
            ORDER BY users.points DESC
            LIMIT 200
        """).fetchall()

    return {
        "users": [
            {
                "id": row["user_id"],
                "user_id": row["user_id"],
                "name": row["name"],
                "points": row["points"],
                "items": row["items_count"]
            }
            for row in rows
        ]
    }


# =========================================================
# АДМИН-ПАНЕЛЬ: НАЧИСЛЕНИЕ БАЛЛОВ
# =========================================================

class PointsRequest(BaseModel):
    user_id: int
    amount: int = Field(gt=0, le=1000000)


@app.post("/api/admin/points")
async def admin_add_points(
    body: PointsRequest,
    request: Request
):
    require_admin(request)

    with db() as conn:
        user = conn.execute("""
            SELECT user_id FROM users WHERE user_id = ?
        """, (body.user_id,)).fetchone()

        if not user:
            raise HTTPException(
                status_code=404,
                detail="Игрок ещё не запускал приложение"
            )

        conn.execute("""
            UPDATE users
            SET points = points + ?
            WHERE user_id = ?
        """, (body.amount, body.user_id))

        conn.commit()

        updated = conn.execute("""
            SELECT points FROM users WHERE user_id = ?
        """, (body.user_id,)).fetchone()

    return {
        "ok": True,
        "user_id": body.user_id,
        "added": body.amount,
        "points": updated["points"]
    }


# =========================================================
# АДМИН-ПАНЕЛЬ: СОЗДАНИЕ ПРОМОКОДА
# =========================================================

class PromoCreate(BaseModel):
    code: str = Field(min_length=2, max_length=40)
    points: int = Field(gt=0, le=1000000)
    max_uses: int = Field(gt=0, le=1000000)


@app.post("/api/admin/promos")
async def admin_create_promo(
    body: PromoCreate,
    request: Request
):
    require_admin(request)

    code = body.code.strip().upper()

    if not code.replace("_", "").replace("-", "").isalnum():
        raise HTTPException(
            status_code=400,
            detail="Используй только буквы, цифры, дефис и подчёркивание"
        )

    with db() as conn:
        existing = conn.execute("""
            SELECT code FROM promo_codes WHERE code = ?
        """, (code,)).fetchone()

        if existing:
            raise HTTPException(
                status_code=400,
                detail="Такой промокод уже существует"
            )

        conn.execute("""
            INSERT INTO promo_codes
            (code, points, max_uses, uses, active, created_at)
            VALUES (?, ?, ?, 0, 1, ?)
        """, (
            code,
            body.points,
            body.max_uses,
            datetime.now(timezone.utc).isoformat()
        ))

        conn.commit()

    return {
        "ok": True,
        "code": code,
        "points": body.points,
        "max_uses": body.max_uses
    }


# =========================================================
# АДМИН-ПАНЕЛЬ: СПИСОК ПРОМОКОДОВ
# =========================================================

@app.get("/api/admin/promos")
async def admin_promos(request: Request):
    require_admin(request)

    with db() as conn:
        rows = conn.execute("""
            SELECT code, points, max_uses, uses, active, created_at
            FROM promo_codes
            ORDER BY created_at DESC
        """).fetchall()

    promos = [
        {
            "code": row["code"],
            "points": row["points"],
            "max_uses": row["max_uses"],
            "uses": row["uses"],
            "active": bool(row["active"]),
            "created_at": row["created_at"]
        }
        for row in rows
    ]

    return {
        "promos": promos
    }


# =========================================================
# АДМИН-ПАНЕЛЬ: ОТКЛЮЧЕНИЕ ПРОМОКОДА
# =========================================================

@app.post("/api/admin/promos/{code}/disable")
async def admin_disable_promo(
    code: str,
    request: Request
):
    require_admin(request)

    code = code.strip().upper()

    with db() as conn:
        result = conn.execute("""
            UPDATE promo_codes
            SET active = 0
            WHERE code = ?
        """, (code,))

        conn.commit()

        if result.rowcount == 0:
            raise HTTPException(
                status_code=404,
                detail="Промокод не найден"
            )

    return {
        "ok": True,
        "message": "Промокод отключён"
    }
# =========================================================
# ЗАПУСК WEB-СЕРВЕРА
# =========================================================

if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        app,
        host="0.0.0.0",
        port=int(os.environ.get("PORT", 10000))
    )
