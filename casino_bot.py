import asyncio
import aiosqlite
import json
import random
import time
import hashlib
import hmac
import os
from urllib.parse import parse_qsl
from aiohttp import web
from aiogram import Bot, Dispatcher, types, F
from aiogram.filters import CommandStart
from aiogram.types import (
    InlineKeyboardMarkup, InlineKeyboardButton, LabeledPrice, WebAppInfo
)
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application

# ─────────── CONFIG ───────────
BOT_TOKEN = "9244901048:AAHlHeGwCwBM-3WSH4y0ERLCd1vgc9ujAh4"
ADMIN_ID = 5784283526
DB_NAME = "casino.db"
MIN_BET = 100
BONUS_CD = 86400
WEBAPP_URL = "https://твой-ник.github.io/репо/" # ЗАМЕНИ НА СВОЙ GITHUB PAGES
RENDER_EXTERNAL_URL = os.getenv("RENDER_EXTERNAL_URL", "https://your-app.onrender.com") # Render подставит сам

bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher()

active_crashes: dict[int, dict] = {}
live_feed = [] # Глобальная лента выигрышей

# ─────────── DB ───────────
async def init_db():
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute("""CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY, username TEXT, balance INTEGER DEFAULT 0,
            wins INTEGER DEFAULT 0, losses INTEGER DEFAULT 0, last_bonus REAL DEFAULT 0,
            total_wagered INTEGER DEFAULT 0, created_at REAL DEFAULT 0
        )""")
        await db.commit()

async def get_user(user_id: int, username: str = ""):
    async with aiosqlite.connect(DB_NAME) as db:
        async with db.execute("SELECT balance, wins, losses, last_bonus, total_wagered, created_at FROM users WHERE user_id=?", (user_id,)) as cur:
            row = await cur.fetchone()
        if not row:
            await db.execute("INSERT INTO users (user_id, username, balance, created_at) VALUES (?, ?, 0, ?)", (user_id, username, time.time()))
            await db.commit()
            return (0, 0, 0, 0, 0, time.time())
        return row

async def update_balance(user_id: int, amount: int):
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute("UPDATE users SET balance = balance + ? WHERE user_id = ?", (amount, user_id))
        await db.commit()

async def log_stat(user_id: int, win: bool):
    async with aiosqlite.connect(DB_NAME) as db:
        col = "wins" if win else "losses"
        await db.execute(f"UPDATE users SET {col} = {col} + 1 WHERE user_id = ?", (user_id,))
        await db.commit()

# ─────────── WEBAPP API ───────────
def verify_tg_data(init_data: str) -> dict | None:
    try:
        parsed_data = dict(parse_qsl(init_data))
        if "hash" not in parsed_data: return None
        hash_val = parsed_data.pop("hash")
        data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(parsed_data.items()))
        secret_key = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
        calculated_hash = hmac.new(secret_key, data_check_string.encode(), hashlib.sha256).hexdigest()
        if calculated_hash == hash_val: return json.loads(parsed_data["user"])
    except Exception: pass
    return None

async def api_profile(request):
    user = verify_tg_data(request.query.get("initData", ""))
    if not user: return web.json_response({"error": "auth"}, status=403)
    uid = user["id"]
    bal, wins, losses, last_bonus, wagered, created = await get_user(uid, user.get("username", ""))
    return web.json_response({
        "name": user.get("first_name", "Игрок"), "balance": bal, "wins": wins, "losses": losses,
        "last_bonus": last_bonus, "photo": user.get("photo_url", "")
    })

async def api_bonus(request):
    user = verify_tg_data(request.query.get("initData", ""))
    if not user: return web.json_response({"error": "auth"}, status=403)
    uid = user["id"]
    _, _, _, last, _, _ = await get_user(uid)
    if time.time() - last < BONUS_CD: return web.json_response({"error": "Не готово"}, status=400)
    amount = random.randint(500, 1500)
    await update_balance(uid, amount)
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute("UPDATE users SET last_bonus = ? WHERE user_id = ?", (time.time(), uid))
        await db.commit()
    return web.json_response({"amount": amount, "balance": (await get_user(uid))[0]})

async def api_live(request):
    return web.json_response(live_feed[-10:])

async def api_upgrade(request):
    user = verify_tg_data(request.query.get("initData", ""))
    if not user: return web.json_response({"error": "auth"}, status=403)
    uid = user["id"]
    data = await request.json()
    bet = int(data.get("bet", 0))
    mult = float(data.get("mult", 2.0))
    bal, *_ = await get_user(uid)
    if bet < MIN_BET or bal < bet: return web.json_response({"error": "Мало средств"}, status=400)
    
    await update_balance(uid, -bet)
    win = random.random() < (95 / mult)
    
    if win:
        win_amt = int(bet * mult)
        await update_balance(uid, win_amt)
        await log_stat(uid, True)
        live_feed.append({"name": user.get("first_name", "Игрок"), "amount": win_amt, "game": "Апгрейд"})
    else:
        await log_stat(uid, False)
        win_amt = 0
        
    bal, *_ = await get_user(uid)
    return web.json_response({"win": win, "balance": bal, "win_amt": win_amt})

async def api_create_invoice(request):
    user = verify_tg_data(request.query.get("initData", ""))
    if not user: return web.json_response({"error": "auth"}, status=403)
    data = await request.json()
    stars = int(data.get("stars", 50))
    amount = stars * 200
    
    await bot.send_invoice(
        chat_id=user["id"],
        title=f"{amount} монет",
        description=f"Пополнение на {amount} монет",
        payload=f"donate_{amount}",
        provider_token="",
        currency="XTR",
        prices=[LabeledPrice(label="Stars", amount=stars)]
    )
    return web.json_response({"ok": True})

# ─────────── BOT HANDLERS ───────────
@dp.message(CommandStart())
async def cmd_start(message: types.Message):
    await get_user(message.from_user.id, message.from_user.username or "")
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🎮 Открыть CrashRoyal", web_app=WebAppInfo(url=WEBAPP_URL))]])
    await message.answer("Добро пожаловать в премиум-клуб CrashRoyal!", reply_markup=kb)

@dp.pre_checkout_query()
async def pre_checkout(q: types.PreCheckoutQuery):
    await bot.answer_pre_checkout_query(q.id, ok=True)

@dp.message(F.successful_payment)
async def on_pay(message: types.Message):
    amount = int(message.successful_payment.invoice_payload.split("_")[1])
    await update_balance(message.from_user.id, amount)
    await message.answer(f"✅ Баланс пополнен на {amount} монет!")

# ─────────── START APP ───────────
async def start_app():
    app = web.Application()
    app.router.add_get("/api/profile", api_profile)
    app.router.add_post("/api/bonus", api_bonus)
    app.router.add_get("/api/live", api_live)
    app.router.add_post("/api/upgrade", api_upgrade)
    app.router.add_post("/api/invoice", api_create_invoice)
    
    async def cors_middleware(app, handler):
        async def middleware_handler(request):
            if request.method == "OPTIONS":
                return web.Response(headers={"Access-Control-Allow-Origin": "*", "Access-Control-Allow-Headers": "*", "Access-Control-Allow-Methods": "POST, GET, OPTIONS"})
            response = await handler(request)
            response.headers["Access-Control-Allow-Origin"] = "*"
            return response
        return middleware_handler
    app.middlewares.append(cors_middleware)

    SimpleRequestHandler(dispatcher=dp, bot=bot).register(app, path="/webhook")
    setup_application(app, dp, bot=bot)
    app.on_startup.append(lambda _: bot.set_webhook(f"{RENDER_EXTERNAL_URL}/webhook"))
    app.on_startup.append(lambda _: init_db())
    
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", int(os.environ.get("PORT", 8081)))
    await site.start()
    print("✅ Server started")
    while True: await asyncio.sleep(3600)

if __name__ == "__main__":
    asyncio.run(start_app())
