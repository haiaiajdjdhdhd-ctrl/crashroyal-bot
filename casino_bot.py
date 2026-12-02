# ═══════════════════════════════════════════════════════════════════════════════
# CRASHROYAL: ЧАСТЬ 1 - ЯДРО, БАЗА ДАННЫХ, RTP, API ПРОФИЛЯ
# ═══════════════════════════════════════════════════════════════════════════════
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
from typing import Optional, List, Dict, Any, Tuple

from aiogram import Bot, Dispatcher, types, F
from aiogram.filters import CommandStart, Command
from aiogram.types import (
    InlineKeyboardMarkup, InlineKeyboardButton, LabeledPrice, WebAppInfo,
    ReplyKeyboardMarkup, KeyboardButton, PreCheckoutQuery, CallbackQuery
)
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode

from fastapi import FastAPI, Request, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
import uvicorn

# ─────────── КОНФИГУРАЦИЯ ───────────
BOT_TOKEN = "9244901048:AAHlHeGwCwBM-3WSH4y0ERLCd1vgc9ujAh4"
ADMIN_ID = 5784283526
WEBAPP_URL = "https://haiaiajdjdhdhd-ctrl.github.io/webapp/"
DB_NAME = "crashroyal.db"
PORT = int(os.environ.get("PORT", 8081))

# Игровые константы
MIN_BET = 10.0
MAX_BET = 1_000_000.0
BONUS_CD = 86400
BONUS_MIN = 500
BONUS_MAX = 1500
STAR_TO_COIN = 200
REFERRAL_REWARD = 5000

# Настройка логирования
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    handlers=[
        logging.StreamHandler()
    ]
)
logger = logging.getLogger("CrashRoyal")

# Инициализация бота и диспетчера
bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher()

# ═══════════════════════════════════════════════════════════════════════════════
# БЛОК: RTP-ДВИЖОК (Управление маржой казино)
# ═══════════════════════════════════════════════════════════════════════════════
class RTPEngine:
    """
    Движок, который следит за тем, сколько денег игроки ставят и сколько выводят.
    Если игроки выигрывают слишком много (реальный RTP > целевого), движок 
    переключается в фазу "down" и начинает подкручивать шансы в пользу казино.
    Если проигрывают слишком много - переключается в "up" и дает им выиграть.
    """
    def __init__(self):
        # Статистика по каждой игре
        self.games: Dict[str, Dict[str, Any]] = {
            "mines": {
                "wagered": 0.0,
                "returned": 0.0,
                "target": 75.0,
                "swing": 5.0,
                "direction": "up"
            },
            "upgrade": {
                "wagered": 0.0,
                "returned": 0.0,
                "target": 75.0,
                "swing": 5.0,
                "direction": "up"
            },
            "dice": {
                "wagered": 0.0,
                "returned": 0.0,
                "target": 75.0,
                "swing": 5.0,
                "direction": "up"
            },
            "crash": {
                "wagered": 0.0,
                "returned": 0.0,
                "target": 75.0,
                "swing": 5.0,
                "direction": "up"
            },
            "cases": {
                "wagered": 0.0,
                "returned": 0.0,
                "target": 75.0,
                "swing": 5.0,
                "direction": "up"
            }
        }
    
    def update(self, game: str, wagered: float, returned: float):
        """Обновляет статистику после каждой игры и переключает фазу."""
        g = self.games.get(game)
        if not g:
            return
            
        g["wagered"] += wagered
        g["returned"] += returned
        
        if g["wagered"] > 0:
            real_rtp = (g["returned"] / g["wagered"]) * 100
            
            # Если реальный RTP вышел за верхнюю границу - переключаем вниз
            if real_rtp > g["target"] + g["swing"]:
                g["direction"] = "down"
                logger.info(f"RTP {game}: переключение в фазу DOWN (реальный {real_rtp:.1f}%)")
            
            # Если реальный RTP упал ниже нижней границы - переключаем вверх
            elif real_rtp < g["target"] - g["swing"]:
                g["direction"] = "up"
                logger.info(f"RTP {game}: переключение в фазу UP (реальный {real_rtp:.1f}%)")

    def get_correction(self, game: str) -> Dict[str, float]:
        """
        Возвращает коэффициенты коррекции для конкретной игры.
        Эти коэффициенты используются в математике игр для подкрутки шансов.
        """
        g = self.games.get(game)
        if not g:
            return {
                "case_ev_mult": 1.0,
                "mine_force_prob": 0.0,
                "upgrade_mult": 1.0,
                "crash_bust_bonus": 0.0
            }
            
        real_rtp = (g["returned"] / g["wagered"] * 100) if g["wagered"] > 0 else 75.0
        diff = real_rtp - g["target"]
        
        mult = 1.0
        if g["direction"] == "up":
            # Щедрая фаза: даем игрокам больше шансов
            mult = max(0.5, min(1.5, 1.0 + (diff / 100.0)))
        else:
            # Фаза экстракции: забираем свое
            mult = max(0.5, min(1.5, 1.0 - (diff / 100.0)))
            
        return {
            "case_ev_mult": mult,
            "mine_force_prob": 0.1 if g["direction"] == "down" else 0.0,
            "upgrade_mult": mult,
            "crash_bust_bonus": 0.15 if g["direction"] == "down" else 0.0
        }
    
    def get_stats(self) -> Dict[str, Any]:
        """Возвращает полную статистику для админ-панели."""
        stats = {}
        for game, data in self.games.items():
            if data["wagered"] > 0:
                real_rtp = (data["returned"] / data["wagered"]) * 100
            else:
                real_rtp = 0.0
            stats[game] = {
                "wagered": round(data["wagered"], 2),
                "returned": round(data["returned"], 2),
                "real_rtp": round(real_rtp, 2),
                "target": data["target"],
                "direction": data["direction"]
            }
        return stats

# Глобальный экземпляр RTP-движка
rtp_engine = RTPEngine()

# ═══════════════════════════════════════════════════════════════════════════════
# БЛОК: РАБОТА С БАЗОЙ ДАННЫХ (SQLite + aiosqlite)
# ═══════════════════════════════════════════════════════════════════════════════

async def init_db():
    """
    Создает все необходимые таблицы при первом запуске.
    Безопасно вызывать повторно - используется IF NOT EXISTS.
    """
    async with aiosqlite.connect(DB_NAME) as db:
        # Таблица пользователей
        await db.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                first_name TEXT,
                balance REAL DEFAULT 0.0,
                bonus_balance REAL DEFAULT 0.0,
                wins INTEGER DEFAULT 0,
                losses INTEGER DEFAULT 0,
                last_bonus REAL DEFAULT 0,
                created_at REAL DEFAULT 0,
                lang TEXT DEFAULT 'ru',
                is_banned INTEGER DEFAULT 0,
                referral_id INTEGER DEFAULT NULL,
                total_wagered REAL DEFAULT 0.0
            )
        """)
        
        # Таблица инвентаря
        await db.execute("""
            CREATE TABLE IF NOT EXISTS inventory (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                item_name TEXT,
                item_price REAL,
                status TEXT DEFAULT 'inventory',
                created_at REAL DEFAULT 0
            )
        """)
        
        # Таблица выполненных заданий
        await db.execute("""
            CREATE TABLE IF NOT EXISTS tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                task_id TEXT,
                completed_at REAL DEFAULT 0
            )
        """)
        
        # Таблица истории игр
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
        
        # Таблица транзакций
        await db.execute("""
            CREATE TABLE IF NOT EXISTS transactions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                amount REAL,
                tx_type TEXT,
                timestamp REAL
            )
        """)
        
        await db.commit()
        logger.info("✅ База данных успешно инициализирована")

async def get_user(user_id: int, username: str = "", first_name: str = "") -> Tuple:
    """
    Получает пользователя из БД. Если его нет - создает нового.
    Возвращает кортеж: (balance, wins, losses, last_bonus, lang, is_banned)
    """
    async with aiosqlite.connect(DB_NAME) as db:
        async with db.execute(
            "SELECT balance, wins, losses, last_bonus, lang, is_banned FROM users WHERE user_id=?",
            (user_id,)
        ) as cur:
            row = await cur.fetchone()
            
        if not row:
            # Создаем нового пользователя с нулевым балансом
            await db.execute(
                "INSERT INTO users (user_id, username, first_name, balance, created_at) VALUES (?, ?, ?, 0.0, ?)",
                (user_id, username, first_name, time.time())
            )
            await db.commit()
            logger.info(f"Новый пользователь: {user_id} ({first_name})")
            return (0.0, 0, 0, 0.0, 'ru', 0)
            
        return row

async def update_balance(user_id: int, amount: float):
    """Изменяет баланс пользователя на указанную сумму."""
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute(
            "UPDATE users SET balance = balance + ? WHERE user_id = ?",
            (amount, user_id)
        )
        await db.commit()

async def log_stat(user_id: int, win: bool):
    """Записывает победу или поражение в статистику."""
    async with aiosqlite.connect(DB_NAME) as db:
        col = "wins" if win else "losses"
        await db.execute(
            f"UPDATE users SET {col} = {col} + 1 WHERE user_id = ?",
            (user_id,)
        )
        await db.commit()

async def add_inventory(user_id: int, name: str, price: float):
    """Добавляет предмет в инвентарь пользователя."""
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute(
            "INSERT INTO inventory (user_id, item_name, item_price, created_at) VALUES (?, ?, ?, ?)",
            (user_id, name, price, time.time())
        )
        await db.commit()

async def log_game(user_id: int, game_type: str, bet: float, win_amount: float, multiplier: float):
    """Записывает игру в историю."""
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute(
            "INSERT INTO game_history (user_id, game_type, bet, win_amount, multiplier, timestamp) VALUES (?, ?, ?, ?, ?, ?)",
            (user_id, game_type, bet, win_amount, multiplier, time.time())
        )
        await db.commit()

async def log_transaction(user_id: int, amount: float, tx_type: str):
    """Записывает транзакцию в историю."""
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute(
            "INSERT INTO transactions (user_id, amount, tx_type, timestamp) VALUES (?, ?, ?, ?)",
            (user_id, amount, tx_type, time.time())
        )
        await db.commit()

# ═══════════════════════════════════════════════════════════════════════════════
# БЛОК: АУТЕНТИФИКАЦИЯ TELEGRAM WEBAPP
# ═══════════════════════════════════════════════════════════════════════════════

def verify_tg_data(init_data: str) -> Optional[dict]:
    """
    Проверяет подпись initData от Telegram WebApp.
    Возвращает данные пользователя, если подпись верна, иначе None.
    """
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

# ═══════════════════════════════════════════════════════════════════════════════
# БЛОК: FASTAPI ПРИЛОЖЕНИЕ И МОДЕЛИ
# ═══════════════════════════════════════════════════════════════════════════════

@asynccontextmanager
async def lifespan(app: FastAPI):
    """Инициализация БД при старте FastAPI."""
    await init_db()
    yield
    logger.info("FastAPI stopped")

app = FastAPI(lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"]
)

# Модели запросов (Pydantic)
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

# ═══════════════════════════════════════════════════════════════════════════════
# ЭНДПОИНТ: ПРОФИЛЬ
# ═══════════════════════════════════════════════════════════════════════════════

@app.get("/api/profile")
async def api_profile(request: Request):
    """
    Возвращает данные профиля пользователя.
    Включает: баланс, статистику, инвентарь, язык.
    """
    user = verify_tg_data(request.query_params.get("initData", ""))
    if not user:
        raise HTTPException(403, "Authentication failed")
        
    uid = user["id"]
    bal, wins, losses, last, lang, banned = await get_user(
        uid, user.get("username", ""), user.get("first_name", "")
    )
    
    if banned:
        raise HTTPException(403, "User is banned")
    
    # Получаем инвентарь
    async with aiosqlite.connect(DB_NAME) as db:
        async with db.execute(
            "SELECT id, item_name, item_price FROM inventory WHERE user_id=? AND status='inventory'",
            (uid,)
        ) as cur:
            inv = await cur.fetchall()
            
    return {
        "id": uid,
        "name": user.get("first_name", "Игрок"),
        "balance": bal,
        "wins": wins,
        "losses": losses,
        "last_bonus": last,
        "lang": lang,
        "photo": user.get("photo_url", ""),
        "inventory": [{"id": i[0], "name": i[1], "price": i[2]} for i in inv]
    }

# ═══════════════════════════════════════════════════════════════════════════════
# КОНЕЦ ЧАСТИ 1
# ═══════════════════════════════════════════════════════════════════════════════
# В следующей части: Эндпоинты для Бонуса, Dice, Mines, Upgrade, Sell Item, Invoice
# и Telegram Бот (команды /start, /adminpanel, обработка платежей)
# ═══════════════════════════════════════════════════════════════════════════════
# ═══════════════════════════════════════════════════════════════════════════════
# CRASHROYAL: ЧАСТЬ 2 - ИГРОВАЯ ЛОГИКА, БОНУСЫ, ИНВОЙСЫ И БОТ
# ═══════════════════════════════════════════════════════════════════════════════

# ═══════════════════════════════════════════════════════════════════════════════
# ЭНДПОИНТ: БОНУС
# ═══════════════════════════════════════════════════════════════════════════════

@app.post("/api/bonus")
async def api_bonus(request: Request):
    """
    Выдает ежедневный бонус.
    Проверяет кулдаун 24 часа, начисляет случайную сумму от BONUS_MIN до BONUS_MAX.
    """
    user = verify_tg_data(request.query_params.get("initData", ""))
    if not user:
        raise HTTPException(403, "Auth failed")
        
    uid = user["id"]
    bal, wins, losses, last, lang, banned = await get_user(uid)
    
    if banned:
        raise HTTPException(403, "Banned")
        
    if time.time() - last < BONUS_CD:
        raise HTTPException(400, "Бонус еще не готов")
    
    # Генерируем случайную сумму
    amount = random.randint(BONUS_MIN, BONUS_MAX)
    await update_balance(uid, amount)
    
    # Обновляем время последнего бонуса
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute("UPDATE users SET last_bonus = ? WHERE user_id = ?", (time.time(), uid))
        await db.commit()
        
    await log_transaction(uid, amount, "bonus")
    new_bal = (await get_user(uid))[0]
    
    logger.info(f"Бонус выдан юзеру {uid}: +{amount} ★")
    return {"amount": amount, "balance": new_bal}

# ═══════════════════════════════════════════════════════════════════════════════
# ЭНДПОИНТ: DICE (Кости/Колесо)
# ═══════════════════════════════════════════════════════════════════════════════

@app.post("/api/play_dice")
async def api_play_dice(request: Request, data: DiceRequest):
    """
    Игра Dice. Игрок выбирает шанс победы (10-90%).
    Чем ниже шанс - тем выше множитель.
    Использует RTP-коррекцию для подкрутки шансов.
    """
    user = verify_tg_data(request.query_params.get("initData", ""))
    if not user:
        raise HTTPException(403, "Auth failed")
        
    uid = user["id"]
    bal, wins, losses, last, lang, banned = await get_user(uid)
    
    if banned:
        raise HTTPException(403, "Banned")
    if data.bet < MIN_BET or data.bet > MAX_BET:
        raise HTTPException(400, f"Ставка должна быть от {MIN_BET} до {MAX_BET}")
    if bal < data.bet:
        raise HTTPException(400, "Недостаточно средств")
    if not (10 <= data.chance <= 90):
        raise HTTPException(400, "Шанс должен быть от 10 до 90%")
    
    # Списываем ставку
    await update_balance(uid, -data.bet)
    
    # Получаем коррекцию от RTP-движка
    corr = rtp_engine.get_correction("dice")
    
    # Корректируем шанс (RTP влияет на вероятность)
    adjusted_chance = min(95, max(5, data.chance * corr["case_ev_mult"]))
    
    # Определяем победу
    win = random.random() * 100 < adjusted_chance
    mult = (100 / data.chance) * 0.975 # Комиссия 2.5%
    win_amt = data.bet * mult if win else 0.0
    
    if win:
        await update_balance(uid, win_amt)
        await log_stat(uid, True)
    else:
        await log_stat(uid, False)
        
    await log_game(uid, "dice", data.bet, win_amt, mult if win else 0)
    rtp_engine.update("dice", data.bet, win_amt)
    
    return {
        "win": win, 
        "win_amt": win_amt, 
        "balance": (await get_user(uid))[0]
    }

# ═══════════════════════════════════════════════════════════════════════════════
# ЭНДПОИНТ: MINES (Сапер)
# ═══════════════════════════════════════════════════════════════════════════════

# Хранилище активных игр в памяти
active_mines: Dict[int, Dict[str, Any]] = {}

@app.post("/api/start_mines")
async def api_start_mines(request: Request, data: MinesStart):
    """
    Начинает игру Mines.
    Генерирует позиции мин, списывает ставку.
    """
    user = verify_tg_data(request.query_params.get("initData", ""))
    if not user:
        raise HTTPException(403, "Auth failed")
        
    uid = user["id"]
    bal, wins, losses, last, lang, banned = await get_user(uid)
    
    if banned:
        raise HTTPException(403, "Banned")
    if data.bet < MIN_BET or data.bet > MAX_BET:
        raise HTTPException(400, "Неверная ставка")
    if bal < data.bet:
        raise HTTPException(400, "Недостаточно средств")
    if data.mines < 1 or data.mines > 24:
        raise HTTPException(400, "Количество мин от 1 до 24")
    
    # Списываем ставку
    await update_balance(uid, -data.bet)
    
    # Генерируем мины
    mines = random.sample(range(25), data.mines)
    active_mines[uid] = {
        "bet": data.bet, 
        "mines": mines, 
        "opened": [], 
        "mine_count": data.mines
    }
    
    return {"balance": (await get_user(uid))[0]}

@app.post("/api/click_mine")
async def api_click_mine(request: Request, data: MinesClick):
    """
    Обрабатывает клик по клетке.
    Проверяет, не мина ли там.
    Если безопасно - увеличивает множитель.
    """
    user = verify_tg_data(request.query_params.get("initData", ""))
    if not user:
        raise HTTPException(403, "Auth failed")
        
    uid = user["id"]
    if uid not in active_mines:
        raise HTTPException(400, "Нет активной игры")
        
    g = active_mines[uid]
    
    if data.index in g["opened"]:
        raise HTTPException(400, "Эта клетка уже открыта")
        
    # RTP-коррекция (принудительный подрыв)
    corr = rtp_engine.get_correction("mines")
    if random.random() < corr["mine_force_prob"] and len(g["opened"]) > 2:
        # Подкидываем мину, если RTP требует
        if data.index not in g["mines"]:
            g["mines"].append(data.index)
    
    # Проверка на мину
    if data.index in g["mines"]:
        del active_mines[uid]
        await log_stat(uid, False)
        await log_game(uid, "mines", g["bet"], 0, 0)
        return {
            "is_mine": True, 
            "mines": g["mines"], 
            "balance": (await get_user(uid))[0]
        }
        
    # Безопасная клетка
    g["opened"].append(data.index)
    safe_total = 25 - g["mine_count"]
    
    # Расчет множителя (комбинаторика)
    comb = 1.0
    for i in range(len(g["opened"])):
        comb *= (safe_total - i) / (25 - i)
    mult = (1.0 / comb) * 0.97 # Комиссия 3%
    
    # Если открыли все безопасные клетки - автоматическая победа
    if len(g["opened"]) == safe_total:
        win = g["bet"] * mult
        await update_balance(uid, win)
        await log_stat(uid, True)
        await log_game(uid, "mines", g["bet"], win, mult)
        rtp_engine.update("mines", g["bet"], win)
        del active_mines[uid]
        return {
            "is_mine": False, 
            "mult": mult, 
            "win": win, 
            "balance": (await get_user(uid))[0], 
            "end": True
        }
        
    return {"is_mine": False, "mult": mult}

@app.post("/api/cashout_mines")
async def api_cashout_mines(request: Request):
    """
    Забирает текущий выигрыш в Mines.
    """
    user = verify_tg_data(request.query_params.get("initData", ""))
    if not user:
        raise HTTPException(403, "Auth failed")
        
    uid = user["id"]
    if uid not in active_mines or not active_mines[uid]["opened"]:
        raise HTTPException(400, "Нет игры для кэшаута")
        
    g = active_mines[uid]
    safe_total = 25 - g["mine_count"]
    
    # Расчет множителя
    comb = 1.0
    for i in range(len(g["opened"])):
        comb *= (safe_total - i) / (25 - i)
    mult = (1.0 / comb) * 0.97
    
    win = g["bet"] * mult
    await update_balance(uid, win)
    await log_stat(uid, True)
    await log_game(uid, "mines", g["bet"], win, mult)
    rtp_engine.update("mines", g["bet"], win)
    del active_mines[uid]
    
    return {"win": win, "balance": (await get_user(uid))[0]}

# ═══════════════════════════════════════════════════════════════════════════════
# ЭНДПОИНТ: UPGRADE (Апгрейд предмета)
# ═══════════════════════════════════════════════════════════════════════════════

@app.post("/api/upgrade")
async def api_upgrade(request: Request, data: UpgradeStart):
    """
    Апгрейд предмета. Игрок ставит ставку и пытается получить предмет дороже.
    Шанс = (ставка / цена цели) * коррекция RTP.
    """
    user = verify_tg_data(request.query_params.get("initData", ""))
    if not user:
        raise HTTPException(403, "Auth failed")
        
    uid = user["id"]
    bal, wins, losses, last, lang, banned = await get_user(uid)
    
    if banned:
        raise HTTPException(403, "Banned")
    if data.bet < MIN_BET or data.bet > MAX_BET:
        raise HTTPException(400, "Неверная ставка")
    if bal < data.bet:
        raise HTTPException(400, "Недостаточно средств")
    if data.target_price <= data.bet:
        raise HTTPException(400, "Цель должна быть дороже ставки")
    
    # Списываем ставку
    await update_balance(uid, -data.bet)
    
    # RTP-коррекция
    corr = rtp_engine.get_correction("upgrade")
    raw_chance = (data.bet / data.target_price) * 100
    chance = min(90, max(1, raw_chance * corr["upgrade_mult"]))
    
    # Определяем победу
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
    
    return {
        "win": win, 
        "win_amt": win_amt, 
        "balance": (await get_user(uid))[0]
    }

# ═══════════════════════════════════════════════════════════════════════════════
# ЭНДПОИНТ: ПРОДАЖА ПРЕДМЕТА
# ═══════════════════════════════════════════════════════════════════════════════

@app.post("/api/sell_item")
async def api_sell_item(request: Request, data: SellItem):
    """
    Продает предмет из инвентаря.
    Начисляет стоимость предмета на баланс.
    """
    user = verify_tg_data(request.query_params.get("initData", ""))
    if not user:
        raise HTTPException(403, "Auth failed")
        
    uid = user["id"]
    
    async with aiosqlite.connect(DB_NAME) as db:
        async with db.execute(
            "SELECT item_price FROM inventory WHERE id=? AND user_id=? AND status='inventory'",
            (data.item_id, uid)
        ) as cur:
            row = await cur.fetchone()
            
        if not row:
            raise HTTPException(400, "Предмет не найден")
            
        price = row[0]
        
        # Помечаем как проданный
        await db.execute(
            "UPDATE inventory SET status='sold' WHERE id=?",
            (data.item_id,)
        )
        await db.commit()
        
    # Начисляем деньги
    await update_balance(uid, price)
    await log_transaction(uid, price, "sell_item")
    
    return {"balance": (await get_user(uid))[0]}

# ═══════════════════════════════════════════════════════════════════════════════
# ЭНДПОИНТ: СОЗДАНИЕ ИНВОЙСА (TELEGRAM STARS)
# ═══════════════════════════════════════════════════════════════════════════════

@app.post("/api/invoice")
async def api_create_invoice(request: Request, data: InvoiceRequest):
    """
    Создает счет для оплаты через Telegram Stars.
    Отправляет инвойс в чат с ботом.
    """
    user = verify_tg_data(request.query_params.get("initData", ""))
    if not user:
        raise HTTPException(403, "Auth failed")
        
    if data.stars < 1 or data.stars > 1000:
        raise HTTPException(400, "Количество Stars от 1 до 1000")
    
    amount = data.stars * STAR_TO_COIN
    
    try:
        await bot.send_invoice(
            chat_id=user["id"],
            title=f"{amount} монет",
            description=f"Пополнение баланса на {amount} виртуальных монет",
            payload=f"donate_{amount}",
            provider_token="",
            currency="XTR",
            prices=[LabeledPrice(label="Stars", amount=data.stars)]
        )
        logger.info(f"Инвойс отправлен юзеру {user['id']} на {data.stars} Stars")
        return {"ok": True}
    except Exception as e:
        logger.error(f"Invoice error: {e}")
        raise HTTPException(500, "Ошибка создания счета")

# ═══════════════════════════════════════════════════════════════════════════════
# БЛОК: TELEGRAM БОТ (КОМАНДЫ)
# ═══════════════════════════════════════════════════════════════════════════════

@dp.message(CommandStart())
async def cmd_start(message: types.Message):
    """Обработка команды /start."""
    await get_user(
        message.from_user.id, 
        message.from_user.username or "", 
        message.from_user.first_name or ""
    )
    
    bal = (await get_user(message.from_user.id))[0]
    
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🎮 Открыть CrashRoyal", web_app=WebAppInfo(url=WEBAPP_URL))]
    ])
    
    await message.answer(
        f"👋 <b>Привет, {message.from_user.first_name}!</b>\n\n"
        f"🆔 Твой ID: <code>{message.from_user.id}</code>\n"
        f"💰 Баланс: <b>{bal:.2f} ★</b>\n\n"
        f"<i>Это не казино. Игра на виртуальные монеты. Вывода нет.</i>",
        reply_markup=kb
    )

# ═══════════════════════════════════════════════════════════════════════════════
# БЛОК: АДМИН-ПАНЕЛЬ
# ═══════════════════════════════════════════════════════════════════════════════

def is_admin(uid: int) -> bool:
    return uid == ADMIN_ID

@dp.message(Command("adminpanel"))
async def admin_panel(message: types.Message):
    """Главное меню админ-панели."""
    if not is_admin(message.from_user.id):
        return
        
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📈 RTP Stats", callback_data="admin_rtp"),
         InlineKeyboardButton(text="👥 Users", callback_data="admin_users")],
        [InlineKeyboardButton(text="🔄 Сброс Daily (себе)", callback_data="admin_reset")]
    ])
    await message.answer("🛠 <b>Админ-панель</b>\n\nВыбери действие:", reply_markup=kb)

@dp.callback_query(F.data == "admin_rtp")
async def admin_rtp(call: CallbackQuery):
    """Показывает статистику RTP по всем играм."""
    if not is_admin(call.from_user.id):
        return
        
    stats = rtp_engine.get_stats()
    txt = "📈 <b>RTP Мониторинг</b>\n\n"
    
    for game, data in stats.items():
        txt += (
            f"<b>{game.capitalize()}</b>\n"
            f"├ Ставок: {data['wagered']:.2f} ★\n"
            f"├ Выплат: {data['returned']:.2f} ★\n"
            f"├ Реальный RTP: {data['real_rtp']:.1f}%\n"
            f"└ Фаза: {data['direction'].upper()}\n\n"
        )
        
    await call.message.edit_text(txt, reply_markup=call.message.reply_markup)

@dp.callback_query(F.data == "admin_users")
async def admin_users(call: CallbackQuery):
    """Показывает топ-10 юзеров по балансу."""
    if not is_admin(call.from_user.id):
        return
        
    async with aiosqlite.connect(DB_NAME) as db:
        async with db.execute(
            "SELECT user_id, first_name, balance FROM users ORDER BY balance DESC LIMIT 10"
        ) as cur:
            users = await cur.fetchall()
            
    txt = "👥 <b>Топ-10 юзеров</b>\n\n"
    for u in users:
        txt += f"ID: <code>{u[0]}</code> | {u[1]} | <b>{u[2]:.2f} ★</b>\n"
        
    await call.message.edit_text(txt, reply_markup=call.message.reply_markup)

@dp.callback_query(F.data == "admin_reset")
async def admin_reset(call: CallbackQuery):
    """Сбрасывает кулдаун ежедневного бонуса для админа."""
    if not is_admin(call.from_user.id):
        return
        
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute(
            "UPDATE users SET last_bonus = 0 WHERE user_id = ?",
            (call.from_user.id,)
        )
        await db.commit()
        
    await call.answer("✅ Твой Daily сброшен!", show_alert=True)

# ═══════════════════════════════════════════════════════════════════════════════
# БЛОК: ОБРАБОТКА ПЛАТЕЖЕЙ
# ═══════════════════════════════════════════════════════════════════════════════

@dp.pre_checkout_query()
async def pre_checkout(q: PreCheckoutQuery):
    """Подтверждает готовность принять платеж."""
    await bot.answer_pre_checkout_query(q.id, ok=True)

@dp.message(F.successful_payment)
async def on_pay(message: types.Message):
    """Обрабатывает успешный платеж."""
    try:
        amount = int(message.successful_payment.invoice_payload.split("_")[1])
        await update_balance(message.from_user.id, amount)
        await log_transaction(message.from_user.id, amount, "stars_donate")
        await message.answer(f"✅ Баланс пополнен на <b>{amount}</b> ★")
        logger.info(f"Юзер {message.from_user.id} пополнил на {amount} ★")
    except Exception as e:
        logger.error(f"Payment error: {e}")

# ═══════════════════════════════════════════════════════════════════════════════
# БЛОК: ЗАПУСК (FastAPI + Бот)
# ═══════════════════════════════════════════════════════════════════════════════

async def main():
    """Главная функция запуска."""
    # Запускаем FastAPI в фоне
    config = uvicorn.Config(app, host="0.0.0.0", port=PORT, log_level="info")
    server = uvicorn.Server(config)
    asyncio.create_task(server.serve())
    
    logger.info("🚀 Сервер FastAPI запущен")
    logger.info("🚀 Бот запускается...")
    
    # Удаляем старый вебхук
    await bot.delete_webhook(drop_pending_updates=True)
    
    # Запускаем бота
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
