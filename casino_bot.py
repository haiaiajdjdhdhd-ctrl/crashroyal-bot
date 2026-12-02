import asyncio
import aiosqlite
import json
import random
import time
import hashlib
import hmac
import os
import logging
from urllib.parse import parse_qsl
from aiohttp import web
from aiogram import Bot, Dispatcher, types, F
from aiogram.filters import CommandStart, Command
from aiogram.types import (
    InlineKeyboardMarkup, InlineKeyboardButton, LabeledPrice, WebAppInfo,
    ReplyKeyboardMarkup, KeyboardButton, PreCheckoutQuery, SuccessfulPayment
)
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramAPIError

# ─────────── CONFIG ───────────
BOT_TOKEN = "9244901048:AAHlHeGwCwBM-3WSH4y0ERLCd1vgc9ujAh4"
WEBAPP_URL = "https://haiaiajdjdhdhd-ctrl.github.io/webapp/" # Твой GitHub Pages
DB_NAME = "crashroyal.db"
PORT = int(os.environ.get("PORT", 8081))
MIN_BET = 10.0
MAX_BET = 1_000_000.0
BONUS_CD = 86400  # 24 часа
BONUS_MIN, BONUS_MAX = 500, 1500
REFERRAL_REWARD = 5000

# Логирование
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(name)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher()

# Хранилище активных игр (в памяти, для скорости)
active_crashes: dict[int, dict] = {}
active_mines: dict[int, dict] = {}
active_upgraders: dict[int, dict] = {}

# ─────────── DB INIT ───────────
async def init_db():
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                first_name TEXT,
                balance REAL DEFAULT 0.0,
                wins INTEGER DEFAULT 0,
                losses INTEGER DEFAULT 0,
                last_bonus REAL DEFAULT 0,
                total_wagered REAL DEFAULT 0,
                lang TEXT DEFAULT 'ru',
                created_at REAL DEFAULT 0,
                is_banned INTEGER DEFAULT 0
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS game_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                game_type TEXT,
                bet REAL,
                win_amount REAL,
                multiplier REAL,
                timestamp REAL
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS transactions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                amount REAL,
                type TEXT,
                timestamp REAL
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS promo_codes (
                code TEXT PRIMARY KEY,
                amount REAL,
                uses_left INTEGER,
                created_at REAL
            )
        """)
        await db.commit()
        logger.info("✅ База данных инициализирована")

# ─────────── DB HELPERS ───────────
async def get_user(user_id: int, username: str = "", first_name: str = ""):
    async with aiosqlite.connect(DB_NAME) as db:
        async with db.execute(
            "SELECT balance, wins, losses, last_bonus, total_wagered, lang, created_at, is_banned "
            "FROM users WHERE user_id=?", (user_id,)
        ) as cur:
            row = await cur.fetchone()
        
        if not row:
            await db.execute(
                "INSERT INTO users (user_id, username, first_name, balance, created_at, lang) "
                "VALUES (?, ?, ?, 0.0, ?, 'ru')",
                (user_id, username, first_name, time.time())
            )
            await db.commit()
            return (0.0, 0, 0, 0, 0, 'ru', time.time(), 0)
        return row

async def update_balance(user_id: int, amount: float):
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute("UPDATE users SET balance = balance + ? WHERE user_id = ?", (amount, user_id))
        await db.commit()

async def set_balance(user_id: int, amount: float):
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute("UPDATE users SET balance = ? WHERE user_id = ?", (amount, user_id))
        await db.commit()

async def add_wagered(user_id: int, amount: float):
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute("UPDATE users SET total_wagered = total_wagered + ? WHERE user_id = ?", (amount, user_id))
        await db.commit()

async def log_stat(user_id: int, win: bool):
    async with aiosqlite.connect(DB_NAME) as db:
        col = "wins" if win else "losses"
        await db.execute(f"UPDATE users SET {col} = {col} + 1 WHERE user_id = ?", (user_id,))
        await db.commit()

async def log_game(user_id: int, game_type: str, bet: float, win_amount: float, multiplier: float):
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute(
            "INSERT INTO game_history (user_id, game_type, bet, win_amount, multiplier, timestamp) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (user_id, game_type, bet, win_amount, multiplier, time.time())
        )
        await db.commit()

async def log_tx(user_id: int, amount: float, tx_type: str):
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute(
            "INSERT INTO transactions (user_id, amount, type, timestamp) VALUES (?, ?, ?, ?)",
            (user_id, amount, tx_type, time.time())
        )
        await db.commit()

async def set_lang(user_id: int, lang: str):
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute("UPDATE users SET lang = ? WHERE user_id = ?", (lang, user_id))
        await db.commit()

# ─────────── AUTH ───────────
def verify_tg_data(init_data: str) -> dict | None:
    try:
        parsed_data = dict(parse_qsl(init_data))
        if "hash" not in parsed_data:
            return None
        hash_val = parsed_data.pop("hash")
        data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(parsed_data.items()))
        secret_key = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
        calculated_hash = hmac.new(secret_key, data_check_string.encode(), hashlib.sha256).hexdigest()
        if calculated_hash == hash_val:
            return json.loads(parsed_data["user"])
    except Exception as e:
        logger.error(f"Auth error: {e}")
    return None

# ─────────── API: PROFILE & BONUS ───────────
async def api_profile(request):
    try:
        user = verify_tg_data(request.query.get("initData", ""))
        if not user:
            return web.json_response({"error": "auth"}, status=403)
        uid = user["id"]
        bal, wins, losses, last_bonus, wagered, lang, created, banned = await get_user(
            uid, user.get("username", ""), user.get("first_name", "")
        )
        return web.json_response({
            "id": uid, "name": user.get("first_name", "Игрок"),
            "username": user.get("username", ""), "balance": bal,
            "wins": wins, "losses": losses, "last_bonus": last_bonus,
            "total_wagered": wagered, "lang": lang, "photo": user.get("photo_url", ""),
            "created_at": created, "is_banned": banned
        })
    except Exception as e:
        logger.error(f"Profile API error: {e}")
        return web.json_response({"error": "server"}, status=500)

async def api_bonus(request):
    try:
        user = verify_tg_data(request.query.get("initData", ""))
        if not user:
            return web.json_response({"error": "auth"}, status=403)
        uid = user["id"]
        _, _, _, last, _, _, _, _ = await get_user(uid)
        
        if time.time() - last < BONUS_CD:
            return web.json_response({"error": "Бонус еще не готов"}, status=400)
        
        amount = random.randint(BONUS_MIN, BONUS_MAX)
        await update_balance(uid, amount)
        async with aiosqlite.connect(DB_NAME) as db:
            await db.execute("UPDATE users SET last_bonus = ? WHERE user_id = ?", (time.time(), uid))
            await db.commit()
        await log_tx(uid, amount, "bonus")
        
        bal = (await get_user(uid))[0]
        return web.json_response({"amount": amount, "balance": bal})
    except Exception as e:
        logger.error(f"Bonus API error: {e}")
        return web.json_response({"error": "server"}, status=500)

async def api_set_lang(request):
    try:
        user = verify_tg_data(request.query.get("initData", ""))
        if not user:
            return web.json_response({"error": "auth"}, status=403)
        data = await request.json()
        lang = data.get("lang", "ru")
        if lang not in ["ru", "en"]:
            return web.json_response({"error": "Bad lang"}, status=400)
        await set_lang(user["id"], lang)
        return web.json_response({"ok": True})
    except Exception as e:
        return web.json_response({"error": "server"}, status=500)

# ─────────── API: UPGRADER ───────────
async def api_upgrade(request):
    try:
        user = verify_tg_data(request.query.get("initData", ""))
        if not user:
            return web.json_response({"error": "auth"}, status=403)
        uid = user["id"]
        
        if uid in active_upgraders:
            return web.json_response({"error": "Уже в игре"}, status=400)
        
        data = await request.json()
        bet = float(data.get("bet", 0))
        mult = float(data.get("mult", 2.0))
        
        if bet < MIN_BET or bet > MAX_BET:
            return web.json_response({"error": "Неверная ставка"}, status=400)
        if mult < 1.5 or mult > 50:
            return web.json_response({"error": "Неверный множитель"}, status=400)
        
        bal = (await get_user(uid))[0]
        if bal < bet:
            return web.json_response({"error": "Мало средств"}, status=400)
        
        await update_balance(uid, -bet)
        await add_wagered(uid, bet)
        
        win_chance = 95 / mult
        win = random.random() * 100 < win_chance
        
        active_upgraders[uid] = {"bet": bet, "mult": mult, "win": win}
        
        return web.json_response({"balance": (await get_user(uid))[0], "win": win, "mult": mult})
    except Exception as e:
        logger.error(f"Upgrade API error: {e}")
        return web.json_response({"error": "server"}, status=500)

async def api_cashout_upgrade(request):
    try:
        user = verify_tg_data(request.query.get("initData", ""))
        if not user:
            return web.json_response({"error": "auth"}, status=403)
        uid = user["id"]
        
        if uid not in active_upgraders:
            return web.json_response({"error": "Нет игры"}, status=400)
        
        g = active_upgraders[uid]
        win_amt = 0.0
        
        if g["win"]:
            win_amt = g["bet"] * g["mult"]
            await update_balance(uid, win_amt)
            await log_stat(uid, True)
            await log_game(uid, "upgrade", g["bet"], win_amt, g["mult"])
        else:
            await log_stat(uid, False)
            await log_game(uid, "upgrade", g["bet"], 0, 0.0)
        
        del active_upgraders[uid]
        
        return web.json_response({"balance": (await get_user(uid))[0], "win": g["win"], "win_amt": win_amt})
    except Exception as e:
        logger.error(f"Upgrade cashout error: {e}")
        return web.json_response({"error": "server"}, status=500)

# ─────────── API: DICE ───────────
async def api_play_dice(request):
    try:
        user = verify_tg_data(request.query.get("initData", ""))
        if not user:
            return web.json_response({"error": "auth"}, status=403)
        uid = user["id"]
        data = await request.json()
        
        bet = float(data.get("bet", 0))
        chance = float(data.get("chance", 50))
        
        if bet < MIN_BET or bet > MAX_BET:
            return web.json_response({"error": "Неверная ставка"}, status=400)
        if chance < 10 or chance > 90:
            return web.json_response({"error": "Неверный шанс"}, status=400)
        
        bal = (await get_user(uid))[0]
        if bal < bet:
            return web.json_response({"error": "Мало средств"}, status=400)
        
        await update_balance(uid, -bet)
        await add_wagered(uid, bet)
        
        win = random.random() * 100 < chance
        mult = (100 / chance) * 0.975
        win_amt = 0.0
        
        if win:
            win_amt = bet * mult
            await update_balance(uid, win_amt)
            await log_stat(uid, True)
            await log_game(uid, "dice", bet, win_amt, mult)
        else:
            await log_stat(uid, False)
            await log_game(uid, "dice", bet, 0, 0.0)
        
        return web.json_response({"win": win, "win_amt": win_amt, "balance": (await get_user(uid))[0]})
    except Exception as e:
        logger.error(f"Dice API error: {e}")
        return web.json_response({"error": "server"}, status=500)

# ─────────── API: MINES ───────────
async def api_start_mines(request):
    try:
        user = verify_tg_data(request.query.get("initData", ""))
        if not user:
            return web.json_response({"error": "auth"}, status=403)
        uid = user["id"]
        
        if uid in active_mines:
            return web.json_response({"error": "Игра уже идет"}, status=400)
        
        data = await request.json()
        bet = float(data.get("bet", 0))
        mines_count = int(data.get("mines", 5))
        
        if bet < MIN_BET or bet > MAX_BET:
            return web.json_response({"error": "Неверная ставка"}, status=400)
        if mines_count < 1 or mines_count > 8:
            return web.json_response({"error": "Неверное кол-во мин"}, status=400)
        
        bal = (await get_user(uid))[0]
        if bal < bet:
            return web.json_response({"error": "Мало средств"}, status=400)
        
        await update_balance(uid, -bet)
        await add_wagered(uid, bet)
        
        mines = random.sample(range(9), mines_count)
        active_mines[uid] = {
            "bet": bet, "mines": mines, "opened": [], "mines_count": mines_count,
            "start_time": time.time()
        }
        
        return web.json_response({"balance": (await get_user(uid))[0]})
    except Exception as e:
        logger.error(f"Mines start error: {e}")
        return web.json_response({"error": "server"}, status=500)

async def api_click_mine(request):
    try:
        user = verify_tg_data(request.query.get("initData", ""))
        if not user:
            return web.json_response({"error": "auth"}, status=403)
        uid = user["id"]
        
        if uid not in active_mines:
            return web.json_response({"error": "Нет игры"}, status=400)
        
        data = await request.json()
        cell = int(data.get("index"))
        
        if cell < 0 or cell > 8:
            return web.json_response({"error": "Неверная клетка"}, status=400)
        
        g = active_mines[uid]
        
        if cell in g["opened"]:
            return web.json_response({"error": "Уже открыто"}, status=400)
        
        if cell in g["mines"]:
            # Попал на мину
            await log_stat(uid, False)
            await log_game(uid, "mines", g["bet"], 0, 0.0)
            del active_mines[uid]
            return web.json_response({"is_mine": True, "mines": g["mines"], "balance": (await get_user(uid))[0]})
        
        g["opened"].append(cell)
        safe_total = 9 - g["mines_count"]
        
        # Гипергеометрическое распределение (упрощенное)
        comb = 1.0
        for i in range(len(g["opened"])):
            comb *= (safe_total - i) / (9 - i)
        mult = (1.0 / comb) * 0.97
        
        if len(g["opened"]) == safe_total:
            # Победа
            win = g["bet"] * mult
            await update_balance(uid, win)
            await log_stat(uid, True)
            await log_game(uid, "mines", g["bet"], win, mult)
            del active_mines[uid]
            return web.json_response({"is_mine": False, "mult": mult, "win": win, "balance": (await get_user(uid))[0], "end": True})
        
        return web.json_response({"is_mine": False, "mult": mult})
    except Exception as e:
        logger.error(f"Mines click error: {e}")
        return web.json_response({"error": "server"}, status=500)

async def api_cashout_mines(request):
    try:
        user = verify_tg_data(request.query.get("initData", ""))
        if not user:
            return web.json_response({"error": "auth"}, status=403)
        uid = user["id"]
        
        if uid not in active_mines or not active_mines[uid]["opened"]:
            return web.json_response({"error": "Нет игры"}, status=400)
        
        g = active_mines[uid]
        safe_total = 9 - g["mines_count"]
        comb = 1.0
        for i in range(len(g["opened"])):
            comb *= (safe_total - i) / (9 - i)
        mult = (1.0 / comb) * 0.97
        
        win = g["bet"] * mult
        await update_balance(uid, win)
        await log_stat(uid, True)
        await log_game(uid, "mines", g["bet"], win, mult)
        del active_mines[uid]
        
        return web.json_response({"win": win, "balance": (await get_user(uid))[0]})
    except Exception as e:
        logger.error(f"Mines cashout error: {e}")
        return web.json_response({"error": "server"}, status=500)

# ─────────── API: CRASH ───────────
async def api_start_crash(request):
    try:
        user = verify_tg_data(request.query.get("initData", ""))
        if not user:
            return web.json_response({"error": "auth"}, status=403)
        uid = user["id"]
        
        if uid in active_crashes:
            return web.json_response({"error": "Игра уже идет"}, status=400)
        
        data = await request.json()
        bet = float(data.get("bet", 0))
        
        if bet < MIN_BET or bet > MAX_BET:
            return web.json_response({"error": "Неверная ставка"}, status=400)
        
        bal = (await get_user(uid))[0]
        if bal < bet:
            return web.json_response({"error": "Мало средств"}, status=400)
        
        await update_balance(uid, -bet)
        await add_wagered(uid, bet)
        
        crash_point = round(random.uniform(1.01, 10.0), 2)
        active_crashes[uid] = {
            "bet": bet, "crash_point": crash_point, "start_time": time.time(),
            "cashed_out": False
        }
        
        return web.json_response({
            "balance": (await get_user(uid))[0],
            "start_time": time.time()
        })
    except Exception as e:
        logger.error(f"Crash start error: {e}")
        return web.json_response({"error": "server"}, status=500)

async def api_cashout_crash(request):
    try:
        user = verify_tg_data(request.query.get("initData", ""))
        if not user:
            return web.json_response({"error": "auth"}, status=403)
        uid = user["id"]
        
        if uid not in active_crashes:
            return web.json_response({"error": "Нет игры"}, status=400)
        
        g = active_crashes[uid]
        
        if g["cashed_out"]:
            return web.json_response({"error": "Уже забрали"}, status=400)
        
        data = await request.json()
        client_mult = float(data.get("mult", 1.0))
        elapsed = time.time() - g["start_time"]
        
        # Защита от читов: сервер считает, каким должен быть множитель
        server_mult = 1.0 + (elapsed * 0.15)
        
        if client_mult > server_mult + 0.5:
            del active_crashes[uid]
            return web.json_response({"error": "Читерство"}, status=400)
        
        if client_mult >= g["crash_point"]:
            # Игрок не успел
            g["cashed_out"] = True
            await log_stat(uid, False)
            await log_game(uid, "crash", g["bet"], 0, 0.0)
            del active_crashes[uid]
            return web.json_response({"error": "Краш!", "crash_point": g["crash_point"]}, status=400)
        
        win = g["bet"] * client_mult
        await update_balance(uid, win)
        await log_stat(uid, True)
        await log_game(uid, "crash", g["bet"], win, client_mult)
        g["cashed_out"] = True
        del active_crashes[uid]
        
        return web.json_response({"win": win, "balance": (await get_user(uid))[0]})
    except Exception as e:
        logger.error(f"Crash cashout error: {e}")
        return web.json_response({"error": "server"}, status=500)

# ─────────── BOT COMMANDS ───────────
@dp.message(CommandStart())
async def cmd_start(message: types.Message):
    try:
        await get_user(message.from_user.id, message.from_user.username or "", message.from_user.first_name or "")
        
        text = (
            f"👋 <b>Добро пожаловать в CrashRoyal, {message.from_user.first_name}!</b>\n\n"
            f"🆔 Твой ID: <code>{message.from_user.id}</code>\n"
            f"💰 Баланс: <b>{(await get_user(message.from_user.id))[0]:.2f} ★</b>\n\n"
            f"<i>Это не казино. Играй на виртуальные монеты. Вывода средств нет.</i>"
        )
        
        kb = ReplyKeyboardMarkup(keyboard=[
            [KeyboardButton(text="👤 Профиль")],
            [KeyboardButton(text="🌐 Язык / Language")]
        ], resize_keyboard=True)
        
        web_kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🎮 Открыть CrashRoyal", web_app=WebAppInfo(url=WEBAPP_URL))]
        ])
        
        await message.answer(text, reply_markup=kb)
        await message.answer("👇 Нажми кнопку ниже:", reply_markup=web_kb)
    except Exception as e:
        logger.error(f"Start error: {e}")

@dp.message(F.text == "👤 Профиль")
async def bot_profile(message: types.Message):
    try:
        bal, wins, losses, _, wagered, lang, _, _ = await get_user(message.from_user.id)
        await message.answer(
            f"👤 <b>Твой профиль</b>\n\n"
            f"🆔 ID: <code>{message.from_user.id}</code>\n"
            f"💰 Баланс: <b>{bal:.2f} ★</b>\n"
            f"🏆 Побед: {wins}\n"
            f"💀 Поражений: {losses}\n"
            f"📊 Всего ставок: {wagered:.2f} ★\n"
            f"🌐 Язык: {lang.upper()}"
        )
    except Exception as e:
        logger.error(f"Profile error: {e}")

@dp.message(F.text.in_(["🌐 Язык / Language", "/lang"]))
async def bot_lang(message: types.Message):
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🇷🇺 Русский", callback_data="setlang_ru")],
        [InlineKeyboardButton(text="🇬🇧 English", callback_data="setlang_en")]
    ])
    await message.answer("Выбери язык / Choose language:", reply_markup=kb)

@dp.callback_query(F.data.startswith("setlang_"))
async def set_lang_cb(call: types.CallbackQuery):
    try:
        lang = call.data.split("_")[1]
        await set_lang(call.from_user.id, lang)
        await call.answer(f"✅ Язык: {lang.upper()}")
        await call.message.edit_text(f"✅ Язык изменен на {lang.upper()}")
    except Exception as e:
        logger.error(f"Lang cb error: {e}")

# ─────────── TELEGRAM STARS ───────────
async def api_create_invoice(request):
    try:
        user = verify_tg_data(request.query.get("initData", ""))
        if not user:
            return web.json_response({"error": "auth"}, status=403)
        
        data = await request.json()
        stars = int(data.get("stars", 10))
        
        if stars < 1 or stars > 1000:
            return web.json_response({"error": "От 1 до 1000 Stars"}, status=400)
        
        amount = stars * 200  # 1 Star = 200 монет
        
        try:
            await bot.send_invoice(
                chat_id=user["id"],
                title=f"{amount} монет",
                description=f"Пополнение баланса на {amount} виртуальных монет",
                payload=f"donate_{amount}",
                provider_token="",
                currency="XTR",
                prices=[LabeledPrice(label="Stars", amount=stars)]
            )
            return web.json_response({"ok": True})
        except Exception as e:
            logger.error(f"Invoice send error: {e}")
            return web.json_response({"error": str(e)}, status=500)
    except Exception as e:
        logger.error(f"Invoice API error: {e}")
        return web.json_response({"error": "server"}, status=500)

@dp.pre_checkout_query()
async def pre_checkout(q: PreCheckoutQuery):
    await bot.answer_pre_checkout_query(q.id, ok=True)

@dp.message(F.successful_payment)
async def on_pay(message: types.Message):
    try:
        amount = int(message.successful_payment.invoice_payload.split("_")[1])
        await update_balance(message.from_user.id, amount)
        await log_tx(message.from_user.id, amount, "donate")
        await message.answer(f"✅ Баланс пополнен на <b>{amount}</b> монет!")
    except Exception as e:
        logger.error(f"Payment error: {e}")

# ─────────── MIDDLEWARE (Anti-spam) ───────────
@dp.message()
async def ignore_all(message: types.Message):
    pass

# ─────────── LAUNCH ───────────
async def on_startup(app: web.Application):
    await init_db()

async def main():
    # 1. Запуск API (aiohttp)
    app = web.Application()
    
    # Маршруты API
    app.router.add_get("/api/profile", api_profile)
    app.router.add_post("/api/bonus", api_bonus)
    app.router.add_post("/api/set_lang", api_set_lang)
    app.router.add_post("/api/upgrade", api_upgrade)
    app.router.add_post("/api/cashout_upgrade", api_cashout_upgrade)
    app.router.add_post("/api/play_dice", api_play_dice)
    app.router.add_post("/api/start_mines", api_start_mines)
    app.router.add_post("/api/click_mine", api_click_mine)
    app.router.add_post("/api/cashout_mines", api_cashout_mines)
    app.router.add_post("/api/start_crash", api_start_crash)
    app.router.add_post("/api/cashout_crash", api_cashout_crash)
    app.router.add_post("/api/invoice", api_create_invoice)
    
    # CORS
    async def cors_middleware(app, handler):
        async def middleware_handler(request):
            if request.method == "OPTIONS":
                return web.Response(headers={
                    "Access-Control-Allow-Origin": "*",
                    "Access-Control-Allow-Headers": "*",
                    "Access-Control-Allow-Methods": "POST, GET, OPTIONS"
                })
            response = await handler(request)
            response.headers["Access-Control-Allow-Origin"] = "*"
            return response
        return middleware_handler
    app.middlewares.append(cors_middleware)
    
    app.on_startup.append(on_startup)
    
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    logger.info(f"✅ API запущен на порту {PORT}")
    
    # 2. Запуск Бота
    logger.info("🚀 Бот запускается...")
    await bot.delete_webhook(drop_pending_updates=True)
    
    try:
        await dp.start_polling(bot)
    except Exception as e:
        logger.error(f"Polling error: {e}")

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("Бот остановлен")
