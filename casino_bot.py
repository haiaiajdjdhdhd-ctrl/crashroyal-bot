"""CrashRoyal backend.
Virtual, non-purchasable points only. No deposits, cash-out, transfers or wagering.
Python 3.11+, aiogram 3, FastAPI, aiosqlite.
"""
from __future__ import annotations
import asyncio, base64, hashlib, hmac, io, json, logging, os, random, time
from contextlib import asynccontextmanager
from html import escape
from typing import Any
from urllib.parse import parse_qsl
import aiosqlite
from aiogram import Bot, Dispatcher, F, types
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import CommandStart, Command
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo, CallbackQuery
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
import uvicorn

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))
WEBAPP_URL = os.getenv("WEBAPP_URL", "https://YOUR-USERNAME.github.io/crashroyal/")
WEB_ORIGIN = os.getenv("WEB_ORIGIN", "*")
DB_NAME = os.getenv("DB_NAME", "crashroyal.db")
PORT = int(os.getenv("PORT", "8081"))
BONUS_COOLDOWN = 86400
BONUS_AMOUNT = 100
MINES_REWARD_PER_SAFE = 8
FLIGHT_MAX_SECONDS = 12
PROMO_CODES = {"GIFT2026": 75, "WELCOME": 50}
logging.basicConfig(level=logging.INFO)
log = logging.getLogger("crashroyal")
bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML)) if BOT_TOKEN else None
dp = Dispatcher()
rng = random.SystemRandom()
locks: dict[int, asyncio.Lock] = {}
mines_sessions: dict[int, dict[str, Any]] = {}
flight_sessions: dict[int, dict[str, Any]] = {}
avatar_cache: dict[int, tuple[float, str]] = {}

def lock_for(uid: int) -> asyncio.Lock:
    return locks.setdefault(uid, asyncio.Lock())

async def init_db():
    async with aiosqlite.connect(DB_NAME) as db:
        await db.executescript("""
        PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS users(
          user_id INTEGER PRIMARY KEY, username TEXT DEFAULT '', first_name TEXT DEFAULT '',
          balance INTEGER NOT NULL DEFAULT 0, last_bonus REAL NOT NULL DEFAULT 0,
          bonus_total INTEGER NOT NULL DEFAULT 0, games INTEGER NOT NULL DEFAULT 0, total_spent INTEGER NOT NULL DEFAULT 0,
          is_banned INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL,
          farm_last REAL NOT NULL DEFAULT 0, upgrade_level INTEGER NOT NULL DEFAULT 1
        );
        CREATE TABLE IF NOT EXISTS inventory(
          id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
          item_name TEXT NOT NULL, emoji TEXT NOT NULL, points INTEGER NOT NULL DEFAULT 0,
          created_at REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS transactions(
          id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
          amount INTEGER NOT NULL, reason TEXT NOT NULL, actor INTEGER DEFAULT 0,
          created_at REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS game_history(
          id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
          game TEXT NOT NULL, points INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS promo_uses(
          user_id INTEGER NOT NULL, code TEXT NOT NULL, created_at REAL NOT NULL,
          PRIMARY KEY(user_id,code)
        );
        CREATE TABLE IF NOT EXISTS admin_log(
          id INTEGER PRIMARY KEY AUTOINCREMENT, admin_id INTEGER NOT NULL,
          action TEXT NOT NULL, target_id INTEGER DEFAULT 0, amount INTEGER DEFAULT 0,
          created_at REAL NOT NULL
        );
        """)
        # Safe additive migrations for an existing database from the earlier build.
        migrations = {
            "users": {
                "bonus_total": "INTEGER NOT NULL DEFAULT 0",
                "games": "INTEGER NOT NULL DEFAULT 0",
                "farm_last": "REAL NOT NULL DEFAULT 0",
                "upgrade_level": "INTEGER NOT NULL DEFAULT 1",
                "total_spent": "INTEGER NOT NULL DEFAULT 0",
            },
            "inventory": {
                "emoji": "TEXT NOT NULL DEFAULT '🎁'",
                "points": "INTEGER NOT NULL DEFAULT 0",
            },
            "game_history": {
                "game": "TEXT NOT NULL DEFAULT 'legacy'",
                "points": "INTEGER NOT NULL DEFAULT 0",
                "created_at": "REAL NOT NULL DEFAULT 0",
            },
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

async def get_user(uid: int):
    async with aiosqlite.connect(DB_NAME) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("SELECT * FROM users WHERE user_id=?", (uid,))
        row = await cur.fetchone()
    if not row: raise HTTPException(404, "Пользователь не найден")
    if row["is_banned"]: raise HTTPException(403, "Аккаунт ограничен")
    return dict(row)

async def change_points(uid: int, amount: int, reason: str, actor: int = 0):
    if amount == 0: return (await get_user(uid))["balance"]
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute("UPDATE users SET balance=balance+? WHERE user_id=? AND is_banned=0 AND balance+?>=0",
                               (amount, uid, amount))
        if cur.rowcount != 1:
            await db.rollback()
            raise HTTPException(400, "Пользователь не найден или недостаточно очков")
        await db.execute("INSERT INTO transactions(user_id,amount,reason,actor,created_at) VALUES(?,?,?,?,?)",
                         (uid, amount, reason, actor, time.time()))
        cur = await db.execute("SELECT balance FROM users WHERE user_id=?", (uid,))
        balance = int((await cur.fetchone())[0])
        await db.commit()
    return balance

def verify_init_data(raw: str) -> dict | None:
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
    row = await get_user(user["id"])
    return user

class MineClick(BaseModel):
    index: int = Field(ge=0, le=24)
class PromoRequest(BaseModel):
    code: str = Field(min_length=2, max_length=32)

@asynccontextmanager
async def lifespan(_: FastAPI):
    await init_db()
    yield

app = FastAPI(title="CrashRoyal API", lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=[WEB_ORIGIN] if WEB_ORIGIN != "*" else ["*"],
                   allow_methods=["GET","POST"], allow_headers=["Content-Type","X-Telegram-Init-Data"])

@app.get("/health")
async def health(): return {"ok": True, "service": "CrashRoyal"}

@app.get("/")
async def root_status():
    # Serve the Mini App from the same origin as the API to avoid CORS/API URL mistakes.
    index_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "index.html")
    if os.path.isfile(index_path):
        return FileResponse(index_path, media_type="text/html")
    return {"service":"CrashRoyal API","status":"online","health":"/health","hint":"Place index.html beside main.py"}

async def telegram_avatar_data(uid: int, provided: str = "") -> str:
    if provided:
        return provided
    cached = avatar_cache.get(uid)
    if cached and time.time() - cached[0] < 3600:
        return cached[1]
    if not bot:
        return ""
    try:
        photos = await bot.get_user_profile_photos(uid, limit=1)
        if not photos.photos:
            return ""
        photo = photos.photos[0][-1]
        file_info = await bot.get_file(photo.file_id)
        buffer = io.BytesIO()
        await bot.download_file(file_info.file_path, destination=buffer)
        encoded = base64.b64encode(buffer.getvalue()).decode("ascii")
        data_uri = "data:image/jpeg;base64," + encoded
        avatar_cache[uid] = (time.time(), data_uri)
        return data_uri
    except Exception:
        log.exception("Could not load Telegram avatar for %s", uid)
        return ""

@app.get("/api/profile")
async def profile(request: Request):
    u = await auth_user(request); row = await get_user(u["id"])
    async with aiosqlite.connect(DB_NAME) as db:
        cur = await db.execute("SELECT COUNT(*) FROM inventory WHERE user_id=?", (u["id"],))
        inv_count = (await cur.fetchone())[0]
    level = int(row.get("upgrade_level", 1))
    display_name = (u.get("first_name", "") + (" " + u.get("last_name", "") if u.get("last_name") else "")).strip() or "Игрок"
    return {"id":u["id"],"name":display_name,"username":u.get("username", ""),"photo":await telegram_avatar_data(u["id"],u.get("photo_url", "")),
            "level":level,"total_spent":row.get("total_spent", 0),
            "balance":row["balance"],"last_bonus":row["last_bonus"],
            "bonus_total":row["bonus_total"],"bonus_available":time.time()-row["last_bonus"]>=BONUS_COOLDOWN,
            "games":row["games"],"inventory_count":inv_count,"achievements":min(9,row["games"]//3)}

@app.post("/api/bonus")
async def bonus(request: Request):
    u=await auth_user(request); uid=u["id"]
    async with lock_for(uid):
        row=await get_user(uid)
        if time.time()-row["last_bonus"]<BONUS_COOLDOWN: raise HTTPException(429,"Ежедневный бонус уже получен")
        now=time.time()
        async with aiosqlite.connect(DB_NAME) as db:
            await db.execute("BEGIN IMMEDIATE")
            cur=await db.execute("UPDATE users SET balance=balance+?,last_bonus=?,bonus_total=bonus_total+? WHERE user_id=? AND last_bonus=?",
                                 (BONUS_AMOUNT,now,BONUS_AMOUNT,uid,row["last_bonus"]))
            if cur.rowcount!=1: await db.rollback(); raise HTTPException(409,"Бонус уже получен")
            await db.execute("INSERT INTO transactions(user_id,amount,reason,created_at) VALUES(?,?,?,?)",(uid,BONUS_AMOUNT,"daily_bonus",now))
            await db.execute("INSERT INTO game_history(user_id,game,points,created_at) VALUES(?,?,?,?)",(uid,"daily_bonus",BONUS_AMOUNT,now))
            cur=await db.execute("SELECT balance FROM users WHERE user_id=?",(uid,)); balance=(await cur.fetchone())[0]
            await db.commit()
        return {"amount":BONUS_AMOUNT,"balance":balance}

@app.get("/api/inventory")
async def inventory(request: Request):
    u=await auth_user(request)
    async with aiosqlite.connect(DB_NAME) as db:
        db.row_factory=aiosqlite.Row
        cur=await db.execute("SELECT id,item_name,emoji,points FROM inventory WHERE user_id=? ORDER BY id DESC",(u["id"],))
        rows=await cur.fetchall()
    return {"items":[{"id":x["id"],"name":x["item_name"],"emoji":x["emoji"],"points":x["points"]} for x in rows]}

@app.get("/api/leaderboard")
async def leaderboard(request: Request):
    await auth_user(request)
    async with aiosqlite.connect(DB_NAME) as db:
        cur=await db.execute("SELECT first_name,balance FROM users WHERE is_banned=0 ORDER BY balance DESC LIMIT 20")
        rows=await cur.fetchall()
    return {"items":[{"name":x[0] or "Игрок","balance":x[1]} for x in rows]}

@app.post("/api/mines/start")
async def mines_start(request: Request):
    u=await auth_user(request); uid=u["id"]
    async with lock_for(uid):
        if uid in mines_sessions: raise HTTPException(409,"Раунд уже идёт")
        mines_sessions[uid]={"mines":set(rng.sample(range(25),5)),"opened":set(),"started":time.time()}
    return {"started":True}

@app.post("/api/mines/click")
async def mines_click(request: Request, data: MineClick):
    u=await auth_user(request); uid=u["id"]
    async with lock_for(uid):
        game=mines_sessions.get(uid)
        if not game: raise HTTPException(400,"Сначала начни раунд")
        if data.index in game["opened"]: raise HTTPException(409,"Клетка уже открыта")
        if data.index in game["mines"]:
            revealed=sorted(game["mines"]); del mines_sessions[uid]
            async with aiosqlite.connect(DB_NAME) as db:
                await db.execute("UPDATE users SET games=games+1 WHERE user_id=?",(uid,))
                await db.execute("INSERT INTO game_history(user_id,game,points,created_at) VALUES(?,?,?,?)",(uid,"mines",0,time.time()))
                await db.commit()
            return {"is_safe":False,"revealed":revealed}
        game["opened"].add(data.index)
        points=len(game["opened"])*MINES_REWARD_PER_SAFE
        return {"is_safe":True,"round_points":points}

@app.post("/api/mines/finish")
async def mines_finish(request: Request):
    u=await auth_user(request); uid=u["id"]
    async with lock_for(uid):
        game=mines_sessions.pop(uid,None)
        if not game or not game["opened"]: raise HTTPException(400,"Нет открытых безопасных клеток")
        awarded=len(game["opened"])*MINES_REWARD_PER_SAFE
        balance=await change_points(uid,awarded,"mines_reward")
        async with aiosqlite.connect(DB_NAME) as db:
            await db.execute("UPDATE users SET games=games+1 WHERE user_id=?",(uid,))
            await db.execute("INSERT INTO game_history(user_id,game,points,created_at) VALUES(?,?,?,?)",(uid,"mines",awarded,time.time()))
            await db.commit()
        return {"awarded":awarded,"balance":balance}

@app.post("/api/flight/start")
async def flight_start(request: Request):
    u=await auth_user(request); uid=u["id"]
    async with lock_for(uid):
        if uid in flight_sessions: raise HTTPException(409,"Полёт уже идёт")
        flight_sessions[uid]={"started":time.time()}
    return {"started":True}

@app.post("/api/flight/stop")
async def flight_stop(request: Request):
    u=await auth_user(request); uid=u["id"]
    async with lock_for(uid):
        game=flight_sessions.pop(uid,None)
        if not game: raise HTTPException(400,"Нет активного полёта")
        elapsed=min(FLIGHT_MAX_SECONDS,max(0,time.time()-game["started"]))
        points=min(120,int(elapsed*10))
        balance=await change_points(uid,points,"flight_activity")
        async with aiosqlite.connect(DB_NAME) as db:
            await db.execute("UPDATE users SET games=games+1 WHERE user_id=?",(uid,))
            await db.execute("INSERT INTO game_history(user_id,game,points,created_at) VALUES(?,?,?,?)",(uid,"flight",points,time.time()))
            await db.commit()
        return {"awarded":points,"balance":balance,"multiplier":round(1+elapsed*.22+elapsed*elapsed*.025,2)}

@app.post("/api/upgrade/collect")
async def upgrade_collect(request: Request):
    """A fixed-price collection upgrade; no random outcome or stake mechanic."""
    u=await auth_user(request); uid=u["id"]; cost=50
    async with lock_for(uid):
        async with aiosqlite.connect(DB_NAME) as db:
            await db.execute("BEGIN IMMEDIATE")
            cur=await db.execute("SELECT balance,upgrade_level,is_banned FROM users WHERE user_id=?",(uid,))
            row=await cur.fetchone()
            if not row or row[2]:
                await db.rollback(); raise HTTPException(403,"Аккаунт недоступен")
            if row[0] < cost:
                await db.rollback(); raise HTTPException(400,f"Нужно {cost} очков для улучшения")
            level=int(row[1])+1
            await db.execute("UPDATE users SET balance=balance-?,total_spent=total_spent+?,upgrade_level=?,games=games+1 WHERE user_id=?",(cost,cost,level,uid))
            await db.execute("INSERT INTO transactions(user_id,amount,reason,created_at) VALUES(?,?,?,?)",(uid,-cost,"collection_upgrade",time.time()))
            await db.execute("INSERT INTO inventory(user_id,item_name,emoji,points,created_at) VALUES(?,?,?,?,?)",
                             (uid,f"Элемент уровня {level}",["💎","🪄","👑","🌟"][level%4],level*10,time.time()))
            await db.execute("INSERT INTO game_history(user_id,game,points,created_at) VALUES(?,?,?,?)",(uid,"upgrade",0,time.time()))
            cur=await db.execute("SELECT balance FROM users WHERE user_id=?",(uid,)); balance=int((await cur.fetchone())[0])
            await db.commit()
        return {"level":level,"balance":balance,"spent":cost}

@app.post("/api/farm/collect")
async def farm_collect(request: Request):
    u=await auth_user(request); uid=u["id"]
    async with lock_for(uid):
        row=await get_user(uid); now=time.time()
        if now-row["farm_last"]<3600: raise HTTPException(429,"Ферма восстановится через час")
        amount=20
        async with aiosqlite.connect(DB_NAME) as db:
            await db.execute("UPDATE users SET farm_last=? WHERE user_id=?",(now,uid)); await db.commit()
        balance=await change_points(uid,amount,"farm_collect")
        return {"amount":amount,"balance":balance}

@app.post("/api/promo")
async def promo(request: Request, data: PromoRequest):
    u=await auth_user(request); uid=u["id"]; code=data.code.upper()
    amount=PROMO_CODES.get(code)
    if amount is None: raise HTTPException(404,"Промокод не найден")
    async with lock_for(uid):
        async with aiosqlite.connect(DB_NAME) as db:
            await db.execute("BEGIN IMMEDIATE")
            try:
                await db.execute("INSERT INTO promo_uses(user_id,code,created_at) VALUES(?,?,?)",(uid,code,time.time()))
            except aiosqlite.IntegrityError:
                await db.rollback()
                raise HTTPException(409,"Этот промокод уже использован")
            cur=await db.execute("UPDATE users SET balance=balance+? WHERE user_id=? AND is_banned=0",(amount,uid))
            if cur.rowcount!=1:
                await db.rollback()
                raise HTTPException(403,"Аккаунт недоступен")
            await db.execute("INSERT INTO transactions(user_id,amount,reason,created_at) VALUES(?,?,?,?)",(uid,amount,"promo:"+code,time.time()))
            cur=await db.execute("SELECT balance FROM users WHERE user_id=?",(uid,))
            balance=(await cur.fetchone())[0]
            await db.commit()
    return {"amount":amount,"balance":balance}

# ── Telegram bot and admin panel ──────────────────────────────────────────────
def admin_only(uid:int)->bool: return ADMIN_ID>0 and uid==ADMIN_ID
def admin_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[
      [InlineKeyboardButton(text="📊 Статистика",callback_data="adm:stats"),
       InlineKeyboardButton(text="👥 Игроки",callback_data="adm:users")],
      [InlineKeyboardButton(text="🔎 Найти игрока",callback_data="adm:find"),
       InlineKeyboardButton(text="🧾 Последние операции",callback_data="adm:tx")],
      [InlineKeyboardButton(text="➕ Начислить очки",callback_data="adm:credit"),
       InlineKeyboardButton(text="➖ Списать очки",callback_data="adm:debit")],
      [InlineKeyboardButton(text="🚫 Блокировка",callback_data="adm:ban"),
       InlineKeyboardButton(text="✅ Разблокировка",callback_data="adm:unban")]
    ])
def back_admin():
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⬅️ В меню",callback_data="adm:home")]])

@dp.message(CommandStart())
async def start_cmd(message:types.Message):
    u=message.from_user
    await ensure_user(u.id,u.username or "",u.first_name or "")
    row=await get_user(u.id)
    kb=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🎮 Открыть CrashRoyal",web_app=WebAppInfo(url=WEBAPP_URL))]])
    await message.answer(f"👑 <b>CrashRoyal</b>\n\nПривет, {escape(u.first_name or 'игрок')}!\n◉ Очки: <b>{row['balance']}</b>",reply_markup=kb)

@dp.message(Command("admin"))
async def admin_cmd(message:types.Message):
    if not admin_only(message.from_user.id): return
    await message.answer("👑 <b>CrashRoyal · Администрирование</b>\nВыбери действие:",reply_markup=admin_keyboard())

@dp.message(Command("user"))
async def user_cmd(message:types.Message):
    if not admin_only(message.from_user.id): return
    parts=(message.text or "").split()
    if len(parts)!=2 or not parts[1].isdigit():
        await message.answer("Использование: <code>/user TELEGRAM_ID</code>"); return
    await show_admin_user(message,int(parts[1]))

async def show_admin_user(message_or_query,uid:int):
    async with aiosqlite.connect(DB_NAME) as db:
        db.row_factory=aiosqlite.Row
        cur=await db.execute("SELECT * FROM users WHERE user_id=?",(uid,)); r=await cur.fetchone()
    if not r:
        text_msg="Пользователь не найден"
        if isinstance(message_or_query,types.Message): await message_or_query.answer(text_msg)
        else: await message_or_query.message.edit_text(text_msg,reply_markup=back_admin())
        return
    text_msg=(f"👤 <b>Игрок {uid}</b>\nИмя: {escape(r['first_name'] or '—')}\n"
              f"Username: @{escape(r['username'] or '—')}\nБаланс: <b>{r['balance']}</b>\n"
              f"Раундов: {r['games']}\nСтатус: {'Заблокирован' if r['is_banned'] else 'Активен'}")
    if isinstance(message_or_query,types.Message): await message_or_query.answer(text_msg)
    else: await message_or_query.message.edit_text(text_msg,reply_markup=back_admin())

@dp.callback_query(F.data.startswith("adm:"))
async def admin_callback(c:CallbackQuery):
    if not admin_only(c.from_user.id):
        await c.answer("Нет доступа",show_alert=True); return
    action=c.data.split(":",1)[1]
    await c.answer()
    if action=="home":
        await c.message.edit_text("👑 <b>CrashRoyal · Администрирование</b>\nВыбери действие:",reply_markup=admin_keyboard())
    elif action=="stats":
        async with aiosqlite.connect(DB_NAME) as db:
            cur=await db.execute("SELECT COUNT(*),COALESCE(SUM(balance),0),COALESCE(SUM(games),0) FROM users WHERE is_banned=0")
            users,points,games=await cur.fetchone()
            cur=await db.execute("SELECT COUNT(*) FROM users WHERE created_at>?",(time.time()-86400,))
            new_users=(await cur.fetchone())[0]
        await c.message.edit_text(f"📊 <b>Статистика</b>\nИгроков: {users}\nНовых за 24ч: {new_users}\nОчков в системе: {points}\nЗавершённых активностей: {games}",reply_markup=back_admin())
    elif action=="users":
        async with aiosqlite.connect(DB_NAME) as db:
            cur=await db.execute("SELECT user_id,first_name,balance FROM users ORDER BY created_at DESC LIMIT 10")
            rows=await cur.fetchall()
        lines=[f"• <code>{x[0]}</code> · {escape(x[1] or 'Игрок')} · {x[2]} оч." for x in rows]
        await c.message.edit_text("👥 <b>Последние игроки</b>\n"+"\n".join(lines or ["Пока пусто"]),reply_markup=back_admin())
    elif action=="tx":
        async with aiosqlite.connect(DB_NAME) as db:
            cur=await db.execute("SELECT user_id,amount,reason,created_at FROM transactions ORDER BY id DESC LIMIT 12")
            rows=await cur.fetchall()
        lines=[f"• <code>{x[0]}</code> · {'+' if x[1]>=0 else ''}{x[1]} · {escape(x[2])}" for x in rows]
        await c.message.edit_text("🧾 <b>Последние операции</b>\n"+"\n".join(lines or ["Операций пока нет"]),reply_markup=back_admin())
    elif action in {"find","credit","debit","ban","unban"}:
        hints={"find":"Отправь ID игрока:","credit":"Отправь: ID СУММА для начисления очков.","debit":"Отправь: ID СУММА для списания очков.","ban":"Отправь ID игрока для блокировки.","unban":"Отправь ID игрока для разблокировки."}
        admin_pending[c.from_user.id]=action
        await c.message.edit_text("✍️ "+hints[action],reply_markup=back_admin())

admin_pending:dict[int,str]={}
@dp.message()
async def admin_text(message:types.Message):
    uid=message.from_user.id
    if not admin_only(uid) or uid not in admin_pending: return
    action=admin_pending.pop(uid)
    parts=(message.text or "").split()
    try:
        target=int(parts[0])
        if action=="find":
            await show_admin_user(message,target); return
        if action in {"credit","debit"}:
            if len(parts)!=2: raise ValueError
            amount=int(parts[1])
            if amount<=0 or amount>10_000_000: raise ValueError
            row=await get_user(target) if action=="debit" else None
            delta=amount if action=="credit" else -amount
            balance=await change_points(target,delta,"admin_"+action,uid)
            async with aiosqlite.connect(DB_NAME) as db:
                await db.execute("INSERT INTO admin_log(admin_id,action,target_id,amount,created_at) VALUES(?,?,?,?,?)",
                                 (uid,action,target,delta,time.time())); await db.commit()
            await message.answer(f"✅ Баланс <code>{target}</code>: <b>{balance}</b> очков")
        elif action in {"ban","unban"}:
            async with aiosqlite.connect(DB_NAME) as db:
                cur=await db.execute("UPDATE users SET is_banned=? WHERE user_id=?",(1 if action=="ban" else 0,target))
                await db.execute("INSERT INTO admin_log(admin_id,action,target_id,created_at) VALUES(?,?,?,?)",(uid,action,target,time.time()))
                await db.commit()
            if cur.rowcount!=1: await message.answer("Пользователь не найден")
            else: await message.answer("✅ Готово")
    except (ValueError,IndexError):
        await message.answer("Неверный формат. Открой /admin и повтори действие.")
    except HTTPException as e:
        await message.answer(escape(str(e.detail)))

async def run_bot():
    if not bot: return
    await bot.delete_webhook(drop_pending_updates=True)
    await dp.start_polling(bot)

async def main():
    config=uvicorn.Config(app,host="0.0.0.0",port=PORT,log_level="info")
    server=uvicorn.Server(config); task=asyncio.create_task(server.serve())
    try: await run_bot()
    finally:
        server.should_exit=True
        await task
        if bot: await bot.session.close()

if __name__=="__main__":
    asyncio.run(main())
