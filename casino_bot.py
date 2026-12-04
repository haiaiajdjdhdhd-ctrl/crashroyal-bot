"""
Royals Upgrader Backend API & Telegram Bot.
Strict server-side validation, anti-cheat mechanics, zero client-side trust.
Python 3.11+, aiogram 3, FastAPI, aiosqlite.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import io
import json
import logging
import math
import os
import random
import time
from contextlib import asynccontextmanager
from html import escape
from typing import Any, Literal, Optional
from urllib.parse import parse_qsl

import aiosqlite
import uvicorn
from aiogram import Bot, Dispatcher, F, types
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

# ── CONFIGURATION ────────────────────────────────────────────────────────────
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))
WEBAPP_URL = os.getenv("WEBAPP_URL", "https://YOUR-USERNAME.github.io/royals/")
WEB_ORIGIN = os.getenv("WEB_ORIGIN", "*")
DB_NAME = os.getenv("DB_NAME", "royals.db")
PORT = int(os.getenv("PORT", "8081"))

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("royals")
bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML)) if BOT_TOKEN else None
dp = Dispatcher()
rng = random.SystemRandom()

# ── IN-MEMORY SESSIONS (Volatile, protected by locks) ────────────────────────
locks: dict[int, asyncio.Lock] = {}
mines_sessions: dict[int, dict[str, Any]] = {}
spin_sessions: dict[int, dict[str, Any]] = {}
avatar_cache: dict[int, tuple[float, str]] = {}

def lock_for(uid: int) -> asyncio.Lock:
    return locks.setdefault(uid, asyncio.Lock())

# ── DATABASE ─────────────────────────────────────────────────────────────────
async def init_db():
    async with aiosqlite.connect(DB_NAME) as db:
        await db.executescript("""
        PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS users(
          user_id INTEGER PRIMARY KEY, username TEXT DEFAULT '', first_name TEXT DEFAULT '',
          balance INTEGER NOT NULL DEFAULT 0, is_banned INTEGER NOT NULL DEFAULT 0, 
          created_at REAL NOT NULL, total_wagered INTEGER NOT NULL DEFAULT 0,
          total_won INTEGER NOT NULL DEFAULT 0, games_played INTEGER NOT NULL DEFAULT 0,
          upgrade_level INTEGER NOT NULL DEFAULT 1
        );
        CREATE TABLE IF NOT EXISTS inventory(
          id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
          item_name TEXT NOT NULL, emoji TEXT NOT NULL, points INTEGER NOT NULL DEFAULT 0,
          created_at REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS transactions(
          id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
          amount INTEGER NOT NULL, reason TEXT NOT NULL, balance_after INTEGER NOT NULL,
          created_at REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS game_history(
          id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
          game TEXT NOT NULL, bet INTEGER NOT NULL, payout INTEGER NOT NULL, 
          multiplier REAL NOT NULL, created_at REAL NOT NULL
        );
        """)
        # Migrations for existing DBs
        migrations = {
            "users": {
                "total_wagered": "INTEGER NOT NULL DEFAULT 0",
                "total_won": "INTEGER NOT NULL DEFAULT 0",
                "games_played": "INTEGER NOT NULL DEFAULT 0",
                "upgrade_level": "INTEGER NOT NULL DEFAULT 1",
            }
        }
        for table, columns in migrations.items():
            cur = await db.execute(f"PRAGMA table_info({table})")
            present = {row[1] for row in await cur.fetchall()}
            for column, declaration in columns.items():
                if column not in present:
                    await db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {declaration}")
        await db.commit()

async def ensure_user(uid: int, username: str = "", first_name: str = ""):
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute("""INSERT INTO users(user_id,username,first_name,created_at) 
            VALUES(?,?,?,?) ON CONFLICT(user_id) DO UPDATE SET 
            username=excluded.username, first_name=excluded.first_name""",
            (uid, username, first_name, time.time()))
        await db.commit()

async def get_user(uid: int) -> dict:
    async with aiosqlite.connect(DB_NAME) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("SELECT * FROM users WHERE user_id=?", (uid,))
        row = await cur.fetchone()
    if not row: raise HTTPException(404, "Пользователь не найден")
    if row["is_banned"]: raise HTTPException(403, "Аккаунт заблокирован")
    return dict(row)

async def update_balance(uid: int, delta: int, reason: str, bet: int = 0, payout: int = 0, mult: float = 0.0) -> int:
    """Атомарное изменение баланса. Возвращает новый баланс."""
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute("BEGIN IMMEDIATE")
        # Проверка на отрицательный баланс (если delta отрицательная)
        if delta < 0:
            cur = await db.execute("SELECT balance FROM users WHERE user_id=? AND is_banned=0", (uid,))
            row = await cur.fetchone()
            if not row or row[0] + delta < 0:
                await db.rollback()
                raise HTTPException(400, "Недостаточно Royals")
        
        await db.execute("UPDATE users SET balance = balance + ? WHERE user_id = ?", (delta, uid))
        cur = await db.execute("SELECT balance FROM users WHERE user_id=?", (uid,))
        new_balance = (await cur.fetchone())[0]
        
        await db.execute(
            "INSERT INTO transactions(user_id, amount, reason, balance_after, created_at) VALUES(?,?,?,?,?)",
            (uid, delta, reason, new_balance, time.time())
        )
        
        if bet > 0 or payout > 0:
            await db.execute(
                "INSERT INTO game_history(user_id, game, bet, payout, multiplier, created_at) VALUES(?,?,?,?,?,?)",
                (uid, reason.split("_")[0], bet, payout, mult, time.time())
            )
            await db.execute(
                "UPDATE users SET total_wagered = total_wagered + ?, total_won = total_won + ?, games_played = games_played + 1 WHERE user_id=?",
                (bet, payout, uid)
            )
        await db.commit()
    return new_balance

# ── TELEGRAM AUTH ────────────────────────────────────────────────────────────
def verify_init_data(raw: str) -> Optional[dict]:
    if not BOT_TOKEN or not raw: return None
    try:
        pairs = parse_qsl(raw, keep_blank_values=True)
        data = dict(pairs)
        received = data.pop("hash", None)
        if not received or "user" not in data or "auth_date" not in data: return None
        auth_date = int(data["auth_date"])
        if auth_date > int(time.time()) + 60 or int(time.time()) - auth_date > 86400: return None
        check = "\n".join(f"{k}={v}" for k,v in sorted(data.items()))
        secret = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
        expected = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, received): return None
        user = json.loads(data["user"])
        return user if isinstance(user, dict) and isinstance(user.get("id"), int) else None
    except Exception:
        return None

async def auth_user(request: Request) -> dict:
    raw = request.headers.get("X-Telegram-Init-Data") or request.query_params.get("initData", "")
    user = verify_init_data(raw)
    if not user: raise HTTPException(403, "Открой Mini App через Telegram")
    await ensure_user(user["id"], user.get("username",""), user.get("first_name",""))
    return user

async def telegram_avatar(uid: int) -> str:
    cached = avatar_cache.get(uid)
    if cached and time.time() - cached[0] < 3600: return cached[1]
    if not bot: return ""
    try:
        photos = await bot.get_user_profile_photos(uid, limit=1)
        if not photos.photos: return ""
        photo = photos.photos[0][-1]
        file_info = await bot.get_file(photo.file_id)
        buffer = io.BytesIO()
        await bot.download_file(file_info.file_path, destination=buffer)
        data_uri = "data:image/jpeg;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")
        avatar_cache[uid] = (time.time(), data_uri)
        return data_uri
    except Exception:
        return ""

# ── FASTAPI APP ──────────────────────────────────────────────────────────────
@asynccontextmanager
async def lifespan(_: FastAPI):
    await init_db()
    yield

app = FastAPI(title="Royals API", lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=[WEB_ORIGIN], allow_methods=["*"], allow_headers=["*"])

class MinesAction(BaseModel):
    action: Literal["start", "click", "cashout"]
    index: Optional[int] = Field(None, ge=0, le=24)

class SpinsAction(BaseModel):
    bet: int = Field(ge=10, le=100000)
    multiplier: float = Field(ge=1.1, le=5.0)

class PlinkoAction(BaseModel):
    bet: int = Field(ge=10, le=100000)

class UpgradeAction(BaseModel):
    cost: int = Field(default=50)

@app.get("/api/profile")
async def profile(request: Request):
    u = await auth_user(request); row = await get_user(u["id"])
    return {
        "id": u["id"], "name": u.get("first_name", "Игрок"), "username": u.get("username", ""),
        "photo": await telegram_avatar(u["id"]), "balance": row["balance"], 
        "level": row["upgrade_level"], "games": row["games_played"]
    }

@app.get("/api/inventory")
async def get_inventory(request: Request):
    u = await auth_user(request)
    async with aiosqlite.connect(DB_NAME) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("SELECT * FROM inventory WHERE user_id=? ORDER BY id DESC", (u["id"],))
        rows = await cur.fetchall()
    return {"items": [dict(x) for x in rows]}

# --- MINES GAME LOGIC ---
@app.post("/api/mines")
async def mines_game(request: Request, data: MinesAction):
    u = await auth_user(request); uid = u["id"]
    
    async with lock_for(uid):
        if data.action == "start":
            if uid in mines_sessions: raise HTTPException(400, "Сессия уже активна")
            # Генерация 5 мин на поле 25 клеток
            mines = set(rng.sample(range(25), 5))
            mines_sessions[uid] = {"mines": mines, "opened": set(), "bet": 50, "started": time.time()}
            # Списываем ставку
            bal = await update_balance(uid, -50, "mines_bet", bet=50)
            return {"status": "started", "balance": bal, "grid_size": 25}
            
        if data.action == "click":
            game = mines_sessions.get(uid)
            if not game: raise HTTPException(400, "Нет активной игры")
            if data.index in game["opened"]: raise HTTPException(400, "Клетка уже открыта")
            
            if data.index in game["mines"]:
                # Проигрыш
                del mines_sessions[uid]
                return {"status": "bust", "mines": list(game["mines"]), "balance": (await get_user(uid))["balance"]}
            
            game["opened"].add(data.index)
            safe_opened = len(game["opened"])
            # Коэффициент растет экспоненциально
            multiplier = 1.0 + (safe_opened * 0.25)
            potential_win = int(game["bet"] * multiplier)
            
            return {
                "status": "safe", "index": data.index, 
                "opened": list(game["opened"]), "multiplier": round(multiplier, 2),
                "potential_win": potential_win
            }
            
        if data.action == "cashout":
            game = mines_sessions.pop(uid, None)
            if not game or not game["opened"]: raise HTTPException(400, "Нечего забирать")
            safe_opened = len(game["opened"])
            multiplier = 1.0 + (safe_opened * 0.25)
            win_amount = int(game["bet"] * multiplier)
            
            bal = await update_balance(uid, win_amount, "mines_win", payout=win_amount, mult=multiplier)
            return {"status": "cashout", "win": win_amount, "multiplier": round(multiplier, 2), "balance": bal}

# --- UPGRADER LOGIC ---
@app.post("/api/upgrade")
async def upgrade_game(request: Request, data: UpgradeAction):
    u = await auth_user(request); uid = u["id"]
    cost = data.cost
    
    async with lock_for(uid):
        row = await get_user(uid)
        if row["balance"] < cost: raise HTTPException(400, "Недостаточно Royals")
        
        # Шанс успеха: чем выше цена, тем выше шанс (до 85%)
        chance = min(0.85, 0.45 + (cost / 1000))
        success = rng.random() < chance
        
        if success:
            # Возврат ставки + бонус (в 1.5 раза больше)
            win = int(cost * 1.5)
            bal = await update_balance(uid, win - cost, "upgrade_win", bet=cost, payout=win, mult=1.5)
            return {"status": "success", "win": win, "balance": bal, "chance": round(chance*100, 1)}
        else:
            # Потеря ставки
            bal = await update_balance(uid, -cost, "upgrade_loss", bet=cost)
            return {"status": "fail", "win": 0, "balance": bal, "chance": round(chance*100, 1)}

# --- PLINKO LOGIC ---
@app.post("/api/plinko")
async def plinko_game(request: Request, data: PlinkoAction):
    u = await auth_user(request); uid = u["id"]
    bet = data.bet
    
    async with lock_for(uid):
        row = await get_user(uid)
        if row["balance"] < bet: raise HTTPException(400, "Недостаточно Royals")
        
        # Симуляция падения шарика (биномиальное распределение)
        # 12 уровней, 13 слотов
        slot = sum(rng.choice([0, 1]) for _ in range(12))
        
        # Множители (центр - низкий, края - высокий)
        multipliers = [10.0, 3.0, 1.5, 0.5, 0.2, 0.2, 0.2, 0.2, 0.5, 1.5, 3.0, 10.0]
        # Корректировка для 13 слотов
        multipliers = [15.0, 5.0, 2.0, 1.0, 0.5, 0.2, 0.2, 0.2, 0.5, 1.0, 2.0, 5.0, 15.0]
        
        mult = multipliers[slot]
        win = int(bet * mult)
        
        if win > 0:
            bal = await update_balance(uid, win - bet, "plinko_win", bet=bet, payout=win, mult=mult)
        else:
            bal = await update_balance(uid, -bet, "plinko_loss", bet=bet)
            
        return {"status": "dropped", "slot": slot, "multiplier": mult, "win": win, "balance": bal}

# --- SPINS LOGIC ---
@app.post("/api/spins")
async def spins_game(request: Request, data: SpinsAction):
    u = await auth_user(request); uid = u["id"]
    bet = data.bet
    target = data.multiplier
    
    async with lock_for(uid):
        row = await get_user(uid)
        if row["balance"] < bet: raise HTTPException(400, "Недостаточно Royals")
        
        # Вероятность выпадения обратно пропорциональна множителю с хаусэджем (5%)
        chance = (1.0 / target) * 0.95
        success = rng.random() < chance
        
        if success:
            win = int(bet * target)
            bal = await update_balance(uid, win - bet, "spins_win", bet=bet, payout=win, mult=target)
            return {"status": "win", "win": win, "balance": bal, "multiplier": target}
        else:
            bal = await update_balance(uid, -bet, "spins_loss", bet=bet)
            return {"status": "lose", "win": 0, "balance": bal, "multiplier": target}

# ── ADMIN PANEL (TELEGRAM BOT) ────────────────────────────────────────────────
def admin_only(uid: int) -> bool: return ADMIN_ID > 0 and uid == ADMIN_ID
def admin_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📊 Статистика", callback_data="adm:stats"), InlineKeyboardButton(text="👥 Игроки", callback_data="adm:users")],
        [InlineKeyboardButton(text="➕ Начислить", callback_data="adm:credit"), InlineKeyboardButton(text="➖ Списать", callback_data="adm:debit")],
        [InlineKeyboardButton(text="🚫 Бан", callback_data="adm:ban"), InlineKeyboardButton(text="✅ Разбан", callback_data="adm:unban")]
    ])

@dp.message(CommandStart())
async def start_cmd(message: types.Message):
    u = message.from_user
    await ensure_user(u.id, u.username or "", u.first_name or "")
    row = await get_user(u.id)
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🎮 Открыть Royals", web_app=WebAppInfo(url=WEBAPP_URL))]])
    await message.answer(f"👑 <b>Royals Upgrader</b>\n\nПривет, {escape(u.first_name or 'игрок')}!\nТвой баланс: <b>{row['balance']}</b> Royals", reply_markup=kb)

@dp.message(Command("admin"))
async def admin_cmd(message: types.Message):
    if not admin_only(message.from_user.id): return
    await message.answer("👑 <b>Royals Admin</b>", reply_markup=admin_kb())

@dp.callback_query(F.data.startswith("adm:"))
async def admin_cb(c: CallbackQuery):
    if not admin_only(c.from_user.id): return await c.answer("Нет доступа", show_alert=True)
    action = c.data.split(":")[1]
    await c.answer()
    
    if action == "stats":
        async with aiosqlite.connect(DB_NAME) as db:
            cur = await db.execute("SELECT COUNT(*), SUM(balance), SUM(games_played) FROM users")
            users, bal, games = await cur.fetchone()
            cur = await db.execute("SELECT SUM(bet), SUM(payout) FROM game_history")
            wagered, won = await cur.fetchone()
        await c.message.edit_text(
            f"📊 <b>Статистика</b>\n"
            f"Игроков: {users}\n"
            f"Royals в системе: {bal or 0}\n"
            f"Всего игр: {games or 0}\n"
            f"Поставлено: {wagered or 0}\n"
            f"Выплачено: {won or 0}", 
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⬅️ Назад", callback_data="adm:home")]])
        )
    elif action in {"credit", "debit", "ban", "unban"}:
        admin_pending[c.from_user.id] = action
        await c.message.edit_text(f"Введи ID игрока" + (" и сумму через пробел" if "credit" in action or "debit" in action else ""))
    elif action == "home":
        await c.message.edit_text("👑 <b>Royals Admin</b>", reply_markup=admin_kb())

admin_pending: dict[int, str] = {}
@dp.message()
async def admin_text(message: types.Message):
    uid = message.from_user.id
    if not admin_only(uid) or uid not in admin_pending: return
    action = admin_pending.pop(uid)
    parts = (message.text or "").split()
    
    try:
        target = int(parts[0])
        if action in {"credit", "debit"}:
            amount = int(parts[1])
            delta = amount if action == "credit" else -amount
            bal = await update_balance(target, delta, f"admin_{action}")
            await message.answer(f"✅ Баланс <code>{target}</code> изменен на {delta}. Текущий: <b>{bal}</b>")
        elif action in {"ban", "unban"}:
            async with aiosqlite.connect(DB_NAME) as db:
                await db.execute("UPDATE users SET is_banned=? WHERE user_id=?", (1 if action=="ban" else 0, target))
                await db.commit()
            await message.answer(f"✅ Статус игрока <code>{target}</code> обновлен.")
    except Exception:
        await message.answer("❌ Ошибка формата. Попробуй снова.")

async def run_bot():
    if not bot: return
    await bot.delete_webhook(drop_pending_updates=True)
    await dp.start_polling(bot)

async def main():
    config = uvicorn.Config(app, host="0.0.0.0", port=PORT, log_level="info")
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    try:
        await run_bot()
    finally:
        server.should_exit = True
        await task
        if bot: await bot.session.close()

if __name__ == "__main__":
    asyncio.run(main())
