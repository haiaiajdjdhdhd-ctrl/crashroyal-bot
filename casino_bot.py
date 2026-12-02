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
    WebAppInfo, MenuButtonWebApp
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
WEBAPP_URL = "https://haiaiajdjdhdhd-ctrl.github.io/webapp/?v=25" # ссылка на твой гитхаб
RENDER_EXTERNAL_URL = os.getenv("RENDER_EXTERNAL_URL", "https://your-app.onrender.com") # Render подставит сам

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
        async with db.execute("PRAGMA table_info(users)") as c:
            cols = {r[1] for r in await c.fetchall()}
        for col, decl in (("total_wagered", "INTEGER DEFAULT 0"),
                          ("created_at", "REAL DEFAULT 0")):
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
                "INSERT INTO users (user_id, username, created_at) VALUES (?, ?, ?)",
                (user_id, username, time.time()),
            )
            await db.commit()
            return (0, 0, 0, 0, 0, time.time())
        return row

async def update_balance(user_id: int, amount: int):
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute("UPDATE users SET balance = balance + ? WHERE user_id = ?",
                         (amount, user_id))
        await db.commit()

async def add_wagered(user_id: int, amount: int):
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute("UPDATE users SET total_wagered = total_wagered + ? WHERE user_id = ?",
                         (amount, user_id))
        await db.commit()

async def update_bonus_time(user_id: int):
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute("UPDATE users SET last_bonus = ? WHERE user_id = ?",
                         (time.time(), user_id))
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
    if total <= 0:
        return "░" * width
    filled = max(0, min(width, round(width * cur / total)))
    return "█" * filled + "░" * (width - filled)

def rank_for(balance: int):
    tiers = [
        ("Новичок",    0,         5_000),
        ("Игрок",      5_000,     25_000),
        ("Хастлер",    25_000,    100_000),
        ("Хайроллер",  100_000,   500_000),
        ("Кит",        500_000,   2_000_000),
        ("Легенда",    2_000_000, 2_000_000),
    ]
    for label, lo, hi in tiers:
        if balance < hi or hi == lo:
            return label, lo, hi
    return tiers[-1]

# ─────────── KEYBOARDS ───────────
def kb_main():
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="👤 Профиль"), KeyboardButton(text="🏆 Топ")],
            [KeyboardButton(text="🎁 Бонус"), KeyboardButton(text="💎 Донат")],
        ],
        resize_keyboard=True,
    )

def kb_donate():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="50 ⭐  →  10 000", callback_data="buy_50")],
        [InlineKeyboardButton(text="100 ⭐  →  25 000", callback_data="buy_100")],
        [InlineKeyboardButton(text="250 ⭐  →  70 000", callback_data="buy_250")],
        [InlineKeyboardButton(text="500 ⭐  →  160 000", callback_data="buy_500")],
    ])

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
        except Exception as e:
            print("ref err:", e)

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
    footer = (
        f"\n\n<a href='https://t.me/{me.username}?startgroup=true'>добавить в чат</a>"
        f" · <a href='https://t.me/gram_chanel'>канал</a>"
    )
    await message.answer(text + footer, reply_markup=kb_main(),
                         disable_web_page_preview=True)
    if message.chat.type == "private":
        await message.answer("мини-апп · полный экран", reply_markup=kb_webapp())

@dp.message(Command("app"), F.chat.type == "private")
async def cmd_app(message: types.Message):
    await message.answer("мини-апп · полный экран", reply_markup=kb_webapp())

# ─────────── PROFILE ───────────
@dp.message(F.text == "👤 Профиль")
async def profile(message: types.Message):
    uid = message.from_user.id
    bal, wins, losses, _, wagered, created = await get_user(
        uid, message.from_user.username or "")
    name = message.from_user.first_name or "игрок"
    link = f'<a href="tg://user?id={uid}">{name}</a>'
    total = wins + losses
    winrate = (wins / total * 100) if total else 0
    rank, lo, hi = rank_for(bal)
    if hi > lo:
        bar = progress_bar(bal - lo, hi - lo)
        next_line = f"{bar}  {fmt(bal - lo)} / {fmt(hi - lo)} до «{rank_for(hi)[0]}»"
    else:
        bar = "█" * 10
        next_line = f"{bar}  максимум"
    days = max(1, int((time.time() - created) / 86400))
    text = (
        f"{link}  ·  <b>{rank}</b>\n\n"
        f"💵 <b>{fmt(bal)}</b> монет\n"
        f"{next_line}\n\n"
        f"🏆 побед: <b>{wins}</b>   💀 поражений: <b>{losses}</b>\n"
        f"📊 винрейт: <b>{winrate:.1f}%</b>\n"
        f"🎯 всего ставок: <b>{fmt(wagered)}</b>\n"
        f"📅 в игре: <b>{days} дн.</b>"
    )
    await message.answer(text)

# ─────────── TOP ───────────
@dp.message(F.text == "🏆 Топ")
async def top(message: types.Message):
    async with aiosqlite.connect(DB_NAME) as db:
        async with db.execute(
            "SELECT user_id, username, balance, wins FROM users "
            "ORDER BY balance DESC LIMIT 10"
        ) as cur:
            rows = await cur.fetchall()
    if not rows:
        return await message.answer("Пока никого нет.")
    medals = ["🥇", "🥈", "🥉"] + ["▫️"] * 7
    lines = ["🏆 <b>Топ игроков</b>\n"]
    for i, (uid, uname, bal, wins) in enumerate(rows):
        label = uname or f"id{uid}"
        lines.append(f"{medals[i]} {label} — <b>{fmt(bal)}</b> · {wins} W")
    await message.answer("\n".join(lines))

# ─────────── BONUS ───────────
@dp.message(F.text == "🎁 Бонус")
async def daily_bonus(message: types.Message):
    uid = message.from_user.id
    _, _, _, last, _, _ = await get_user(uid, message.from_user.username or "")
    now = time.time()
    if now - last < BONUS_CD:
        wait = int(BONUS_CD - (now - last))
        h, m = wait // 3600, (wait % 3600) // 60
        return await message.answer(f"⏳ следующий бонус через <b>{h} ч. {m} мин.</b>")
    amount = random.randint(BONUS_MIN, BONUS_MAX)
    await update_balance(uid, amount)
    await update_bonus_time(uid)
    await log_tx(uid, amount, "bonus")
    await message.answer(
        f"🎁 бонус получен\n\n"
        f"💰 <b>+{fmt(amount)}</b> монет\n"
        f"следующий — через 24 часа"
    )

# ─────────── DONATE ───────────
@dp.message(F.text == "💎 Донат")
async def donate_menu(message: types.Message):
    await message.answer(
        "💎 <b>Пополнение</b>\n\n"
        "оплата звёздами telegram\n"
        "монеты начисляются мгновенно",
        reply_markup=kb_donate(),
    )

DONATE_TIERS = {50: 10_000, 100: 25_000, 250: 70_000, 500: 160_000}

@dp.callback_query(F.data.startswith("buy_"))
async def process_donate(call: types.CallbackQuery):
    try:
        stars = int(call.data.split("_")[1])
    except (IndexError, ValueError):
        return await call.answer()
    amount = DONATE_TIERS.get(stars)
    if not amount:
        return await call.answer("пакет недоступен", show_alert=True)
    await bot.send_invoice(
        chat_id=call.from_user.id,
        title=f"{fmt(amount)} монет",
        description=f"пакет {stars} ⭐ → {fmt(amount)} монет",
        payload=f"donate_{amount}",
        provider_token="",
        currency="XTR",
        prices=[LabeledPrice(label=f"{stars} ⭐", amount=stars)],
    )
    await call.answer()

@dp.pre_checkout_query()
async def process_pre_checkout(q: types.PreCheckoutQuery):
    await bot.answer_pre_checkout_query(q.id, ok=True)

@dp.message(F.successful_payment)
async def process_successful_payment(message: types.Message):
    payload = message.successful_payment.invoice_payload
    try:
        amount = int(payload.split("_")[1])
    except (IndexError, ValueError):
        return
    await update_balance(message.from_user.id, amount)
    await log_tx(message.from_user.id, amount, "donate")
    await message.answer(
        f"✅ <b>Пополнено</b>\n\n"
        f"💰 <b>+{fmt(amount)}</b> монет\n"
        f"спасибо за поддержку"
    )

# ─────────── ADMIN ───────────
def is_admin(uid: int) -> bool:
    return uid == ADMIN_ID

@dp.message(Command("give"))
async def admin_give(message: types.Message):
    if not is_admin(message.from_user.id):
        return
    parts = message.text.split()
    if len(parts) != 3:
        return await message.reply("формат: <code>/give ID сумма</code>")
    try:
        target, amount = int(parts[1]), int(parts[2])
    except ValueError:
        return await message.reply("ID и сумма должны быть числами")
    await get_user(target)
    await update_balance(target, amount)
    await log_tx(target, amount, "admin_give")
    await message.reply(f"✅ выдано <b>{fmt(amount)}</b> юзеру <code>{target}</code>")

@dp.message(Command("take"))
async def admin_take(message: types.Message):
    if not is_admin(message.from_user.id):
        return
    parts = message.text.split()
    if len(parts) != 3:
        return await message.reply("формат: <code>/take ID сумма</code>")
    try:
        target, amount = int(parts[1]), int(parts[2])
    except ValueError:
        return await message.reply("ID и сумма должны быть числами")
    await get_user(target)
    await update_balance(target, -amount)
    await log_tx(target, -amount, "admin_take")
    await message.reply(f"✅ снято <b>{fmt(amount)}</b> у <code>{target}</code>")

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
    except Exception:
        pass
    return None

async def api_profile(request):
    init_data = request.query.get("initData")
    user = verify_tg_data(init_data)
    if not user: return web.json_response({"error": "auth"}, status=403)
    uid = user["id"]
    bal, wins, losses, *_ = await get_user(uid, user.get("username", ""))
    return web.json_response({"name": user.get("first_name", "Игрок"), "balance": bal, "wins": wins, "losses": losses})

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

async def api_start_mines(request):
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
    mines = random.sample(range(9), 2)
    active_mines[uid] = {"state": "playing", "bet": bet, "mines": mines, "opened": [], "mult": 1.0}
    bal, *_ = await get_user(uid)
    return web.json_response({"balance": bal, "mult": 1.0})

async def api_click_mine(request):
    init_data = request.query.get("initData")
    user = verify_tg_data(init_data)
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
        bal, *_ = await get_user(uid)
        return web.json_response({"is_mine": True, "mines": g["mines"], "balance": bal})
    g["opened"].append(cell)
    g["mult"] = round(1.0 + 0.5 * len(g["opened"]), 2)
    if len(g["opened"]) == 7:
        win = int(g["bet"] * g["mult"])
        await update_balance(uid, win)
        await log_stat(uid, True)
        await log_game(uid, "mines", g["bet"], win, g["mult"])
        del active_mines[uid]
        bal, *_ = await get_user(uid)
        return web.json_response({"is_mine": False, "mult": g["mult"], "win": win, "balance": bal, "end": True})
    return web.json_response({"is_mine": False, "mult": g["mult"]})

async def api_cashout_mines(request):
    init_data = request.query.get("initData")
    user = verify_tg_data(init_data)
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
    crash_point = round(random.uniform(1.01, 10.0), 2)
    active_crashes[uid] = {"state": "playing", "bet": bet, "multiplier": 1.0, "crash_point": crash_point}
    bal, *_ = await get_user(uid)
    return web.json_response({"balance": bal, "crash_point": crash_point})

async def api_cashout_crash(request):
    init_data = request.query.get("initData")
    user = verify_tg_data(init_data)
    if not user: return web.json_response({"error": "auth"}, status=403)
    uid = user["id"]
    if uid not in active_crashes: return web.json_response({"error": "Нет игры"}, status=400)
    data = await request.json()
    mult = float(data.get("mult", 1.0))
    g = active_crashes[uid]
    win = int(g["bet"] * mult)
    await update_balance(uid, win)
    await log_stat(uid, True)
    await log_game(uid, "crash", g["bet"], win, mult)
    del active_crashes[uid]
    bal, *_ = await get_user(uid)
    return web.json_response({"win": win, "balance": bal})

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
    win = False; tie = False; win_amount = 0
    if you > bot_r:
        win = True; win_amount = bet * 2
        await update_balance(uid, win_amount)
        await log_stat(uid, True)
        await log_game(uid, "dice", bet, win_amount, 2.0)
    elif you == bot_r:
        tie = True
        await update_balance(uid, bet)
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
    
    # API routes
    app.router.add_get("/api/profile", api_profile)
    app.router.add_post("/api/bonus", api_bonus)
    app.router.add_post("/api/start_mines", api_start_mines)
    app.router.add_post("/api/click_mine", api_click_mine)
    app.router.add_post("/api/cashout_mines", api_cashout_mines)
    app.router.add_post("/api/start_crash", api_start_crash)
    app.router.add_post("/api/cashout_crash", api_cashout_crash)
    app.router.add_post("/api/play_dice", api_play_dice)
    app.router.add_post("/api/play_coin", api_play_coin)
    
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
    
    # Telegram Webhook
    SimpleRequestHandler(dispatcher=dp, bot=bot).register(app, path="/webhook")
    setup_application(app, dp, bot=bot)
    
    app.on_startup.append(on_startup)
    
    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.environ.get("PORT", 8081))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    print(f"✅ Сервер запущен на порту {port}")
    while True:
        await asyncio.sleep(3600)

if __name__ == "__main__":
    asyncio.run(start_app())
