"""
EAU Confessions Bot - webhook-ready, improved, async DB (aiosqlite), Render-friendly.

ENV vars required on Render:
- BOT_TOKEN       -> your Telegram bot token (DO NOT commit to repo)
- CHANNEL_ID      -> the channel ID where confessions are posted (e.g. -1001234567890)
- WEBHOOK_URL     -> https://<your-render-service>.onrender.com  (no path)
- PORT (optional) -> port to listen on (Render sets this automatically)
"""

import os
import logging
import random
import html
import time
from datetime import datetime
import asyncio
from typing import Optional, Tuple, List

import aiosqlite
from aiohttp import web

from aiogram import Bot, Dispatcher, types
from aiogram.types import (
    InlineKeyboardMarkup, InlineKeyboardButton, ParseMode,
    ReplyKeyboardMarkup, KeyboardButton
)
from aiogram.contrib.fsm_storage.memory import MemoryStorage
from aiogram.dispatcher import FSMContext
from aiogram.dispatcher.filters.state import State, StatesGroup

# ---------- CONFIG FROM ENV ----------
BOT_TOKEN = os.getenv("BOT_TOKEN")
CHANNEL_ID = int(os.getenv("CHANNEL_ID", "0"))  # set on Render
WEBHOOK_BASE = os.getenv("WEBHOOK_URL", "").rstrip("/")  # set on Render
WEBHOOK_PATH = "/webhook"
WEBHOOK_URL = f"{WEBHOOK_BASE}{WEBHOOK_PATH}" if WEBHOOK_BASE else None
APP_HOST = "0.0.0.0"
APP_PORT = int(os.getenv("PORT", 10000))

if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN is not set in env variables")

if not CHANNEL_ID:
    raise RuntimeError("CHANNEL_ID is not set in env variables")

if not WEBHOOK_BASE:
    raise RuntimeError("WEBHOOK_URL is not set in env variables (set to https://<your-service>.onrender.com)")

# ---------- Bot / Dispatcher ----------
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("eaubot")

bot = Bot(token=BOT_TOKEN)
storage = MemoryStorage()
dp = Dispatcher(bot, storage=storage)

# ---------- Constants ----------
CONFESSION_NAME = "EAU Confession"
CONFESSION_COOLDOWN = 30
COMMENT_COOLDOWN = 10

BAD_WORDS = {"badword1", "badword2", "fuck", "shit", "bitch", "asshole"}
AVATAR_EMOJIS = ["🗿","👤","👽","🤖","👻","🦊","🐼","🐵","🐥","🦄","😺","😎","🫥","🪄","🧋"]

DB_PATH = "eaubot.db"

# ---------- In-memory cooldown state ----------
_last_confession = {}
_last_comment = {}

# ---------- States ----------
class AddCommentState(StatesGroup):
    waiting_for_comment = State()

# ---------- Async DB helpers (aiosqlite) ----------
async def init_db():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
        CREATE TABLE IF NOT EXISTS confessions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            text TEXT NOT NULL,
            timestamp INTEGER NOT NULL,
            channel_message_id INTEGER,
            author_id INTEGER
        )
        """)
        await db.execute("""
        CREATE TABLE IF NOT EXISTS comments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            confession_id INTEGER NOT NULL,
            text TEXT NOT NULL,
            avatar TEXT,
            timestamp INTEGER NOT NULL
        )
        """)
        await db.commit()

async def db_execute(query: str, params: Tuple = (), fetch: bool = False, many: bool = False):
    """
    Unified helper for queries. Returns rows when fetch=True.
    """
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.cursor()
        if many:
            await cur.executemany(query, params)
            await db.commit()
            await cur.close()
            return None
        await cur.execute(query, params)
        if fetch:
            rows = await cur.fetchall()
            await db.commit()
            await cur.close()
            return [tuple(r) for r in rows]
        await db.commit()
        await cur.close()
        return None

# ---------- Helpers ----------
def check_profanity(text: str) -> bool:
    t = text.lower()
    for w in BAD_WORDS:
        if w in t:
            return True
    return False

def format_confession_message(conf_id: int, text: str) -> str:
    t = html.escape(text)
    return f"👀 <b>{CONFESSION_NAME} #{conf_id}</b>\n\n{t}\n\n#Other"

def build_channel_keyboard(conf_id: int, comment_count: int, bot_username: str) -> InlineKeyboardMarkup:
    view_url = f"https://t.me/{bot_username}?start=view_{conf_id}"
    add_url = f"https://t.me/{bot_username}?start=add_{conf_id}"
    kb = InlineKeyboardMarkup(row_width=1)
    kb.add(
        InlineKeyboardButton(f"👀 Browse Comments ({comment_count})", url=view_url),
        InlineKeyboardButton("➕ Add Comment", url=add_url)
    )
    return kb

def build_comment_page_keyboard(conf_id: int, page: int, total_pages: int) -> InlineKeyboardMarkup:
    kb = InlineKeyboardMarkup(row_width=2)
    if page > 1:
        kb.row(InlineKeyboardButton("⬅️ Prev", callback_data=f"page:{conf_id}:{page-1}"))
    if page < total_pages:
        kb.insert(InlineKeyboardButton("Next ➡️", callback_data=f"page:{conf_id}:{page+1}"))
    kb.add(InlineKeyboardButton("➕ Add Comment", url=f"https://t.me/{BOT_USERNAME}?start=add_{conf_id}"))
    return kb

def get_top_menu() -> ReplyKeyboardMarkup:
    kb = ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=False)
    kb.add(KeyboardButton("📝 Confess"))
    kb.add(KeyboardButton("👀 Browse Confessions"))
    return kb

# ---------- Bot Handlers (unchanged behaviour, adapted to async DB) ----------

@dp.message_handler(commands=["start"])
async def cmd_start(message: types.Message):
    global BOT_USERNAME
    text = "Welcome to EAU Confessions — send an anonymous confession and I'll post it.\n\n"
    await message.answer(text, reply_markup=get_top_menu())

    if message.get_args():
        arg = message.get_args()
        if arg.startswith("view_"):
            try:
                conf_id = int(arg.split("_",1)[1])
                await send_comments_page(message.chat.id, conf_id, page=1, edit_message_id=None)
                return
            except:
                pass
        if arg.startswith("add_"):
            try:
                conf_id = int(arg.split("_",1)[1])
                await message.answer("Send your comment:")
                state = dp.current_state(chat=message.chat.id, user=message.from_user.id)
                await state.update_data(confession_id=conf_id)
                await AddCommentState.waiting_for_comment.set()
                return
            except:
                pass

@dp.message_handler(commands=["help"])
async def cmd_help(message: types.Message):
    await message.answer("Use the buttons in the channel to interact with confessions.")

@dp.message_handler(lambda m: m.text in ["📝 Confess", "👀 Browse Confessions"])
async def top_menu_buttons(message: types.Message):
    if message.text == "📝 Confess":
        await message.answer("Send your confession now.", reply_markup=types.ReplyKeyboardRemove())
    else:
        await message.answer("Browse confessions:", reply_markup=types.ReplyKeyboardRemove())
        await message.answer("https://t.me/eauvents")

@dp.message_handler()
async def receive_confession(message: types.Message):
    if message.chat.type != "private":
        return
    uid = message.from_user.id
    now = time.time()
    last = _last_confession.get(uid, 0)
    if now - last < CONFESSION_COOLDOWN:
        await message.reply(f"Wait {int(CONFESSION_COOLDOWN - (now-last))}s before sending another confession.")
        return

    text = message.text.strip() if message.text else (message.caption.strip() if message.caption else "")
    if not text:
        await message.reply("Empty confession.")
        return
    if check_profanity(text):
        await message.reply("Your confession contains banned words.")
        return

    ts = int(time.time())
    await db_execute("INSERT INTO confessions (text, timestamp, author_id) VALUES (?, ?, ?)", (text, ts, uid))
    # fetch last inserted id
    rows = await db_execute("SELECT id FROM confessions ORDER BY id DESC LIMIT 1", fetch=True)
    conf_id = rows[0][0]
    formatted = format_confession_message(conf_id, text)

    try:
        sent = await bot.send_message(
            CHANNEL_ID,
            formatted,
            parse_mode=ParseMode.HTML,
            reply_markup=build_channel_keyboard(conf_id, 0, BOT_USERNAME)
        )
        await db_execute("UPDATE confessions SET channel_message_id=? WHERE id=?", (sent.message_id, conf_id))
    except Exception as e:
        logger.exception("Failed to post confession to channel")
        await message.reply("Bot cannot post in channel.")
        return

    _last_confession[uid] = now
    await message.reply(f"Posted as {CONFESSION_NAME} #{conf_id}")

@dp.message_handler(state=AddCommentState.waiting_for_comment)
async def process_comment(message: types.Message, state: FSMContext):
    data = await state.get_data()
    confession_id = data.get("confession_id")
    if not confession_id:
        await message.reply("Session expired.")
        await state.finish()
        return

    uid = message.from_user.id
    now = time.time()
    last = _last_comment.get(uid, 0)
    if now - last < COMMENT_COOLDOWN:
        await message.reply(f"Wait {int(COMMENT_COOLDOWN - (now-last))}s before commenting again.")
        await state.finish()
        return

    text = message.text.strip()
    if not text:
        await message.reply("Comment canceled.")
        await state.finish()
        return

    if check_profanity(text):
        await message.reply("Your comment contains banned words.")
        await state.finish()
        return

    avatar = random.choice(AVATAR_EMOJIS)
    ts = int(time.time())
    await db_execute(
        "INSERT INTO comments (confession_id, text, avatar, timestamp) VALUES (?, ?, ?, ?)",
        (confession_id, text, avatar, ts)
    )

    rows = await db_execute("SELECT channel_message_id FROM confessions WHERE id=?", (confession_id,), fetch=True)
    if rows and rows[0][0]:
        ch_msg = rows[0][0]
        cnt = (await db_execute("SELECT COUNT(*) FROM comments WHERE confession_id=?", (confession_id,), fetch=True))[0][0]
        try:
            await bot.edit_message_reply_markup(
                CHANNEL_ID, ch_msg,
                reply_markup=build_channel_keyboard(confession_id, cnt, BOT_USERNAME)
            )
        except Exception:
            # not critical
            logger.exception("Couldn't update channel message markup after comment")
            pass

    _last_comment[uid] = now
    await message.reply("Comment added!")
    await state.finish()

async def send_comments_page(chat_id: int, confession_id: int, page: int = 1, edit_message_id: Optional[int] = None):
    PAGE_SIZE = 4
    conf = await db_execute("SELECT id, text FROM confessions WHERE id=?", (confession_id,), fetch=True)
    if not conf:
        await bot.send_message(chat_id, "Confession not found.")
        return

    conf_text = conf[0][1]
    total = (await db_execute("SELECT COUNT(*) FROM comments WHERE confession_id=?", (confession_id,), fetch=True))[0][0]
    total_pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
    page = max(1, min(page, total_pages))
    offset = (page - 1) * PAGE_SIZE

    rows = await db_execute(
        "SELECT id, text, avatar, timestamp FROM comments WHERE confession_id=? ORDER BY id DESC LIMIT ? OFFSET ?",
        (confession_id, PAGE_SIZE, offset), fetch=True)

    body = f"👀 <b>{CONFESSION_NAME} #{confession_id}</b>\n\n{html.escape(conf_text)}\n\n"
    body += f"💬 Comments (page {page}/{total_pages}):\n\n"

    for r in rows:
        cid, ctext, avatar, ts = r
        snippet = html.escape(ctext if len(ctext) <= 250 else ctext[:247] + "...")
        body += f"{avatar} <b>Comment #{cid}</b>\n{snippet}\n\n"

    kb = build_comment_page_keyboard(confession_id, page, total_pages)

    if edit_message_id:
        try:
            await bot.edit_message_text(body, chat_id, edit_message_id, parse_mode=ParseMode.HTML, reply_markup=kb)
            return
        except Exception:
            logger.exception("Failed to edit message when sending comments page")

    await bot.send_message(chat_id, body, parse_mode=ParseMode.HTML, reply_markup=kb)

@dp.callback_query_handler(lambda c: c.data and c.data.startswith("page:"))
async def callback_page(call: types.CallbackQuery):
    await call.answer()
    _, conf, pg = call.data.split(":")
    await send_comments_page(call.from_user.id, int(conf), int(pg), edit_message_id=call.message.message_id)

# ---------- Webhook / aiohttp integration ----------
BOT_USERNAME = None

async def on_startup(app: web.Application):
    global BOT_USERNAME
    logger.info("Starting up: initializing DB and setting webhook")
    await init_db()
    me = await bot.get_me()
    BOT_USERNAME = me.username
    # Set webhook
    try:
        await bot.set_webhook(WEBHOOK_URL)
        logger.info(f"Webhook set to: {WEBHOOK_URL}")
    except Exception:
        logger.exception("Failed to set webhook")

    # store dp for aiohttp route to use if needed
    app["dispatcher"] = dp

async def on_shutdown(app: web.Application):
    logger.info("Shutting down: deleting webhook and closing storage")
    try:
        await bot.delete_webhook()
    except Exception:
        logger.exception("Failed to delete webhook")
    await dp.storage.close()
    await dp.storage.wait_closed()

async def handle_webhook(request: web.Request):
    """
    aiohttp handler for Telegram webhook POSTs to /webhook
    """
    try:
        data = await request.json()
    except Exception:
        return web.Response(status=400, text="invalid json")

    try:
        update = types.Update.to_object(data)
        await dp.process_update(update)
    except Exception:
        logger.exception("Failed to process update")
        return web.Response(status=500, text="error")
    return web.Response(status=200, text="ok")

async def health(request: web.Request):
    return web.Response(text="EAU Confessions Bot OK")

def create_app():
    app = web.Application()
    app.router.add_post(WEBHOOK_PATH, handle_webhook)
    app.router.add_get("/", health)
    app.on_startup.append(on_startup)
    app.on_shutdown.append(on_shutdown)
    return app

if __name__ == "__main__":
    # Start aiohttp app (Render will call this)
    app = create_app()
    web.run_app(app, host=APP_HOST, port=APP_PORT)
