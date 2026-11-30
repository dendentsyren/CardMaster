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

# Защита CPU от одновременной работы rembg (максимум 2 фото разом)
CPU_SEMAPHORE = asyncio.Semaphore(2)

# Хранилище состояний: {user_id: {message_id: {"file_id": "...", "state": "..."}}}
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
    [InlineKeyboardButton(text="📐 Изменить размер", callback_data="action_resize")],
    [InlineKeyboardButton(text="✍️ Добавить текст", callback_data="action_add_text")]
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

# ---------- Очистка зависших состояний ----------
async def cleanup_states():
    while True:
        await asyncio.sleep(3600)
        now = time.time()
        # Удаляем все фото, которые старше 1 часа
        for uid in list(user_states.keys()):
            for mid in list(user_states[uid].keys()):
                if now - user_states[uid][mid].get("timestamp", 0) > 3600:
                    del user_states[uid][mid]
            if not user_states[uid]:
                del user_states[uid]

# ---------- Хендлеры ----------
@dp.message(CommandStart())
async def cmd_start(message: types.Message):
    args = message.text.split(maxsplit=1)
    ref_id = int(args[1]) if len(args) > 1 and args[1].isdigit() else 0
    (balance, bonus), status = get_user(message.from_user.id, ref_id)
    if status == "banned":
        await message.answer("⛔ Вы заблокированы."); return

    bonus_text = ""
    if status == "daily_bonus": bonus_text = "\n\n🎁 *Ежедневный бонус:* +1 обработка!"
    elif status == "new" and ref_id: bonus_text = "\n\n🤝 *Вы пришли по ссылке друга!*"

    await message.answer(f"👋 Привет! Я бот CardMaster.\n\n💳 Твой баланс: *{balance}* обработок.{bonus_text}\n\n👇 Выбери действие:", reply_markup=main_kb, parse_mode="Markdown")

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

@dp.message(F.text == "📸 Обработать фото")
async def ask_photo(message: types.Message):
    (balance, _), _ = get_user(message.from_user.id)
    if balance <= 0:
        await message.answer("❌ Закончились обработки. Купи в меню."); return
    await message.answer("Отправь мне фото товара.")

@dp.message(F.photo)
async def handle_photo(message: types.Message):
    user_id = message.from_user.id
    (_, _), status = get_user(user_id)
    if status == "banned": await message.answer("⛔ Вы заблокированы."); return

    photo = message.photo[-1]
    msg = await message.answer_photo(photo=photo.file_id, caption="📸 Фото получено! Что с ним сделать?", reply_markup=photo_actions_kb)
    
    # Сохраняем состояние привязывая его к message_id сообщения с кнопками
    if user_id not in user_states: user_states[user_id] = {}
    user_states[user_id][msg.message_id] = {
        "state": "waiting_action", 
        "file_id": photo.file_id,
        "timestamp": time.time()
    }

async def download_image(file_id: str) -> Image.Image:
    file_info = await bot.get_file(file_id)
    file_bytes = await bot.download_file(file_info.file_path)
    return Image.open(io.BytesIO(file_bytes.read()))

@dp.callback_query(F.data == "action_remove_bg")
async def action_remove_bg(callback: types.CallbackQuery):
    user_id = callback.from_user.id
    msg_id = callback.message.message_id
    
    # Ищем состояние по message_id
    state = user_states.get(user_id, {}).get(msg_id)
    if not state or state.get("state") != "waiting_action": 
        await callback.answer("Это фото уже обработано или устарело.", show_alert=True); return
    
    ref_paid_to = check_and_pay_referral(user_id)
    if ref_paid_to:
        try: await bot.send_message(ref_paid_to, "🤝 Твой друг сделал обработку! Тебе +3 обработки.", parse_mode="Markdown")
        except: pass

    if not try_consume(user_id): 
        await callback.message.edit_caption("❌ У тебя закончились обработки."); return
    
    if CPU_SEMAPHORE.locked():
        await callback.answer("⏳ Очередь загружена. Пожалуйста, подождите 5-10 секунд...", show_alert=True)
        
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
        
        output_bytes = io.BytesIO()
        final_image.save(output_bytes, format="JPEG", quality=95)
        output_bytes.seek(0)
        
        await callback.message.delete()
        await callback.message.answer_photo(photo=BufferedInputFile(output_bytes.read(), filename="result_bg.jpg"), caption="✅ Готово! Фон удален, качество улучшено.")
        del user_states[user_id][msg_id]
    except Exception as e:
        update_balance(user_id, 1); 
        await callback.message.answer(f"⚠️ Ошибка: {str(e)[:100]}")
    await callback.answer()

@dp.callback_query(F.data == "action_resize")
async def action_resize(callback: types.CallbackQuery):
    user_id = callback.from_user.id
    msg_id = callback.message.message_id
    state = user_states.get(user_id, {}).get(msg_id)
    
    if not state or state.get("state") != "waiting_action": 
        await callback.answer("Это фото уже обработано или устарело.", show_alert=True); return
    
    try:
        await callback.message.edit_caption("📐 Выбери нужный формат для фото:", reply_markup=format_kb)
    except TelegramBadRequest:
        await callback.message.edit_text("📐 Выбери нужный формат для фото:", reply_markup=format_kb)
    await callback.answer()

@dp.callback_query(F.data.startswith("format_"))
async def process_format_choice(callback: types.CallbackQuery):
    user_id = callback.from_user.id
    # В данном случае callback.message - это сообщение, которое мы отредактировали (format_kb)
    # Но file_id у нас привязан к предыдущему сообщению, поэтому нам нужно найти его.
    # Проще всего - хранить file_id в самом callback_data или искать по user_id.
    # Для простоты будем брать первый попавшийся waiting_action (так как пользователь обычно работает с одним фото).
    
    state_msg_id = None
    for mid, st in user_states.get(user_id, {}).items():
        if st.get("state") == "waiting_action":
            state_msg_id = mid
            break
            
    if not state_msg_id:
        await callback.answer("Фото устарело.", show_alert=True); return
        
    state = user_states[user_id][state_msg_id]

    if callback.data == "format_900x1200": target_size = (900, 1200)
    elif callback.data == "format_1000x1000": target_size = (1000, 1000)
    elif callback.data == "format_1200x1600": target_size = (1200, 1600)
    else: await callback.answer("Неизвестный формат.", show_alert=True); return

    if not try_consume(user_id): 
        await callback.message.edit_text("❌ У тебя закончились обработки."); return
    
    try:
        await callback.message.edit_text(f"⏳ Изменяю размер до {target_size[0]}x{target_size[1]}...")
    except TelegramBadRequest:
        await callback.message.edit_caption(f"⏳ Изменяю размер до {target_size[0]}x{target_size[1]}...")
    
    try:
        input_image = await download_image(state["file_id"])
        
        bg = input_image.copy()
        bg = ImageOps.fit(bg, target_size, Image.Resampling.LANCZOS)
        bg = bg.filter(ImageFilter.GaussianBlur(radius=20))
        
        img_copy = input_image.copy()
        img_copy.thumbnail(target_size, Image.Resampling.LANCZOS)
        
        x = (target_size[0] - img_copy.width) // 2
        y = (target_size[1] - img_copy.height) // 2
        
        if img_copy.mode == 'RGBA':
            bg.paste(img_copy, (x, y), mask=img_copy.split()[3])
        else:
            bg.paste(img_copy, (x, y))
            
        final_image = bg

        output_bytes = io.BytesIO()
        final_image.save(output_bytes, format="JPEG", quality=95)
        output_bytes.seek(0)
        
        await callback.message.delete()
        await callback.message.answer_photo(
            photo=BufferedInputFile(output_bytes.read(), filename="result_resize.jpg"), 
            caption=f"✅ Готово! Размер {target_size[0]}x{target_size[1]}."
        )
        del user_states[user_id][state_msg_id]
    except Exception as e:
        update_balance(user_id, 1); 
        await callback.message.answer(f"⚠️ Ошибка: {str(e)[:100]}")
    await callback.answer()

@dp.callback_query(F.data == "back_to_actions")
async def back_to_actions(callback: types.CallbackQuery):
    user_id = callback.from_user.id
    try:
        await callback.message.edit_caption("📸 Фото получено! Что с ним сделать?", reply_markup=photo_actions_kb)
    except TelegramBadRequest:
        await callback.message.edit_text("📸 Фото получено! Что с ним сделать?", reply_markup=photo_actions_kb)
    await callback.answer()

@dp.callback_query(F.data == "action_add_text")
async def action_add_text(callback: types.CallbackQuery):
    user_id = callback.from_user.id
    msg_id = callback.message.message_id
    state = user_states.get(user_id, {}).get(msg_id)
    if not state or state.get("state") != "waiting_action": 
        await callback.answer("Фото устарело.", show_alert=True); return
        
    user_states[user_id][msg_id]["state"] = "waiting_text"
    await callback.message.edit_caption("✍️ Режим добавления текста включен.")
    await callback.message.answer("📝 Напиши текст, который нужно добавить на фото (например: «Скидка 20%»).")
    await callback.answer()

@dp.message(F.text & ~F.text.startswith("/"))
async def handle_text_input(message: types.Message):
    user_id = message.from_user.id
    
    # Ищем фото в состоянии waiting_text
    state_msg_id = None
    for mid, st in user_states.get(user_id, {}).items():
        if st.get("state") == "waiting_text":
            state_msg_id = mid
            break
            
    if state_msg_id:
        user_states[user_id][state_msg_id]["state"] = "waiting_color"
        user_states[user_id][state_msg_id]["text"] = message.text
        await message.answer(f"Текст «{message.text}» принят. Каким цветом его написать?", reply_markup=color_kb)
        return

    await message.answer("Используй меню 👇", reply_markup=main_kb)

@dp.callback_query(F.data.startswith("color_"))
async def process_color_choice(callback: types.CallbackQuery):
    user_id = callback.from_user.id
    
    state_msg_id = None
    for mid, st in user_states.get(user_id, {}).items():
        if st.get("state") == "waiting_color":
            state_msg_id = mid
            break
            
    if not state_msg_id:
        await callback.answer("Ошибка. Начни заново.", show_alert=True); return
        
    user_states[user_id][state_msg_id]["state"] = "waiting_size"
    user_states[user_id][state_msg_id]["color"] = callback.data
    await callback.message.edit_text("Выбери размер шрифта:", reply_markup=size_kb)
    await callback.answer()

@dp.callback_query(F.data.startswith("size_"))
async def process_size_choice(callback: types.CallbackQuery):
    user_id = callback.from_user.id
    
    state_msg_id = None
    for mid, st in user_states.get(user_id, {}).items():
        if st.get("state") == "waiting_size":
            state_msg_id = mid
            break
            
    if not state_msg_id:
        await callback.answer("Ошибка. Начни заново.", show_alert=True); return
        
    state = user_states[user_id][state_msg_id]

    color_data = state["color"]
    if color_data == "color_red": fill_color = (255, 0, 0)
    elif color_data == "color_white": fill_color = (255, 255, 255)
    elif color_data == "color_yellow": fill_color = (255, 255, 0)
    elif color_data == "color_green": fill_color = (0, 255, 0)
    else: fill_color = (255, 0, 0)

    size_data = callback.data
    font_size = 80
    if size_data == "size_small": font_size = 60
    elif size_data == "size_medium": font_size = 120
    elif size_data == "size_large": font_size = 180

    text_to_add = state["text"]
    
    if not try_consume(user_id):
        await callback.message.edit_text("❌ Закончились обработки.")
        del user_states[user_id][state_msg_id]
        return

    try:
        image = await download_image(state["file_id"])
        img = image.copy()
        
        draw = ImageDraw.Draw(img) 
        
        font_path = os.path.join(os.path.dirname(__file__), "ofont.ru_Roboto.ttf")
        
        try: 
            font = ImageFont.truetype(font_path, font_size)
        except IOError: 
            font = ImageFont.load_default()

        img_width, img_height = img.size
        
        padding_x = int(img_width * 0.05)
        padding_y = int(img_height * 0.05)
        max_width = img_width - (padding_x * 2)
        max_height = img_height - (padding_y * 2)

        while True:
            try:
                left, top, right, bottom = draw.textbbox((0, 0), text_to_add, font=font)
                text_width = right - left
                text_height = bottom - top
            except AttributeError:
                text_width, text_height = draw.textsize(text_to_add, font=font)
            
            if (text_width > max_width or text_height > max_height) and font_size > 10:
                font_size -= 5
                try: 
                    font = ImageFont.truetype(font_path, font_size)
                except IOError: 
                    font = ImageFont.load_default()
            else:
                break

        x = (img_width - text_width) / 2
        y = (img_height - text_height) / 2
        
        overlay = Image.new('RGBA', img.size, (255, 255, 255, 0))
        draw_overlay = ImageDraw.Draw(overlay)
        
        padding_box = int(font_size * 0.2)
        bg_color = (0, 0, 0, 150) 
        
        box_x0 = x - padding_box
        box_y0 = y - padding_box
        box_x1 = x + text_width + padding_box
        box_y1 = y + text_height + padding_box
        
        draw_overlay.rounded_rectangle([box_x0, box_y0, box_x1, box_y1], radius=int(font_size*0.2), fill=bg_color)
        
        img = Image.alpha_composite(img.convert('RGBA'), overlay).convert('RGB')
        draw = ImageDraw.Draw(img) 

        draw.text((x, y), text_to_add, fill=fill_color, font=font, stroke_width=0)
        
        output_bytes = io.BytesIO()
        img.save(output_bytes, format="JPEG", quality=95)
        output_bytes.seek(0)
        
        await callback.message.delete()
        await callback.message.answer_photo(photo=BufferedInputFile(output_bytes.read(), filename="result_text.jpg"), caption="✅ Готово! Текст с плашкой добавлен.")
        del user_states[user_id][state_msg_id]
    except Exception as e:
        update_balance(user_id, 1); 
        await callback.message.answer(f"⚠️ Ошибка: {str(e)[:100]}")
    await callback.answer()

# ---------- ВАША АДМИН-ПАНЕЛЬ ----------
# ... (тут идет код админки без изменений, я его не трогаю, чтобы не раздувать сообщение, он такой же как в прошлом файле) ...
# Пожалуйста, вставьте сюда ваши функции admin_panel, admin_add, admin_take, admin_ban, admin_unban, admin_info, admin_top, admin_broadcast из предыдущего кода.

# ---------- ОПЛАТА STARS ----------
# ... (тут идет код оплаты без изменений, он такой же как в прошлом файле) ...
# Пожалуйста, вставьте сюда ваши функции process_buy, process_pre_checkout_query, process_successful_payment из предыдущего кода.

@dp.message()
async def fallback(message: types.Message):
    if message.text and not message.text.startswith("/"):
        await message.answer("Пожалуйста, используй кнопки меню ниже 👇", reply_markup=main_kb)
    else:
        await message.answer("Я умею работать только с картинками. Пожалуйста, отправь фото товара 📸", reply_markup=main_kb)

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
