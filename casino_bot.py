import os
import random
import hashlib
import hmac
import json
import asyncio
import secrets
from datetime import datetime, timedelta
from typing import Optional
from urllib.parse import parse_qsl

from fastapi import FastAPI, Depends, HTTPException, Header
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field
from sqlalchemy import create_async_engine, BigInteger, Float, Integer, String, DateTime, Boolean, select, func
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import declarative_base, Mapped, mapped_column

from aiogram import Bot, Dispatcher, F, types
from aiogram.filters import CommandStart, Command
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton, WebAppInfo, LabeledPrice, PreCheckoutQuery, Message, CallbackQuery
from aiogram.utils.keyboard import InlineKeyboardBuilder
from aiogram.enums import ParseMode

# =====================================================================
# 1. КОНФИГУРАЦИЯ
# =====================================================================
BOT_TOKEN = os.getenv("BOT_TOKEN", "ТВОЙ_ТОКЕН")
ADMIN_ID = int(os.getenv("ADMIN_ID", "5784283526"))
WEBAPP_URL = os.getenv("WEBAPP_URL", "https://crashroyal-bot.onrender.com/")
DATABASE_URL = os.getenv("DATABASE_URL", "sqlite+aiosqlite:///./casino.db")

bot = Bot(token=BOT_TOKEN, default=types.DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher()

engine = create_async_engine(DATABASE_URL, echo=False)
async_session = async_sessionmaker(engine, expire_on_commit=False)
Base = declarative_base()

# =====================================================================
# 2. МОДЕЛИ
# =====================================================================
class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    username: Mapped[str] = mapped_column(String, nullable=True)
    first_name: Mapped[str] = mapped_column(String, nullable=True)
    balance: Mapped[float] = mapped_column(Float, default=100000.0)
    rank_lvl: Mapped[int] = mapped_column(Integer, default=1)
    xp: Mapped[int] = mapped_column(Integer, default=0)
    is_banned: Mapped[bool] = mapped_column(Boolean, default=False)
    is_vip: Mapped[bool] = mapped_column(Boolean, default=False)
    last_bonus_time: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    last_roulette_time: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

class MinesGame(Base):
    __tablename__ = "mines_games"
    id: Mapped[str] = mapped_column(String, primary_key=True)
    user_id: Mapped[int] = mapped_column(BigInteger, index=True)
    bet: Mapped[float] = mapped_column(Float)
    mines_count: Mapped[int] = mapped_column(Integer)
    mines_positions: Mapped[str] = mapped_column(String)
    opened_tiles: Mapped[str] = mapped_column(String, default="[]")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)

async def init_db():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

# =====================================================================
# 3. УТИЛИТЫ
# =====================================================================
def validate_telegram_data(init_data: str) -> dict:
    try:
        parsed_data = dict(parse_qsl(init_data))
        if "hash" not in parsed_data: return None
        hash_ = parsed_data.pop("hash")
        data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(parsed_data.items()))
        secret_key = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
        calculated_hash = hmac.new(secret_key, data_check_string.encode(), hashlib.sha256).hexdigest()
        if calculated_hash == hash_: return json.loads(parsed_data["user"])
        return None
    except Exception: return None

def get_rank_info(lvl: int) -> str:
    ranks = {1: "Новичок", 2: "Стажер", 3: "Продвинутый", 4: "Рисковый", 5: "Должник", 6: "Азартный", 7: "Хайроллер", 8: "Кит", 9: "Лудоман", 10: "Успешный"}
    return ranks.get(lvl, "Легенда")

async def get_db():
    async with async_session() as session: yield session

async def get_current_user(x_init_data: str = Header(None), db: AsyncSession = Depends(get_db)) -> User:
    if not x_init_data: raise HTTPException(401, "Нет авторизации")
    tg_user = validate_telegram_data(x_init_data)
    if not tg_user: raise HTTPException(403, "Ошибка подписи")
    result = await db.execute(select(User).where(User.id == tg_user["id"]))
    user = result.scalar_one_or_none()
    if not user:
        user = User(id=tg_user["id"], username=tg_user.get("username"), first_name=tg_user.get("first_name"))
        db.add(user); await db.commit(); await db.refresh(user)
    if user.is_banned: raise HTTPException(403, "Вы забанены")
    return user

# =====================================================================
# 4. FASTAPI (API + ОТДАЧА HTML)
# =====================================================================
app = FastAPI()
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])

@app.on_event("startup")
async def startup(): await init_db()

@app.get("/", response_class=HTMLResponse)
async def serve_index():
    try:
        with open("index.html", "r", encoding="utf-8") as f: return f.read()
    except: return "<h1>Ошибка: index.html не найден в папке с ботом</h1>"

@app.get("/api/me")
async def get_me(user: User = Depends(get_current_user)):
    return {"id": user.id, "balance": round(user.balance, 2), "rank_lvl": user.rank_lvl, "rank_name": get_rank_info(user.rank_lvl), "is_vip": user.is_vip}

class UpgradeRequest(BaseModel):
    bet: float = Field(gt=0)
    multiplier: float = Field(ge=1.1, le=100.0)

@app.post("/api/game/upgrade")
async def play_upgrade(req: UpgradeRequest, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    if user.balance < req.bet: raise HTTPException(400, "Мало средств")
    win_chance = min(95.0, max(5.0, (90.0 / req.multiplier) * 0.95)) 
    is_win = random.uniform(0, 100) <= win_chance
    if is_win: user.balance += (req.bet * req.multiplier - req.bet)
    else: user.balance -= req.bet
    await db.commit()
    return {"win": is_win, "new_balance": user.balance}

class MinesStartRequest(BaseModel):
    bet: float
    mines_count: int = Field(ge=3, le=24)

@app.post("/api/game/mines/start")
async def mines_start(req: MinesStartRequest, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    if user.balance < req.bet: raise HTTPException(400, "Мало средств")
    all_tiles = list(range(25))
    mines = random.sample(all_tiles, req.mines_count)
    game_id = secrets.token_hex(16)
    user.balance -= req.bet
    game = MinesGame(id=game_id, user_id=user.id, bet=req.bet, mines_count=req.mines_count, mines_positions=json.dumps(mines))
    db.add(game); await db.commit()
    return {"game_id": game_id, "new_balance": user.balance}

class MinesClickRequest(BaseModel):
    game_id: str
    tile_index: int

@app.post("/api/game/mines/click")
async def mines_click(req: MinesClickRequest, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(MinesGame).where(MinesGame.id == req.game_id, MinesGame.user_id == user.id, MinesGame.is_active == True))
    game = result.scalar_one_or_none()
    if not game: raise HTTPException(404, "Игра не найдена")
    mines = json.loads(game.mines_positions)
    opened = json.loads(game.opened_tiles)
    if req.tile_index in opened: raise HTTPException(400, "Уже открыто")
    if req.tile_index in mines:
        game.is_active = False
        await db.commit()
        return {"status": "boom", "mines": mines}
    else:
        opened.append(req.tile_index)
        game.opened_tiles = json.dumps(opened)
        current_mult = round(1.0 + (len(opened) * (game.mines_count / 10)), 2)
        await db.commit()
        return {"status": "safe", "opened": opened, "current_multiplier": current_mult}

class MinesCashoutRequest(BaseModel):
    game_id: str

@app.post("/api/game/mines/cashout")
async def mines_cashout(req: MinesCashoutRequest, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(MinesGame).where(MinesGame.id == req.game_id, MinesGame.user_id == user.id, MinesGame.is_active == True))
    game = result.scalar_one_or_none()
    if not game: raise HTTPException(404, "Игра не найдена")
    opened = json.loads(game.opened_tiles)
    if len(opened) == 0: raise HTTPException(400, "Вы не открыли ни одной клетки")
    current_mult = round(1.0 + (len(opened) * (game.mines_count / 10)), 2)
    win_amount = game.bet * current_mult
    game.is_active = False
    user.balance += win_amount
    await db.commit()
    return {"success": True, "win_amount": round(win_amount, 2), "multiplier": current_mult, "new_balance": round(user.balance, 2)}

@app.post("/api/bonus")
async def claim_bonus(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    now = datetime.utcnow()
    if user.last_bonus_time and now - user.last_bonus_time < timedelta(hours=1): raise HTTPException(429, "Ждите еще")
    amounts = [1000, 5000, 10000, 25000, 50000]
    weights = [0.4, 0.3, 0.15, 0.1, 0.05]
    bonus = random.choices(amounts, weights=weights, k=1)[0]
    if user.is_vip: bonus = int(bonus * 1.2)
    user.balance += bonus; user.last_bonus_time = now; await db.commit()
    return {"success": True, "amount": bonus, "new_balance": user.balance}

@app.post("/api/game/roulette")
async def daily_roulette(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    now = datetime.utcnow()
    if user.last_roulette_time and now - user.last_roulette_time < timedelta(hours=24): raise HTTPException(429, "Ждите еще")
    amounts = [5000, 10000, 50000, 100000, 250000, 500000]
    weights = [0.35, 0.25, 0.2, 0.1, 0.07, 0.03]
    win = random.choices(amounts, weights=weights, k=1)[0]
    if user.is_vip: win = int(win * 1.2)
    user.balance += win; user.last_roulette_time = now; await db.commit()
    return {"success": True, "amount": win, "new_balance": user.balance}

@app.get("/api/leaderboard")
async def get_leaderboard(db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(User).order_by(User.balance.desc()).limit(50))
    return [{"id": u.id, "username": u.username or u.first_name, "balance": u.balance, "rank": get_rank_info(u.rank_lvl)} for u in result.scalars().all()]

# =====================================================================
# 5. БОТ
# =====================================================================
def main_menu():
    kb = InlineKeyboardBuilder()
    kb.button(text="👤 Профиль", callback_data="menu_profile")
    kb.button(text="🚀 Открыть Mini App", web_app=WebAppInfo(url=WEBAPP_URL))
    kb.adjust(1)
    return kb.as_markup()

@dp.message(CommandStart())
async def cmd_start(message: Message):
    async with async_session() as session:
        user = await session.get(User, message.from_user.id)
        if not user:
            session.add(User(id=message.from_user.id, username=message.from_user.username, first_name=message.from_user.first_name))
            await session.commit()
            text = f"👋 <b>Добро пожаловать!</b>\nБаланс: <b>100,000 монет</b>."
        else:
            text = f"👋 <b>С возвращением!</b>\nБаланс: <b>{int(user.balance):,} монет</b>."
    await message.answer(text, reply_markup=main_menu())

# --- АДМИНКА: ВЫДАЧА МОНЕТ ---
@dp.message(Command("admin"))
async def cmd_admin(message: Message):
    if message.from_user.id != ADMIN_ID: return
    await message.answer("Введите ID юзера и сумму через пробел (например: <code>123456789 5000000</code>)")

@dp.message(F.text.regexp(r'^\d+\s+\d+$'))
async def admin_give_coins(message: Message):
    if message.from_user.id != ADMIN_ID: return
    try:
        target_id, amount = map(int, message.text.split())
        async with async_session() as session:
            user = await session.get(User, target_id)
            if not user: return await message.answer("Юзер не найден в БД. Пусть зайдет в Mini App.")
            user.balance += amount
            await session.commit()
            await message.answer(f"✅ Выдано {amount:,} монет юзеру {target_id}.\nНовый баланс: {int(user.balance):,}")
    except Exception as e:
        await message.answer(f"Ошибка: {e}")

# =====================================================================
# 6. ЗАПУСК
# =====================================================================
async def main():
    await init_db()
    import uvicorn
    config = uvicorn.Config(app, host="0.0.0.0", port=int(os.getenv("PORT", 8000)), log_level="warning")
    server = uvicorn.Server(config)
    asyncio.create_task(server.serve())
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
