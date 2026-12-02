"""CrashRoyal backend.

Virtual points only: no deposits, withdrawals, prizes with cash value, or Telegram Stars.
Game outcomes use independent server-side randomness; there is no player-specific RTP steering.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import random
import time
from contextlib import asynccontextmanager
from html import escape
from typing import Any
from urllib.parse import parse_qsl

import aiosqlite
from aiogram import Bot, Dispatcher, F, types
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
import uvicorn

# ── Configuration ────────────────────────────────────────────────────────────
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))
WEBAPP_URL = os.getenv("WEBAPP_URL", "https://haiaiajdjdhdhd-ctrl.github.io/webapp/")
DB_NAME = os.getenv("DB_NAME", "crashroyal.db")
PORT = int(os.getenv("PORT", "8081"))
ALLOWED_ORIGINS = [x.strip() for x in os.getenv("ALLOWED_ORIGINS", "https://haiaiajdjdhdhd-ctrl.github.io").split(",") if x.strip()]
MIN_BET = 100
MAX_BET = 1_000_000
BONUS_COOLDOWN = 86_400
BONUS_MIN, BONUS_MAX = 500, 1_500
UPGRADE_MULTS = (1.5, 2, 3, 5, 10, 25, 50)
INIT_DATA_MAX_AGE = 86_400

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("CrashRoyal")
if not BOT_TOKEN:
    log.warning("BOT_TOKEN is not set. Set it in the hosting environment before starting the bot.")

bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML)) if BOT_TOKEN else None
dp = Dispatcher()
rng = random.SystemRandom()
user_locks: dict[int, asyncio.Lock] = {}
active_crashes: dict[int, dict[str, Any]] = {}
active_mines: dict[int, dict[str, Any]] = {}


def lock_for(uid: int) -> asyncio.Lock:
    return user_locks.setdefault(uid, asyncio.Lock())


# ── Database ─────────────────────────────────────────────────────────────────
async def init_db() -> None:
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute("PRAGMA journal_mode=WAL")
        await db.execute("PRAGMA foreign_keys=ON")
        await db.executescript("""
        CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY,
            username TEXT NOT NULL DEFAULT '', first_name TEXT NOT NULL DEFAULT '',
            balance REAL NOT NULL DEFAULT 0 CHECK(balance >= 0),
            wins INTEGER NOT NULL DEFAULT 0, losses INTEGER NOT NULL DEFAULT 0,
            last_bonus REAL NOT NULL DEFAULT 0, created_at REAL NOT NULL DEFAULT 0,
            lang TEXT NOT NULL DEFAULT 'ru', is_banned INTEGER NOT NULL DEFAULT 0,
            total_wagered REAL NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS inventory (
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
            item_name TEXT NOT NULL, item_price REAL NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'inventory', created_at REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS game_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
            game_type TEXT NOT NULL, bet REAL NOT NULL DEFAULT 0,
            win_amount REAL NOT NULL DEFAULT 0, multiplier REAL NOT NULL DEFAULT 0,
            timestamp REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS transactions (
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
            amount REAL NOT NULL, tx_type TEXT NOT NULL, timestamp REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS daily_cases (
            user_id INTEGER PRIMARY KEY, opened_at REAL NOT NULL, item_name TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_inventory_user ON inventory(user_id, status);
        CREATE INDEX IF NOT EXISTS idx_history_user ON game_history(user_id, timestamp);
        """)
        # Migrate databases created by the earlier prototype.
        cur = await db.execute("PRAGMA table_info(users)")
        columns = {row[1] for row in await cur.fetchall()}
        migrations = {
            "username": "TEXT NOT NULL DEFAULT ''", "first_name": "TEXT NOT NULL DEFAULT ''",
            "balance": "REAL NOT NULL DEFAULT 0", "wins": "INTEGER NOT NULL DEFAULT 0",
            "losses": "INTEGER NOT NULL DEFAULT 0", "last_bonus": "REAL NOT NULL DEFAULT 0",
            "created_at": "REAL NOT NULL DEFAULT 0", "lang": "TEXT NOT NULL DEFAULT 'ru'",
            "is_banned": "INTEGER NOT NULL DEFAULT 0", "total_wagered": "REAL NOT NULL DEFAULT 0",
        }
        for name, decl in migrations.items():
            if name not in columns:
                await db.execute(f"ALTER TABLE users ADD COLUMN {name} {decl}")
        await db.commit()
    log.info("Database initialized")


async def ensure_user(uid: int, username: str = "", first_name: str = "") -> None:
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute(
            "INSERT INTO users(user_id,username,first_name,created_at) VALUES(?,?,?,?) "
            "ON CONFLICT(user_id) DO UPDATE SET username=excluded.username, first_name=excluded.first_name",
            (uid, username, first_name, time.time()),
        )
        await db.commit()


async def user_row(uid: int):
    async with aiosqlite.connect(DB_NAME) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("SELECT * FROM users WHERE user_id=?", (uid,))
        row = await cur.fetchone()
        if not row:
            raise HTTPException(404, "Профиль не найден")
        if row["is_banned"]:
            raise HTTPException(403, "Аккаунт ограничен")
        return row


async def change_balance(uid: int, delta: float, *, wager: float = 0) -> float:
    """Atomic balance update; negative balances are rejected by the SQL predicate."""
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute(
            "UPDATE users SET balance=balance+?, total_wagered=total_wagered+? "
            "WHERE user_id=? AND is_banned=0 AND balance+?>=0",
            (delta, wager, uid, delta),
        )
        if cur.rowcount != 1:
            await db.rollback()
            raise HTTPException(400, "Недостаточно игровых очков")
        cur = await db.execute("SELECT balance FROM users WHERE user_id=?", (uid,))
        row = await cur.fetchone()
        await db.commit()
        return float(row[0])


async def record_game(uid: int, game: str, bet: float, returned: float, mult: float, won: bool) -> None:
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute(
            "INSERT INTO game_history(user_id,game_type,bet,win_amount,multiplier,timestamp) VALUES(?,?,?,?,?,?)",
            (uid, game, bet, returned, mult, time.time()),
        )
        await db.execute(f"UPDATE users SET {'wins' if won else 'losses'}={'wins' if won else 'losses'}+1 WHERE user_id=?", (uid,))
        await db.commit()


# ── Telegram WebApp authentication ───────────────────────────────────────────
def verify_tg_data(init_data: str) -> dict | None:
    if not BOT_TOKEN or not init_data:
        return None
    try:
        pairs = parse_qsl(init_data, keep_blank_values=True)
        data = dict(pairs)
        received_hash = data.pop("hash", None)
        if not received_hash or "user" not in data or "auth_date" not in data:
            return None
        auth_date = int(data["auth_date"])
        now = int(time.time())
        if auth_date > now + 60 or now - auth_date > INIT_DATA_MAX_AGE:
            return None
        check_string = "\n".join(f"{k}={v}" for k, v in sorted(data.items()))
        secret = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
        expected = hmac.new(secret, check_string.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, received_hash):
            return None
        parsed_user = json.loads(data["user"])
        return parsed_user if isinstance(parsed_user, dict) and "id" in parsed_user else None
    except (ValueError, TypeError, json.JSONDecodeError):
        return None


async def auth_user(request: Request) -> dict:
    # Telegram sends initData in the query string in this existing frontend.
    user = verify_tg_data(request.query_params.get("initData", ""))
    if not user:
        raise HTTPException(403, "Не удалось подтвердить Telegram-профиль")
    await ensure_user(int(user["id"]), user.get("username", ""), user.get("first_name", ""))
    await user_row(int(user["id"]))
    return user


def validate_bet(value: float) -> int:
    if not isinstance(value, (int, float)) or not float(value).is_integer():
        raise HTTPException(400, "Ставка должна быть целым числом")
    bet = int(value)
    if bet < MIN_BET or bet > MAX_BET:
        raise HTTPException(400, f"Ставка должна быть от {MIN_BET} до {MAX_BET}")
    return bet


# ── API models ───────────────────────────────────────────────────────────────
class UpgradeRequest(BaseModel):
    bet: int = Field(ge=MIN_BET, le=MAX_BET)
    mult: float

class DiceRequest(BaseModel):
    bet: int = Field(ge=MIN_BET, le=MAX_BET)
    chance: float = Field(ge=10, le=90)

class MinesStart(BaseModel):
    bet: int = Field(ge=MIN_BET, le=MAX_BET)
    mines: int = Field(ge=1, le=24)

class MinesClick(BaseModel):
    index: int = Field(ge=0, le=24)

class SellItem(BaseModel):
    item_id: int = Field(gt=0)


@asynccontextmanager
async def lifespan(_: FastAPI):
    await init_db()
    yield
    log.info("FastAPI stopped")

app = FastAPI(title="CrashRoyal API", version="2.0", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=False,
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type"],
)


# ── Profile and daily reward ─────────────────────────────────────────────────
@app.get("/api/profile")
async def api_profile(request: Request):
    user = await auth_user(request)
    uid = int(user["id"])
    row = await user_row(uid)
    async with aiosqlite.connect(DB_NAME) as db:
        cur = await db.execute("SELECT id,item_name,item_price FROM inventory WHERE user_id=? AND status='inventory' ORDER BY id DESC", (uid,))
        inventory = await cur.fetchall()
        cur = await db.execute("SELECT COUNT(*) FROM game_history WHERE user_id=?", (uid,))
        games = (await cur.fetchone())[0]
    return {
        "id": uid, "name": user.get("first_name", "Игрок"), "balance": row["balance"],
        "wins": row["wins"], "losses": row["losses"], "last_bonus": row["last_bonus"],
        "lang": row["lang"], "photo": user.get("photo_url", ""), "games": games,
        "inventory": [{"id": x[0], "name": x[1], "price": x[2]} for x in inventory],
    }


@app.post("/api/bonus")
async def api_bonus(request: Request):
    user = await auth_user(request)
    uid = int(user["id"])
    async with lock_for(uid):
        row = await user_row(uid)
        now = time.time()
        remaining = BONUS_COOLDOWN - (now - float(row["last_bonus"]))
        if remaining > 0:
            raise HTTPException(400, f"Бонус будет доступен через {int(remaining)} сек.")
        amount = rng.randint(BONUS_MIN, BONUS_MAX)
        async with aiosqlite.connect(DB_NAME) as db:
            await db.execute("BEGIN IMMEDIATE")
            cur = await db.execute("UPDATE users SET balance=balance+?,last_bonus=? WHERE user_id=? AND last_bonus=?", (amount, now, uid, row["last_bonus"]))
            if cur.rowcount != 1:
                await db.rollback()
                raise HTTPException(409, "Бонус уже был получен")
            await db.execute("INSERT INTO transactions(user_id,amount,tx_type,timestamp) VALUES(?,?,?,?)", (uid, amount, "daily_bonus", now))
            cur = await db.execute("SELECT balance FROM users WHERE user_id=?", (uid,))
            balance = (await cur.fetchone())[0]
            await db.commit()
        return {"amount": amount, "balance": balance}


# ── Upgrader: same UI payload as index.html, no RTP manipulation ──────────────
@app.post("/api/upgrade")
async def api_upgrade(request: Request, data: UpgradeRequest):
    user = await auth_user(request)
    uid = int(user["id"])
    if data.mult not in UPGRADE_MULTS:
        raise HTTPException(400, "Недопустимый множитель")
    async with lock_for(uid):
        await user_row(uid)
        chance = min(95.0, 95.0 / data.mult)
        roll = rng.random() * 100
        won = roll < chance
        payout = int(data.bet * data.mult) if won else 0
        # Debit and payout happen atomically from the player's point balance.
        async with aiosqlite.connect(DB_NAME) as db:
            await db.execute("BEGIN IMMEDIATE")
            cur = await db.execute("UPDATE users SET balance=balance-?,total_wagered=total_wagered+? WHERE user_id=? AND balance>=? AND is_banned=0", (data.bet, data.bet, uid, data.bet))
            if cur.rowcount != 1:
                await db.rollback()
                raise HTTPException(400, "Недостаточно игровых очков")
            if won:
                await db.execute("UPDATE users SET balance=balance+? WHERE user_id=?", (payout, uid))
                await db.execute("INSERT INTO inventory(user_id,item_name,item_price,created_at) VALUES(?,?,?,?)", (uid, f"Награда x{data.mult:g}", payout, time.time()))
            await db.execute("UPDATE users SET " + ("wins=wins+1" if won else "losses=losses+1") + " WHERE user_id=?", (uid,))
            await db.execute("INSERT INTO game_history(user_id,game_type,bet,win_amount,multiplier,timestamp) VALUES(?,?,?,?,?,?)", (uid, "upgrade", data.bet, payout, data.mult if won else 0, time.time()))
            cur = await db.execute("SELECT balance FROM users WHERE user_id=?", (uid,))
            balance = (await cur.fetchone())[0]
            await db.commit()
        return {"roll": round(roll, 4), "chance": round(chance, 2), "win": won, "win_amount": payout, "balance": balance}


# ── Crash: crash point is generated and retained only on the server ──────────
@app.post("/api/start_crash")
async def api_start_crash(request: Request):
    user = await auth_user(request)
    uid = int(user["id"])
    body = await request.json()
    bet = validate_bet(body.get("bet", 0))
    async with lock_for(uid):
        if uid in active_crashes:
            raise HTTPException(409, "Раунд Crash уже запущен")
        await user_row(uid)
        balance = await change_balance(uid, -bet, wager=bet)
        # Independent round point. Never returned to the client before the round ends.
        point = max(1.01, round(0.97 / max(1.0 - rng.random(), 0.0001), 2))
        point = min(point, 100.0)
        active_crashes[uid] = {"bet": bet, "crash_point": point, "started": time.time()}
        return {"balance": balance, "started": True}


@app.get("/api/crash_status")
async def api_crash_status(request: Request):
    user = await auth_user(request)
    uid = int(user["id"])
    async with lock_for(uid):
        game = active_crashes.get(uid)
        if not game:
            return {"active": False, "balance": (await user_row(uid))["balance"]}
        elapsed = time.time() - game["started"]
        current = 1.0 + 0.022 * elapsed + 0.0008 * elapsed * elapsed
        if current >= game["crash_point"]:
            del active_crashes[uid]
            await record_game(uid, "crash", game["bet"], 0, 0, False)
            return {"active": False, "crashed": True, "balance": (await user_row(uid))["balance"]}
        return {"active": True, "mult": round(current, 2)}


@app.post("/api/cashout_crash")
async def api_cashout_crash(request: Request):
    user = await auth_user(request)
    uid = int(user["id"])
    body = await request.json()
    try:
        requested = float(body.get("mult", 1.0))
    except (TypeError, ValueError):
        raise HTTPException(400, "Некорректный множитель")
    async with lock_for(uid):
        game = active_crashes.get(uid)
        if not game:
            raise HTTPException(400, "Нет активного раунда")
        elapsed = time.time() - game["started"]
        # Server and client use the same growth curve: 1 + 0.022*t + acceleration.
        server_mult = 1.0 + 0.022 * elapsed + 0.0008 * elapsed * elapsed
        if server_mult >= game["crash_point"] or requested > server_mult + 0.15:
            del active_crashes[uid]
            await record_game(uid, "crash", game["bet"], 0, 0, False)
            return {"win": 0, "balance": (await user_row(uid))["balance"], "crashed": True}
        mult = min(requested, server_mult, game["crash_point"] - 0.01)
        mult = max(1.0, mult)
        payout = int(game["bet"] * mult)
        balance = await change_balance(uid, payout)
        await record_game(uid, "crash", game["bet"], payout, mult, True)
        del active_crashes[uid]
        return {"win": payout, "multiplier": round(mult, 2), "balance": balance, "crashed": False}


# ── Dice ─────────────────────────────────────────────────────────────────────
@app.post("/api/play_dice")
async def api_play_dice(request: Request, data: DiceRequest):
    user = await auth_user(request)
    uid = int(user["id"])
    async with lock_for(uid):
        await user_row(uid)
        won = rng.random() * 100 < data.chance
        multiplier = 97.5 / data.chance
        payout = int(data.bet * multiplier) if won else 0
        async with aiosqlite.connect(DB_NAME) as db:
            await db.execute("BEGIN IMMEDIATE")
            cur = await db.execute("UPDATE users SET balance=balance-?,total_wagered=total_wagered+? WHERE user_id=? AND balance>=?", (data.bet, data.bet, uid, data.bet))
            if cur.rowcount != 1:
                await db.rollback()
                raise HTTPException(400, "Недостаточно игровых очков")
            if won:
                await db.execute("UPDATE users SET balance=balance+?,wins=wins+1 WHERE user_id=?", (payout, uid))
            else:
                await db.execute("UPDATE users SET losses=losses+1 WHERE user_id=?", (uid,))
            await db.execute("INSERT INTO game_history(user_id,game_type,bet,win_amount,multiplier,timestamp) VALUES(?,?,?,?,?,?)", (uid, "dice", data.bet, payout, multiplier if won else 0, time.time()))
            cur = await db.execute("SELECT balance FROM users WHERE user_id=?", (uid,))
            balance = (await cur.fetchone())[0]
            await db.commit()
        return {"win": won, "win_amt": payout, "balance": balance}


# ── Mines ────────────────────────────────────────────────────────────────────
@app.post("/api/start_mines")
async def api_start_mines(request: Request, data: MinesStart):
    user = await auth_user(request)
    uid = int(user["id"])
    async with lock_for(uid):
        if uid in active_mines:
            raise HTTPException(409, "Игра Mines уже запущена")
        await user_row(uid)
        balance = await change_balance(uid, -data.bet, wager=data.bet)
        active_mines[uid] = {"bet": data.bet, "mines": set(rng.sample(range(25), data.mines)), "opened": set(), "mine_count": data.mines}
        return {"balance": balance}


@app.post("/api/click_mine")
async def api_click_mine(request: Request, data: MinesClick):
    user = await auth_user(request)
    uid = int(user["id"])
    async with lock_for(uid):
        game = active_mines.get(uid)
        if not game:
            raise HTTPException(400, "Нет активной игры")
        if data.index in game["opened"]:
            raise HTTPException(400, "Клетка уже открыта")
        if data.index in game["mines"]:
            del active_mines[uid]
            await record_game(uid, "mines", game["bet"], 0, 0, False)
            return {"is_mine": True, "mines": sorted(game["mines"]), "balance": (await user_row(uid))["balance"], "end": True}
        game["opened"].add(data.index)
        safe_total = 25 - game["mine_count"]
        probability = 1.0
        for i in range(len(game["opened"])):
            probability *= (safe_total - i) / (25 - i)
        multiplier = (1 / probability) * 0.97
        if len(game["opened"]) == safe_total:
            payout = int(game["bet"] * multiplier)
            balance = await change_balance(uid, payout)
            await record_game(uid, "mines", game["bet"], payout, multiplier, True)
            del active_mines[uid]
            return {"is_mine": False, "mult": multiplier, "win": payout, "balance": balance, "end": True}
        return {"is_mine": False, "mult": round(multiplier, 3), "opened": len(game["opened"])}


@app.post("/api/cashout_mines")
async def api_cashout_mines(request: Request):
    user = await auth_user(request)
    uid = int(user["id"])
    async with lock_for(uid):
        game = active_mines.get(uid)
        if not game or not game["opened"]:
            raise HTTPException(400, "Нет игры для получения результата")
        safe_total = 25 - game["mine_count"]
        probability = 1.0
        for i in range(len(game["opened"])):
            probability *= (safe_total - i) / (25 - i)
        multiplier = (1 / probability) * 0.97
        payout = int(game["bet"] * multiplier)
        balance = await change_balance(uid, payout)
        await record_game(uid, "mines", game["bet"], payout, multiplier, True)
        del active_mines[uid]
        return {"win": payout, "balance": balance}


# ── Free daily cosmetic case ─────────────────────────────────────────────────
@app.post("/api/open_case")
async def api_open_case(request: Request):
    user = await auth_user(request)
    uid = int(user["id"])
    items = ["✨ Звёздный след", "👑 Королевская корона", "💠 Аметистовый значок", "🌙 Лунный аватар", "🔥 Огненная рамка"]
    async with lock_for(uid):
        now = time.time()
        async with aiosqlite.connect(DB_NAME) as db:
            await db.execute("BEGIN IMMEDIATE")
            cur = await db.execute("SELECT opened_at FROM daily_cases WHERE user_id=?", (uid,))
            row = await cur.fetchone()
            if row and now - row[0] < BONUS_COOLDOWN:
                await db.rollback()
                raise HTTPException(400, "Новый набор будет доступен через 24 часа")
            item = rng.choice(items)
            await db.execute("INSERT INTO daily_cases(user_id,opened_at,item_name) VALUES(?,?,?) ON CONFLICT(user_id) DO UPDATE SET opened_at=excluded.opened_at,item_name=excluded.item_name", (uid, now, item))
            await db.execute("INSERT INTO inventory(user_id,item_name,item_price,status,created_at) VALUES(?,?,0,'inventory',?)", (uid, item, now))
            await db.commit()
        return {"item": item, "opened_at": now}


# ── Inventory sale: returns virtual points only ──────────────────────────────
@app.post("/api/sell_item")
async def api_sell_item(request: Request, data: SellItem):
    user = await auth_user(request)
    uid = int(user["id"])
    async with lock_for(uid):
        async with aiosqlite.connect(DB_NAME) as db:
            await db.execute("BEGIN IMMEDIATE")
            cur = await db.execute("SELECT item_price FROM inventory WHERE id=? AND user_id=? AND status='inventory'", (data.item_id, uid))
            row = await cur.fetchone()
            if not row:
                await db.rollback()
                raise HTTPException(404, "Предмет не найден")
            price = int(row[0])
            await db.execute("UPDATE inventory SET status='sold' WHERE id=? AND user_id=?", (data.item_id, uid))
            await db.execute("UPDATE users SET balance=balance+? WHERE user_id=?", (price, uid))
            await db.execute("INSERT INTO transactions(user_id,amount,tx_type,timestamp) VALUES(?,?,?,?)", (uid, price, "virtual_item_sale", time.time()))
            cur = await db.execute("SELECT balance FROM users WHERE user_id=?", (uid,))
            balance = (await cur.fetchone())[0]
            await db.commit()
        return {"balance": balance}


# ── Telegram bot ─────────────────────────────────────────────────────────────
@dp.message(CommandStart())
async def cmd_start(message: types.Message):
    u = message.from_user
    await ensure_user(u.id, u.username or "", u.first_name or "")
    row = await user_row(u.id)
    keyboard = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="🎮 Открыть CrashRoyal", web_app=WebAppInfo(url=WEBAPP_URL))
    ]])
    await message.answer(
        f"👑 <b>CrashRoyal</b>\n\nПривет, {escape(u.first_name or 'игрок')}!\n"
        f"🪙 Игровые очки: <b>{int(row['balance'])}</b>\n\n"
        "Аркадные режимы с виртуальными очками. Нет денежных ставок, пополнений или вывода.",
        reply_markup=keyboard,
    )


def is_admin(uid: int) -> bool:
    return ADMIN_ID > 0 and uid == ADMIN_ID


@dp.message(Command("adminpanel"))
async def admin_panel(message: types.Message):
    if not is_admin(message.from_user.id):
        return
    async with aiosqlite.connect(DB_NAME) as db:
        cur = await db.execute("SELECT COUNT(*),COALESCE(SUM(balance),0) FROM users")
        users, points = await cur.fetchone()
    await message.answer(f"🛠 <b>CrashRoyal admin</b>\nИгроков: {users}\nВсего игровых очков: {int(points)}")


async def run_bot() -> None:
    if bot is None:
        log.error("Bot not started: BOT_TOKEN environment variable is missing")
        return
    await bot.delete_webhook(drop_pending_updates=True)
    await dp.start_polling(bot)


async def main() -> None:
    if bot is None:
        raise RuntimeError("Set BOT_TOKEN in environment variables")
    config = uvicorn.Config(app, host="0.0.0.0", port=PORT, log_level="info")
    server = uvicorn.Server(config)
    server_task = asyncio.create_task(server.serve())
    try:
        await run_bot()
    finally:
        server.should_exit = True
        await server_task
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
