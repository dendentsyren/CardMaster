import os
import asyncio
import logging
import io
import sqlite3
import time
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
from PIL import Image, ImageFilter, ImageOps, ImageDraw, ImageFont, ImageEnhance

# ---------- Конфигурация ----------
BOT_TOKEN = os.getenv("BOT_TOKEN")
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))
DB_PATH = "cardmaster.db"

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("card-bot")

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()

CPU_SEMAPHORE = asyncio.Semaphore(2)
user_states = {}
media_groups = {}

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
            is_banned INTEGER DEFAULT 0,
            total_processed INTEGER DEFAULT 0
        )
    """)
    try:
        conn.execute("ALTER TABLE users ADD COLUMN total_processed INTEGER DEFAULT 0")
    except sqlite3.OperationalError: pass
    conn.commit()
    return conn

def get_user(user_id: int, ref_id: int = 0) -> tuple[tuple[int, int], str]:
    with closing(get_conn()) as conn:
        cur = conn.execute("SELECT balance, last_bonus_time, is_banned FROM users WHERE user_id = ?", (user_id,))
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

        conn.execute("INSERT INTO users (user_id, balance, referred_by, last_bonus_time) VALUES (?, 3, ?, ?)", (user_id, valid_ref, now_str))
        conn.commit()
        return (3, 1), "new"

def update_balance(user_id: int, delta: int) -> None:
    with closing(get_conn()) as conn:
        if delta < 0: conn.execute("UPDATE users SET balance = MAX(0, balance + ?) WHERE user_id = ?", (delta, user_id))
        else: conn.execute("UPDATE users SET balance = balance + ? WHERE user_id = ?", (delta, user_id))
        conn.commit()

def try_consume(user_id: int, amount: int = 1) -> bool:
    with closing(get_conn()) as conn:
        cur = conn.execute("UPDATE users SET balance = balance - ? WHERE user_id = ? AND balance >= ?", (amount, user_id, amount))
        conn.commit()
        return cur.rowcount > 0

def increment_processed(user_id: int, amount: int = 1) -> None:
    with closing(get_conn()) as conn:
        conn.execute("UPDATE users SET total_processed = total_processed + ? WHERE user_id = ?", (amount, user_id))
        conn.commit()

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

# ---------- ВОДЯНОЙ ЗНАК ----------
def add_watermark(image: Image.Image) -> Image.Image:
    try:
        img = image.copy().convert("RGBA")
        overlay = Image.new("RGBA", img.size, (255, 255, 255, 0))
        draw = ImageDraw.Draw(overlay)
        font_path = os.path.join(os.path.dirname(__file__), "ofont.ru_Roboto.ttf")
        try: font = ImageFont.truetype(font_path, 40) 
        except IOError: font = ImageFont.load_default()
        
        text = "CardMaster"
        try:
            left, top, right, bottom = draw.textbbox((0, 0), text, font=font)
            text_width = right - left
            text_height = bottom - top
        except AttributeError:
            text_width, text_height = draw.textsize(text, font=font)
        
        x = img.width - text_width - 20
        y = img.height - text_height - 20
        draw.text((x, y), text, fill=(255, 255, 255, 150), font=font)
        
        return Image.alpha_composite(img, overlay).convert("RGB")
    except Exception as e:
        logger.error(f"Ошибка водяного знака: {e}")
        return image

# ---------- Клавиатуры ----------
main_kb = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="📸 Обработать фото")],
        [KeyboardButton(text="📦 Пакетная обработка")],
        [KeyboardButton(text="💎 Купить обработки"), KeyboardButton(text="👤 Мой профиль")],
        [KeyboardButton(text="🎁 Бесплатные обработки")]
    ], resize_keyboard=True,
)

photo_actions_kb = InlineKeyboardMarkup(inline_keyboard=[
    [InlineKeyboardButton(text="🖼 Убрать фон", callback_data="action_remove_bg")],
    [InlineKeyboardButton(text="📐 Изменить размер", callback_data="action_resize")],
    [InlineKeyboardButton(text="✍️ Добавить текст", callback_data="action_add_text")]
])

# Клавиатура выбора действия для пакета
batch_action_kb = InlineKeyboardMarkup(inline_keyboard=[
    [InlineKeyboardButton(text="🖼 Убрать фон (для всех)", callback_data="batch_remove_bg")],
    [InlineKeyboardButton(text="📐 Изменить размер (для всех)", callback_data="batch_resize")],
    [InlineKeyboardButton(text="✍️ Добавить текст (для всех)", callback_data="batch_add_text")]
])

format_kb = InlineKeyboardMarkup(inline_keyboard=[
    [InlineKeyboardButton(text="WB / Ozon (900x1200)", callback_data="format_900x1200")],
    [InlineKeyboardButton(text="Квадрат (1000x1000)", callback_data="format_1000x1000")],
    [InlineKeyboardButton(text="Большой вертикальный (1200x1600)", callback_data="format_1200x1600")],
    [InlineKeyboardButton(text="⬅️ Назад", callback_data="back_to_actions")]
])

color_kb = InlineKeyboardMarkup(inline_keyboard=[
    [InlineKeyboardButton(text="🔴 Красный", callback_data="color_red")],
    [InlineKeyboardButton(text="⚪ Белый", callback_data="color_white")],
    [InlineKeyboardButton(text="🟡 Желтый", callback_data="color_yellow")],
    [InlineKeyboardButton(text="🟢 Зеленый", callback_data="color_green")]
])

place_kb = InlineKeyboardMarkup(inline_keyboard=[
    [InlineKeyboardButton(text="⬇️ Снизу справа", callback_data="place_br")],
    [InlineKeyboardButton(text="⬆️ Сверху слева", callback_data="place_tl")],
    [InlineKeyboardButton(text="🎯 По центру", callback_data="place_center")]
])

size_kb = InlineKeyboardMarkup(inline_keyboard=[
    [InlineKeyboardButton(text="Маленький", callback_data="size_small")],
    [InlineKeyboardButton(text="Средний", callback_data="size_medium")],
    [InlineKeyboardButton(text="Большой", callback_data="size_large")]
])

buy_menu_kb = InlineKeyboardMarkup(inline_keyboard=[
    [InlineKeyboardButton(text="30 обработок (250 ⭐) ~530 ₽", callback_data="buy_30")],
    [InlineKeyboardButton(text="100 обработок (750 ⭐) ~1600 ₽", callback_data="buy_100")],
    [InlineKeyboardButton(text="500 обработок (3000 ⭐) ~6300 ₽", callback_data="buy_500")],
    [InlineKeyboardButton(text="💳 Купить звезды (если нет на балансе)", url="https://t.me/PremiumBot")]
])

# ---------- Очистка состояний ----------
async def cleanup_states():
    while True:
        await asyncio.sleep(3600)
        now = time.time()
        for uid in list(user_states.keys()):
            for mid in list(user_states[uid].keys()):
                if now - user_states[uid][mid].get("timestamp", 0) > 3600:
                    del user_states[uid][mid]
            if not user_states[uid]:
                del user_states[uid]

# ---------- ХЕНДЛЕРЫ ----------
@dp.message(CommandStart())
async def cmd_start(message: types.Message):
    args = message.text.split(maxsplit=1)
    ref_id = int(args[1]) if len(args) > 1 and args[1].isdigit() else 0
    (balance, bonus), status = get_user(message.from_user.id, ref_id)
    if status == "banned":
        await message.answer("⛔ Вы заблокированы."); return

    if status == "new" and ADMIN_ID != 0:
        try:
            await bot.send_message(
                ADMIN_ID,
                f"🆕 **Новый пользователь!**\n\n"
                f"👤 Имя: {message.from_user.first_name}\n"
                f"🆔 ID: `{message.from_user.id}`\n"
                f"🔗 Юзернейм: @{message.from_user.username or 'нет'}",
                parse_mode="Markdown"
            )
        except Exception: pass

    bonus_text = ""
    if status == "daily_bonus": bonus_text = "\n\n🎁 *Ежедневный бонус:* +1 обработка!"
    elif status == "new" and ref_id: bonus_text = "\n\n🤝 *Вы пришли по ссылке друга!*"

    await message.answer(f"👋 Привет! Я бот CardMaster.\n\n💳 Твой баланс: *{balance}* обработок.{bonus_text}\n\n👇 Выбери действие:", reply_markup=main_kb, parse_mode="Markdown")

@dp.message(F.text == "👤 Мой профиль")
async def show_profile(message: types.Message):
    user_id = message.from_user.id
    (balance, _), _ = get_user(user_id)
    with closing(get_conn()) as conn:
        cur = conn.execute("SELECT total_processed FROM users WHERE user_id = ?", (user_id,))
        row = cur.fetchone()
        total_processed = row[0] if row else 0
    await message.answer(f"👤 *Профиль*\n\n💳 Остаток обработок: *{balance}*\n📸 Всего обработано: *{total_processed}* фото", parse_mode="Markdown")

@dp.message(F.text == "🎁 Бесплатные обработки")
async def show_referral(message: types.Message):
    me = await bot.get_me()
    ref_link = f"https://t.me/{me.username}?start={message.from_user.id}"
    await message.answer(f"🎁 *Пригласи друга!*\n\nЗа каждого друга +3 обработки:\n\n`{ref_link}`", parse_mode="Markdown")

@dp.message(F.text == "💎 Купить обработки")
async def show_tariffs(message: types.Message):
    await message.answer("💎 *Выбери пакет:*", reply_markup=buy_menu_kb, parse_mode="Markdown")

@dp.message(F.text == "📸 Обработать фото")
async def ask_photo(message: types.Message):
    (balance, _), _ = get_user(message.from_user.id)
    if balance <= 0:
        await message.answer("❌ Закончились обработки. Купи в меню."); return
    await message.answer("Отправь мне фото товара.")

# --- ПАКЕТНАЯ ОБРАБОТКА С ВЫБОРОМ ДЕЙСТВИЯ ---
@dp.message(F.text == "📦 Пакетная обработка")
async def ask_batch_photo(message: types.Message):
    (balance, _), _ = get_user(message.from_user.id)
    if balance <= 0:
        await message.answer("❌ Закончились обработки. Купи в меню."); return
    await message.answer("Выбери действие для пакета фото:", reply_markup=batch_action_kb)

@dp.callback_query(F.data.startswith("batch_"))
async def process_batch_action(callback: types.CallbackQuery):
    user_id = callback.from_user.id
    action = callback.data.replace("batch_", "")
    
    if user_id not in user_states: user_states[user_id] = {}
    user_states[user_id]["batch_action"] = action
    
    await callback.message.edit_text("Отправь мне альбом с фото (до 10 штук). Я обработаю их все.")
    await callback.answer()

@dp.message(F.media_group_id)
async def handle_media_group(message: types.Message):
    user_id = message.from_user.id
    
    if user_id not in user_states or "batch_action" not in user_states[user_id]:
        await message.answer("Сначала нажми «📦 Пакетная обработка» и выбери действие.")
        return

    media_group_id = message.media_group_id
    if user_id not in media_groups: media_groups[user_id] = {}
    if media_group_id not in media_groups[user_id]:
        media_groups[user_id][media_group_id] = []
        asyncio.create_task(process_media_group(user_id, media_group_id))
    if message.photo:
        media_groups[user_id][media_group_id].append(message.photo[-1].file_id)

async def process_media_group(user_id: int, media_group_id: str):
    await asyncio.sleep(2) 
    if user_id not in media_groups or media_group_id not in media_groups[user_id]: return
    photos = media_groups[user_id][media_group_id]
    del media_groups[user_id][media_group_id]
    if not photos: return

    action = user_states.get(user_id, {}).get("batch_action")
    if not action: return
    
    if action == "add_text":
        user_states[user_id]["batch_photos"] = photos
        await bot.send_message(user_id, "📝 Напиши текст, который нужно добавить на все фото.")
        return

    (balance, _), _ = get_user(user_id)
    if balance < len(photos):
        await bot.send_message(user_id, f"❌ У тебя {balance} обработок, а фото {len(photos)}. Пополни баланс или отправь меньше фото.")
        return

    if not try_consume(user_id, len(photos)):
        await bot.send_message(user_id, "❌ Не удалось списать обработки."); return

    await bot.send_message(user_id, f"📦 Принял {len(photos)} фото. Начинаю обработку...")
    success_count = 0
    for i, file_id in enumerate(photos):
        try:
            await bot.send_message(user_id, f"⏳ Обрабатываю {i+1} из {len(photos)}...")
            input_image = await download_image(file_id)
            input_image.thumbnail((1200, 1200))
            
            if action == "remove_bg":
                async with CPU_SEMAPHORE:
                    session = new_session("isnet-general-use")
                    output_image = remove(input_image, session=session)
                if output_image.mode == 'RGBA':
                    alpha = output_image.split()[3]
                    alpha = alpha.filter(ImageFilter.GaussianBlur(radius=1))
                    output_image.putalpha(alpha)
                final_image = Image.new("RGB", output_image.size, (255, 255, 255))
                if output_image.mode == 'RGBA': final_image.paste(output_image, mask=output_image.split()[3])
                else: final_image.paste(output_image, (0, 0))
            elif action == "resize":
                target_size = (900, 1200)
                bg = input_image.copy()
                bg = ImageOps.fit(bg, target_size, Image.Resampling.LANCZOS)
                bg = bg.filter(ImageFilter.GaussianBlur(radius=20))
                img_copy = input_image.copy()
                img_copy.thumbnail(target_size, Image.Resampling.LANCZOS)
                x = (target_size[0] - img_copy.width) // 2
                y = (target_size[1] - img_copy.height) // 2
                if img_copy.mode == 'RGBA': bg.paste(img_copy, (x, y), mask=img_copy.split()[3])
                else: bg.paste(img_copy, (x, y))
                final_image = bg
            else:
                final_image = input_image

            enhancer = ImageEnhance.Brightness(final_image)
            final_image = enhancer.enhance(1.05) 
            enhancer = ImageEnhance.Contrast(final_image)
            final_image = enhancer.enhance(1.05) 
            enhancer = ImageEnhance.Sharpness(final_image)
            final_image = enhancer.enhance(1.2) 
            final_image = add_watermark(final_image)
            
            output_bytes = io.BytesIO()
            final_image.save(output_bytes, format="JPEG", quality=95)
            output_bytes.seek(0)
            await bot.send_photo(chat_id=user_id, photo=BufferedInputFile(output_bytes.read(), filename=f"batch_{i+1}.jpg"), caption=f"✅ Фото {i+1} готово!")
            success_count += 1
            increment_processed(user_id)
        except Exception as e:
            logger.error(f"Ошибка пакетной обработки: {e}")
            await bot.send_message(user_id, f"⚠️ Ошибка с фото {i+1}: {str(e)[:100]}")
    await bot.send_message(user_id, f"✅ Пакетная обработка завершена! Успешно: {success_count}/{len(photos)}.")
    user_states[user_id].pop("batch_action", None)
    user_states[user_id].pop("batch_photos", None)

# --- ОДИНОЧНАЯ ОБРАБОТКА ---
@dp.message(F.photo)
async def handle_photo(message: types.Message):
    user_id = message.from_user.id
    (_, _), status = get_user(user_id)
    if status == "banned": await message.answer("⛔ Вы заблокированы."); return
    photo = message.photo[-1]
    msg = await message.answer_photo(photo=photo.file_id, caption="📸 Фото получено! Что с ним сделать?", reply_markup=photo_actions_kb)
    if user_id not in user_states: user_states[user_id] = {}
    user_states[user_id][msg.message_id] = {"state": "waiting_action", "file_id": photo.file_id, "timestamp": time.time()}

async def download_image(file_id: str) -> Image.Image:
    file_info = await bot.get_file(file_id)
    file_bytes = await bot.download_file(file_info.file_path)
    return Image.open(io.BytesIO(file_bytes.read()))

@dp.callback_query(F.data == "action_remove_bg")
async def action_remove_bg(callback: types.CallbackQuery):
    user_id = callback.from_user.id
    msg_id = callback.message.message_id
    state = user_states.get(user_id, {}).get(msg_id)
    if not state or state.get("state") != "waiting_action": 
        await callback.answer("Это фото уже обработано или в процессе.", show_alert=True); return
    state["state"] = "processing"
    ref_paid_to = check_and_pay_referral(user_id)
    if ref_paid_to:
        try: await bot.send_message(ref_paid_to, "🤝 Твой друг сделал обработку! Тебе +3 обработки.", parse_mode="Markdown")
        except: pass
    if not try_consume(user_id, 1): 
        state["state"] = "waiting_action"
        await callback.message.edit_caption("❌ У тебя закончились обработки."); return
    await callback.message.edit_caption("⏳ Убираю фон и улучшаю качество...")
    try:
        input_image = await download_image(state["file_id"])
        input_image.thumbnail((1200, 1200)) 
        async with CPU_SEMAPHORE:
            session = new_session("isnet-general-use")
            output_image = remove(input_image, session=session)
        if output_image.mode == 'RGBA':
            alpha = output_image.split()[3]
            alpha = alpha.filter(ImageFilter.GaussianBlur(radius=1))
            output_image.putalpha(alpha)
        final_image = Image.new("RGB", output_image.size, (255, 255, 255))
        if output_image.mode == 'RGBA': final_image.paste(output_image, mask=output_image.split()[3])
        else: final_image.paste(output_image, (0, 0))
        enhancer = ImageEnhance.Brightness(final_image)
        final_image = enhancer.enhance(1.05) 
        enhancer = ImageEnhance.Contrast(final_image)
        final_image = enhancer.enhance(1.05) 
        enhancer = ImageEnhance.Sharpness(final_image)
        final_image = enhancer.enhance(1.2) 
        final_image = add_watermark(final_image)
        increment_processed(user_id)
        output_bytes = io.BytesIO()
        final_image.save(output_bytes, format="JPEG", quality=95)
        output_bytes.seek(0)
        await callback.message.delete()
        await callback.message.answer_photo(photo=BufferedInputFile(output_bytes.read(), filename="result_bg.jpg"), caption="✅ Готово! Фон удален, качество улучшено.")
        del user_states[user_id][msg_id]
    except Exception as e:
        update_balance(user_id, 1); 
        state["state"] = "waiting_action"
        await callback.message.answer(f"⚠️ Ошибка: {str(e)[:100]}")
    await callback.answer()

@dp.callback_query(F.data == "action_resize")
async def action_resize(callback: types.CallbackQuery):
    user_id = callback.from_user.id
    msg_id = callback.message.message_id
    state = user_states.get(user_id, {}).get(msg_id)
    if not state or state.get("state") != "waiting_action": 
        await callback.answer("Это фото уже обработано или устарело.", show_alert=True); return
    try: await callback.message.edit_caption("📐 Выбери нужный формат для фото:", reply_markup=format_kb)
    except TelegramBadRequest: await callback.message.edit_text("📐 Выбери нужный формат для фото:", reply_markup=format_kb)
    await callback.answer()

@dp.callback_query(F.data.startswith("format_"))
async def process_format_choice(callback: types.CallbackQuery):
    user_id = callback.from_user.id
    state_msg_id = None
    for mid, st in user_states.get(user_id, {}).items():
        if st.get("state") == "waiting_action": state_msg_id = mid; break
    if not state_msg_id: await callback.answer("Фото устарело.", show_alert=True); return
    state = user_states[user_id][state_msg_id]
    if callback.data == "format_900x1200": target_size = (900, 1200)
    elif callback.data == "format_1000x1000": target_size = (1000, 1000)
    elif callback.data == "format_1200x1600": target_size = (1200, 1600)
    else: await callback.answer("Неизвестный формат.", show_alert=True); return
    if not try_consume(user_id, 1): await callback.message.edit_text("❌ У тебя закончились обработки."); return
    try: await callback.message.edit_text(f"⏳ Изменяю размер до {target_size[0]}x{target_size[1]}...")
    except TelegramBadRequest: await callback.message.edit_caption(f"⏳ Изменяю размер до {target_size[0]}x{target_size[1]}...")
    try:
        input_image = await download_image(state["file_id"])
        bg = input_image.copy()
        bg = ImageOps.fit(bg, target_size, Image.Resampling.LANCZOS)
        bg = bg.filter(ImageFilter.GaussianBlur(radius=20))
        img_copy = input_image.copy()
        img_copy.thumbnail(target_size, Image.Resampling.LANCZOS)
        x = (target_size[0] - img_copy.width) // 2
        y = (target_size[1] - img_copy.height) // 2
        if img_copy.mode == 'RGBA': bg.paste(img_copy, (x, y), mask=img_copy.split()[3])
        else: bg.paste(img_copy, (x, y))
        final_image = add_watermark(bg)
        increment_processed(user_id)
        output_bytes = io.BytesIO()
        final_image.save(output_bytes, format="JPEG", quality=95)
        output_bytes.seek(0)
        await callback.message.delete()
        await callback.message.answer_photo(photo=BufferedInputFile(output_bytes.read(), filename="result_resize.jpg"), caption=f"✅ Готово! Размер {target_size[0]}x{target_size[1]}.")
        del user_states[user_id][state_msg_id]
    except Exception as e:
        update_balance(user_id, 1); await callback.message.answer(f"⚠️ Ошибка: {str(e)[:100]}")
    await callback.answer()

@dp.callback_query(F.data == "back_to_actions")
async def back_to_actions(callback: types.CallbackQuery):
    try: await callback.message.edit_caption("📸 Фото получено! Что с ним сделать?", reply_markup=photo_actions_kb)
    except TelegramBadRequest: await callback.message.edit_text("📸 Фото получено! Что с ним сделать?", reply_markup=photo_actions_kb)
    await callback.answer()

@dp.callback_query(F.data == "action_add_text")
async def action_add_text(callback: types.CallbackQuery):
    user_id = callback.from_user.id
    msg_id = callback.message.message_id
    state = user_states.get(user_id, {}).get(msg_id)
    if not state or state.get("state") != "waiting_action": await callback.answer("Фото устарело.", show_alert=True); return
    user_states[user_id][msg_id]["state"] = "waiting_text"
    await callback.message.edit_caption("✍️ Режим добавления текста включен.")
    await callback.message.answer("📝 Напиши текст, который нужно добавить на фото.\n\n💡 *Совет:* используйте короткие фразы (например, «ХИТ», «-50%», «НОВИНКА»), чтобы текст был крупным и хорошо читался.", parse_mode="Markdown")
    await callback.answer()

@dp.message(F.text & ~F.text.startswith("/"))
async def handle_text_input(message: types.Message):
    user_id = message.from_user.id
    
    # Пакетный текст
    if user_id in user_states and "batch_photos" in user_states[user_id]:
        photos = user_states[user_id]["batch_photos"]
        text = message.text
        del user_states[user_id]["batch_photos"]
        user_states[user_id]["batch_text"] = text
        user_states[user_id]["batch_text_step"] = "color"
        await message.answer(f"Текст «{text}» принят. Каким цветом его написать?", reply_markup=color_kb)
        return

    # Одиночный текст
    state_msg_id = None
    for mid, st in user_states.get(user_id, {}).items():
        if isinstance(st, dict) and st.get("state") == "waiting_text": state_msg_id = mid; break
    if state_msg_id:
        user_states[user_id][state_msg_id]["state"] = "waiting_color"
        user_states[user_id][state_msg_id]["text"] = message.text
        await message.answer(f"Текст «{message.text}» принят. Каким цветом его написать?", reply_markup=color_kb)
        return
    await message.answer("Используй меню 👇", reply_markup=main_kb)

@dp.callback_query(F.data.startswith("color_"))
async def process_color_choice(callback: types.CallbackQuery):
    user_id = callback.from_user.id
    
    # Пакетный текст
    if user_id in user_states and "batch_text" in user_states[user_id]:
        user_states[user_id]["batch_text_color"] = callback.data
        user_states[user_id]["batch_text_step"] = "place"
        await callback.message.edit_text("📍 Выбери место для текста:", reply_markup=place_kb)
        await callback.answer()
        return

    # Одиночный текст
    state_msg_id = None
    for mid, st in user_states.get(user_id, {}).items():
        if isinstance(st, dict) and st.get("state") == "waiting_color": state_msg_id = mid; break
    if not state_msg_id: await callback.answer("Ошибка. Начни заново.", show_alert=True); return
    user_states[user_id][state_msg_id]["state"] = "waiting_place"
    user_states[user_id][state_msg_id]["color"] = callback.data
    await callback.message.edit_text("📍 Выбери место для текста:", reply_markup=place_kb)
    await callback.answer()

@dp.callback_query(F.data.startswith("place_"))
async def process_place_choice(callback: types.CallbackQuery):
    user_id = callback.from_user.id
    
    # Пакетный текст
    if user_id in user_states and "batch_text_color" in user_states[user_id]:
        user_states[user_id]["batch_text_place"] = callback.data
        user_states[user_id]["batch_text_step"] = "size"
        await callback.message.edit_text("Выбери размер шрифта:", reply_markup=size_kb)
        await callback.answer()
        return

    # Одиночный текст
    state_msg_id = None
    for mid, st in user_states.get(user_id, {}).items():
        if isinstance(st, dict) and st.get("state") == "waiting_place": state_msg_id = mid; break
    if not state_msg_id: await callback.answer("Ошибка. Начни заново.", show_alert=True); return
    user_states[user_id][state_msg_id]["state"] = "waiting_size"
    user_states[user_id][state_msg_id]["place"] = callback.data
    await callback.message.edit_text("Выбери размер шрифта:", reply_markup=size_kb)
    await callback.answer()

@dp.callback_query(F.data.startswith("size_"))
async def process_size_choice(callback: types.CallbackQuery):
    user_id = callback.from_user.id
    
    # Пакетный текст
    if user_id in user_states and "batch_text_place" in user_states[user_id]:
        photos = user_states[user_id].get("batch_photos", [])
        text = user_states[user_id].get("batch_text")
        color_data = user_states[user_id].get("batch_text_color")
        place_data = user_states[user_id].get("batch_text_place")
        size_data = callback.data
        
        if not photos or not text:
            await callback.answer("Ошибка. Начни заново.", show_alert=True); return

        if color_data == "color_red": fill_color = (255, 0, 0)
        elif color_data == "color_white": fill_color = (255, 255, 255)
        elif color_data == "color_yellow": fill_color = (255, 255, 0)
        elif color_data == "color_green": fill_color = (0, 255, 0)
        else: fill_color = (255, 0, 0)
        if color_data == "color_white": bg_color = (0, 0, 0, 150)
        else: bg_color = (255, 255, 255, 150)
        
        font_size = 80
        if size_data == "size_small": font_size = 40
        elif size_data == "size_medium": font_size = 80
        elif size_data == "size_large": font_size = 120

        (balance, _), _ = get_user(user_id)
        if balance < len(photos):
            await callback.message.edit_text(f"❌ У тебя {balance} обработок, а фото {len(photos)}. Пополни баланс.")
            return
        if not try_consume(user_id, len(photos)):
            await callback.message.edit_text("❌ Не удалось списать обработки.")
            return

        await callback.message.edit_text(f"📦 Принял {len(photos)} фото. Начинаю обработку...")
        success_count = 0
        for i, file_id in enumerate(photos):
            try:
                await bot.send_message(user_id, f"⏳ Обрабатываю {i+1} из {len(photos)}...")
                image = await download_image(file_id)
                image.thumbnail((1200, 1200))
                draw = ImageDraw.Draw(image)
                font_path = os.path.join(os.path.dirname(__file__), "ofont.ru_Roboto.ttf")
                try: font = ImageFont.truetype(font_path, font_size)
                except IOError: font = ImageFont.load_default()
                img_width, img_height = image.size
                safe_margin_x = 10
                safe_margin_y = 10
                if place_data in ["place_br", "place_tl"]: max_box_width = int(img_width * 0.9) 
                else: max_box_width = img_width - (safe_margin_x * 2)
                max_box_height = img_height - (safe_margin_y * 2)
                words = text.split()
                lines = []
                if len(words) > 2 and place_data in ["place_br", "place_tl"]:
                    mid = len(words) // 2
                    lines.append(" ".join(words[:mid]))
                    lines.append(" ".join(words[mid:]))
                else: lines.append(text)
                while True:
                    try:
                        max_line_width = 0
                        total_height = 0
                        for line in lines:
                            left, top, right, bottom = draw.textbbox((0, 0), line, font=font)
                            max_line_width = max(max_line_width, right - left)
                            total_height += (bottom - top) + 10
                    except AttributeError:
                        max_line_width = 0
                        total_height = 0
                        for line in lines:
                            w, h = draw.textsize(line, font=font)
                            max_line_width = max(max_line_width, w)
                            total_height += h + 10
                    padding_box = int(font_size * 0.2)
                    box_width = max_line_width + (padding_box * 2)
                    box_height = total_height + (padding_box * 2)
                    if (box_width > max_box_width or box_height > max_box_height) and font_size > 10:
                        font_size -= 5
                        try: font = ImageFont.truetype(font_path, font_size)
                        except IOError: font = ImageFont.load_default()
                    else: break
                if place_data == "place_br":
                    box_x = img_width - box_width - safe_margin_x
                    box_y = img_height - box_height - safe_margin_y
                elif place_data == "place_tl":
                    box_x = safe_margin_x
                    box_y = safe_margin_y
                else:
                    box_x = (img_width - box_width) / 2
                    box_y = (img_height - box_height) / 2
                overlay = Image.new('RGBA', image.size, (255, 255, 255, 0))
                draw_overlay = ImageDraw.Draw(overlay)
                draw_overlay.rounded_rectangle([box_x, box_y, box_x + box_width, box_y + box_height], radius=int(font_size*0.2), fill=bg_color)
                image = Image.alpha_composite(image.convert('RGBA'), overlay).convert('RGB')
                draw = ImageDraw.Draw(image) 
                current_y = box_y + padding_box
                for line in lines:
                    try:
                        left, top, right, bottom = draw.textbbox((0, 0), line, font=font)
                        w = right - left
                        h = bottom - top
                    except AttributeError: w, h = draw.textsize(line, font=font)
                    line_x = box_x + (box_width - w) / 2
                    draw.text((line_x, current_y), line, fill=fill_color, font=font, stroke_width=0)
                    current_y += h + 10
                image = add_watermark(image)
                output_bytes = io.BytesIO()
                image.save(output_bytes, format="JPEG", quality=95)
                output_bytes.seek(0)
                await bot.send_photo(chat_id=user_id, photo=BufferedInputFile(output_bytes.read(), filename=f"batch_text_{i+1}.jpg"), caption=f"✅ Фото {i+1} готово!")
                success_count += 1
                increment_processed(user_id)
            except Exception as e:
                logger.error(f"Ошибка пакетного текста: {e}")
                await bot.send_message(user_id, f"⚠️ Ошибка с фото {i+1}: {str(e)[:100]}")
        await bot.send_message(user_id, f"✅ Пакетная обработка завершена! Успешно: {success_count}/{len(photos)}.")
        for key in ["batch_photos", "batch_text", "batch_text_color", "batch_text_place", "batch_text_step"]:
            user_states[user_id].pop(key, None)
        await callback.answer()
        return

    # Одиночный текст
    state_msg_id = None
    for mid, st in user_states.get(user_id, {}).items():
        if isinstance(st, dict) and st.get("state") == "waiting_size": state_msg_id = mid; break
    if not state_msg_id: await callback.answer("Ошибка. Начни заново.", show_alert=True); return
    state = user_states[user_id][state_msg_id]
    color_data = state["color"]
    if color_data == "color_red": fill_color = (255, 0, 0)
    elif color_data == "color_white": fill_color = (255, 255, 255)
    elif color_data == "color_yellow": fill_color = (255, 255, 0)
    elif color_data == "color_green": fill_color = (0, 255, 0)
    else: fill_color = (255, 0, 0)
    if color_data == "color_white": bg_color = (0, 0, 0, 150)
    else: bg_color = (255, 255, 255, 150)
    place_data = state["place"]
    size_data = callback.data
    font_size = 80
    if size_data == "size_small": font_size = 40
    elif size_data == "size_medium": font_size = 80
    elif size_data == "size_large": font_size = 120
    text_to_add = state["text"]
    if not try_consume(user_id, 1): await callback.message.edit_text("❌ Закончились обработки."); return
    try:
        image = await download_image(state["file_id"])
        img = image.copy()
        draw = ImageDraw.Draw(img) 
        font_path = os.path.join(os.path.dirname(__file__), "ofont.ru_Roboto.ttf")
        try: font = ImageFont.truetype(font_path, font_size)
        except IOError: font = ImageFont.load_default()
        img_width, img_height = img.size
        safe_margin_x = 10
        safe_margin_y = 10
        if place_data in ["place_br", "place_tl"]: max_box_width = int(img_width * 0.9) 
        else: max_box_width = img_width - (safe_margin_x * 2)
        max_box_height = img_height - (safe_margin_y * 2)
        words = text_to_add.split()
        lines = []
        if len(words) > 2 and place_data in ["place_br", "place_tl"]:
            mid = len(words) // 2
            lines.append(" ".join(words[:mid]))
            lines.append(" ".join(words[mid:]))
        else: lines.append(text_to_add)
        while True:
            try:
                max_line_width = 0
                total_height = 0
                for line in lines:
                    left, top, right, bottom = draw.textbbox((0, 0), line, font=font)
                    max_line_width = max(max_line_width, right - left)
                    total_height += (bottom - top) + 10
            except AttributeError:
                max_line_width = 0
                total_height = 0
                for line in lines:
                    w, h = draw.textsize(line, font=font)
                    max_line_width = max(max_line_width, w)
                    total_height += h + 10
            padding_box = int(font_size * 0.2)
            box_width = max_line_width + (padding_box * 2)
            box_height = total_height + (padding_box * 2)
            if (box_width > max_box_width or box_height > max_box_height) and font_size > 10:
                font_size -= 5
                try: font = ImageFont.truetype(font_path, font_size)
                except IOError: font = ImageFont.load_default()
            else: break
        if place_data == "place_br":
            box_x = img_width - box_width - safe_margin_x
            box_y = img_height - box_height - safe_margin_y
        elif place_data == "place_tl":
            box_x = safe_margin_x
            box_y = safe_margin_y
        else:
            box_x = (img_width - box_width) / 2
            box_y = (img_height - box_height) / 2
        overlay = Image.new('RGBA', img.size, (255, 255, 255, 0))
        draw_overlay = ImageDraw.Draw(overlay)
        draw_overlay.rounded_rectangle([box_x, box_y, box_x + box_width, box_y + box_height], radius=int(font_size*0.2), fill=bg_color)
        img = Image.alpha_composite(img.convert('RGBA'), overlay).convert('RGB')
        draw = ImageDraw.Draw(img) 
        current_y = box_y + padding_box
        for line in lines:
            try:
                left, top, right, bottom = draw.textbbox((0, 0), line, font=font)
                w = right - left
                h = bottom - top
            except AttributeError: w, h = draw.textsize(line, font=font)
            line_x = box_x + (box_width - w) / 2
            draw.text((line_x, current_y), line, fill=fill_color, font=font, stroke_width=0)
            current_y += h + 10
        img = add_watermark(img)
        increment_processed(user_id)
        output_bytes = io.BytesIO()
        img.save(output_bytes, format="JPEG", quality=95)
        output_bytes.seek(0)
        await callback.message.delete()
        await callback.message.answer_photo(photo=BufferedInputFile(output_bytes.read(), filename="result_text.jpg"), caption="✅ Готово! Текст с плашкой добавлен.")
        del user_states[user_id][state_msg_id]
    except Exception as e:
        update_balance(user_id, 1); await callback.message.answer(f"⚠️ Ошибка: {str(e)[:100]}")
    await callback.answer()

# ---------- АДМИНКА ----------
@dp.message(Command("admin"))
async def admin_panel(message: types.Message):
    if message.from_user.id != ADMIN_ID: return
    await message.answer("/add ID кол-во\n/take ID кол-во\n/info ID\n/ban ID\n/unban ID\n/top\n/broadcast Текст", parse_mode="Markdown")

@dp.message(Command("add"))
async def admin_add(message: types.Message):
    if message.from_user.id != ADMIN_ID: return
    try:
        parts = message.text.split(); target_id = int(parts[1]); amount = int(parts[2])
        update_balance(target_id, amount)
        await message.answer(f"✅ Начислено {amount} обработок пользователю {target_id}.")
        try: await bot.send_message(target_id, f"🎁 Админ начислил тебе *+{amount}* обработок!", parse_mode="Markdown")
        except: pass
    except: await message.answer("❌ Формат: /add ID количество")

@dp.message(Command("take"))
async def admin_take(message: types.Message):
    if message.from_user.id != ADMIN_ID: return
    try:
        parts = message.text.split(); target_id = int(parts[1]); amount = int(parts[2])
        update_balance(target_id, -amount)
        await message.answer(f"✅ Забрано {amount} обработок у {target_id}.")
    except: await message.answer("❌ Формат: /take ID количество")

@dp.message(Command("ban"))
async def admin_ban(message: types.Message):
    if message.from_user.id != ADMIN_ID: return
    try:
        target_id = int(message.text.split()[1])
        with closing(get_conn()) as conn:
            conn.execute("UPDATE users SET is_banned = 1 WHERE user_id = ?", (target_id,)); conn.commit()
        await message.answer(f"⛔ Пользователь {target_id} забанен.")
    except: await message.answer("❌ Формат: /ban ID")

@dp.message(Command("unban"))
async def admin_unban(message: types.Message):
    if message.from_user.id != ADMIN_ID: return
    try:
        target_id = int(message.text.split()[1])
        with closing(get_conn()) as conn:
            conn.execute("UPDATE users SET is_banned = 0 WHERE user_id = ?", (target_id,)); conn.commit()
        await message.answer(f"✅ Пользователь {target_id} разбанен.")
    except: await message.answer("❌ Формат: /unban ID")

@dp.message(Command("info"))
async def admin_info(message: types.Message):
    if message.from_user.id != ADMIN_ID: return
    try:
        target_id = int(message.text.split()[1])
        with closing(get_conn()) as conn:
            cur = conn.execute("SELECT balance, is_banned FROM users WHERE user_id = ?", (target_id,))
            row = cur.fetchone()
        if row: await message.answer(f"👤 ID: `{target_id}`\n💰 Баланс: {row[0]}\n🚫 Бан: {'Да' if row[1] else 'Нет'}", parse_mode="Markdown")
        else: await message.answer("Пользователь не найден.")
    except: await message.answer("❌ Формат: /info ID")

@dp.message(Command("top"))
async def admin_top(message: types.Message):
    if message.from_user.id != ADMIN_ID: return
    with closing(get_conn()) as conn:
        cur = conn.execute("SELECT user_id, balance FROM users ORDER BY balance DESC LIMIT 10")
        rows = cur.fetchall()
    if not rows: return await message.answer("База пуста.")
    text = "🏆 *Топ-10 по балансу:*\n\n"
    for i, (uid, bal) in enumerate(rows, 1): text += f"{i}. `{uid}` — {bal} шт.\n"
    await message.answer(text, parse_mode="Markdown")

@dp.message(Command("broadcast"))
async def admin_broadcast(message: types.Message):
    if message.from_user.id != ADMIN_ID: return
    text = message.text.replace("/broadcast ", "").strip()
    if not text: return await message.answer("❌ Введите текст.")
    with closing(get_conn()) as conn:
        cur = conn.execute("SELECT user_id FROM users")
        users = cur.fetchall()
    success = 0
    await message.answer(f"⏳ Рассылка для {len(users)}...")
    for (uid,) in users:
        try:
            await bot.send_message(uid, text); success += 1; await asyncio.sleep(0.05)
        except: pass
    await message.answer(f"✅ Успешно: {success}/{len(users)}")

# ---------- ОПЛАТА ----------
@dp.callback_query(F.data.startswith("buy_"))
async def process_buy(callback: types.CallbackQuery):
    payload = callback.data
    if payload == "buy_30": title = "Пакет 30 обработок"; amount = 250
    elif payload == "buy_100": title = "Пакет 100 обработок"; amount = 750
    elif payload == "buy_500": title = "Пакет 500 обработок"; amount = 3000
    else: await callback.answer("Неизвестный тариф.", show_alert=True); return
    await bot.send_invoice(chat_id=callback.from_user.id, title=title, description=f"Оплата: {title}", payload=payload, provider_token="", currency="XTR", prices=[LabeledPrice(label=title, amount=amount)], start_parameter="create_invoice")
    await callback.answer()

@dp.pre_checkout_query()
async def process_pre_checkout_query(pre_checkout_query: PreCheckoutQuery):
    await bot.answer_pre_checkout_query(pre_checkout_query.id, ok=True)

@dp.message(F.successful_payment)
async def process_successful_payment(message: types.Message):
    payload = message.successful_payment.invoice_payload
    user_id = message.from_user.id
    username = message.from_user.username or "без_юзернейма"
    first_name = message.from_user.first_name or "Пользователь"
    if payload == "buy_30": update_balance(user_id, 30); item = "Пакет 30 обработок"; stars = 250
    elif payload == "buy_100": update_balance(user_id, 100); item = "Пакет 100 обработок"; stars = 750
    elif payload == "buy_500": update_balance(user_id, 500); item = "Пакет 500 обработок"; stars = 3000
    else: return
    await message.answer(f"✅ Успешная оплата! Начислено: {item}.")
    if ADMIN_ID != 0:
        try: await bot.send_message(ADMIN_ID, f"💰 **НОВАЯ ОПЛАТА!**\n\n👤 Пользователь: {first_name} (@{username})\n🆔 ID: `{user_id}`\n📦 Товар: {item}\n⭐ Сумма: {stars} звезд", parse_mode="Markdown")
        except Exception: pass

@dp.message()
async def fallback(message: types.Message):
    if message.text and not message.text.startswith("/"): await message.answer("Пожалуйста, используй кнопки меню ниже 👇", reply_markup=main_kb)
    else: await message.answer("Я умею работать только с картинками. Пожалуйста, отправь фото товара 📸", reply_markup=main_kb)

# ---------- Запуск ----------
async def main() -> None:
    with closing(get_conn()) as conn: pass
    await bot.delete_webhook(drop_pending_updates=True)
    logger.info("CardMaster Bot started")
    asyncio.create_task(cleanup_states())
    try: await dp.start_polling(bot)
    finally: await bot.session.close()

if __name__ == "__main__":
    asyncio.run(main())
