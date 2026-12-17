import asyncio
import logging
import os
import json
import hmac
import hashlib
from html import escape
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


ORDER_STATUSES = {
    "awaiting_payment": "🕒 Ожидают оплаты",
    "payment_review": "🔍 На проверке",
    "paid": "💰 Оплачены / ожидают выдачи",
    "completed": "✅ Завершённые",
    "rejected": "❌ Отклонённые"
}


def orders_categories_kb(counts):
    rows = []

    for status, title in ORDER_STATUSES.items():
        count = counts.get(status, 0)
        rows.append([
            InlineKeyboardButton(
                text=f"{title} ({count})",
                callback_data=f"a_orders_status:{status}"
            )
        ])

    return InlineKeyboardMarkup(inline_keyboard=rows)


def order_detail_kb(oid, status):
    rows = []

    if status == "payment_review":
        rows.append([
            InlineKeyboardButton(
                text="✅ Подтвердить оплату",
                callback_data=f"paid:{oid}"
            ),
            InlineKeyboardButton(
                text="❌ Отклонить",
                callback_data=f"reject:{oid}"
            )
        ])

    elif status == "awaiting_payment":
        rows.append([
            InlineKeyboardButton(
                text="❌ Отклонить заказ",
                callback_data=f"reject:{oid}"
            )
        ])

    elif status == "paid":
        rows.append([
            InlineKeyboardButton(
                text="📦 Выдано — завершить",
                callback_data=f"done:{oid}"
            )
        ])

    rows.append([
        InlineKeyboardButton(
            text="⬅️ К списку заказов",
            callback_data=f"a_orders_status:{status}"
        )
    ])

    return InlineKeyboardMarkup(inline_keyboard=rows)


@dp.callback_query(F.data == "a_orders")
async def a_orders(c: CallbackQuery):
    if not admin(c.from_user.id):
        await c.answer("Нет доступа", show_alert=True)
        return

    async with aiosqlite.connect(DB) as d:
        cur = await d.execute(
            "SELECT status, COUNT(*) FROM orders GROUP BY status"
        )
        counts = dict(await cur.fetchall())

    await c.message.answer(
        "📦 <b>Управление заказами</b>\n\n"
        "Выберите категорию:",
        reply_markup=orders_categories_kb(counts)
    )
    await c.answer()


@dp.callback_query(F.data.startswith("a_orders_status:"))
async def a_orders_status(c: CallbackQuery):
    if not admin(c.from_user.id):
        await c.answer("Нет доступа", show_alert=True)
        return

    status = c.data.split(":", 1)[1]

    if status not in ORDER_STATUSES:
        await c.answer("Неизвестная категория", show_alert=True)
        return

    async with aiosqlite.connect(DB) as d:
        cur = await d.execute(
            "SELECT id FROM orders WHERE status=? ORDER BY id DESC LIMIT 10",
            (status,)
        )
        ids = await cur.fetchall()

    if not ids:
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(
                text="⬅️ К категориям",
                callback_data="a_orders"
            )
        ]])

        await c.message.answer(
            f"{ORDER_STATUSES[status]}\n\nЗаказов в этой категории пока нет.",
            reply_markup=kb
        )
        await c.answer()
        return

    rows = []

    for (oid,) in ids:
        o = await order_get(oid)
        if not o:
            continue

        rows.append([
            InlineKeyboardButton(
                text=f"Заказ №{oid} — {o['quantity']} ⭐ — {fmt(o['amount'])}",
                callback_data=f"a_order:{oid}"
            )
        ])

    rows.append([
        InlineKeyboardButton(
            text="⬅️ К категориям",
            callback_data="a_orders"
        )
    ])

    await c.message.answer(
        f"📦 <b>{ORDER_STATUSES[status]}</b>\n\n"
        "Выберите заказ:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows)
    )
    await c.answer()


@dp.callback_query(F.data.startswith("a_order:"))
async def a_order_detail(c: CallbackQuery):
    if not admin(c.from_user.id):
        await c.answer("Нет доступа", show_alert=True)
        return

    oid = int(c.data.split(":")[1])
    o = await order_get(oid)

    if not o:
        await c.answer("Заказ не найден", show_alert=True)
        return

    status_name = ORDER_STATUSES.get(o["status"], o["status"])

    await c.message.answer(
        "📋 <b>Подробная информация о заказе</b>\n\n"
        f"{order_description(o)}\n\n"
        f"Текущий статус: <b>{status_name}</b>",
        reply_markup=order_detail_kb(oid, o["status"])
    )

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
    if not admin(c.from_user.id): await c.answer("Нет доступа", show_alert=True); return
    async with aiosqlite.connect(DB) as d:
        cur = await d.execute("""SELECT u.full_name,u.username,u.user_id,SUM(o.quantity) FROM orders o
            JOIN users u ON u.user_id=o.user_id WHERE o.status='completed'
            GROUP BY o.user_id ORDER BY SUM(o.quantity) DESC LIMIT 5""")
        rows = await cur.fetchall()
    if rows:
        lines = ["🏆 <b>ТОП-5 за всё время</b>"]
        for i,(name,username,uid,stars) in enumerate(rows,1):
            lines.append(f"{i}. {name or 'Покупатель'} ({'@'+username if username else uid}) — <b>{stars} ⭐</b>")
        text = "\n".join(lines)
    else: text = "Завершённых покупок пока нет."
    await c.message.answer(text); await c.answer()

@dp.message(Command("setprice"))
async def setprice(m: Message):
    global PRICE
    if not admin(m.from_user.id): return
    parts = (m.text or "").split(maxsplit=1)
    if len(parts) != 2:
        await m.answer("Формат: /setprice 1.30"); return
    try:
        value = Decimal(parts[1].replace(",", "."))
        if value <= 0 or value > 100000: raise ValueError
    except Exception:
        await m.answer("Введите корректную цену, например /setprice 1.30"); return
    PRICE = value
    await m.answer(f"✅ Цена обновлена: {fmt(PRICE)} за 1 ⭐. После перезапуска обновите PRICE_PER_STAR_UAH в .env.")

@dp.message(Command("vip"))
async def vip_on(m: Message):
    if not admin(m.from_user.id): return
    p = (m.text or "").split()
    if len(p) != 2 or not p[1].isdigit(): await m.answer("Формат: /vip USER_ID"); return
    async with aiosqlite.connect(DB) as d:
        await d.execute("UPDATE users SET is_vip=1 WHERE user_id=?", (int(p[1]),)); await d.commit()
    await m.answer("VIP активирован, если пользователь уже запускал бота.")

@dp.message(Command("unvip"))
async def vip_off(m: Message):
    if not admin(m.from_user.id): return
    p = (m.text or "").split()
    if len(p) != 2 or not p[1].isdigit(): await m.answer("Формат: /unvip USER_ID"); return
    async with aiosqlite.connect(DB) as d:
        await d.execute("UPDATE users SET is_vip=0 WHERE user_id=?", (int(p[1]),)); await d.commit()
    await m.answer("VIP снят.")

def verify_webapp_init_data(init_data: str):
    if not init_data:
        logging.warning("AUTH: initData is EMPTY")
        return None

    if not TOKEN:
        logging.warning("AUTH: BOT_TOKEN is EMPTY")
        return None

    try:
        pairs = dict(parse_qsl(init_data, keep_blank_values=True))
        received_hash = pairs.pop("hash", None)

        if not received_hash:
            logging.warning("AUTH: HASH is MISSING")
            return None

        check = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
        secret = hmac.new(
            b"WebAppData", TOKEN.encode(), hashlib.sha256
        ).digest()
        calculated = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()

        if not hmac.compare_digest(calculated, received_hash):
            logging.warning("AUTH: HASH MISMATCH")
            return None

        if int(pairs.get("auth_date", "0")) < int(time.time()) - 86400:
            logging.warning("AUTH: DATA EXPIRED")
            return None

        logging.info("AUTH: SUCCESS")
        return json.loads(pairs.get("user", "{}"))

    except Exception as e:
        logging.warning("AUTH: ERROR %s", type(e).__name__)
        return None
        return None

async def webapp_user(request):
    user = verify_webapp_init_data(request.headers.get("X-Telegram-Init-Data", ""))
    if not user or not user.get("id"):
        raise web.HTTPUnauthorized(text=json.dumps({"error":"Откройте Mini App через Telegram-бота."}), content_type="application/json")
    uid = int(user["id"])
    async with aiosqlite.connect(DB) as d:
        await d.execute("INSERT INTO users(user_id,username,full_name) VALUES(?,?,?) ON CONFLICT(user_id) DO UPDATE SET username=excluded.username,full_name=excluded.full_name", (uid,user.get("username", "")," ".join(x for x in [user.get("first_name", ""),user.get("last_name", "")] if x)))
        await d.execute("INSERT OR IGNORE INTO carts(user_id,quantity) VALUES(?,0)",(uid,))
        await d.commit()
    return user

async def api_bootstrap(request):
    u=await webapp_user(request); uid=int(u["id"])
    async with aiosqlite.connect(DB) as d:
        d.row_factory=aiosqlite.Row
        cur=await d.execute("SELECT id,quantity FROM cart_items WHERE user_id=? ORDER BY id",(uid,)); cart=[dict(x) for x in await cur.fetchall()]
        cur=await d.execute("SELECT id,quantity,amount,status,created_at FROM orders WHERE user_id=? ORDER BY id DESC",(uid,)); orders=[dict(x) for x in await cur.fetchall()]
        cur=await d.execute("SELECT is_vip,avatar_mode,avatar_value FROM users WHERE user_id=?",(uid,)); row=await cur.fetchone()
    labels={"awaiting_payment":"ожидает оплаты","payment_review":"проверяется","paid":"оплата подтверждена","completed":"выполнен","rejected":"отклонён"}
    for o in orders:o["status_label"]=labels.get(o["status"],o["status"])
    return web.json_response({"user":u,"vip":bool(row[0]) if row else False,"avatarMode":row[1] or "initial" if row else "initial","avatarValue":row[2] if row else None,"cart":cart,"orders":orders})

async def api_cart_add(request):
    u=await webapp_user(request); data=await request.json(); q=data.get("quantity")
    if not isinstance(q,int) or q<50 or q>1000000:return web.json_response({"error":"Количество должно быть от 50 до 1 000 000 ⭐"},status=400)
    async with aiosqlite.connect(DB) as d:
        cur=await d.execute("SELECT COALESCE(SUM(quantity),0) FROM cart_items WHERE user_id=?",(u["id"],)); total=(await cur.fetchone())[0]
        if total+q>1000000:return web.json_response({"error":"В корзине максимум 1 000 000 ⭐"},status=400)
        await d.execute("INSERT INTO cart_items(user_id,quantity) VALUES(?,?)",(u["id"],q)); await d.commit()
    return web.json_response({"ok":True})

async def api_cart_remove(request):
    u=await webapp_user(request); data=await request.json(); idx=data.get("index")
    async with aiosqlite.connect(DB) as d:
        cur=await d.execute("SELECT id FROM cart_items WHERE user_id=? ORDER BY id",(u["id"],)); rows=await cur.fetchall()
        if not isinstance(idx,int) or idx<0 or idx>=len(rows):return web.json_response({"error":"Позиция не найдена"},status=404)
        await d.execute("DELETE FROM cart_items WHERE id=? AND user_id=?",(rows[idx][0],u["id"])); await d.commit()
    return web.json_response({"ok":True})

async def api_cart_adjust(request):
    u=await webapp_user(request); data=await request.json()
    idx=data.get("index"); delta=data.get("delta")
    if not isinstance(idx,int) or not isinstance(delta,int) or delta not in (-1,1):
        return web.json_response({"error":"Некорректное изменение количества"},status=400)
    async with aiosqlite.connect(DB) as d:
        cur=await d.execute("SELECT id,quantity FROM cart_items WHERE user_id=? ORDER BY id",(u["id"],))
        rows=await cur.fetchall()
        if idx<0 or idx>=len(rows):
            return web.json_response({"error":"Позиция не найдена"},status=404)
        item_id, quantity=rows[idx]
        new_quantity=quantity+delta
        if new_quantity<1:
            return web.json_response({"error":"В корзине должна остаться минимум 1 ⭐"},status=400)
        cur=await d.execute("SELECT COALESCE(SUM(quantity),0) FROM cart_items WHERE user_id=?",(u["id"],))
        total=(await cur.fetchone())[0]
        if delta>0 and total>=1000000:
            return web.json_response({"error":"В корзине максимум 1 000 000 ⭐"},status=400)
        await d.execute("UPDATE cart_items SET quantity=? WHERE id=? AND user_id=?",(new_quantity,item_id,u["id"]))
        await d.commit()
    return web.json_response({"ok":True,"quantity":new_quantity})

async def api_checkout(request):
    u=await webapp_user(request); uid=int(u["id"])
    async with aiosqlite.connect(DB) as d:
        cur=await d.execute("SELECT quantity FROM cart_items WHERE user_id=? ORDER BY id",(uid,)); items=[x[0] for x in await cur.fetchall()]
        if not items:return web.json_response({"error":"Корзина пуста"},status=400)
        q=sum(items); amount=cost(q)
        cur=await d.execute("INSERT INTO orders(user_id,quantity,amount,status) VALUES(?,?,?,'awaiting_payment')",(uid,q,float(amount))); oid=cur.lastrowid
        for item in items:await d.execute("INSERT INTO order_items(order_id,quantity) VALUES(?,?)",(oid,item))
        await d.execute("DELETE FROM cart_items WHERE user_id=?",(uid,)); await d.commit()
    try:
        await bot.send_message(uid,f"🧾 <b>Заказ №{oid} создан</b>\nПозиции: {', '.join(str(x)+' ⭐' for x in items)}\nВсего: <b>{q} ⭐ — {fmt(amount)}</b>\n\n💳 Инструкция по оплате:\n{PAYMENT}\n\nОплата проверяется администратором вручную. Не отправляйте CVV, пароли или коды.")
    except Exception:
        logging.exception("Не удалось отправить детали заказа пользователю")

    buyer_name = escape(" ".join(x for x in [u.get("first_name", ""), u.get("last_name", "")] if x) or "Без имени")
    buyer_username = "@" + escape(u["username"]) if u.get("username") else "Не указан"
    buyer_link = f'<a href="tg://user?id={uid}">Открыть профиль покупателя</a>'

    await notify_admins(
        f"🆕 <b>Новый заказ №{oid}</b>\n\n"
        f"👤 Покупатель: {buyer_name}\n"
        f"📱 Username: {buyer_username}\n"
        f"🆔 ID: <code>{uid}</code>\n"
        f"🔗 {buyer_link}\n\n"
        f"⭐ Количество: {q}\n"
        f"💰 Сумма: {fmt(amount)}"
    )

    return web.json_response({"ok":True,"order_id":oid})

async def api_avatar_mode(request):
    u=await webapp_user(request); data=await request.json(); mode=data.get("mode")
    if mode not in ("initial","brand","telegram","custom"):return web.json_response({"error":"Неизвестный вариант аватарки"},status=400)
    async with aiosqlite.connect(DB) as d:
        await d.execute("UPDATE users SET avatar_mode=?,avatar_value=CASE WHEN ?='initial' THEN NULL ELSE avatar_value END WHERE user_id=?",(mode,mode,u["id"])); await d.commit()
    return web.json_response({"ok":True})

async def api_avatar_upload(request):
    u=await webapp_user(request); data=await request.json(); raw=data.get("data","")
    try:
        header,payload=raw.split(",",1); mime=header.split(":",1)[1].split(";",1)[0]
        if mime not in ("image/png","image/jpeg","image/webp"):raise ValueError()
        blob=base64.b64decode(payload,validate=True)
        if len(blob)>2*1024*1024:raise ValueError()
    except Exception:return web.json_response({"error":"Нужна картинка PNG, JPG или WEBP размером до 2 МБ"},status=400)
    ext={"image/png":"png","image/jpeg":"jpg","image/webp":"webp"}[mime]; folder=Path(__file__).parent/"avatars"; folder.mkdir(exist_ok=True); filename=f"{int(u['id'])}.{ext}"; (folder/filename).write_bytes(blob); url=f"/avatars/{filename}"
    async with aiosqlite.connect(DB) as d:
        await d.execute("UPDATE users SET avatar_mode='custom',avatar_value=? WHERE user_id=?",(url,u["id"])); await d.commit()
    return web.json_response({"ok":True,"url":url})

async def api_sponsor(request):
    u=await webapp_user(request); data=await request.json(); amount=data.get("amount")
    if not isinstance(amount,int) or not 1<=amount<=1000000:return web.json_response({"error":"Сумма должна быть от 1 до 1 000 000 грн"},status=400)
    async with aiosqlite.connect(DB) as d:
        cur=await d.execute("INSERT INTO sponsorships(user_id,amount) VALUES(?,?)",(u["id"],amount)); sid=cur.lastrowid; await d.commit()
    await notify_admins(f"💛 Запрос на спонсорство №{sid}: пользователь {u['id']}, сумма {amount} грн")
    try: await bot.send_message(int(u["id"]),f"💛 Запрос на спонсорство №{sid} получен. Для дальнейших инструкций напишите в поддержку: {SUPPORT}")
    except Exception: logging.exception("Не удалось отправить ответ о спонсорстве")
    return web.json_response({"ok":True,"request_id":sid})

WEB_RUNNER = None

async def start_web_server():
    global WEB_RUNNER
    app=web.Application(client_max_size=3*1024*1024)
    root=Path(__file__).parent
    app.router.add_get("/",lambda r:web.FileResponse(root/"index.html"))
    app.router.add_get("/mini_app/star_shop_bot.png",lambda r:web.FileResponse(root/"star_shop_bot.png"))
    app.router.add_static("/avatars/",root/"avatars",show_index=False)
    app.router.add_get("/api/bootstrap",api_bootstrap)
    app.router.add_post("/api/cart/add",api_cart_add)
    app.router.add_post("/api/cart/remove",api_cart_remove)
    app.router.add_post("/api/cart/adjust",api_cart_adjust)
    app.router.add_post("/api/cart/checkout",api_checkout)
    app.router.add_post("/api/avatar/mode",api_avatar_mode)
    app.router.add_post("/api/avatar/upload",api_avatar_upload)
    app.router.add_post("/api/sponsor",api_sponsor)
    runner=web.AppRunner(app); await runner.setup(); WEB_RUNNER=runner; site=web.TCPSite(runner,"0.0.0.0",int(os.getenv("PORT",os.getenv("WEBAPP_PORT","8080")))); await site.start()
    logging.info("Mini App web server started on port %s",os.getenv("PORT",os.getenv("WEBAPP_PORT","8080")))

async def main():
    await db_init()
    asyncio.create_task(start_web_server())
    await bot.set_my_commands([
        BotCommand(command="start", description="Главное меню"),
        BotCommand(command="admin", description="Админ-панель"),
        BotCommand(command="cancel", description="Отменить действие")
    ])
    logging.info("STAR SHOP started")
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
        
