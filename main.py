import os
import asyncio
import logging
import io
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta
from aiogram import Bot, Dispatcher, F, types
from aiogram.filters import CommandStart, Command
from aiogram.types import (
    ReplyKeyboardMarkup, KeyboardButton,
    InlineKeyboardMarkup, InlineKeyboardButton,
    BufferedInputFile,
    LabeledPrice, PreCheckoutQuery
)
from aiogram.exceptions import TelegramBadRequest
from rembg import remove, new_session
from PIL import Image, ImageFilter, ImageOps, ImageDraw, ImageFont

# ---------- Конфигурация ----------
BOT_TOKEN = os.getenv("BOT_TOKEN")
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))
DB_PATH = "cardmaster.db"

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("card-bot")

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()

# Хранилище состояний
user_states = {}

# ---------- БД ----------
def get_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY,
            balance INTEGER DEFAULT 3,
            last_bonus_time TEXT DEFAULT '',
            referred_by INTEGER DEFAULT 0,
            has_made_request INTEGER DEFAULT 0,
            ref_bonus_paid INTEGER DEFAULT 0,
            is_banned INTEGER DEFAULT 0
        )
    """)
    conn.commit()
    return conn

def get_user(user_id: int, ref_id: int = 0) -> tuple[tuple[int, int], str]:
    with closing(get_conn()) as conn:
        cur = conn.execute(
            "SELECT balance, last_bonus_time, is_banned FROM users WHERE user_id = ?",
            (user_id,),
        )
        row = cur.fetchone()
        now = datetime.now()
        now_str = now.strftime("%Y-%m-%d %H:%M:%S")
        
        if row:
            if row[2] == 1: return (0, 0), "banned"
            
            give_bonus = False
            if not row[1]: give_bonus = True
            else:
                try:
                    last_time = datetime.strptime(row[1], "%Y-%m-%d %H:%M:%S")
                    if (now - last_time) > timedelta(hours=24): give_bonus = True
                except ValueError: give_bonus = True

            if give_bonus:
                conn.execute("UPDATE users SET balance = balance + 1, last_bonus_time = ? WHERE user_id = ?", (now_str, user_id))
                conn.commit()
                return (row[0] + 1, 1), "daily_bonus"
            
            return (row[0], 0), "existing"

        valid_ref = 0
        if ref_id and ref_id != user_id:
            cur = conn.execute("SELECT 1 FROM users WHERE user_id = ?", (ref_id,))
            if cur.fetchone(): valid_ref = ref_id

        conn.execute(
            "INSERT INTO users (user_id, balance, referred_by, last_bonus_time) VALUES (?, 3, ?, ?)",
            (user_id, valid_ref, now_str),
        )
        conn.commit()
        return (3, 1), "new"

def update_balance(user_id: int, delta: int) -> None:
    with closing(get_conn()) as conn:
        if delta < 0:
            conn.execute("UPDATE users SET balance = MAX(0, balance + ?) WHERE user_id = ?", (delta, user_id))
        else:
            conn.execute("UPDATE users SET balance = balance + ? WHERE user_id = ?", (delta, user_id))
        conn.commit()

def try_consume(user_id: int) -> bool:
    with closing(get_conn()) as conn:
        cur = conn.execute("UPDATE users SET balance = balance - 1 WHERE user_id = ? AND balance > 0", (user_id,))
        conn.commit()
        return cur.rowcount > 0

def check_and_pay_referral(user_id: int):
    with closing(get_conn()) as conn:
        cur = conn.execute("SELECT referred_by, has_made_request, ref_bonus_paid FROM users WHERE user_id = ?", (user_id,))
        row = cur.fetchone()
        if row and row[0] != 0 and row[1] == 0 and row[2] == 0:
            ref_id = row[0]
            conn.execute("UPDATE users SET has_made_request = 1, ref_bonus_paid = 1 WHERE user_id = ?", (user_id,))
            conn.execute("UPDATE users SET balance = balance + 3 WHERE user_id = ?", (ref_id,))
            conn.commit()
            return ref_id
    return None

# ---------- Клавиатуры ----------
main_kb = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="📸 Обработать фото")],
        [KeyboardButton(text="💎 Купить обработки"), KeyboardButton(text="👤 Мой профиль")],
        [KeyboardButton(text="🎁 Бесплатные обработки")]
    ], resize_keyboard=True,
)

photo_actions_kb = InlineKeyboardMarkup(inline_keyboard=[
    [InlineKeyboardButton(text="🖼 Убрать фон", callback_data="action_remove_bg")],
    [InlineKeyboardButton(text="📐 Изменить размер (900x1200)", callback_data="action_resize")],
    [InlineKeyboardButton(text="✍️ Добавить текст", callback_data="action_add_text")]
])

buy_menu_kb = InlineKeyboardMarkup(inline_keyboard=[
    [InlineKeyboardButton(text="10 обработок (50 ⭐)", callback_data="buy_10")],
    [InlineKeyboardButton(text="30 обработок (120 ⭐)", callback_data="buy_30")],
    [InlineKeyboardButton(text="100 обработок (300 ⭐)", callback_data="buy_100")]
])

# ---------- Хендлеры ----------
@dp.message(CommandStart())
async def cmd_start(message: types.Message):
    args = message.text.split(maxsplit=1)
    ref_id = int(args[1]) if len(args) > 1 and args[1].isdigit() else 0

    (balance, bonus), status = get_user(message.from_user.id, ref_id)
    if status == "banned":
        await message.answer("⛔ Вы заблокированы.")
        return

    bonus_text = ""
    if status == "daily_bonus": bonus_text = "\n\n🎁 *Ежедневный бонус:* +1 обработка!"
    elif status == "new" and ref_id: bonus_text = "\n\n🤝 *Вы пришли по ссылке друга!*"

    await message.answer(
        "👋 Привет! Я бот CardMaster.\n\n"
        "Я помогу обработать фото для маркетплейсов.\n\n"
        f"💳 Твой баланс: *{balance}* обработок."
        f"{bonus_text}\n\n"
        "👇 Выбери действие:",
        reply_markup=main_kb, parse_mode="Markdown"
    )

# --- АДМИНКА ---
@dp.message(Command("admin"))
async def cmd_admin(message: types.Message):
    if message.from_user.id != ADMIN_ID: return
    await message.answer(
        "👑 *Админ-панель*\n\n"
        "`/add ID количество` — начислить\n"
        "`/take ID количество` — забрать\n"
        "`/info ID` — инфо\n"
        "`/ban ID` — бан\n"
        "`/unban ID` — разбан\n"
        "`/top` — топ по балансу\n"
        "`/broadcast Текст` — рассылка",
        parse_mode="Markdown"
    )

@dp.message(Command("add"))
async def cmd_add(message: types.Message):
    if message.from_user.id != ADMIN_ID: return
    parts = message.text.split()
    if len(parts) != 3: return
    try:
        target_id, amount = int(parts[1]), int(parts[2])
        update_balance(target_id, amount)
        await message.answer(f"✅ Начислено {amount} обработок пользователю `{target_id}`.", parse_mode="Markdown")
        try: await bot.send_message(target_id, f"🎁 Админ начислил тебе *+{amount}* обработок!")
        except: pass
    except: pass

@dp.message(Command("take"))
async def cmd_take(message: types.Message):
    if message.from_user.id != ADMIN_ID: return
    parts = message.text.split()
    if len(parts) != 3: return
    try:
        target_id, amount = int(parts[1]), int(parts[2])
        update_balance(target_id, -amount)
        await message.answer(f"✅ Списано {amount} обработок у `{target_id}`.", parse_mode="Markdown")
    except: pass

@dp.message(Command("info"))
async def cmd_info(message: types.Message):
    if message.from_user.id != ADMIN_ID: return
    parts = message.text.split()
    if len(parts) != 2: return
    try:
        target_id = int(parts[1])
        with closing(get_conn()) as conn:
            cur = conn.execute("SELECT balance, has_made_request, is_banned FROM users WHERE user_id = ?", (target_id,))
            row = cur.fetchone()
        if row:
            await message.answer(f"👤 ID: `{target_id}`\n💳 Баланс: *{row[0]}*\n✅ Запрос: {'Да' if row[1] else 'Нет'}\n🚫 Бан: {'Да' if row[2] else 'Нет'}", parse_mode="Markdown")
        else:
            await message.answer("❌ Не найден.")
    except: pass

@dp.message(Command("ban"))
async def cmd_ban(message: types.Message):
    if message.from_user.id != ADMIN_ID: return
    parts = message.text.split()
    if len(parts) == 2:
        try:
            with closing(get_conn()) as conn:
                conn.execute("UPDATE users SET is_banned = 1 WHERE user_id = ?", (int(parts[1]),))
                conn.commit()
            await message.answer(f"🚫 Пользователь `{parts[1]}` забанен.")
        except: pass

@dp.message(Command("unban"))
async def cmd_unban(message: types.Message):
    if message.from_user.id != ADMIN_ID: return
    parts = message.text.split()
    if len(parts) == 2:
        try:
            with closing(get_conn()) as conn:
                conn.execute("UPDATE users SET is_banned = 0 WHERE user_id = ?", (int(parts[1]),))
                conn.commit()
            await message.answer(f"✅ Пользователь `{parts[1]}` разбанен.")
        except: pass

@dp.message(Command("top"))
async def cmd_top(message: types.Message):
    if message.from_user.id != ADMIN_ID: return
    with closing(get_conn()) as conn:
        cur = conn.execute("SELECT user_id, balance FROM users ORDER BY balance DESC LIMIT 10")
        rows = cur.fetchall()
    text = "🏆 *Топ-10 по балансу:*\n\n"
    for i, row in enumerate(rows, 1):
        text += f"{i}. `{row[0]}` — {row[1]} обработок\n"
    await message.answer(text, parse_mode="Markdown")

@dp.message(Command("broadcast"))
async def cmd_broadcast(message: types.Message):
    if message.from_user.id != ADMIN_ID: return
    text_to_send = message.text.replace("/broadcast", "").strip()
    if not text_to_send: return
    with closing(get_conn()) as conn:
        cur = conn.execute("SELECT user_id FROM users WHERE is_banned = 0")
        users = cur.fetchall()
    success, failed = 0, 0
    await message.answer("⏳ Начинаю рассылку...")
    for (user_id,) in users:
        try:
            await bot.send_message(user_id, text_to_send)
            success += 1
            await asyncio.sleep(0.05)
        except: failed += 1
    await message.answer(f"✅ Доставлено: {success}\nОшибок: {failed}")

# --- ПОЛЬЗОВАТЕЛЬСКИЕ ФУНКЦИИ ---
@dp.message(F.text == "👤 Мой профиль")
async def show_profile(message: types.Message):
    (balance, _), _ = get_user(message.from_user.id)
    await message.answer(f"👤 *Профиль*\n\n💳 Остаток обработок: *{balance}*", parse_mode="Markdown")

@dp.message(F.text == "🎁 Бесплатные обработки")
async def show_referral(message: types.Message):
    me = await bot.get_me()
    ref_link = f"https://t.me/{me.username}?start={message.from_user.id}"
    await message.answer(f"🎁 *Пригласи друга!*\n\nЗа каждого друга +3 обработки:\n\n`{ref_link}`", parse_mode="Markdown")

@dp.message(F.text == "💎 Купить обработки")
async def show_tariffs(message: types.Message):
    await message.answer("💎 *Выбери пакет:*", reply_markup=buy_menu_kb, parse_mode="Markdown")

# --- ОПЛАТА ЗВЕЗДАМИ ---
async def send_invoice(chat_id: int, title: str, description: str, payload: str, stars_amount: int):
    await bot.send_invoice(chat_id=chat_id, title=title, description=description, payload=payload, provider_token="", currency="XTR", prices=[LabeledPrice(label=title, amount=stars_amount)])

@dp.callback_query(F.data.startswith("buy_"))
async def cb_buy(callback: types.CallbackQuery):
    data = callback.data
    if data == "buy_10": await send_invoice(callback.message.chat.id, "10 обработок", "Пакет", data, 50)
    elif data == "buy_30": await send_invoice(callback.message.chat.id, "30 обработок", "Пакет", data, 120)
    elif data == "buy_100": await send_invoice(callback.message.chat.id, "100 обработок", "Пакет", data, 300)
    await callback.answer()

@dp.pre_checkout_query()
async def process_pre_checkout_query(pre_checkout_query: PreCheckoutQuery):
    await bot.answer_pre_checkout_query(pre_checkout_query.id, ok=True)

@dp.message(F.successful_payment)
async def process_successful_payment(message: types.Message):
    payload = message.successful_payment.invoice_payload
    user_id = message.from_user.id
    if payload == "buy_10": update_balance(user_id, 10); await message.answer("✅ Начислено *10 обработок*.")
    elif payload == "buy_30": update_balance(user_id, 30); await message.answer("✅ Начислено *30 обработок*.")
    elif payload == "buy_100": update_balance(user_id, 100); await message.answer("✅ Начислено *100 обработок*.")

# --- ОБРАБОТКА ФОТО ---
@dp.message(F.text == "📸 Обработать фото")
async def ask_photo(message: types.Message):
    (balance, _), _ = get_user(message.from_user.id)
    if balance <= 0:
        await message.answer("❌ Закончились обработки. Купи в меню.")
        return
    await message.answer("Отправь мне фото товара.")

@dp.message(F.photo)
async def handle_photo(message: types.Message):
    user_id = message.from_user.id
    (_, _), status = get_user(user_id)
    if status == "banned":
        await message.answer("⛔ Вы заблокированы.")
        return

    photo = message.photo[-1]
    file_info = await bot.get_file(photo.file_id)
    file_bytes = await bot.download_file(file_info.file_path)
    input_image = Image.open(io.BytesIO(file_bytes.read()))
    
    user_states[user_id] = {"state": "waiting_action", "image": input_image}
    
    await message.answer_photo(
        photo=photo.file_id,
        caption="📸 Фото получено! Что с ним сделать?",
        reply_markup=photo_actions_kb
    )

@dp.callback_query(F.data == "action_remove_bg")
async def action_remove_bg(callback: types.CallbackQuery):
    user_id = callback.from_user.id
    state = user_states.get(user_id)
    if not state or state.get("state") != "waiting_action":
        await callback.answer("Фото устарело.", show_alert=True); return
        
    ref_paid_to = check_and_pay_referral(user_id)
    if ref_paid_to:
        try: await bot.send_message(ref_paid_to, "🤝 Твой друг сделал обработку! Тебе +3 обработки.", parse_mode="Markdown")
        except: pass

    if not try_consume(user_id):
        await callback.message.edit_caption("❌ У тебя закончились обработки.")
        return

    await callback.message.edit_caption("⏳ Убираю фон...")
    try:
        input_image = state["image"]
        input_image.thumbnail((1200, 1200)) 
        session = new_session("silueta")
        output_image = remove(input_image, session=session)
        if output_image.mode == 'RGBA':
            alpha = output_image.split()[3]
            alpha = alpha.filter(ImageFilter.GaussianBlur(radius=1))
            output_image.putalpha(alpha)
        final_image = Image.new("RGB", output_image.size, (255, 255, 255))
        if output_image.mode == 'RGBA':
            final_image.paste(output_image, mask=output_image.split()[3])
        else:
            final_image.paste(output_image, (0, 0))
        output_bytes = io.BytesIO()
        final_image.save(output_bytes, format="JPEG", quality=95)
        output_bytes.seek(0)
        await callback.message.delete()
        await callback.message.answer_photo(photo=BufferedInputFile(output_bytes.read(), filename="result_bg.jpg"), caption="✅ Готово! Фон удален.")
        user_states.pop(user_id, None)
    except Exception as e:
        update_balance(user_id, 1)
        await callback.message.answer(f"⚠️ Ошибка: {str(e)[:100]}")
    await callback.answer()

@dp.callback_query(F.data == "action_resize")
async def action_resize(callback: types.CallbackQuery):
    user_id = callback.from_user.id
    state = user_states.get(user_id)
    if not state or state.get("state") != "waiting_action":
        await callback.answer("Фото устарело.", show_alert=True); return
        
    if not try_consume(user_id):
        await callback.message.edit_caption("❌ У тебя закончились обработки.")
        return

    await callback.message.edit_caption("⏳ Изменяю размер...")
    try:
        input_image = state["image"]
        final_image = ImageOps.fit(input_image, (900, 1200), method=Image.Resampling.LANCZOS)
        output_bytes = io.BytesIO()
        final_image.save(output_bytes, format="JPEG", quality=95)
        output_bytes.seek(0)
        await callback.message.delete()
        await callback.message.answer_photo(photo=BufferedInputFile(output_bytes.read(), filename="result_resize.jpg"), caption="✅ Готово! Размер 900x1200.")
        user_states.pop(user_id, None)
    except Exception as e:
        update_balance(user_id, 1)
        await callback.message.answer(f"⚠️ Ошибка: {str(e)[:100]}")
    await callback.answer()

# --- ДОБАВЛЕНИЕ ТЕКСТА ---
@dp.callback_query(F.data == "action_add_text")
async def action_add_text(callback: types.CallbackQuery):
    user_id = callback.from_user.id
    state = user_states.get(user_id)
    if not state or state.get("state") != "waiting_action":
        await callback.answer("Фото устарело.", show_alert=True); return
    
    user_states[user_id] = {"state": "waiting_text", "image": state["image"]}
    await callback.message.edit_caption("📝 Напиши текст, который нужно добавить на фото (например: «Скидка 20%»).")
    await callback.answer()

# --- ОБРАБОТКА ТЕКСТА (НОВАЯ ВЕРСИЯ) ---
@dp.message(F.text & ~F.text.startswith("/"))
async def handle_text_input(message: types.Message):
    user_id = message.from_user.id
    state = user_states.get(user_id)
    
    if isinstance(state, dict) and state.get("state") == "waiting_text":
        if not try_consume(user_id):
            await message.answer("❌ Закончились обработки.")
            user_states.pop(user_id, None)
            return

        text_to_add = message.text
        image = state["image"]
        
        try:
            # Создаем копию изображения, чтобы не портить оригинал
            img = image.copy()
            draw = ImageDraw.Draw(img)
            
            # Пытаемся загрузить ваш шрифт. Если его нет - берем стандартный.
            try:
                # Укажите точное имя файла, которое вы загрузили на Bothost
                font = ImageFont.truetype("ofont.ru_Roboto.ttf", 80) 
            except IOError:
                logger.warning("Шрифт не найден, используется стандартный.")
                font = ImageFont.load_default()
                
            # Вычисляем позицию для центрирования текста
            # Получаем размеры текста (работает в новых версиях Pillow)
            try:
                left, top, right, bottom = draw.textbbox((0, 0), text_to_add, font=font)
                text_width = right - left
                text_height = bottom - top
            except AttributeError:
                # Для старых версий Pillow
                text_width, text_height = draw.textsize(text_to_add, font=font)
            
            img_width, img_height = img.size
            x = (img_width - text_width) / 2
            y = (img_height - text_height) / 2
            
            # Накладываем текст (красный цвет, по центру)
            draw.text((x, y), text_to_add, fill=(255, 0, 0), font=font)
            
            output_bytes = io.BytesIO()
            img.save(output_bytes, format="JPEG", quality=95)
            output_bytes.seek(0)
            
            await message.answer_photo(
                photo=BufferedInputFile(output_bytes.read(), filename="result_text.jpg"),
                caption="✅ Готово! Текст добавлен."
            )
            user_states.pop(user_id, None)
            
        except Exception as e:
            update_balance(user_id, 1)
            await message.answer(f"⚠️ Ошибка: {str(e)[:100]}")
        return

    await message.answer("Используй меню 👇", reply_markup=main_kb)

@dp.message()
async def fallback(message: types.Message):
    await message.answer("Используй меню 👇", reply_markup=main_kb)

# ---------- Запуск ----------
async def main() -> None:
    with closing(get_conn()) as conn: pass
    await bot.delete_webhook(drop_pending_updates=True)
    logger.info("CardMaster Bot started")
    try: await dp.start_polling(bot)
    finally: await bot.session.close()

if __name__ == "__main__":
    asyncio.run(main())
