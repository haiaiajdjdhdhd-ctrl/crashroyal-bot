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
from aiogram.filters import CommandStart, Command, CommandObject
from aiogram.types import (
    ReplyKeyboardMarkup, KeyboardButton,
    InlineKeyboardMarkup, InlineKeyboardButton, LabeledPrice,
    WebAppInfo
)
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application

# ─────────── CONFIG ───────────
BOT_TOKEN = "ТВОЙ_ТОКЕН_БОТА"  # ЗАМЕНИ
ADMIN_ID = 5784283526
DB_NAME = "casino.db"
MIN_BET = 100
BONUS_CD = 86400
BONUS_MIN, BONUS_MAX = 500, 1500
REFERRAL_REWARD = 5000
WEBAPP_URL = "https://твой-ник.github.io/твой-репозиторий/" # Ссылка на GitHub Pages
RENDER_EXTERNAL_URL = os.getenv("RENDER_EXTERNAL_URL", "https://your-app.onrender.com")

bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher()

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
        # Проверка на старые БД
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
            # Стартовый баланс = 0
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

# ─────────── FORMAT ───────────
def fmt(n: int) -> str:
    return f"{n:,}".replace(",", " ")

def progress_bar(cur: int, total: int, width: int = 10) -> str:
    if total <= 0: return "░" * width
    filled = max(0, min(width, round(width * cur / total)))
    return "█" * filled + "░" * (width - filled)

def rank_for(balance: int):
    tiers = [("Новичок", 0, 5_000), ("Игрок", 5_000, 25_000), ("Хастлер", 25_000, 100_000),
             ("Хайроллер", 100_000, 500_000), ("Кит", 500_000, 2_000_000), ("Легенда", 2_000_000, 2_000_000)]
    for label, lo, hi in tiers:
        if balance < hi or hi == lo: return label, lo, hi
    return tiers[-1]

# ─────────── KEYBOARDS ───────────
def kb_main():
    return ReplyKeyboardMarkup(keyboard=[
        [KeyboardButton(text="👤 Профиль"), KeyboardButton(text="🏆 Топ")],
        [KeyboardButton(text="🎁 Бонус"), KeyboardButton(text="💎 Донат")],
    ], resize_keyboard=True)

def kb_webapp():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🎮 Открыть CrashRoyal", web_app=WebAppInfo(url=WEBAPP_URL))]
    ])

# ─────────── START / REFERRAL ───────────
@dp.message(CommandStart(), F.chat.type == "private")
async def cmd_start(message: types.Message, command: CommandObject):
    uid = message.from_user.id
    await get_user(uid, message.from_user.username or "")
    
    if command.args and command.args.startswith("ref_"):
        try:
            referrer_id = int(command.args.split("_")[1])
            if referrer_id != uid:
                user_data = await get_user(uid)
                if time.time() - user_data[5] < 60:
                    await update_balance(referrer_id, REFERRAL_REWARD)
                    await log_tx(referrer_id, REFERRAL_REWARD, "referral")
                    await bot.send_message(referrer_id, f"🎉 Твой друг зашёл в игру! Тебе начислено <b>{fmt(REFERRAL_REWARD)}</b> монет.")
        except Exception: pass

    me = await bot.get_me()
    text = (
        f"👑 <b>CrashRoyal</b>\n\n"
        f"Твоя игровая вселенная.\n"
        f"Играй, собирай кейсы и выполняй задания прямо в мини-аппе.\n\n"
        f"<b>Механики</b>\n"
        f"  🎁 ежедневный бонус\n"
        f"  👥 рефералка: +5000 за друга\n"
        f"  🏆 рейтинг игроков\n\n"
        f"<i>18+ · играй на виртуальные монеты</i>"
    )
    await message.answer(text, reply_markup=kb_main())
    await message.answer("мини-апп · полный экран", reply_markup=kb_webapp())

# ─────────── WEBAPP API ───────────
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

async def api_profile(request):
    init_data = request.query.get("initData")
    user = verify_tg_data(init_data)
    if not user: return web.json_response({"error": "auth"}, status=403)
    uid = user["id"]
    bal, wins, losses, last_bonus, wagered, created = await get_user(uid, user.get("username", ""))
    return web.json_response({
        "name": user.get("first_name", "Игрок"), "balance": bal, "wins": wins, "losses": losses,
        "last_bonus": last_bonus, "total_wagered": wagered, "created_at": created
    })

async def api_bonus(request):
    init_data = request.query.get("initData")
    user = verify_tg_data(init_data)
    if not user: return web.json_response({"error": "auth"}, status=403)
    uid = user["id"]
    _, _, _, last, _, _ = await get_user(uid)
    now = time.time()
    if now - last < BONUS_CD:
        return web.json_response({"error": "Бонус еще не готов"}, status=400)
    amount = random.randint(BONUS_MIN, BONUS_MAX)
    await update_balance(uid, amount)
    await update_bonus_time(uid)
    await log_tx(uid, amount, "bonus")
    bal, *_ = await get_user(uid)
    return web.json_response({"amount": amount, "balance": bal})

# --- START CRASH ---
async def api_start_crash(request):
    init_data = request.query.get("initData")
    user = verify_tg_data(init_data)
    if not user: return web.json_response({"error": "auth"}, status=403)
    uid = user["id"]
    data = await request.json()
    bet = int(data.get("bet", 0))
    bal, *_ = await get_user(uid)
    if bet < MIN_BET or bal < bet: return web.json_response({"error": "Недостаточно средств"}, status=400)
    
    await update_balance(uid, -bet)
    await add_wagered(uid, bet)
    
    # Сервер генерирует точку краша
    crash_point = round(random.uniform(1.01, 10.0), 2)
    
    # Сохраняем время старта на сервере для проверки честности
    active_crashes[uid] = {
        "state": "playing", "bet": bet, "multiplier": 1.0, 
        "crash_point": crash_point, "start_time": time.time()
    }
    bal, *_ = await get_user(uid)
    return web.json_response({"balance": bal})

# --- CASHOUT CRASH ---
async def api_cashout_crash(request):
    init_data = request.query.get("initData")
    user = verify_tg_data(init_data)
    if not user: return web.json_response({"error": "auth"}, status=403)
    uid = user["id"]
    if uid not in active_crashes: return web.json_response({"error": "Нет игры"}, status=400)
    
    data = await request.json()
    client_mult = float(data.get("mult", 1.0)) # Клиент присылает свой множитель для проверки
    
    g = active_crashes[uid]
    elapsed = time.time() - g["start_time"]
    
    # Защита: Сервер сам считает множитель. Клиент не может прислать 1000x, если прошло 1 сек.
    # Формула роста: 1 + elapsed * 0.1 (примерная)
    server_mult = 1.0 + (elapsed * 0.15) 
    
    if client_mult > server_mult + 0.5: # Допуск на пинг
        # Попытка читерства - аннулируем игру
        del active_crashes[uid]
        return web.json_response({"error": "Обнаружено читерство"}, status=400)

    win = int(g["bet"] * client_mult)
    await update_balance(uid, win)
    await log_stat(uid, True)
    await log_game(uid, "crash", g["bet"], win, client_mult)
    del active_crashes[uid]
    bal, *_ = await get_user(uid)
    return web.json_response({"win": win, "balance": bal})

# --- DICE & COIN (Реализуем на сервере) ---
async def api_play_dice(request):
    init_data = request.query.get("initData")
    user = verify_tg_data(init_data)
    if not user: return web.json_response({"error": "auth"}, status=403)
    uid = user["id"]
    data = await request.json()
    bet = int(data.get("bet", 0))
    bal, *_ = await get_user(uid)
    if bet < MIN_BET or bal < bet: return web.json_response({"error": "Недостаточно средств"}, status=400)
    
    await update_balance(uid, -bet)
    await add_wagered(uid, bet)
    
    you, bot_r = random.randint(1,6), random.randint(1,6)
    win, tie, win_amount = False, False, 0
    
    if you > bot_r:
        win = True; win_amount = bet * 2
        await update_balance(uid, win_amount)
        await log_stat(uid, True)
        await log_game(uid, "dice", bet, win_amount, 2.0)
    elif you == bot_r:
        tie = True
        await update_balance(uid, bet) # Возврат
        await log_game(uid, "dice", bet, bet, 1.0)
    else:
        await log_stat(uid, False)
        await log_game(uid, "dice", bet, 0, 0.0)
    bal, *_ = await get_user(uid)
    return web.json_response({"you": you, "bot": bot_r, "win": win, "tie": tie, "win_amount": win_amount, "balance": bal})

async def api_play_coin(request):
    init_data = request.query.get("initData")
    user = verify_tg_data(init_data)
    if not user: return web.json_response({"error": "auth"}, status=403)
    uid = user["id"]
    data = await request.json()
    bet = int(data.get("bet", 0))
    bal, *_ = await get_user(uid)
    if bet < MIN_BET or bal < bet: return web.json_response({"error": "Недостаточно средств"}, status=400)
    
    await update_balance(uid, -bet)
    await add_wagered(uid, bet)
    
    win = random.choice([True, False])
    if win:
        await update_balance(uid, bet * 2)
        await log_stat(uid, True)
        await log_game(uid, "coin", bet, bet * 2, 2.0)
    else:
        await log_stat(uid, False)
        await log_game(uid, "coin", bet, 0, 0.0)
    bal, *_ = await get_user(uid)
    return web.json_response({"win": win, "balance": bal})


# ─────────── SETUP WEBHOOK + API ───────────
async def on_startup(app: web.Application):
    await init_db()
    await bot.set_webhook(f"{RENDER_EXTERNAL_URL}/webhook")
    print(f"✅ Webhook установлен на {RENDER_EXTERNAL_URL}/webhook")

async def start_app():
    app = web.Application()
    
    # Маршруты API
    app.router.add_get("/api/profile", api_profile)
    app.router.add_post("/api/bonus", api_bonus)
    app.router.add_post("/api/start_crash", api_start_crash)
    app.router.add_post("/api/cashout_crash", api_cashout_crash)
    app.router.add_post("/api/play_dice", api_play_dice)
    app.router.add_post("/api/play_coin", api_play_coin)
    
    # CORS (чтобы GitHub Pages мог стучаться)
    async def cors_middleware(app, handler):
        async def middleware_handler(request):
            if request.method == "OPTIONS":
                return web.Response(headers={"Access-Control-Allow-Origin": "*", "Access-Control-Allow-Headers": "*", "Access-Control-Allow-Methods": "POST, GET, OPTIONS"})
            response = await handler(request)
            response.headers["Access-Control-Allow-Origin"] = "*"
            return response
        return middleware_handler
    app.middlewares.append(cors_middleware)
    
    # Webhook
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
