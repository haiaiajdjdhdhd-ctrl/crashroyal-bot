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

# ─────────── CONFIG ───────────
BOT_TOKEN = "9244901048:AAHlHeGwCwBM-3WSH4y0ERLCd1vgc9ujAh4"
WEBAPP_URL = "https://haiaiajdjdhdhd-ctrl.github.io/webapp/" # Твой GitHub Pages
DB_NAME = "casino.db"
MIN_BET = 10
BONUS_CD = 86400
PORT = int(os.environ.get("PORT", 8081))

bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher()

active_crashes = {}
active_mines = {}

# ─────────── DB ───────────
async def init_db():
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute("""CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY, username TEXT, balance REAL DEFAULT 1000.0,
            wins INTEGER DEFAULT 0, losses INTEGER DEFAULT 0, last_bonus REAL DEFAULT 0,
            created_at REAL DEFAULT 0
        )""")
        await db.commit()

async def get_user(user_id: int, username: str = ""):
    async with aiosqlite.connect(DB_NAME) as db:
        async with db.execute("SELECT balance, wins, losses, last_bonus, created_at FROM users WHERE user_id=?", (user_id,)) as cur:
            row = await cur.fetchone()
        if not row:
            await db.execute("INSERT INTO users (user_id, username, balance, created_at) VALUES (?, ?, 1000.0, ?)", (user_id, username, time.time()))
            await db.commit()
            return (1000.0, 0, 0, 0, time.time())
        return row

async def update_balance(user_id: int, amount: float):
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute("UPDATE users SET balance = balance + ? WHERE user_id = ?", (amount, user_id))
        await db.commit()

async def log_stat(user_id: int, win: bool):
    async with aiosqlite.connect(DB_NAME) as db:
        col = "wins" if win else "losses"
        await db.execute(f"UPDATE users SET {col} = {col} + 1 WHERE user_id = ?", (user_id,))
        await db.commit()

# ─────────── AUTH ───────────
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

# ─────────── API: PROFILE & BONUS ───────────
async def api_profile(request):
    user = verify_tg_data(request.query.get("initData", ""))
    if not user: return web.json_response({"error": "auth"}, status=403)
    uid = user["id"]
    bal, wins, losses, last_bonus, created = await get_user(uid, user.get("username", ""))
    return web.json_response({
        "name": user.get("first_name", "Игрок"), "balance": bal, "wins": wins, "losses": losses,
        "last_bonus": last_bonus, "photo": user.get("photo_url", "")
    })

async def api_bonus(request):
    user = verify_tg_data(request.query.get("initData", ""))
    if not user: return web.json_response({"error": "auth"}, status=403)
    uid = user["id"]
    _, _, _, last, _ = await get_user(uid)
    if time.time() - last < BONUS_CD: return web.json_response({"error": "Не готово"}, status=400)
    
    amount = random.randint(500, 1500)
    await update_balance(uid, amount)
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute("UPDATE users SET last_bonus = ? WHERE user_id = ?", (time.time(), uid))
        await db.commit()
    return web.json_response({"amount": amount, "balance": (await get_user(uid))[0]})

# ─────────── API: DICE ───────────
async def api_play_dice(request):
    user = verify_tg_data(request.query.get("initData", ""))
    if not user: return web.json_response({"error": "auth"}, status=403)
    uid = user["id"]
    data = await request.json()
    bet = float(data.get("bet", 0))
    chance = float(data.get("chance", 50))
    
    if bet < MIN_BET: return web.json_response({"error": "Мин. ставка 10"}, status=400)
    if chance < 10 or chance > 90: return web.json_response({"error": "Неверный шанс"}, status=400)
    
    bal = (await get_user(uid))[0]
    if bal < bet: return web.json_response({"error": "Мало средств"}, status=400)
    
    await update_balance(uid, -bet)
    
    win = random.random() * 100 < chance
    mult = (100 / chance) * 0.975
    win_amt = 0
    
    if win:
        win_amt = bet * mult
        await update_balance(uid, win_amt)
        await log_stat(uid, True)
    else:
        await log_stat(uid, False)
        
    return web.json_response({"win": win, "win_amt": win_amt, "balance": (await get_user(uid))[0]})

# ─────────── API: MINES ───────────
async def api_start_mines(request):
    user = verify_tg_data(request.query.get("initData", ""))
    if not user: return web.json_response({"error": "auth"}, status=403)
    uid = user["id"]
    data = await request.json()
    bet = float(data.get("bet", 0))
    mines_count = int(data.get("mines", 5))
    
    if bet < MIN_BET: return web.json_response({"error": "Мин. ставка 10"}, status=400)
    if mines_count < 1 or mines_count > 8: return web.json_response({"error": "Неверное кол-во мин"}, status=400)
    
    bal = (await get_user(uid))[0]
    if bal < bet: return web.json_response({"error": "Мало средств"}, status=400)
    
    await update_balance(uid, -bet)
    
    mines = random.sample(range(9), mines_count)
    active_mines[uid] = {"bet": bet, "mines": mines, "opened": [], "mines_count": mines_count}
    
    return web.json_response({"balance": (await get_user(uid))[0]})

async def api_click_mine(request):
    user = verify_tg_data(request.query.get("initData", ""))
    if not user: return web.json_response({"error": "auth"}, status=403)
    uid = user["id"]
    if uid not in active_mines: return web.json_response({"error": "Нет игры"}, status=400)
    
    data = await request.json()
    cell = int(data.get("index"))
    g = active_mines[uid]
    
    if cell in g["opened"]: return web.json_response({"error": "Уже открыто"}, status=400)
    
    if cell in g["mines"]:
        await log_stat(uid, False)
        del active_mines[uid]
        return web.json_response({"is_mine": True, "mines": g["mines"], "balance": (await get_user(uid))[0]})
    
    g["opened"].append(cell)
    safe_total = 9 - g["mines_count"]
    comb = 1
    for i in range(len(g["opened"])):
        comb *= (safe_total - i) / (9 - i)
    mult = (1 / comb) * 0.97
    
    if len(g["opened"]) == safe_total:
        win = g["bet"] * mult
        await update_balance(uid, win)
        await log_stat(uid, True)
        del active_mines[uid]
        return web.json_response({"is_mine": False, "mult": mult, "win": win, "balance": (await get_user(uid))[0], "end": True})
        
    return web.json_response({"is_mine": False, "mult": mult})

async def api_cashout_mines(request):
    user = verify_tg_data(request.query.get("initData", ""))
    if not user: return web.json_response({"error": "auth"}, status=403)
    uid = user["id"]
    if uid not in active_mines or not active_mines[uid]["opened"]:
        return web.json_response({"error": "Нет игры"}, status=400)
        
    g = active_mines[uid]
    safe_total = 9 - g["mines_count"]
    comb = 1
    for i in range(len(g["opened"])):
        comb *= (safe_total - i) / (9 - i)
    mult = (1 / comb) * 0.97
    
    win = g["bet"] * mult
    await update_balance(uid, win)
    await log_stat(uid, True)
    del active_mines[uid]
    
    return web.json_response({"win": win, "balance": (await get_user(uid))[0]})

# ─────────── BOT & STARS ───────────
@dp.message(CommandStart())
async def cmd_start(message: types.Message):
    await get_user(message.from_user.id, message.from_user.username or "")
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🎮 Открыть CrashRoyal", web_app=WebAppInfo(url=WEBAPP_URL))]])
    await message.answer("👑 <b>CrashRoyal</b>\n\nНажми кнопку ниже, чтобы начать.", reply_markup=kb)

async def api_create_invoice(request):
    user = verify_tg_data(request.query.get("initData", ""))
    if not user: return web.json_response({"error": "auth"}, status=403)
    data = await request.json()
    stars = int(data.get("stars", 50))
    amount = stars * 200
    try:
        await bot.send_invoice(
            chat_id=user["id"], title=f"{amount} монет", description=f"Пополнение на {amount}",
            payload=f"donate_{amount}", provider_token="", currency="XTR",
            prices=[LabeledPrice(label="Stars", amount=stars)]
        )
        return web.json_response({"ok": True})
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)

@dp.pre_checkout_query()
async def pre_checkout(q: types.PreCheckoutQuery):
    await bot.answer_pre_checkout_query(q.id, ok=True)

@dp.message(F.successful_payment)
async def on_pay(message: types.Message):
    amount = int(message.successful_payment.invoice_payload.split("_")[1])
    await update_balance(message.from_user.id, amount)
    await message.answer(f"✅ Баланс пополнен на {amount} монет!")

# ─────────── LAUNCH ───────────
async def main():
    await init_db()
    
    app = web.Application()
    app.router.add_get("/api/profile", api_profile)
    app.router.add_post("/api/bonus", api_bonus)
    app.router.add_post("/api/play_dice", api_play_dice)
    app.router.add_post("/api/start_mines", api_start_mines)
    app.router.add_post("/api/click_mine", api_click_mine)
    app.router.add_post("/api/cashout_mines", api_cashout_mines)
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
    
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    print(f"✅ API запущен на порту {PORT}")
    
    print("🚀 Бот запущен в режиме Long Polling...")
    await bot.delete_webhook(drop_pending_updates=True)
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
