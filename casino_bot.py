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
from contextlib import asynccontextmanager

from aiogram import Bot, Dispatcher, types, F
from aiogram.filters import CommandStart, Command
from aiogram.types import (
    InlineKeyboardMarkup, InlineKeyboardButton, LabeledPrice, WebAppInfo,
    ReplyKeyboardMarkup, KeyboardButton, PreCheckoutQuery
)
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode

from fastapi import FastAPI, WebSocket, WebSocketDisconnect, Request, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
import uvicorn

# ─────────── CONFIG ───────────
BOT_TOKEN = "9244901048:AAHlHeGwCwBM-3WSH4y0ERLCd1vgc9ujAh4"
WEBAPP_URL = "https://haiaiajdjdhdhd-ctrl.github.io/webapp/"
DB_NAME = "gift_roulette.db"
PORT = int(os.environ.get("PORT", 8081))
MIN_BET = 10.0
STAR_TO_COIN = 200  # 1 Star = 200 монет

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher()

# ─────────── RTP ENGINE ───────────
class RTPEngine:
    def __init__(self):
        self.games = {
            "cases": {"wagered": 0.0, "returned": 0.0, "target": 75.0, "swing": 5.0, "direction": "up"},
            "mines": {"wagered": 0.0, "returned": 0.0, "target": 75.0, "swing": 5.0, "direction": "up"},
            "upgrade": {"wagered": 0.0, "returned": 0.0, "target": 75.0, "swing": 5.0, "direction": "up"},
            "crash": {"wagered": 0.0, "returned": 0.0, "target": 75.0, "swing": 5.0, "direction": "up"}
        }
    
    def update(self, game: str, wagered: float, returned: float):
        g = self.games.get(game)
        if not g: return
        g["wagered"] += wagered
        g["returned"] += returned
        
        if g["wagered"] > 0:
            real_rtp = (g["returned"] / g["wagered"]) * 100
            if real_rtp > g["target"] + g["swing"]:
                g["direction"] = "down"
            elif real_rtp < g["target"] - g["swing"]:
                g["direction"] = "up"

    def get_correction(self, game: str) -> dict:
        g = self.games.get(game, {"wagered": 1, "returned": 1, "target": 75, "direction": "up"})
        real_rtp = (g["returned"] / g["wagered"] * 100) if g["wagered"] > 0 else 75.0
        diff = real_rtp - g["target"]
        
        mult = 1.0
        if g["direction"] == "up":
            mult = max(0.5, min(1.5, 1.0 + (diff / 100.0)))
        else:
            mult = max(0.5, min(1.5, 1.0 - (diff / 100.0)))
            
        return {
            "case_ev_mult": mult,
            "mine_force_prob": 0.1 if g["direction"] == "down" else 0.0,
            "upgrade_mult": mult,
            "crash_bust_bonus": 0.15 if g["direction"] == "down" else 0.0
        }

rtp_engine = RTPEngine()

# ─────────── DB ───────────
async def init_db():
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute("""CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY, username TEXT, first_name TEXT,
            balance REAL DEFAULT 0.0, bonus_balance REAL DEFAULT 0.0,
            wins INTEGER DEFAULT 0, losses INTEGER DEFAULT 0,
            last_bonus REAL DEFAULT 0, created_at REAL DEFAULT 0,
            lang TEXT DEFAULT 'ru', is_banned INTEGER DEFAULT 0
        )""")
        await db.execute("""CREATE TABLE IF NOT EXISTS inventory (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER, item_name TEXT, item_price REAL,
            status TEXT DEFAULT 'inventory', -- inventory, sold
            created_at REAL DEFAULT 0
        )""")
        await db.execute("""CREATE TABLE IF NOT EXISTS game_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER,
            game_type TEXT, bet REAL, win_amount REAL,
            multiplier REAL, timestamp REAL
        )""")
        await db.commit()

async def get_user(user_id: int, username: str = "", first_name: str = ""):
    async with aiosqlite.connect(DB_NAME) as db:
        async with db.execute("SELECT balance, bonus_balance, wins, losses, last_bonus, lang FROM users WHERE user_id=?", (user_id,)) as cur:
            row = await cur.fetchone()
        if not row:
            await db.execute("INSERT INTO users (user_id, username, first_name, balance, created_at) VALUES (?, ?, ?, 0.0, ?)", (user_id, username, first_name, time.time()))
            await db.commit()
            return (0.0, 0.0, 0, 0, 0.0, 'ru')
        return row

async def update_balance(user_id: int, amount: float, is_bonus: bool = False):
    col = "bonus_balance" if is_bonus else "balance"
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute(f"UPDATE users SET {col} = {col} + ? WHERE user_id = ?", (amount, user_id))
        await db.commit()

async def log_stat(user_id: int, win: bool):
    async with aiosqlite.connect(DB_NAME) as db:
        col = "wins" if win else "losses"
        await db.execute(f"UPDATE users SET {col} = {col} + 1 WHERE user_id = ?", (user_id,))
        await db.commit()

async def add_inventory(user_id: int, name: str, price: float):
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute("INSERT INTO inventory (user_id, item_name, item_price, created_at) VALUES (?, ?, ?, ?)", (user_id, name, price, time.time()))
        await db.commit()

async def log_game(user_id: int, game_type: str, bet: float, win_amount: float, multiplier: float):
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute("INSERT INTO game_history (user_id, game_type, bet, win_amount, multiplier, timestamp) VALUES (?, ?, ?, ?, ?, ?)", (user_id, game_type, bet, win_amount, multiplier, time.time()))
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

# ─────────── FASTAPI APP ───────────
@asynccontextmanager
async def lifespan(app: FastAPI):
    await init_db()
    yield

app = FastAPI(lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])

# --- MODELS ---
class DiceRequest(BaseModel):
    bet: float
    chance: float

class MinesStart(BaseModel):
    bet: float
    mines: int

class MinesClick(BaseModel):
    index: int

class UpgradeStart(BaseModel):
    bet: float
    target_price: float

class InvoiceRequest(BaseModel):
    stars: int

class SellItem(BaseModel):
    item_id: int

# --- API ENDPOINTS ---

@app.get("/api/profile")
async def api_profile(request: Request):
    user = verify_tg_data(request.query_params.get("initData", ""))
    if not user: raise HTTPException(403, "Auth failed")
    uid = user["id"]
    bal, bonus, wins, losses, last_bonus, lang = await get_user(uid, user.get("username", ""), user.get("first_name", ""))
    
    async with aiosqlite.connect(DB_NAME) as db:
        async with db.execute("SELECT id, item_name, item_price FROM inventory WHERE user_id=? AND status='inventory'", (uid,)) as cur:
            inv = await cur.fetchall()
            
    return {
        "id": uid, "name": user.get("first_name", "Игрок"), "balance": bal, "bonus_balance": bonus,
        "wins": wins, "losses": losses, "last_bonus": last_bonus, "lang": lang,
        "photo": user.get("photo_url", ""),
        "inventory": [{"id": i[0], "name": i[1], "price": i[2]} for i in inv]
    }

@app.post("/api/bonus")
async def api_bonus(request: Request):
    user = verify_tg_data(request.query_params.get("initData", ""))
    if not user: raise HTTPException(403)
    uid = user["id"]
    _, _, _, _, last, _ = await get_user(uid)
    if time.time() - last < 86400: raise HTTPException(400, "Not ready")
    
    amount = random.randint(500, 1500)
    await update_balance(uid, amount)
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute("UPDATE users SET last_bonus = ? WHERE user_id = ?", (time.time(), uid))
        await db.commit()
    return {"amount": amount, "balance": (await get_user(uid))[0]}

@app.post("/api/play_dice")
async def api_play_dice(request: Request, data: DiceRequest):
    user = verify_tg_data(request.query_params.get("initData", ""))
    if not user: raise HTTPException(403)
    uid = user["id"]
    bal = (await get_user(uid))[0]
    
    if data.bet < MIN_BET or bal < data.bet: raise HTTPException(400, "Мало средств")
    if not (10 <= data.chance <= 90): raise HTTPException(400, "Неверный шанс")
    
    await update_balance(uid, -data.bet)
    corr = rtp_engine.get_correction("cases")
    adjusted_chance = min(95, max(5, data.chance * corr["case_ev_mult"]))
    
    win = random.random() * 100 < adjusted_chance
    mult = (100 / data.chance) * 0.975
    win_amt = data.bet * mult if win else 0.0
    
    if win: await update_balance(uid, win_amt)
    await log_stat(uid, win)
    await log_game(uid, "dice", data.bet, win_amt, mult if win else 0)
    rtp_engine.update("cases", data.bet, win_amt)
    
    return {"win": win, "win_amt": win_amt, "balance": (await get_user(uid))[0]}

# --- MINES ---
active_mines = {}

@app.post("/api/start_mines")
async def api_start_mines(request: Request, data: MinesStart):
    user = verify_tg_data(request.query_params.get("initData", ""))
    if not user: raise HTTPException(403)
    uid = user["id"]
    bal = (await get_user(uid))[0]
    if data.bet < MIN_BET or bal < data.bet: raise HTTPException(400, "Мало средств")
    
    await update_balance(uid, -data.bet)
    mines = random.sample(range(9), data.mines)
    active_mines[uid] = {"bet": data.bet, "mines": mines, "opened": [], "mine_count": data.mines}
    return {"balance": (await get_user(uid))[0]}

@app.post("/api/click_mine")
async def api_click_mine(request: Request, data: MinesClick):
    user = verify_tg_data(request.query_params.get("initData", ""))
    if not user: raise HTTPException(403)
    uid = user["id"]
    if uid not in active_mines: raise HTTPException(400, "Нет игры")
    
    g = active_mines[uid]
    if data.index in g["opened"]: raise HTTPException(400, "Уже открыто")
    
    corr = rtp_engine.get_correction("mines")
    # Принудительный подрыв (RTP)
    if random.random() < corr["mine_force_prob"] and len(g["opened"]) > 2:
        g["mines"].append(data.index) # Делаем мину
    
    if data.index in g["mines"]:
        del active_mines[uid]
        await log_stat(uid, False)
        return {"is_mine": True, "mines": g["mines"], "balance": (await get_user(uid))[0]}
        
    g["opened"].append(data.index)
    safe_total = 9 - g["mine_count"]
    comb = 1.0
    for i in range(len(g["opened"])): comb *= (safe_total - i) / (9 - i)
    mult = (1.0 / comb) * 0.97
    
    if len(g["opened"]) == safe_total:
        win = g["bet"] * mult
        await update_balance(uid, win)
        await log_stat(uid, True)
        await log_game(uid, "mines", g["bet"], win, mult)
        rtp_engine.update("mines", g["bet"], win)
        del active_mines[uid]
        return {"is_mine": False, "mult": mult, "win": win, "balance": (await get_user(uid))[0], "end": True}
        
    return {"is_mine": False, "mult": mult}

@app.post("/api/cashout_mines")
async def api_cashout_mines(request: Request):
    user = verify_tg_data(request.query_params.get("initData", ""))
    if not user: raise HTTPException(403)
    uid = user["id"]
    if uid not in active_mines or not active_mines[uid]["opened"]: raise HTTPException(400, "Нет игры")
    
    g = active_mines[uid]
    safe_total = 9 - g["mine_count"]
    comb = 1.0
    for i in range(len(g["opened"])): comb *= (safe_total - i) / (9 - i)
    mult = (1.0 / comb) * 0.97
    
    win = g["bet"] * mult
    await update_balance(uid, win)
    await log_stat(uid, True)
    await log_game(uid, "mines", g["bet"], win, mult)
    rtp_engine.update("mines", g["bet"], win)
    del active_mines[uid]
    return {"win": win, "balance": (await get_user(uid))[0]}

# --- UPGRADE ---
@app.post("/api/upgrade")
async def api_upgrade(request: Request, data: UpgradeStart):
    user = verify_tg_data(request.query_params.get("initData", ""))
    if not user: raise HTTPException(403)
    uid = user["id"]
    bal = (await get_user(uid))[0]
    if data.bet < MIN_BET or bal < data.bet: raise HTTPException(400, "Мало средств")
    
    await update_balance(uid, -data.bet)
    corr = rtp_engine.get_correction("upgrade")
    
    # Шанс = (ставка / цена цели) * множитель
    raw_chance = (data.bet / data.target_price) * 100
    chance = min(90, max(1, raw_chance * corr["upgrade_mult"]))
    
    win = random.random() * 100 < chance
    win_amt = data.target_price if win else 0.0
    
    if win:
        await update_balance(uid, win_amt)
        await add_inventory(uid, f"Предмет за {data.target_price}", data.target_price)
        await log_stat(uid, True)
    else:
        await log_stat(uid, False)
        
    await log_game(uid, "upgrade", data.bet, win_amt, 0)
    rtp_engine.update("upgrade", data.bet, win_amt)
    
    return {"win": win, "win_amt": win_amt, "balance": (await get_user(uid))[0]}

# --- CASES ---
@app.post("/api/open_case")
async def api_open_case(request: Request, data: dict):
    user = verify_tg_data(request.query_params.get("initData", ""))
    if not user: raise HTTPException(403)
    uid = user["id"]
    price = data.get("price", 100)
    bal = (await get_user(uid))[0]
    if bal < price: raise HTTPException(400, "Мало средств")
    
    await update_balance(uid, -price)
    corr = rtp_engine.get_correction("cases")
    
    # Простая генерация предмета (в реальности нужен список призов)
    prizes = [
        {"name": "Обычный", "price": price * 0.5, "chance": 50 * corr["case_ev_mult"]},
        {"name": "Редкий", "price": price * 1.5, "chance": 30 * corr["case_ev_mult"]},
        {"name": "Эпик", "price": price * 4.0, "chance": 15 * corr["case_ev_mult"]},
        {"name": "Легенда", "price": price * 10.0, "chance": 5 * corr["case_ev_mult"]}
    ]
    
    total_chance = sum(p["chance"] for p in prizes)
    r = random.random() * total_chance
    acc = 0
    won = prizes[0]
    for p in prizes:
        acc += p["chance"]
        if r <= acc:
            won = p
            break
            
    await update_balance(uid, won["price"])
    await add_inventory(uid, won["name"], won["price"])
    await log_game(uid, "cases", price, won["price"], 0)
    rtp_engine.update("cases", price, won["price"])
    
    return {"item": won, "balance": (await get_user(uid))[0]}

# --- INVENTORY ---
@app.post("/api/sell_item")
async def api_sell_item(request: Request, data: SellItem):
    user = verify_tg_data(request.query_params.get("initData", ""))
    if not user: raise HTTPException(403)
    uid = user["id"]
    
    async with aiosqlite.connect(DB_NAME) as db:
        async with db.execute("SELECT item_price FROM inventory WHERE id=? AND user_id=? AND status='inventory'", (data.item_id, uid)) as cur:
            row = await cur.fetchone()
        if not row: raise HTTPException(400, "Предмет не найден")
        
        price = row[0]
        await db.execute("UPDATE inventory SET status='sold' WHERE id=?", (data.item_id,))
        await db.commit()
        
    await update_balance(uid, price)
    return {"balance": (await get_user(uid))[0]}

# --- INVOICE (STARS) ---
@app.post("/api/invoice")
async def api_create_invoice(request: Request, data: InvoiceRequest):
    user = verify_tg_data(request.query_params.get("initData", ""))
    if not user: raise HTTPException(403)
    
    if data.stars < 1 or data.stars > 1000: raise HTTPException(400, "От 1 до 1000 Stars")
    amount = data.stars * STAR_TO_COIN
    
    try:
        await bot.send_invoice(
            chat_id=user["id"], title=f"{amount} монет", description=f"Пополнение на {amount}",
            payload=f"donate_{amount}", provider_token="", currency="XTR",
            prices=[LabeledPrice(label="Stars", amount=data.stars)]
        )
        return {"ok": True}
    except Exception as e:
        raise HTTPException(500, str(e))

# ─────────── WEBSOCKET CRASH ───────────
active_crash_players = {}
crash_state = {"phase": "waiting", "mult": 1.0, "crash_at": 0, "time_left": 5}

@app.websocket("/ws/crash")
async def websocket_crash(websocket: WebSocket):
    await websocket.accept()
    try:
        while True:
            data = await websocket.receive_json()
            action = data.get("action")
            
            if action == "bet":
                init_data = data.get("initData", "")
                user = verify_tg_data(init_data)
                if not user: continue
                
                bet = float(data.get("bet", 0))
                uid = user["id"]
                bal = (await get_user(uid))[0]
                
                if crash_state["phase"] == "waiting" and bet >= MIN_BET and bal >= bet:
                    await update_balance(uid, -bet)
                    active_crash_players[uid] = {"bet": bet, "cashed_out": False, "mult": 1.0}
                    await websocket.send_json({"type": "bet_ok", "balance": (await get_user(uid))[0]})
                    
            elif action == "cashout":
                uid = verify_tg_data(data.get("initData", ""))["id"]
                if uid in active_crash_players and not active_crash_players[uid]["cashed_out"]:
                    p = active_crash_players[uid]
                    p["cashed_out"] = True
                    win = p["bet"] * crash_state["mult"]
                    await update_balance(uid, win)
                    await log_game(uid, "crash", p["bet"], win, crash_state["mult"])
                    rtp_engine.update("crash", p["bet"], win)
                    await websocket.send_json({"type": "cashout_ok", "win": win, "balance": (await get_user(uid))[0]})
                    
    except WebSocketDisconnect:
        pass

# Фоновая задача для краша
async def crash_loop():
    while True:
        # Ожидание
        crash_state["phase"] = "waiting"
        crash_state["mult"] = 1.0
        crash_state["time_left"] = 5
        active_crash_players.clear()
        await asyncio.sleep(5)
        
        # Игра
        crash_state["phase"] = "running"
        corr = rtp_engine.get_correction("crash")
        
        # Генерация точки краша с бонусом RTP
        base_crash = max(1.01, 0.97 / (1 - random.random()))
        if random.random() < corr["crash_bust_bonus"]:
            base_crash = 1.0 # Мгновенный краш
            
        crash_state["crash_at"] = min(base_crash, 50.0)
        
        while crash_state["mult"] < crash_state["crash_at"]:
            crash_state["mult"] += 0.01 * crash_state["mult"]
            await asyncio.sleep(0.1)
            
        crash_state["phase"] = "crashed"
        crash_state["mult"] = crash_state["crash_at"]
        await asyncio.sleep(3)

# ─────────── TELEGRAM BOT ───────────
@dp.message(CommandStart())
async def cmd_start(message: types.Message):
    await get_user(message.from_user.id, message.from_user.username or "", message.from_user.first_name or "")
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🎮 Открыть Gift Roulette", web_app=WebAppInfo(url=WEBAPP_URL))]])
    await message.answer("👑 <b>Gift Roulette</b>\n\nИграй на виртуальные монеты и собирай коллекцию подарков.\nЭто не казино, вывода нет.", reply_markup=kb)

@dp.message(Command("admin"))
async def admin_panel(message: types.Message):
    if message.from_user.id != 5784283526: return
    await message.answer(f"📊 <b>RTP Stats:</b>\n{json.dumps(rtp_engine.games, indent=2)}")

@dp.pre_checkout_query()
async def pre_checkout(q: PreCheckoutQuery):
    await bot.answer_pre_checkout_query(q.id, ok=True)

@dp.message(F.successful_payment)
async def on_pay(message: types.Message):
    amount = int(message.successful_payment.invoice_payload.split("_")[1])
    await update_balance(message.from_user.id, amount)
    await message.answer(f"✅ Баланс пополнен на {amount} ★")

# ─────────── MAIN ───────────
async def main():
    # Запуск фоновой задачи для Краша
    asyncio.create_task(crash_loop())
    
    # Запуск FastAPI в фоне
    config = uvicorn.Config(app, host="0.0.0.0", port=PORT, log_level="info")
    server = uvicorn.Server(config)
    asyncio.create_task(server.serve())
    
    # Запуск бота
    await bot.delete_webhook(drop_pending_updates=True)
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
