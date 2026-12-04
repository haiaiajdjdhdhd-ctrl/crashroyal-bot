import os
import random
import hashlib
import hmac
import json
import asyncio
import secrets
from datetime import datetime, timedelta
from typing import Optional, List, Dict
from urllib.parse import parse_qsl

from fastapi import FastAPI, Depends, HTTPException, Header, Request
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
from sqlalchemy import (
    create_async_engine, BigInteger, Float, Integer, String, DateTime, 
    Boolean, select, func, JSON
)
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import declarative_base, Mapped, mapped_column

# AIOGRAM IMPORTS
from aiogram import Bot, Dispatcher, F, types
from aiogram.filters import CommandStart, Command
from aiogram.types import (
    InlineKeyboardMarkup, InlineKeyboardButton, WebAppInfo, 
    LabeledPrice, PreCheckoutQuery, Message, CallbackQuery
)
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
    balance: Mapped[float] = mapped_column(Float, default=1000.0)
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
    id: Mapped[int] = mapped_column(String, primary_key=True) # UUID игры
    user_id: Mapped[int] = mapped_column(BigInteger, index=True)
    bet: Mapped[float] = mapped_column(Float)
    mines_count: Mapped[int] = mapped_column(Integer)
    mines_positions: Mapped[str] = mapped_column(String) # JSON список индексов мин
    opened_tiles: Mapped[str] = mapped_column(String, default="[]") # JSON список открытых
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
# 3. УТИЛИТЫ И ВАЛИДАЦИЯ
# =====================================================================
def validate_telegram_data(init_data: str) -> dict:
    try:
        parsed_data = dict(parse_qsl(init_data))
        if "hash" not in parsed_data: return None
        hash_ = parsed_data.pop("hash")
        data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(parsed_data.items()))
        secret_key = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
        calculated_hash = hmac.new(secret_key, data_check_string.encode(), hashlib.sha256).hexdigest()
        if calculated_hash == hash_:
            return json.loads(parsed_data["user"])
        return None
    except Exception:
        return None

def get_rank_info(lvl: int) -> str:
    ranks = {1: "Новичок", 2: "Стажер", 3: "Продвинутый", 4: "Рисковый", 5: "Должник",
             6: "Азартный", 7: "Хайроллер", 8: "Кит", 9: "Лудоман", 10: "Успешный"}
    return ranks.get(lvl, "Легенда")

async def get_db():
    async with async_session() as session:
        yield session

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
# 4. FASTAPI ЭНДПОИНТЫ (MINI APP)
# =====================================================================
app = FastAPI()
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])

@app.on_event("startup")
async def startup(): await init_db()

@app.get("/api/me")
async def get_me(user: User = Depends(get_current_user)):
    return {
        "id": user.id, "balance": round(user.balance, 2), "rank_lvl": user.rank_lvl,
        "rank_name": get_rank_info(user.rank_lvl), "is_vip": user.is_vip,
        "is_premium": bool(user.premium_until and user.premium_until > datetime.utcnow())
    }

# --- UPGRADER ---
class UpgradeRequest(BaseModel):
    bet: float = Field(gt=0)
    multiplier: float = Field(ge=1.1, le=100.0)

@app.post("/api/game/upgrade")
async def play_upgrade(req: UpgradeRequest, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    if user.balance < req.bet: raise HTTPException(400, "Мало средств")
    win_chance = min(95.0, max(5.0, 90.0 / req.multiplier))
    is_win = random.uniform(0, 100) <= win_chance
    
    if is_win: user.balance += (req.bet * req.multiplier - req.bet)
    else: user.balance -= req.bet
        
    user.xp += int(req.bet * 0.1)
    if user.xp >= user.rank_lvl * 1000: user.rank_lvl += 1; user.xp = 0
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
    
    # Генерируем поле на сервере (защита от читов)
    all_tiles = list(range(25))
    mines = random.sample(all_tiles, req.mines_count)
    
    game_id = secrets.token_hex(16)
    user.balance -= req.bet
    
    game = MinesGame(id=game_id, user_id=user.id, bet=req.bet, mines_count=req.mines_count, mines_positions=json.dumps(mines))
    db.add(game)
    await db.commit()
    return {"game_id": game_id, "new_balance": user.balance}

class MinesClickRequest(BaseModel):
    game_id: str
    tile_index: int

@app.post("/api/game/mines/click")
async def mines_click(req: MinesClickRequest, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(MinesGame).where(MinesGame.id == req.game_id, MinesGame.user_id == user.id, MinesGame.is_active == True))
    game = result.scalar_one_or_none()
    if not game: raise HTTPException(404, "Игра не найдена или окончена")
    
    mines = json.loads(game.mines_positions)
    opened = json.loads(game.opened_tiles)
    
    if req.tile_index in opened: raise HTTPException(400, "Клетка уже открыта")
    
    if req.tile_index in mines:
        # Взрыв
        game.is_active = False
        db.add(GameHistory(user_id=user.id, game_type="mines", bet=game.bet, win_amount=0, is_win=False))
        await db.commit()
        return {"status": "boom", "mines": mines}
    else:
        # Безопасно
        opened.append(req.tile_index)
        game.opened_tiles = json.dumps(opened)
        
        # Математика множителя (упрощенно)
        safe_tiles = 25 - game.mines_count
        # Чем больше открыто, тем выше множитель
        current_mult = 1.0 + (len(opened) * (game.mines_count / 10))
        current_mult = round(current_mult, 2)
        
        await db.commit()
        return {"status": "safe", "opened": opened, "current_multiplier": current_mult}

# --- LEADERBOARD ---
@app.get("/api/leaderboard")
async def get_leaderboard(db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(User).order_by(User.balance.desc()).limit(50))
    return [{"username": u.username or u.first_name, "balance": u.balance, "rank": get_rank_info(u.rank_lvl)} for u in result.scalars().all()]


# =====================================================================
# 5. AIOGRAM (БОТ И МЕНЮ)
# =====================================================================

def main_menu():
    kb = InlineKeyboardBuilder()
    kb.button(text="👤 Профиль", callback_data="menu_profile")
    kb.button(text="🎮 Игры в боте", callback_data="menu_games")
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
            new_user = User(id=message.from_user.id, username=message.from_user.username, first_name=message.from_user.first_name)
            session.add(new_user); await session.commit()
            text = f"👋 <b>Добро пожаловать в Gift Run!</b>\n\nТвой стартовый баланс: <b>1,000 монет</b>."
        else:
            text = f"👋 <b>С возвращением, {user.first_name}!</b>\n\nТвой баланс: <b>{int(user.balance)} монет</b>."
    await message.answer(text, reply_markup=main_menu())

@dp.callback_query(F.data == "menu_profile")
async def cb_profile(call: CallbackQuery):
    async with async_session() as session:
        user = await session.get(User, call.from_user.id)
        vip_status = "💎 VIP" if user.is_vip else "Стандарт"
        rank = get_rank_info(user.rank_lvl)
        
        text = (f"👤 <b>Профиль игрока</b>\n\n"
                f"Никнейм: @{user.username}\n"
                f"Баланс: <code>{int(user.balance)}</code> монет\n"
                f"Ранг: {rank} ({user.rank_lvl} lvl)\n"
                f"Статус: {vip_status}")
        
        kb = InlineKeyboardBuilder().button(text="🔙 Назад", callback_data="menu_back").as_markup()
        await call.message.edit_text(text, reply_markup=kb)

@dp.callback_query(F.data == "menu_bonus")
async def cb_bonus(call: CallbackQuery):
    async with async_session() as session:
        user = await session.get(User, call.from_user.id)
        now = datetime.utcnow()
        if user.last_bonus_time and now - user.last_bonus_time < timedelta(hours=1):
            wait = int(((user.last_bonus_time + timedelta(hours=1)) - now).total_seconds() // 60)
            await call.answer(f"⏳ Ждите {wait} мин.", show_alert=True)
            return
        
        bonus = random.choice([100, 500, 1000, 2500, 5000])
        if user.is_vip: bonus = int(bonus * 1.2)
        
        user.balance += bonus
        user.last_bonus_time = now
        await session.commit()
        await call.answer(f"🎁 Вы получили {bonus} монет!", show_alert=True)

# --- ДОНАТ (TELEGRAM STARS) ---
@dp.callback_query(F.data == "menu_donate")
async def cb_donate(call: CallbackQuery):
    kb = InlineKeyboardBuilder()
    kb.button(text="💎 VIP (500 ⭐)", callback_data="buy_vip")
    kb.button(text="⚡ Premium (50 ⭐)", callback_data="buy_premium")
    kb.button(text="💰 10k Монет (100 ⭐)", callback_data="buy_coins")
    kb.button(text="🔙 Назад", callback_data="menu_back")
    kb.adjust(1)
    await call.message.edit_text("💎 <b>Магазин доната</b>\n\nВыберите товар:", reply_markup=kb.as_markup())

@dp.callback_query(F.data.startswith("buy_"))
async def process_buy(call: CallbackQuery):
    item = call.data.split("_")[1]
    prices = {"vip": (500, "VIP статус"), "premium": (50, "Premium на 7 дней"), "coins": (100, "10,000 монет")}
    price, title = prices[item]
    
    # Отправляем инвойс в Telegram Stars (XTR)
    await bot.send_invoice(
        chat_id=call.from_user.id,
        title=title,
        description=f"Покупка: {title}",
        payload=f"shop_{item}_{call.from_user.id}",
        provider_token="", # Для Stars оставляем пустым
        currency="XTR",
        prices=[LabeledPrice(label=title, amount=price)]
    )
    await call.answer()

@dp.pre_checkout_query()
async def pre_checkout(query: PreCheckoutQuery):
    await query.answer(ok=True) # Подтверждаем готовность принять платеж

@dp.message(F.successful_payment)
async def success_payment(message: Message):
    payload = message.successful_payment.invoice_payload
    item = payload.split("_")[1]
    
    async with async_session() as session:
        user = await session.get(User, message.from_user.id)
        if item == "vip":
            user.is_vip = True
            text = "✅ Вы успешно купили VIP статус!"
        elif item == "premium":
            user.premium_until = datetime.utcnow() + timedelta(days=7)
            text = "✅ Premium активирован на 7 дней!"
        elif item == "coins":
            user.balance += 10000
            text = "✅ Баланс пополнен на 10,000 монет!"
            
        await session.commit()
        await message.answer(text, reply_markup=main_menu())

# =====================================================================
# 6. АДМИН-ПАНЕЛЬ
# =====================================================================
@dp.message(Command("admin"))
async def cmd_admin(message: Message):
    if message.from_user.id != ADMIN_ID: return
    kb = InlineKeyboardBuilder()
    kb.button(text="👥 Все юзеры", callback_data="adm_users")
    kb.button(text="📊 Статистика", callback_data="adm_stats")
    kb.button(text="🎁 Создать промо", callback_data="adm_promo")
    kb.button(text="❌ Закрыть", callback_data="adm_close")
    kb.adjust(2)
    await message.answer("🔧 <b>Админ-панель</b>", reply_markup=kb.as_markup())

@dp.callback_query(F.data == "adm_stats")
async def adm_stats(call: CallbackQuery):
    async with async_session() as session:
        total_users = await session.scalar(select(func.count(User.id)))
        total_balance = await session.scalar(select(func.sum(User.balance)))
        text = f"📊 <b>Статистика</b>\n\nЮзеров: {total_users}\nОбщий баланс: {int(total_balance or 0)} монет"
        await call.message.edit_text(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🔙 Назад", callback_data="adm_back")]]))

@dp.callback_query(F.data == "adm_close")
async def adm_close(call: CallbackQuery):
    await call.message.delete()

@dp.callback_query(F.data == "menu_back")
@dp.callback_query(F.data == "adm_back")
async def menu_back(call: CallbackQuery):
    if call.data == "adm_back":
        await cmd_admin(call.message)
    else:
        await call.message.edit_text("Главное меню:", reply_markup=main_menu())

# =====================================================================
# 7. ЗАПУСК (FastAPI + Aiogram в одном процессе)
# =====================================================================
async def main():
    await init_db()
    import uvicorn
    # Запуск API в фоне
    config = uvicorn.Config(app, host="0.0.0.0", port=int(os.getenv("PORT", 8000)), log_level="warning")
    server = uvicorn.Server(config)
    asyncio.create_task(server.serve())
    
    print("Бот запущен...")
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
    # =====================================================================
# ЧАСТЬ 2: MINES, STARS, AIOGRAM БОТ И АДМИНКА
# (Вставить в конец файла casino_bot.py перед запуском uvicorn)
# =====================================================================

# --- ИМПОРТЫ ДЛЯ AIOGRAM ---
from aiogram import Bot, Dispatcher, F, types
from aiogram.filters import CommandStart, Command
from aiogram.types import (
    InlineKeyboardMarkup, InlineKeyboardButton, WebAppInfo, 
    LabeledPrice, PreCheckoutQuery, Message, CallbackQuery
)
from aiogram.utils.keyboard import InlineKeyboardBuilder
from aiogram.enums import ParseMode
import secrets

# --- НОВЫЕ МОДЕЛИ БАЗЫ ДАННЫХ ---
class MinesGame(Base):
    __tablename__ = "mines_games"
    id: Mapped[str] = mapped_column(String, primary_key=True) # UUID игры
    user_id: Mapped[int] = mapped_column(BigInteger, index=True)
    bet: Mapped[float] = mapped_column(Float)
    mines_count: Mapped[int] = mapped_column(Integer)
    mines_positions: Mapped[str] = mapped_column(String) # JSON массив индексов мин
    opened_tiles: Mapped[str] = mapped_column(String, default="[]") # JSON массив открытых клеток
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

# Применяем модель в БД
# (При следующем перезапуске таблица создастся автоматически)

# --- ЭНДПОИНТЫ MINES (FASTAPI) ---

class MinesStartRequest(BaseModel):
    bet: float
    mines_count: int = Field(ge=3, le=24)

@app.post("/api/game/mines/start")
async def mines_start(req: MinesStartRequest, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """Старт игры. Сервер генерирует поле, чтобы клиент не мог читерить."""
    if user.balance < req.bet: 
        raise HTTPException(status_code=400, detail="Недостаточно средств")
    
    # Генерируем позиции мин (от 0 до 24)
    all_tiles = list(range(25))
    mines = random.sample(all_tiles, req.mines_count)
    
    game_id = secrets.token_hex(16)
    user.balance -= req.bet
    
    game = MinesGame(
        id=game_id, 
        user_id=user.id, 
        bet=req.bet, 
        mines_count=req.mines_count, 
        mines_positions=json.dumps(mines)
    )
    db.add(game)
    
    db.add(GameHistory(user_id=user.id, game_type="mines", bet=req.bet, win_amount=0, is_win=False))
    await db.commit()
    
    return {"game_id": game_id, "new_balance": round(user.balance, 2)}

class MinesClickRequest(BaseModel):
    game_id: str
    tile_index: int

@app.post("/api/game/mines/click")
async def mines_click(req: MinesClickRequest, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """Обработка клика по клетке."""
    result = await db.execute(select(MinesGame).where(MinesGame.id == req.game_id, MinesGame.user_id == user.id, MinesGame.is_active == True))
    game = result.scalar_one_or_none()
    
    if not game: 
        raise HTTPException(status_code=404, detail="Игра не найдена или уже окончена")
    
    mines = json.loads(game.mines_positions)
    opened = json.loads(game.opened_tiles)
    
    if req.tile_index in opened: 
        raise HTTPException(status_code=400, detail="Эта клетка уже открыта")
    
    if req.tile_index in mines:
        # Попал на мину
        game.is_active = False
        db.add(GameHistory(user_id=user.id, game_type="mines", bet=game.bet, win_amount=0, is_win=False))
        await db.commit()
        return {"status": "boom", "mines": mines, "new_balance": round(user.balance, 2)}
    else:
        # Безопасная клетка
        opened.append(req.tile_index)
        game.opened_tiles = json.dumps(opened)
        
        # Расчет множителя (упрощенная формула)
        safe_count = 25 - game.mines_count
        current_mult = round(1.0 + (len(opened) * (game.mines_count / 10)), 2)
        
        await db.commit()
        return {"status": "safe", "opened": opened, "current_multiplier": current_mult}

@app.post("/api/game/mines/cashout")
async def mines_cashout(req: dict, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """Забрать выигрыш."""
    game_id = req.get("game_id")
    result = await db.execute(select(MinesGame).where(MinesGame.id == game_id, MinesGame.user_id == user.id, MinesGame.is_active == True))
    game = result.scalar_one_or_none()
    
    if not game: 
        raise HTTPException(status_code=404, detail="Игра не найдена")
    
    opened = json.loads(game.opened_tiles)
    if len(opened) == 0:
        raise HTTPException(status_code=400, detail="Вы не открыли ни одной клетки")
    
    current_mult = round(1.0 + (len(opened) * (game.mines_count / 10)), 2)
    win_amount = game.bet * current_mult
    
    game.is_active = False
    user.balance += win_amount
    
    db.add(GameHistory(user_id=user.id, game_type="mines", bet=game.bet, win_amount=win_amount, is_win=True))
    await db.commit()
    
    return {"success": True, "win_amount": round(win_amount, 2), "multiplier": current_mult, "new_balance": round(user.balance, 2)}

# --- ЭНДПОИНТЫ ПРОМО И ЛИДЕРБОРДА ---

class PromoActivateRequest(BaseModel):
    code: str

@app.post("/api/promo")
async def activate_promo(req: PromoActivateRequest, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(PromoCode).where(PromoCode.code == req.code))
    promo = result.scalar_one_or_none()
    
    if not promo or promo.uses_left <= 0:
        raise HTTPException(status_code=400, detail="Промокод недействителен или закончился")
        
    promo.uses_left -= 1
    user.balance += promo.reward
    await db.commit()
    
    return {"success": True, "reward": promo.reward, "new_balance": round(user.balance, 2)}

@app.get("/api/leaderboard")
async def get_leaderboard(db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(User).order_by(User.balance.desc()).limit(50))
    users = result.scalars().all()
    return [
        {
            "id": u.id, 
            "username": u.username or u.first_name or "Игрок", 
            "balance": round(u.balance, 2), 
            "rank": get_rank_info(u.rank_lvl)
        } for u in users
    ]

# =====================================================================
# AIOGRAM БОТ: ИНИЦИАЛИЗАЦИЯ И МЕНЮ
# =====================================================================

bot = Bot(token=BOT_TOKEN, default=types.DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher()

def main_menu():
    kb = InlineKeyboardBuilder()
    kb.button(text="👤 Профиль", callback_data="menu_profile")
    kb.button(text="🎮 Игры в чате", callback_data="menu_games")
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
            new_user = User(
                id=message.from_user.id, 
                username=message.from_user.username, 
                first_name=message.from_user.first_name or "Игрок"
            )
            session.add(new_user)
            await session.commit()
            text = f"👋 <b>Добро пожаловать в Gift Run!</b>\n\nТвой стартовый баланс: <b>1,000 монет</b>.\n\nВыбирай действие на клавиатуре ниже."
        else:
            text = f"👋 <b>С возвращением, {user.first_name}!</b>\n\nТвой баланс: <b>{int(user.balance)} монет</b>."
    
    await message.answer(text, reply_markup=main_menu())

@dp.callback_query(F.data == "menu_back")
async def menu_back(call: CallbackQuery):
    await call.message.edit_text("Главное меню:", reply_markup=main_menu())

@dp.callback_query(F.data == "menu_profile")
async def cb_profile(call: CallbackQuery):
    async with async_session() as session:
        user = await session.get(User, call.from_user.id)
        vip_status = "💎 VIP (x1.2)" if user.is_vip else "Стандарт"
        premium = "Да" if user.premium_until and user.premium_until > datetime.utcnow() else "Нет"
        rank = get_rank_info(user.rank_lvl)
        
        text = (f"👤 <b>Профиль игрока</b>\n\n"
                f"Никнейм: @{user.username}\n"
                f"Баланс: <code>{int(user.balance)}</code> монет\n"
                f"Ранг: {rank} ({user.rank_lvl} lvl)\n"
                f"Статус: {vip_status}\n"
                f"Premium: {premium}")
        
        kb = InlineKeyboardBuilder().button(text="🔙 Назад", callback_data="menu_back").as_markup()
        await call.message.edit_text(text, reply_markup=kb)

@dp.callback_query(F.data == "menu_bonus")
async def cb_bonus(call: CallbackQuery):
    async with async_session() as session:
        user = await session.get(User, call.from_user.id)
        now = datetime.utcnow()
        
        if user.last_bonus_time and now - user.last_bonus_time < timedelta(hours=1):
            wait = int(((user.last_bonus_time + timedelta(hours=1)) - now).total_seconds() // 60)
            await call.answer(f"⏳ Бонус будет доступен через {wait} мин.", show_alert=True)
            return
        
        bonus = random.choice([100, 500, 1000, 2500, 5000])
        if user.is_vip: bonus = int(bonus * 1.2)
        
        user.balance += bonus
        user.last_bonus_time = now
        await session.commit()
        await call.answer(f"🎁 Вы получили {bonus} монет!", show_alert=True)

# --- ИГРЫ В ЧАТЕ (Упрощенные версии) ---

@dp.callback_query(F.data == "menu_games")
async def cb_games(call: CallbackQuery):
    kb = InlineKeyboardBuilder()
    kb.button(text="🎰 Рулетка (24ч)", callback_data="game_roulette")
    kb.button(text="🔙 Назад", callback_data="menu_back")
    await call.message.edit_text("🎮 <b>Игры в чате</b>\n\nДоступна ежедневная рулетка. Остальные игры открывайте в Mini App!", reply_markup=kb.as_markup())

@dp.callback_query(F.data == "game_roulette")
async def cb_roulette(call: CallbackQuery):
    async with async_session() as session:
        user = await session.get(User, call.from_user.id)
        now = datetime.utcnow()
        
        if user.last_roulette_time and now - user.last_roulette_time < timedelta(hours=24):
            wait_hours = int(((user.last_roulette_time + timedelta(hours=24)) - now).total_seconds() // 3600)
            await call.answer(f"⏳ Крутите через {wait_hours} ч.", show_alert=True)
            return
            
        amounts = [500, 1000, 2500, 5000, 10000, 15000]
        weights = [0.35, 0.25, 0.2, 0.1, 0.07, 0.03]
        win = random.choices(amounts, weights=weights, k=1)[0]
        
        if user.is_vip: win = int(win * 1.2)
        
        user.balance += win
        user.last_roulette_time = now
        await session.commit()
        
        await call.answer(f"🎰 Рулетка крутится...\n\nВам выпало {win} монет!", show_alert=True)

# --- ДОНАТ (TELEGRAM STARS) ---

@dp.callback_query(F.data == "menu_donate")
async def cb_donate(call: CallbackQuery):
    kb = InlineKeyboardBuilder()
    kb.button(text="💎 VIP (500 ⭐)", callback_data="buy_vip")
    kb.button(text="⚡ Premium 7д (50 ⭐)", callback_data="buy_premium")
    kb.button(text="💰 10k Монет (100 ⭐)", callback_data="buy_coins")
    kb.button(text="🔙 Назад", callback_data="menu_back")
    kb.adjust(1)
    await call.message.edit_text("💎 <b>Магазин доната</b>\n\nВыберите товар для покупки:", reply_markup=kb.as_markup())

@dp.callback_query(F.data.startswith("buy_"))
async def process_buy(call: CallbackQuery):
    item = call.data.split("_")[1]
    prices = {"vip": (500, "VIP статус навсегда"), "premium": (50, "Premium на 7 дней"), "coins": (100, "10,000 монет")}
    price, title = prices[item]
    
    # Выставляем счет в Telegram Stars (валюта XTR)
    await bot.send_invoice(
        chat_id=call.from_user.id,
        title=title,
        description=f"Покупка в Gift Run: {title}",
        payload=f"shop_{item}_{call.from_user.id}",
        provider_token="", # Для Stars оставляем пустым
        currency="XTR",
        prices=[LabeledPrice(label=title, amount=price)]
    )
    await call.answer()

@dp.pre_checkout_query()
async def pre_checkout(query: PreCheckoutQuery):
    await query.answer(ok=True)

@dp.message(F.successful_payment)
async def success_payment(message: Message):
    payload = message.successful_payment.invoice_payload
    item = payload.split("_")[1]
    
    async with async_session() as session:
        user = await session.get(User, message.from_user.id)
        if item == "vip":
            user.is_vip = True
            text = "✅ VIP статус успешно активирован! Теперь ваш шанс выигрыша и бонусы увеличены на 20%."
        elif item == "premium":
            user.premium_until = datetime.utcnow() + timedelta(days=7)
            text = "✅ Premium подписка активирована на 7 дней!"
        elif item == "coins":
            user.balance += 10000
            text = "✅ Баланс успешно пополнен на 10,000 монет!"
            
        await session.commit()
        await message.answer(text, reply_markup=main_menu())

# =====================================================================
# АДМИН-ПАНЕЛЬ
# =====================================================================

@dp.message(Command("admin"))
async def cmd_admin(message: Message):
    if message.from_user.id != ADMIN_ID: return
    
    kb = InlineKeyboardBuilder()
    kb.button(text="👥 Пользователи", callback_data="adm_users")
    kb.button(text="📊 Статистика", callback_data="adm_stats")
    kb.button(text="🎁 Создать промо", callback_data="adm_promo")
    kb.button(text="📢 Рассылка", callback_data="adm_broadcast")
    kb.button(text="❌ Закрыть", callback_data="adm_close")
    kb.adjust(2, 2, 1)
    
    await message.answer("🔧 <b>Админ-панель Gift Run</b>\n\nВыберите действие:", reply_markup=kb.as_markup())

@dp.callback_query(F.data == "adm_stats")
async def adm_stats(call: CallbackQuery):
    async with async_session() as session:
        total_users = await session.scalar(select(func.count(User.id)))
        total_balance = await session.scalar(select(func.sum(User.balance)))
        vip_users = await session.scalar(select(func.count(User.id)).where(User.is_vip == True))
        
        text = (f"📊 <b>Статистика проекта</b>\n\n"
                f"Всего юзеров: {total_users}\n"
                f"Общий баланс: {int(total_balance or 0)} монет\n"
                f"VIP пользователей: {vip_users}")
        
        kb = InlineKeyboardBuilder().button(text="🔙 Назад", callback_data="adm_back").as_markup()
        await call.message.edit_text(text, reply_markup=kb)

@dp.callback_query(F.data == "adm_back")
async def adm_back(call: CallbackQuery):
    await cmd_admin(call.message)

@dp.callback_query(F.data == "adm_close")
async def adm_close(call: CallbackQuery):
    await call.message.delete()

# =====================================================================
# ЗАПУСК БОТА (ИНТЕГРАЦИЯ С FASTAPI)
# =====================================================================

async def run_bot_and_api():
    """Запуск FastAPI и Aiogram в одном процессе."""
    await init_db()
    
    import uvicorn
    # Запуск веб-сервера API в фоне
    config = uvicorn.Config(app, host="0.0.0.0", port=int(os.getenv("PORT", 8000)), log_level="warning")
    server = uvicorn.Server(config)
    asyncio.create_task(server.serve())
    
    print("✅ FastAPI запущен. Бот слушает Telegram...")
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(run_bot_and_api())
