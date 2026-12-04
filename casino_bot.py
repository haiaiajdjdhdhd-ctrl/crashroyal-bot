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
WEBAPP_URL = os.getenv("WEBAPP_URL", "https://твой-сайт.github.io/webapp/")
DATABASE_URL = os.getenv("DATABASE_URL", "sqlite+aiosqlite:///./casino.db")

bot = Bot(token=BOT_TOKEN, default=types.DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher()

engine = create_async_engine(DATABASE_URL, echo=False)
async_session = async_sessionmaker(engine, expire_on_commit=False)
Base = declarative_base()

# =====================================================================
# 2. МОДЕЛИ БАЗЫ ДАННЫХ
# =====================================================================
class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    username: Mapped[str] = mapped_column(String, nullable=True)
    first_name: Mapped[str] = mapped_column(String, nullable=True)
    balance: Mapped[float] = mapped_column(Float, default=100000.0) # Стартовый баланс 100к
    stars_balance: Mapped[int] = mapped_column(Integer, default=0)
    rank_lvl: Mapped[int] = mapped_column(Integer, default=1)
    xp: Mapped[int] = mapped_column(Integer, default=0)
    is_banned: Mapped[bool] = mapped_column(Boolean, default=False)
    is_vip: Mapped[bool] = mapped_column(Boolean, default=False)
    premium_until: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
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
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

class GameHistory(Base):
    __tablename__ = "game_history"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BigInteger, index=True)
    game_type: Mapped[str] = mapped_column(String)
    bet: Mapped[float] = mapped_column(Float)
    win_amount: Mapped[float] = mapped_column(Float)
    is_win: Mapped[bool] = mapped_column(Boolean)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

class PromoCode(Base):
    __tablename__ = "promo_codes"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    code: Mapped[str] = mapped_column(String, unique=True, index=True)
    reward: Mapped[float] = mapped_column(Float)
    uses_left: Mapped[int] = mapped_column(Integer, default=1)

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
    ranks = {1: "Новичок", 2: "Стажер", 3: "Продвинутый", 4: "Рисковый", 5: "Должник",
             6: "Азартный", 7: "Хайроллер", 8: "Кит", 9: "Лудоман", 10: "Успешный"}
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
    if user.is_banned: raise HTTPException(403, "Бан")
    return user

# =====================================================================
# 4. FASTAPI ЭНДПОИНТЫ
# =====================================================================
app = FastAPI()
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])

@app.on_event("startup")
async def startup(): await init_db()

@app.get("/api/me")
async def get_me(user: User = Depends(get_current_user)):
    return {"id": user.id, "balance": round(user.balance, 2), "rank_lvl": user.rank_lvl, "rank_name": get_rank_info(user.rank_lvl), "is_vip": user.is_vip}

# --- UPGRADER ---
class UpgradeRequest(BaseModel):
    bet: float = Field(gt=0)
    multiplier: float = Field(ge=1.1, le=100.0)

@app.post("/api/game/upgrade")
async def play_upgrade(req: UpgradeRequest, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    if user.balance < req.bet: raise HTTPException(400, "Мало средств")
    # Комиссия казино 5% (шанс чуть ниже математического)
    win_chance = min(95.0, max(5.0, (90.0 / req.multiplier) * 0.95)) 
    is_win = random.uniform(0, 100) <= win_chance
    
    if is_win: user.balance += (req.bet * req.multiplier - req.bet)
    else: user.balance -= req.bet
        
    user.xp += int(req.bet * 0.001)
    if user.xp >= user.rank_lvl * 100000: user.rank_lvl += 1; user.xp = 0
    
    db.add(GameHistory(user_id=user.id, game_type="upgrader", bet=req.bet, win_amount=req.bet*req.multiplier if is_win else 0, is_win=is_win))
    await db.commit()
    return {"win": is_win, "new_balance": user.balance}

# --- MINES ---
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
        db.add(GameHistory(user_id=user.id, game_type="mines", bet=game.bet, win_amount=0, is_win=False))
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
    db.add(GameHistory(user_id=user.id, game_type="mines", bet=game.bet, win_amount=win_amount, is_win=True))
    await db.commit()
    return {"success": True, "win_amount": round(win_amount, 2), "multiplier": current_mult, "new_balance": round(user.balance, 2)}

# --- БОНУСЫ И РУЛЕТКА ---
@app.post("/api/bonus")
async def claim_bonus(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    now = datetime.utcnow()
    if user.last_bonus_time and now - user.last_bonus_time < timedelta(hours=1):
        raise HTTPException(429, "Ждите еще")
    
    amounts = [1000, 5000, 10000, 25000, 50000]
    weights = [0.4, 0.3, 0.15, 0.1, 0.05]
    bonus = random.choices(amounts, weights=weights, k=1)[0]
    if user.is_vip: bonus = int(bonus * 1.2)
    
    user.balance += bonus
    user.last_bonus_time = now
    await db.commit()
    return {"success": True, "amount": bonus, "new_balance": user.balance}

@app.post("/api/game/roulette")
async def daily_roulette(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    now = datetime.utcnow()
    if user.last_roulette_time and now - user.last_roulette_time < timedelta(hours=24):
        raise HTTPException(429, "Ждите еще")
    
    amounts = [5000, 10000, 50000, 100000, 250000, 500000]
    weights = [0.35, 0.25, 0.2, 0.1, 0.07, 0.03]
    win = random.choices(amounts, weights=weights, k=1)[0]
    if user.is_vip: win = int(win * 1.2)
    
    user.balance += win
    user.last_roulette_time = now
    await db.commit()
    return {"success": True, "amount": win, "new_balance": user.balance}

@app.get("/api/leaderboard")
async def get_leaderboard(db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(User).order_by(User.balance.desc()).limit(50))
    return [{"id": u.id, "username": u.username or u.first_name, "balance": u.balance, "rank": get_rank_info(u.rank_lvl)} for u in result.scalars().all()]

# =====================================================================
# 5. AIOGRAM (БОТ)
# =====================================================================
def main_menu():
    kb = InlineKeyboardBuilder()
    kb.button(text="👤 Профиль", callback_data="menu_profile")
    kb.button(text="🎮 Игры", callback_data="menu_games")
    kb.button(text="🎁 Бонус", callback_data="menu_bonus")
    kb.button(text="💎 Донат", callback_data="menu_donate")
    kb.button(text="🚀 Открыть Mini App", web_app=WebAppInfo(url=WEBAPP_URL))
    kb.adjust(2, 2, 1)
    return kb.as_markup()

@dp.message(CommandStart())
async def cmd_start(message: Message):
    async with async_session() as session:
        user = await session.get(User, message.from_user.id)
        if not user:
            session.add(User(id=message.from_user.id, username=message.from_user.username, first_name=message.from_user.first_name))
            await session.commit()
            text = f"👋 <b>Добро пожаловать в Gift Run!</b>\n\nТвой стартовый баланс: <b>100,000 монет</b>."
        else:
            text = f"👋 <b>С возвращением, {user.first_name}!</b>\n\nТвой баланс: <b>{int(user.balance):,} монет</b>."
    await message.answer(text, reply_markup=main_menu())

@dp.callback_query(F.data == "menu_profile")
async def cb_profile(call: CallbackQuery):
    async with async_session() as session:
        user = await session.get(User, call.from_user.id)
        text = (f"👤 <b>Профиль</b>\n\nБаланс: <code>{int(user.balance):,}</code>\nРанг: {get_rank_info(user.rank_lvl)}\nVIP: {'Да' if user.is_vip else 'Нет'}")
        kb = InlineKeyboardBuilder().button(text="🔙 Назад", callback_data="menu_back").as_markup()
        await call.message.edit_text(text, reply_markup=kb)

@dp.callback_query(F.data == "menu_back")
async def menu_back(call: CallbackQuery):
    await call.message.edit_text("Главное меню:", reply_markup=main_menu())

@dp.callback_query(F.data == "menu_bonus")
async def cb_bonus(call: CallbackQuery):
    async with async_session() as session:
        user = await session.get(User, call.from_user.id)
        now = datetime.utcnow()
        if user.last_bonus_time and now - user.last_bonus_time < timedelta(hours=1):
            wait = int(((user.last_bonus_time + timedelta(hours=1)) - now).total_seconds() // 60)
            await call.answer(f"⏳ Ждите {wait} мин.", show_alert=True); return
        
        bonus = random.choice([1000, 5000, 10000, 25000, 50000])
        if user.is_vip: bonus = int(bonus * 1.2)
        user.balance += bonus; user.last_bonus_time = now; await session.commit()
        await call.answer(f"🎁 Вы получили {bonus:,} монет!", show_alert=True)

# --- ДОНАТ ---
@dp.callback_query(F.data == "menu_donate")
async def cb_donate(call: CallbackQuery):
    kb = InlineKeyboardBuilder()
    kb.button(text="💰 100k Монет (100 ⭐)", callback_data="buy_coins_100k")
    kb.button(text="💰 500k Монет (450 ⭐)", callback_data="buy_coins_500k")
    kb.button(text="💰 1M Монет (850 ⭐)", callback_data="buy_coins_1m")
    kb.button(text="💰 5M Монет (3999 ⭐)", callback_data="buy_coins_5m")
    kb.button(text="💎 VIP (500 ⭐)", callback_data="buy_vip_forever")
    kb.button(text="⚡ Premium (50 ⭐)", callback_data="buy_premium_week")
    kb.button(text="🔙 Назад", callback_data="menu_back")
    kb.adjust(1)
    await call.message.edit_text("💎 <b>Магазин доната</b>\n\nВыберите товар:", reply_markup=kb.as_markup())

@dp.callback_query(F.data.startswith("buy_"))
async def process_buy(call: CallbackQuery):
    item = call.data.replace("buy_", "")
    prices = {
        "coins_100k": (100, "100,000 монет"), "coins_500k": (450, "500,000 монет"),
        "coins_1m": (850, "1,000,000 монет"), "coins_5m": (3999, "5,000,000 монет"),
        "vip_forever": (500, "VIP статус навсегда"), "premium_week": (50, "Premium на 7 дней")
    }
    price, title = prices.get(item, (100, "Товар"))
    await bot.send_invoice(
        chat_id=call.from_user.id, title=title, description=f"Покупка: {title}",
        payload=f"shop_{item}", provider_token="", currency="XTR", prices=[LabeledPrice(label=title, amount=price)]
    )
    await call.answer()

@dp.pre_checkout_query()
async def pre_checkout(query: PreCheckoutQuery): await query.answer(ok=True)

@dp.message(F.successful_payment)
async def success_payment(message: Message):
    payload = message.successful_payment.invoice_payload
    item = payload.replace("shop_", "")
    
    async with async_session() as session:
        user = await session.get(User, message.from_user.id)
        if item == "vip_forever": user.is_vip = True; text = "✅ VIP активирован!"
        elif item == "premium_week": user.premium_until = datetime.utcnow() + timedelta(days=7); text = "✅ Premium на 7 дней!"
        elif item == "coins_100k": user.balance += 100_000; text = "✅ +100,000 монет!"
        elif item == "coins_500k": user.balance += 500_000; text = "✅ +500,000 монет!"
        elif item == "coins_1m": user.balance += 1_000_000; text = "✅ +1,000,000 монет!"
        elif item == "coins_5m": user.balance += 5_000_000; text = "✅ +5,000,000 монет!"
        else: text = "✅ Покупка совершена!"
        
        await session.commit()
        await message.answer(text, reply_markup=main_menu())

# --- АДМИНКА ---
@dp.message(Command("admin"))
async def cmd_admin(message: Message):
    if message.from_user.id != ADMIN_ID: return
    kb = InlineKeyboardBuilder()
    kb.button(text="📊 Статистика", callback_data="adm_stats")
    kb.button(text="❌ Закрыть", callback_data="adm_close")
    kb.adjust(1)
    await message.answer("🔧 <b>Админ-панель</b>", reply_markup=kb.as_markup())

@dp.callback_query(F.data == "adm_stats")
async def adm_stats(call: CallbackQuery):
    async with async_session() as session:
        total_users = await session.scalar(select(func.count(User.id)))
        total_balance = await session.scalar(select(func.sum(User.balance)))
        text = f"📊 Юзеров: {total_users}\n💰 Общий баланс: {int(total_balance or 0):,} монет"
        kb = InlineKeyboardBuilder().button(text="🔙 Назад", callback_data="adm_back").as_markup()
        await call.message.edit_text(text, reply_markup=kb)

@dp.callback_query(F.data == "adm_back")
async def adm_back(call: CallbackQuery): await cmd_admin(call.message)

@dp.callback_query(F.data == "adm_close")
async def adm_close(call: CallbackQuery): await call.message.delete()

# =====================================================================
# 6. ЗАПУСК
# =====================================================================
async def main():
    await init_db()
    import uvicorn
    config = uvicorn.Config(app, host="0.0.0.0", port=int(os.getenv("PORT", 8000)), log_level="warning")
    server = uvicorn.Server(config)
    asyncio.create_task(server.serve())
    print("✅ API и Бот запущены...")
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
