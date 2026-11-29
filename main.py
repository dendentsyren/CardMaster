import os
import asyncio
import logging
import io
from aiogram import Bot, Dispatcher, F, types
from aiogram.filters import CommandStart
from aiogram.types import (
    ReplyKeyboardMarkup, KeyboardButton,
    BufferedInputFile
)
from rembg import remove, new_session
from PIL import Image

# ---------- Конфигурация ----------
BOT_TOKEN = os.getenv("BOT_TOKEN")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
logger = logging.getLogger("card-bot")

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()

# ---------- Клавиатура ----------
main_kb = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="📸 Загрузить фото")],
        [KeyboardButton(text="ℹ️ Помощь")]
    ],
    resize_keyboard=True,
)

# ---------- Хендлеры ----------
@dp.message(CommandStart())
async def cmd_start(message: types.Message):
    await message.answer(
        "👋 Привет! Я бот CardMaster.\n\n"
        "Я помогу тебе обработать фото для маркетплейсов: убрать фон.\n\n"
        "👇 Нажми кнопку ниже, чтобы отправить фото:",
        reply_markup=main_kb,
    )

@dp.message(F.text == "📸 Загрузить фото")
async def ask_photo(message: types.Message):
    await message.answer("Пожалуйста, отправь мне фото товара.")

@dp.message(F.text == "ℹ️ Помощь")
async def help_cmd(message: types.Message):
    await message.answer("Это бот CardMaster. Отправь мне фото, и я уберу с него фон, сделав его белым.")

@dp.message(F.photo)
async def handle_photo(message: types.Message):
    wait_msg = await message.answer("⏳ Обрабатываю фото, подождите...")

    try:
        # 1. Скачиваем фото в память
        photo = message.photo[-1]
        file_info = await bot.get_file(photo.file_id)
        file_bytes = await bot.download_file(file_info.file_path)
        
        # 2. Открываем и ограничиваем разрешение (чтобы не съесть память)
        input_image = Image.open(io.BytesIO(file_bytes.read()))
        # Ограничиваем до 1500px (чтобы сохранить детали волос, но не перегружать сервер)
        input_image.thumbnail((1500, 1500)) 

        # 3. Используем более качественную модель (isnet-general-use)
        session = new_session("isnet-general-use")
        output_image = remove(input_image, session=session)

        # 4. Накладываем белый фон
        white_bg = Image.new("RGB", output_image.size, (255, 255, 255))
        if output_image.mode == 'RGBA':
            white_bg.paste(output_image, mask=output_image.split()[3])
        else:
            white_bg.paste(output_image, (0, 0))

        # 5. Сохраняем результат
        output_bytes = io.BytesIO()
        white_bg.save(output_bytes, format="JPEG", quality=95)
        output_bytes.seek(0)

        # 6. Отправляем пользователю
        await wait_msg.delete()
        await message.answer_photo(
            photo=BufferedInputFile(output_bytes.read(), filename="result.jpg"),
            caption="✅ Готово! Фон удален.",
        )

    except Exception as e:
        logger.error(f"Ошибка обработки фото: {e}")
        await wait_msg.delete()
        await message.answer(f"⚠️ Ошибка: {str(e)[:200]}")

@dp.message()
async def fallback(message: types.Message):
    await message.answer("Пожалуйста, отправь фото или выбери режим в меню 👇", reply_markup=main_kb)

# ---------- Запуск ----------
async def main() -> None:
    await bot.delete_webhook(drop_pending_updates=True)
    logger.info("CardMaster Bot started")
    try:
        await dp.start_polling(bot)
    finally:
        await bot.session.close()

if __name__ == "__main__":
    asyncio.run(main())
