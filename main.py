import asyncio
import logging
import os
import json
import hmac
import hashlib
import base64
import time
from pathlib import Path
from urllib.parse import parse_qsl
from aiohttp import web
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

import aiosqlite
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    Message, CallbackQuery, ReplyKeyboardMarkup, KeyboardButton,
    InlineKeyboardMarkup, InlineKeyboardButton, BotCommand, WebAppInfo
)
from dotenv import load_dotenv

load_dotenv()
logging.basicConfig(level=logging.INFO)
TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_IDS = {int(x.strip()) for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip().isdigit()}
DB = "star_shop.db"
try:
    PRICE = Decimal(os.getenv("PRICE_PER_STAR_UAH", "0.82").replace(",", "."))
except InvalidOperation:
    PRICE = Decimal("0.82")
PAYMENT = os.getenv("PAYMENT_DETAILS", "Свяжитесь с поддержкой для инструкции по оплате.")
SUPPORT = os.getenv("SUPPORT_CONTACT", "@your_support")
RULES = os.getenv("SHOP_RULES", "Уточняйте условия у поддержки.")
SPONSOR = os.getenv("SPONSORSHIP_INFO", "Свяжитесь с поддержкой.")

if not TOKEN or TOKEN == "PASTE_BOT_TOKEN_HERE":
    raise RuntimeError("Set BOT_TOKEN in Render Environment")

bot = Bot(TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher(storage=MemoryStorage())

WEBAPP_URL = os.getenv("WEBAPP_URL", "").strip()
MENU_ROWS = [
    [KeyboardButton(text="⭐ Купить Telegram Stars"), KeyboardButton(text="☎️ Калькулятор")],
    [KeyboardButton(text="🛒 Моя корзина"), KeyboardButton(text="🔥 Мои покупки")],
    [KeyboardButton(text="🤯 Вип"), KeyboardButton(text="🪪 Профиль")],
    [KeyboardButton(text="📞 Поддержка"), KeyboardButton(text="📜 Правила магазина")],
    [KeyboardButton(text="💲 Спонсорство")],
]
if WEBAPP_URL:
    MENU_ROWS.insert(0, [KeyboardButton(text="🚀 Открыть STAR SHOP", web_app=WebAppInfo(url=WEBAPP_URL))])
MENU = ReplyKeyboardMarkup(keyboard=MENU_ROWS, resize_keyboard=True)

class Flow(StatesGroup):
    quantity = State()
    calculator = State()

def fmt(amount):
    return f"{Decimal(str(amount)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP):.2f} ₴"

def cost(q):
    return (PRICE * q).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

def admin(uid):
    return uid in ADMIN_IDS

async def db_init():
    async with aiosqlite.connect(DB) as d:
        await d.execute("""CREATE TABLE IF NOT EXISTS users(
            user_id INTEGER PRIMARY KEY, username TEXT, full_name TEXT,
            joined_at TEXT DEFAULT CURRENT_TIMESTAMP, is_vip INTEGER DEFAULT 0)""")
        await d.execute("""CREATE TABLE IF NOT EXISTS carts(
            user_id INTEGER PRIMARY KEY, quantity INTEGER DEFAULT 0)""")
        await d.execute("""CREATE TABLE IF NOT EXISTS orders(
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, quantity INTEGER,
            amount REAL, status TEXT, proof_id TEXT,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP, updated_at TEXT DEFAULT CURRENT_TIMESTAMP)""")
        await d.execute("CREATE TABLE IF NOT EXISTS cart_items(id INTEGER PRIMARY KEY AUTOINCREMENT,user_id INTEGER NOT NULL,quantity INTEGER NOT NULL,created_at TEXT DEFAULT CURRENT_TIMESTAMP)")
        await d.execute("CREATE TABLE IF NOT EXISTS order_items(id INTEGER PRIMARY KEY AUTOINCREMENT,order_id INTEGER NOT NULL,quantity INTEGER NOT NULL)")
        await d.execute("CREATE TABLE IF NOT EXISTS sponsorships(id INTEGER PRIMARY KEY AUTOINCREMENT,user_id INTEGER NOT NULL,amount INTEGER NOT NULL,status TEXT DEFAULT 'pending',created_at TEXT DEFAULT CURRENT_TIMESTAMP)")
        await d.execute("CREATE TABLE IF NOT EXISTS user_avatars(user_id INTEGER PRIMARY KEY,mode TEXT DEFAULT 'initial',avatar_url TEXT)")
        # Migrations for databases created by the previous bot version.
        for statement in ["ALTER TABLE users ADD COLUMN avatar_mode TEXT DEFAULT 'initial'", "ALTER TABLE users ADD COLUMN avatar_value TEXT"]:
            try: await d.execute(statement)
            except Exception: pass
        await d.execute("INSERT INTO cart_items(user_id,quantity) SELECT c.user_id,c.quantity FROM carts c WHERE c.quantity>0 AND NOT EXISTS(SELECT 1 FROM cart_items i WHERE i.user_id=c.user_id)")
        await d.commit()

async def register(u):
    async with aiosqlite.connect(DB) as d:
        await d.execute("""INSERT INTO users(user_id,username,full_name) VALUES(?,?,?)
            ON CONFLICT(user_id) DO UPDATE SET username=excluded.username,full_name=excluded.full_name""",
            (u.id, u.username or "", u.full_name or ""))
        await d.execute("INSERT OR IGNORE INTO carts(user_id,quantity) VALUES(?,0)", (u.id,))
        await d.commit()

async def cart_get(uid):
    async with aiosqlite.connect(DB) as d:
        c = await d.execute("SELECT quantity FROM carts WHERE user_id=?", (uid,))
        r = await c.fetchone()
        return r[0] if r else 0

async def cart_set(uid, q):
    async with aiosqlite.connect(DB) as d:
        await d.execute("INSERT INTO carts(user_id,quantity) VALUES(?,?) ON CONFLICT(user_id) DO UPDATE SET quantity=excluded.quantity", (uid, q))
        await d.commit()

async def order_get(oid):
    async with aiosqlite.connect(DB) as d:
        d.row_factory = aiosqlite.Row
        c = await d.execute("""SELECT o.*,u.username,u.full_name FROM orders o
            LEFT JOIN users u ON u.user_id=o.user_id WHERE o.id=?""", (oid,))
        r = await c.fetchone()
        return dict(r) if r else None

async def order_status(oid, status, proof=None):
    async with aiosqlite.connect(DB) as d:
        if proof:
            await d.execute("UPDATE orders SET status=?,proof_id=?,updated_at=CURRENT_TIMESTAMP WHERE id=?", (status, proof, oid))
        else:
            await d.execute("UPDATE orders SET status=?,updated_at=CURRENT_TIMESTAMP WHERE id=?", (status, oid))
        await d.commit()

async def notify_admins(text):
    for aid in ADMIN_IDS:
        try:
            await bot.send_message(aid, text)
        except Exception:
            logging.exception("Admin notification failed")

def admin_kb(oid, include_paid=True):
    rows = []
    if include_paid:
        rows.append([InlineKeyboardButton(text="✅ Подтвердить оплату", callback_data=f"paid:{oid}"),
                     InlineKeyboardButton(text="❌ Отклонить", callback_data=f"reject:{oid}")])
    rows.append([InlineKeyboardButton(text="📦 Выдано — завершить", callback_data=f"done:{oid}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)

def order_description(o):
    username = "@" + o["username"] if o.get("username") else "не указан"
    return (f"🧾 <b>Заказ №{o['id']}</b>\nПокупатель: {o.get('full_name') or '—'} ({username})\n"
            f"ID: <code>{o['user_id']}</code>\nКоличество: <b>{o['quantity']} ⭐</b>\n"
            f"Сумма: <b>{fmt(o['amount'])}</b>\nСтатус: <code>{o['status']}</code>")

async def checkout(message, uid):
    q = await cart_get(uid)
    if q <= 0:
        await message.answer("Корзина пуста.")
        return
    amount = cost(q)
    async with aiosqlite.connect(DB) as d:
        c = await d.execute("INSERT INTO orders(user_id,quantity,amount,status) VALUES(?,?,?,'awaiting_payment')",
                            (uid, q, float(amount)))
        oid = c.lastrowid
        await d.execute("UPDATE carts SET quantity=0 WHERE user_id=?", (uid,))
        await d.commit()
    await message.answer(
        f"🧾 <b>Заказ №{oid} создан</b>\n{q} ⭐ — <b>{fmt(amount)}</b>\n\n"
        f"💳 <b>Инструкция по оплате:</b>\n{PAYMENT}\n\n"
        "После оплаты отправьте скриншот или файл подтверждения сюда. "
        "Администратор проверит платёж вручную. Не отправляйте CVV, пароли или коды.")
    await notify_admins(f"🆕 Новый заказ №{oid}: пользователь {uid}, {q} ⭐, {fmt(amount)}")

@dp.message(CommandStart())
async def start(m: Message, state: FSMContext):
    await state.clear()
    await register(m.from_user)
    await m.answer(f"Привет, <b>{m.from_user.full_name}</b>!\nДобро пожаловать в ⭐ <b>STAR SHOP</b>.", reply_markup=MENU)

@dp.message(Command("cancel"))
async def cancel(m: Message, state: FSMContext):
    await state.clear()
    await m.answer("Действие отменено.", reply_markup=MENU)

@dp.message(F.text == "⭐ Купить Telegram Stars")
async def buy(m: Message, state: FSMContext):
    await state.set_state(Flow.quantity)
    await m.answer(f"Введите количество Stars (от 50 до 1 000 000).\nЦена: {fmt(PRICE)} за 1 ⭐. Для отмены /cancel")

@dp.message(Flow.quantity)
async def quantity(m: Message, state: FSMContext):
    try:
        q = int((m.text or "").strip())
        if not 50 <= q <= 1_000_000: raise ValueError
    except ValueError:
        await m.answer("Введите целое число от 50 до 1 000 000.")
        return
    await state.clear()
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="➕ В корзину", callback_data=f"add:{q}")],
        [InlineKeyboardButton(text="⚡ Заказать сейчас", callback_data=f"now:{q}")]
    ])
    await m.answer(f"Выбрано: <b>{q} ⭐</b>\nСтоимость: <b>{fmt(cost(q))}</b>", reply_markup=kb)

@dp.callback_query(F.data.startswith("add:"))
async def add_cart(c: CallbackQuery):
    q = int(c.data.split(":")[1])
    new = await cart_get(c.from_user.id) + q
    if new > 1_000_000:
        await c.answer("Слишком большое количество", show_alert=True); return
    await cart_set(c.from_user.id, new)
    await c.answer("Добавлено в корзину")
    await c.message.answer(f"🛒 В корзине: {new} ⭐ — {fmt(cost(new))}", reply_markup=MENU)

@dp.callback_query(F.data.startswith("now:"))
async def now(c: CallbackQuery):
    q = int(c.data.split(":")[1])
    await cart_set(c.from_user.id, q)
    await c.answer()
    await checkout(c.message, c.from_user.id)

@dp.message(F.text == "🛒 Моя корзина")
async def cart(m: Message):
    q = await cart_get(m.from_user.id)
    if not q:
        await m.answer("🛒 Корзина пуста."); return
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="➖ Уменьшить на 1", callback_data="minus"),
         InlineKeyboardButton(text="🗑 Очистить", callback_data="clear")],
        [InlineKeyboardButton(text="✅ Оформить заказ", callback_data="checkout")]
    ])
    await m.answer(f"🛒 <b>Корзина</b>\n{q} ⭐\nИтого: <b>{fmt(cost(q))}</b>", reply_markup=kb)

@dp.callback_query(F.data == "minus")
async def minus(c: CallbackQuery):
    q = max(0, await cart_get(c.from_user.id)-1)
    await cart_set(c.from_user.id, q)
    await c.answer("Корзина обновлена")
    if q:
        await c.message.edit_text(f"🛒 <b>Корзина</b>\n{q} ⭐\nИтого: <b>{fmt(cost(q))}</b>",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="➖ Уменьшить на 1", callback_data="minus"),
                 InlineKeyboardButton(text="🗑 Очистить", callback_data="clear")],
                [InlineKeyboardButton(text="✅ Оформить заказ", callback_data="checkout")]]))
    else:
        await c.message.edit_text("🛒 Корзина пуста.")

@dp.callback_query(F.data == "clear")
async def clear(c: CallbackQuery):
    await cart_set(c.from_user.id, 0)
    await c.answer("Корзина очищена")
    await c.message.edit_text("🛒 Корзина очищена.")

@dp.callback_query(F.data == "checkout")
async def checkout_cb(c: CallbackQuery):
    await c.answer()
    await checkout(c.message, c.from_user.id)

@dp.message(F.text == "☎️ Калькулятор")
async def calc(m: Message, state: FSMContext):
    await state.set_state(Flow.calculator)
    await m.answer("Введите количество Stars для расчёта. Для отмены /cancel")

@dp.message(Flow.calculator)
async def calc_input(m: Message, state: FSMContext):
    try:
        q = int((m.text or "").strip())
        if not 50 <= q <= 1_000_000: raise ValueError
    except ValueError:
        await m.answer("Введите целое число от 50 до 1 000 000."); return
    await state.clear()
    await m.answer(f"🧮 {q} ⭐ × {fmt(PRICE)} = <b>{fmt(cost(q))}</b>", reply_markup=MENU)

@dp.message(F.text == "🔥 Мои покупки")
async def purchases(m: Message):
    async with aiosqlite.connect(DB) as d:
        c = await d.execute("SELECT id,quantity,amount,status FROM orders WHERE user_id=? ORDER BY id DESC", (m.from_user.id,))
        rows = await c.fetchall()
    if not rows:
        await m.answer("Покупок пока нет."); return
    labels = {"awaiting_payment":"ожидает оплаты","payment_review":"проверяется","paid":"оплата подтверждена, ожидает выдачи","completed":"выполнен","rejected":"отклонён"}
    out = ["🔥 <b>Мои покупки</b>"]
    for oid,q,a,s in rows:
        out.append(f"\n№{oid}: {q} ⭐ — {fmt(a)}\nСтатус: {labels.get(s,s)}")
    await m.answer("\n".join(out))

@dp.message(F.text == "🤯 Вип")
async def vip(m: Message):
    async with aiosqlite.connect(DB) as d:
        c = await d.execute("SELECT is_vip FROM users WHERE user_id=?", (m.from_user.id,))
        r = await c.fetchone()
    await m.answer(f"🤯 VIP: <b>{'активен ⭐' if r and r[0] else 'не активирован'}</b>\nУсловия: {SUPPORT}")

@dp.message(F.text == "🪪 Профиль")
async def profile(m: Message):
    async with aiosqlite.connect(DB) as d:
        c = await d.execute("SELECT joined_at,is_vip FROM users WHERE user_id=?", (m.from_user.id,)); u = await c.fetchone()
        c = await d.execute("SELECT COUNT(*),COALESCE(SUM(quantity),0),COALESCE(SUM(amount),0) FROM orders WHERE user_id=? AND status='completed'", (m.from_user.id,)); s = await c.fetchone()
    await m.answer(f"🪪 <b>Профиль</b>\nИмя: {m.from_user.full_name}\nID: <code>{m.from_user.id}</code>\n"
        f"Username: @{m.from_user.username or 'не указан'}\nРегистрация: {u[0] if u else '—'}\nVIP: {'Да' if u and u[1] else 'Нет'}\n\n"
        f"Выполнено покупок: <b>{s[0]}</b>\nПолучено Stars: <b>{s[1]} ⭐</b>\nПотрачено: <b>{fmt(s[2])}</b>")

@dp.message(F.text == "📞 Поддержка")
async def support(m: Message): await m.answer(f"📞 Поддержка: {SUPPORT}")

@dp.message(F.text == "📜 Правила магазина")
async def rules(m: Message): await m.answer(f"📜 <b>Правила магазина</b>\n{RULES}")

@dp.message(F.text == "💲 Спонсорство")
async def sponsor(m: Message): await m.answer(f"💲 <b>Спонсорство</b>\n{SPONSOR}")

async def receive_proof(m: Message, file_id: str, as_photo: bool):
    async with aiosqlite.connect(DB) as d:
        c = await d.execute("SELECT id FROM orders WHERE user_id=? AND status='awaiting_payment' ORDER BY id DESC LIMIT 1", (m.from_user.id,))
        r = await c.fetchone()
    if not r:
        await m.answer("Нет заказа, ожидающего подтверждение оплаты. Сначала оформите заказ."); return
    oid = r[0]
    await order_status(oid, "payment_review", file_id)
    o = await order_get(oid)
    await m.answer(f"📨 Подтверждение получено. Заказ №{oid} отправлен администратору.")
    for aid in ADMIN_IDS:
        try:
            if as_photo:
                await bot.send_photo(aid, file_id, caption="📸 <b>Подтверждение оплаты</b>\n\n"+order_description(o), reply_markup=admin_kb(oid))
            else:
                await bot.send_document(aid, file_id, caption="📸 <b>Подтверждение оплаты</b>\n\n"+order_description(o), reply_markup=admin_kb(oid))
        except Exception:
            logging.exception("Не удалось переслать подтверждение")

@dp.message(F.photo)
async def proof_photo(m: Message):
    await receive_proof(m, m.photo[-1].file_id, True)

@dp.message(F.document)
async def proof_doc(m: Message):
    await receive_proof(m, m.document.file_id, False)

@dp.callback_query(F.data.startswith("paid:"))
async def paid(c: CallbackQuery):
    if not admin(c.from_user.id):
        await c.answer("Нет доступа", show_alert=True); return
    oid = int(c.data.split(":")[1]); o = await order_get(oid)
    if not o or o["status"] != "payment_review":
        await c.answer("Заказ уже обработан или не ожидает проверки", show_alert=True); return
    await order_status(oid, "paid")
    await bot.send_message(o["user_id"], f"✅ Оплата заказа №{oid} подтверждена. Ожидайте ручную выдачу {o['quantity']} ⭐.")
    await c.message.edit_reply_markup(reply_markup=admin_kb(oid, include_paid=False))
    await c.answer("Оплата подтверждена")

@dp.callback_query(F.data.startswith("reject:"))
async def reject(c: CallbackQuery):
    if not admin(c.from_user.id):
        await c.answer("Нет доступа", show_alert=True); return
    oid = int(c.data.split(":")[1]); o = await order_get(oid)
    if not o or o["status"] in ("completed","rejected"):
        await c.answer("Нельзя изменить заказ", show_alert=True); return
    await order_status(oid, "rejected")
    await bot.send_message(o["user_id"], f"❌ Заказ №{oid} отклонён. Обратитесь в поддержку: {SUPPORT}")
    await c.message.edit_reply_markup(reply_markup=None)
    await c.answer("Заказ отклонён")

@dp.callback_query(F.data.startswith("done:"))
async def done(c: CallbackQuery):
    if not admin(c.from_user.id):
        await c.answer("Нет доступа", show_alert=True); return
    oid = int(c.data.split(":")[1]); o = await order_get(oid)
    if not o or o["status"] != "paid":
        await c.answer("Сначала подтвердите оплату", show_alert=True); return
    await order_status(oid, "completed")
    await bot.send_message(o["user_id"], f"🎉 Заказ №{oid} выполнен! Администратор подтвердил ручную выдачу {o['quantity']} ⭐. Спасибо!")
    await c.message.edit_reply_markup(reply_markup=None)
    await c.answer("Заказ завершён")

@dp.message(Command("admin"))
async def admin_panel(m: Message):
    if not admin(m.from_user.id): return
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📦 Последние заказы", callback_data="a_orders")],
        [InlineKeyboardButton(text="📊 Статистика", callback_data="a_stats")],
        [InlineKeyboardButton(text="🏆 Топ-5", callback_data="a_top")]
    ])
    await m.answer("🛠 <b>Админ-панель STAR SHOP</b>", reply_markup=kb)
    await m.answer("Команды:\n/setprice 1.30 — цена за 1 ⭐\n/vip USER_ID — выдать VIP\n/unvip USER_ID — снять VIP")

@dp.callback_query(F.data == "a_orders")
async def a_orders(c: CallbackQuery):
    if not admin(c.from_user.id): await c.answer("Нет доступа", show_alert=True); return
    async with aiosqlite.connect(DB) as d:
        cur = await d.execute("SELECT id FROM orders ORDER BY id DESC LIMIT 10"); ids = await cur.fetchall()
    if not ids: await c.message.answer("Заказов пока нет.")
    for (oid,) in ids:
        o = await order_get(oid)
        kb = admin_kb(oid, include_paid=(o["status"] == "payment_review")) if o["status"] in ("payment_review","paid") else None
        await c.message.answer(order_description(o), reply_markup=kb)
    await c.answer()

@dp.callback_query(F.data == "a_stats")
async def a_stats(c: CallbackQuery):
    if not admin(c.from_user.id): await c.answer("Нет доступа", show_alert=True); return
    async with aiosqlite.connect(DB) as d:
        cur = await d.execute("SELECT COUNT(*) FROM users"); users = (await cur.fetchone())[0]
        cur = await d.execute("SELECT COUNT(*),COALESCE(SUM(quantity),0),COALESCE(SUM(amount),0) FROM orders WHERE status='completed'"); completed,stars,revenue = await cur.fetchone()
        cur = await d.execute("SELECT COUNT(*) FROM orders"); total = (await cur.fetchone())[0]
        cur = await d.execute("SELECT COUNT(*) FROM orders WHERE status='payment_review'"); review = (await cur.fetchone())[0]
    await c.message.answer(f"📊 <b>Статистика</b>\n👥 Участников: <b>{users}</b>\n🧾 Всего заказов: <b>{total}</b>\n🔎 На проверке: <b>{review}</b>\n✅ Выполнено покупок: <b>{completed}</b>\n⭐ Выдано Stars: <b>{stars}</b>\n💰 Выручка: <b>{fmt(revenue)}</b>")
    await c.answer()

@dp.callback_query(F.data == "a_top")
async def a_top(c: CallbackQuery):
    if not admin(c.from_user.id): await c.answer("Нет д
