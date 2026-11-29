import os
import asyncio
import logging
from aiogram import Bot, Dispatcher, F, types
from aiogram.filters import CommandStart
from aiogram.types import ReplyKeyboardMarkup, KeyboardButton

# ---------- Конфигурация ----------
BOT_TOKEN = os.getenv("BOT_TOKEN")

logging.basicConfig(level=logging.INFO)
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
        "Я помогу тебе обработать фото для маркетплейсов: убрать фон, добавить текст.\n\n"
        "👇 Нажми кнопку ниже, чтобы отправить фото:",
        reply_markup=main_kb,
    )

@dp.message(F.text == "📸 Загрузить фото")
async def ask_photo(message: types.Message):
    await message.answer("Пожалуйста, отправь мне фото товара (как картинку, не файлом).")

@dp.message(F.text == "ℹ️ Помощь")
async def help_cmd(message: types.Message):
    await message.answer("Это бот CardMaster. Я умею обрабатывать фото. Скоро я научусь убирать фон и добавлять текст. Следи за обновлениями!")

# Пока просто принимаем фото и отвечаем, что получили (проверка связи)
@dp.message(F.photo)
async def handle_photo(message: types.Message):
    await message.answer("✅ Фото получено! Скоро я научусь его обрабатывать. Пока это тестовый режим.")

@dp.message()
async def fallback(message: types.Message):
    await message.answer("Пожалуйста, используй кнопки в меню ниже 👇", reply_markup=main_kb)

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
