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
BONUS_MIN, BONUS_MAX = 500, 1500
REFERRAL_REWARD = 5000

# Ссылка на твой GitHub Pages (ОБЯЗАТЕЛЬНО ЗАМЕНИ)
WEBAPP_URL = "https://haiaiajdjdhdhd-ctrl.github.io/webapp/" 
# Render автоматически подставит этот URL. Если тестируешь локально - замени.
RENDER_EXTERNAL_URL = os.getenv("RENDER_EXTERNAL_URL", "https://your-app.onrender.com")

bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher()

# Хранилище активных игр в памяти (для скорости)
# В продакшене лучше использовать Redis, но для старта сойдет и dict
active_crashes: dict[int, dict] = {}
active_mines: dict[int, dict] = {}

# ─────────── DB ───────────
async def init_db():
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute("""CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY,
            username TEXT,
            balance INTEGER DEFAULT 0,
            wins INTEGER DEFAULT 0,
            losses INTEGER DEFAULT 0,
            last_bonus REAL DEFAULT 0,
            total_wagered INTEGER DEFAULT 0,
            created_at REAL DEFAULT 0
        )""")
        # Добавляем колонки, если база старая
        async with db.execute("PRAGMA table_info(users)") as c:
            cols = {r[1] for r in await c.fetchall()}
        for col, decl in (("total_wagered", "INTEGER DEFAULT 0"), ("created_at", "REAL DEFAULT 0")):
            if col not in cols:
                await db.execute(f"ALTER TABLE users ADD COLUMN {col} {decl}")
                
        await db.execute("""CREATE TABLE IF NOT EXISTS game_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER, game_type TEXT, bet INTEGER,
            win_amount INTEGER, multiplier REAL, timestamp REAL
        )""")
        await db.execute("""CREATE TABLE IF NOT EXISTS transactions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER, amount INTEGER, type TEXT, timestamp REAL
        )""")
        await db.commit()

async def get_user(user_id: int, username: str = ""):
    async with aiosqlite.connect(DB_NAME) as db:
        async with db.execute(
            "SELECT balance, wins, losses, last_bonus, total_wagered, created_at "
            "FROM users WHERE user_id=?", (user_id,)
        ) as cur:
            row = await cur.fetchone()
        if not row:
            await db.execute(
                "INSERT INTO users (user_id, username, balance, created_at) VALUES (?, ?, 0, ?)",
                (user_id, username, time.time()),
            )
            await db.commit()
            return (0, 0, 0, 0, 0, time.time())
        return row

async def update_balance(user_id: int, amount: int):
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute("UPDATE users SET balance = balance + ? WHERE user_id = ?", (amount, user_id))
        await db.commit()

async def add_wagered(user_id: int, amount: int):
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute("UPDATE users SET total_wagered = total_wagered + ? WHERE user_id = ?", (amount, user_id))
        await db.commit()

async def update_bonus_time(user_id: int):
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute("UPDATE users SET last_bonus = ? WHERE user_id = ?", (time.time(), user_id))
        await db.commit()

async def log_stat(user_id: int, win: bool):
    async with aiosqlite.connect(DB_NAME) as db:
        col = "wins" if win else "losses"
        await db.execute(f"UPDATE users SET {col} = {col} + 1 WHERE user_id = ?", (user_id,))
        await db.commit()

async def log_game(user_id, game_type, bet, win_amount, multiplier):
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute(
            "INSERT INTO game_history (user_id, game_type, bet, win_amount, multiplier, timestamp) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (user_id, game_type, bet, win_amount, multiplier, time.time()),
        )
        await db.commit()

async def log_tx(user_id, amount, tx_type):
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute(
            "INSERT INTO transactions (user_id, amount, type, timestamp) VALUES (?, ?, ?, ?)",
            (user_id, amount, tx_type, time.time()),
        )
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
        if calculated_hash == hash_val:
            return json.loads(parsed_data["user"])
    except Exception: pass
    return None

# ─────────── API: PROFILE & BONUS ───────────
async def api_profile(request):
    user = verify_tg_data(request.query.get("initData", ""))
    if not user: return web.json_response({"error": "auth"}, status=403)
    uid = user["id"]
    bal, wins, losses, last_bonus, wagered, created = await get_user(uid, user.get("username", ""))
    return web.json_response({
        "name": user.get("first_name", "Игрок"), "balance": bal, "wins": wins, "losses": losses,
        "last_bonus": last_bonus, "total_wagered": wagered, "photo": user.get("photo_url", "")
    })

async def api_bonus(request):
    user = verify_tg_data(request.query.get("initData", ""))
    if not user: return web.json_response({"error": "auth"}, status=403)
    uid = user["id"]
    _, _, _, last, _, _ = await get_user(uid)
    if time.time() - last < BONUS_CD:
        return web.json_response({"error": "Бонус еще не готов"}, status=400)
    
    amount = random.randint(BONUS_MIN, BONUS_MAX)
    await update_balance(uid, amount)
    await update_bonus_time(uid)
    await log_tx(uid, amount, "bonus")
    
    bal, *_ = await get_user(uid)
    return web.json_response({"amount": amount, "balance": bal})

# ─────────── API: UPGRADER ───────────
async def api_upgrade(request):
    user = verify_tg_data(request.query.get("initData", ""))
    if not user: return web.json_response({"error": "auth"}, status=403)
    uid = user["id"]
    data = await request.json()
    bet = int(data.get("bet", 0))
    mult = float(data.get("mult", 2.0))
    
    if mult < 1.1 or mult > 50: return web.json_response({"error": "Неверный множитель"}, status=400)
    
    bal, *_ = await get_user(uid)
    if bet < MIN_BET or bal < bet: return web.json_response({"error": "Недостаточно средств"}, status=400)
    
    # Списываем ставку
    await update_balance(uid, -bet)
    await add_wagered(uid, bet)
    
    # Честный рандом на сервере
    win_chance = 95 / mult
    win = random.random() * 100 < win_chance
    win_amt = 0
    
    if win:
        win_amt = int(bet * mult)
        await update_balance(uid, win_amt)
        await log_stat(uid, True)
        await log_game(uid, "upgrade", bet, win_amt, mult)
    else:
        await log_stat(uid, False)
        await log_game(uid, "upgrade", bet, 0, 0.0)
        
    bal, *_ = await get_user(uid)
    return web.json_response({"win": win, "balance": bal, "win_amt": win_amt})

# ─────────── API: CRASH ───────────
async def api_start_crash(request):
    user = verify_tg_data(request.query.get("initData", ""))
    if not user: return web.json_response({"error": "auth"}, status=403)
    uid = user["id"]
    data = await request.json()
    bet = int(data.get("bet", 0))
    bal, *_ = await get_user(uid)
    if bet < MIN_BET or bal < bet: return web.json_response({"error": "Недостаточно средств"}, status=400)
    
    await update_balance(uid, -bet)
    await add_wagered(uid, bet)
    
    # Сервер генерирует секретную точку краша
    crash_point = round(random.uniform(1.01, 15.0), 2)
    
    active_crashes[uid] = {
        "bet": bet, "crash_point": crash_point, "start_time": time.time()
    }
    
    bal, *_ = await get_user(uid)
    return web.json_response({"balance": bal, "crash_point": crash_point})

async def api_cashout_crash(request):
    user = verify_tg_data(request.query.get("initData", ""))
    if not user: return web.json_response({"error": "auth"}, status=403)
    uid = user["id"]
    if uid not in active_crashes: return web.json_response({"error": "Нет активной игры"}, status=400)
    
    data = await request.json()
    client_mult = float(data.get("mult", 1.0))
    
    g = active_crashes[uid]
    elapsed = time.time() - g["start_time"]
    
    # ФОРМУЛА РОСТА: 1.0 + (время * 0.15) - это скорость ракеты. 
    # Клиент не может прислать 100x, если прошло 2 секунды.
    server_mult = 1.0 + (elapsed * 0.15)
    
    # Допуск на пинг (0.3 сек)
    if client_mult > server_mult + 0.3:
        del active_crashes[uid]
        return web.json_response({"error": "Обнаружено читерство"}, status=400)
    
    # Проверка на краш
    if client_mult >= g["crash_point"]:
        del active_crashes[uid]
        await log_stat(uid, False)
        await log_game(uid, "crash", g["bet"], 0, 0.0)
        return web.json_response({"error": "Вы не успели забрать!", "balance": (await get_user(uid))[0]}, status=400)

    win = int(g["bet"] * client_mult)
    await update_balance(uid, win)
    await log_stat(uid, True)
    await log_game(uid, "crash", g["bet"], win, client_mult)
    del active_crashes[uid]
    
    bal, *_ = await get_user(uid)
    return web.json_response({"win": win, "balance": bal})

# ─────────── API: MINES ───────────
async def api_start_mines(request):
    user = verify_tg_data(request.query.get("initData", ""))
    if not user: return web.json_response({"error": "auth"}, status=403)
    uid = user["id"]
    data = await request.json()
    bet = int(data.get("bet", 0))
    bal, *_ = await get_user(uid)
    if bet < MIN_BET or bal < bet: return web.json_response({"error": "Недостаточно средств"}, status=400)
    
    await update_balance(uid, -bet)
    await add_wagered(uid, bet)
    
    # 2 мины на 9 клеток
    mines = random.sample(range(9), 2)
    active_mines[uid] = {"state": "playing", "bet": bet, "mines": mines, "opened": [], "mult": 1.0}
    
    bal, *_ = await get_user(uid)
    return web.json_response({"balance": bal, "mult": 1.0})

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
        g["state"] = "boom"
        await log_stat(uid, False)
        await log_game(uid, "mines", g["bet"], 0, 0.0)
        del active_mines[uid]
        return web.json_response({"is_mine": True, "mines": g["mines"], "balance": (await get_user(uid))[0]})
    
    g["opened"].append(cell)
    g["mult"] = round(1.0 + 0.5 * len(g["opened"]), 2)
    
    if len(g["opened"]) == 7:
        win = int(g["bet"] * g["mult"])
        await update_balance(uid, win)
        await log_stat(uid, True)
        await log_game(uid, "mines", g["bet"], win, g["mult"])
        del active_mines[uid]
        return web.json_response({"is_mine": False, "mult": g["mult"], "win": win, "balance": (await get_user(uid))[0], "end": True})
        
    return web.json_response({"is_mine": False, "mult": g["mult"]})

async def api_cashout_mines(request):
    user = verify_tg_data(request.query.get("initData", ""))
    if not user: return web.json_response({"error": "auth"}, status=403)
    uid = user["id"]
    if uid not in active_mines or not active_mines[uid]["opened"]:
        return web.json_response({"error": "Нет игры"}, status=400)
        
    g = active_mines[uid]
    win = int(g["bet"] * g["mult"])
    await update_balance(uid, win)
    await log_stat(uid, True)
    await log_game(uid, "mines", g["bet"], win, g["mult"])
    del active_mines[uid]
    
    bal, *_ = await get_user(uid)
    return web.json_response({"win": win, "balance": bal})

# ─────────── BOT COMMANDS & STARS ───────────
@dp.message(CommandStart())
async def cmd_start(message: types.Message):
    await get_user(message.from_user.id, message.from_user.username or "")
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🎮 Открыть CrashRoyal", web_app=WebAppInfo(url=WEBAPP_URL))]])
    await message.answer("👑 <b>CrashRoyal</b>\n\nТвоя игровая вселенная.\nНажми кнопку ниже, чтобы начать.", reply_markup=kb)

async def api_create_invoice(request):
    user = verify_tg_data(request.query.get("initData", ""))
    if not user: return web.json_response({"error": "auth"}, status=403)
    data = await request.json()
    stars = int(data.get("stars", 50))
    amount = stars * 200
    
    try:
        await bot.send_invoice(
            chat_id=user["id"], title=f"{amount} монет", description=f"Пополнение на {amount} монет",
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
    await log_tx(message.from_user.id, amount, "donate")
    await message.answer(f"✅ Баланс пополнен на {amount} монет!")

# ─────────── LAUNCH ───────────
async def on_startup(app):
    await init_db()
    await bot.delete_webhook(drop_pending_updates=True)
    await bot.set_webhook(f"{RENDER_EXTERNAL_URL}/webhook")
    print(f"✅ Webhook установлен на {RENDER_EXTERNAL_URL}/webhook")

async def start_app():
    app = web.Application()
    
    # Маршруты API
    app.router.add_get("/api/profile", api_profile)
    app.router.add_post("/api/bonus", api_bonus)
    app.router.add_post("/api/upgrade", api_upgrade)
    app.router.add_post("/api/start_crash", api_start_crash)
    app.router.add_post("/api/cashout_crash", api_cashout_crash)
    app.router.add_post("/api/start_mines", api_start_mines)
    app.router.add_post("/api/click_mine", api_click_mine)
    app.router.add_post("/api/cashout_mines", api_cashout_mines)
    app.router.add_post("/api/invoice", api_create_invoice)
    
    # CORS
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
    app.on_startup.append(on_startup)
    
    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.environ.get("PORT", 8081))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    print(f"✅ Сервер запущен на порту {port}")
    while True: await asyncio.sleep(3600)

if __name__ == "__main__":
    asyncio.run(start_app())
