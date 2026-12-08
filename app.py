import os, sqlite3, asyncio
from contextlib import closing
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
from aiogram import Bot, Dispatcher
from aiogram.filters import Command
from aiogram.types import Message, MenuButtonWebApp, WebAppInfo
import uvicorn

TOKEN = os.environ["BOT_TOKEN"]
ADMIN_ID = int(os.environ.get("ADMIN_ID", "0"))
WEBAPP_URL = os.environ.get("WEBAPP_URL", "https://YOUR-DOMAIN.example")

bot = Bot(TOKEN)
dp = Dispatcher()
app = FastAPI()
DB = os.environ.get("DB_PATH", "luckybox.db")

def init_db():
    with closing(sqlite3.connect(DB)) as con:
        con.execute("""CREATE TABLE IF NOT EXISTS users(
            id INTEGER PRIMARY KEY, name TEXT, points INTEGER NOT NULL DEFAULT 100
        )""")
        con.execute("""CREATE TABLE IF NOT EXISTS inventory(
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, item TEXT
        )""")
        con.commit()

def user(uid, name):
    with closing(sqlite3.connect(DB)) as con:
        con.execute("INSERT OR IGNORE INTO users(id,name) VALUES(?,?)", (uid,name))
        con.execute("UPDATE users SET name=? WHERE id=?", (name,uid))
        row = con.execute("SELECT points FROM users WHERE id=?", (uid,)).fetchone()
        con.commit()
        return row[0]

@dp.message(Command("start"))
async def start(message: Message):
    user(message.from_user.id, message.from_user.first_name or "Игрок")
    # Configure the Mini App button after replacing WEBAPP_URL with your HTTPS address.
    if "YOUR-DOMAIN" not in WEBAPP_URL:
        await bot.set_chat_menu_button(
            chat_id=message.chat.id,
            menu_button=MenuButtonWebApp(
                text="Открыть Lucky Box",
                web_app=WebAppInfo(url=WEBAPP_URL)
            )
        )
    await message.answer(
        "✨ Добро пожаловать в LUCKY BOX!\n\n"
        "Открой мини-приложение кнопкой внизу слева. "
        "У тебя есть стартовые игровые баллы."
    )

@dp.message(Command("admin"))
async def admin(message: Message):
    if message.from_user.id != ADMIN_ID or ADMIN_ID == 0:
        return
    await message.answer("Админ-команда:\n/give USER_ID POINTS")

@dp.message(Command("give"))
async def give(message: Message):
    if message.from_user.id != ADMIN_ID or ADMIN_ID == 0:
        return
    try:
        _, uid, amount = message.text.split()
        uid, amount = int(uid), int(amount)
        if amount <= 0 or amount > 100000:
            raise ValueError
        with closing(sqlite3.connect(DB)) as con:
            cur = con.execute("UPDATE users SET points=points+? WHERE id=?", (amount,uid))
            con.commit()
        await message.answer("Баланс пополнен." if cur.rowcount else "Пользователь не найден.")
    except Exception:
        await message.answer("Формат: /give USER_ID POINTS")

@app.get("/", response_class=HTMLResponse)
async def index():
   from pathlib import Path
    with open(Path(__file__).parent / "static" / "index.html", encoding="utf-8") as f:
        return f.read()

@app.get("/api/profile")
async def profile(request: Request):
    # For production, validate Telegram WebApp initData on the server before trusting user identity.
    # This starter deliberately refuses unsigned browser identities.
    init_data = request.headers.get("X-Telegram-Init-Data", "")
    if not init_data:
        return JSONResponse({"error":"Открой приложение из Telegram."}, status_code=401)
    from telegram_auth import validate_init_data
    data = validate_init_data(init_data, TOKEN)
    if not data:
        return JSONResponse({"error":"Не удалось проверить Telegram."}, status_code=401)
    import json
    tg_user = json.loads(data.get("user", "{}"))
    uid = int(tg_user["id"])
    name = tg_user.get("first_name", "Игрок")
    points = user(uid, name)
    with closing(sqlite3.connect(DB)) as con:
        items = con.execute("SELECT item FROM inventory WHERE user_id=? ORDER BY id DESC", (uid,)).fetchall()
    return {"id":uid, "name":name, "points":points, "items":[x[0] for x in items]}

@app.post("/api/daily")
async def daily(request: Request):
    init_data = request.headers.get("X-Telegram-Init-Data", "")
    from telegram_auth import validate_init_data
    data = validate_init_data(init_data, TOKEN)
    if not data:
        return JSONResponse({"error":"Проверка Telegram не пройдена."}, status_code=401)
    import json, datetime
    uid = int(json.loads(data["user"])["id"])
    today = datetime.date.today().isoformat()
    with closing(sqlite3.connect(DB)) as con:
        con.execute("CREATE TABLE IF NOT EXISTS bonuses(user_id INTEGER PRIMARY KEY, day TEXT)")
        row = con.execute("SELECT day FROM bonuses WHERE user_id=?", (uid,)).fetchone()
        if row and row[0] == today:
            return {"ok":False, "message":"Бонус уже получен сегодня."}
        con.execute("INSERT OR REPLACE INTO bonuses(user_id,day) VALUES(?,?)", (uid,today))
        con.execute("UPDATE users SET points=points+25 WHERE id=?", (uid,))
        con.commit()
    return {"ok":True, "message":"+25 ✨"}

@app.post("/api/buy/{sku}")
async def buy(sku: str, request: Request):
    init_data = request.headers.get("X-Telegram-Init-Data", "")
    from telegram_auth import validate_init_data
    data = validate_init_data(init_data, TOKEN)
    if not data:
        return JSONResponse({"error":"Проверка Telegram не пройдена."}, status_code=401)
    import json
    uid = int(json.loads(data["user"])["id"])
    catalog = {"bear":("Мишка 🧸",50), "ring":("Кольцо 💍",100), "star":("Звезда 🌟",150)}
    if sku not in catalog:
        return JSONResponse({"error":"Нет такого товара."}, status_code=404)
    item, price = catalog[sku]
    with closing(sqlite3.connect(DB)) as con:
        row = con.execute("SELECT points FROM users WHERE id=?", (uid,)).fetchone()
        if not row or row[0] < price:
            return JSONResponse({"error":"Недостаточно баллов."}, status_code=400)
        con.execute("UPDATE users SET points=points-? WHERE id=?", (price,uid))
        con.execute("INSERT INTO inventory(user_id,item) VALUES(?,?)", (uid,item))
        con.commit()
    return {"ok":True, "message":f"Получено: {item}"}

async def run_bot():
    await dp.start_polling(bot)

if __name__ == "__main__":
    init_db()
    async def serve():
        config = uvicorn.Config(app, host="0.0.0.0", port=int(os.environ.get("PORT","8000")))
        server = uvicorn.Server(config)
        await asyncio.gather(server.serve(), run_bot())
    asyncio.run(serve())
