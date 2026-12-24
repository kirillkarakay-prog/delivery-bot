import asyncio
import logging
from pathlib import Path

from dotenv import load_dotenv
from telegram import ReplyKeyboardMarkup, Update
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)
import os


# Ищем настройки рядом с bot.py.
load_dotenv(Path(__file__).with_name(".env"))

# Не записываем токен и запросы Telegram в обычный журнал.
logging.basicConfig(
    level=logging.WARNING,
    format="%(levelname)s: %(message)s",
)
logging.getLogger("httpx").setLevel(logging.WARNING)

MENU = ReplyKeyboardMarkup(
    [
        ["🟢 Начать смену", "➕ Добавить заказ"],
        ["💰 Моя смена", "📋 Заказы"],
        ["📊 Статистика", "🔴 Завершить смену"],
    ],
    resize_keyboard=True,
)


async def start(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    await update.message.reply_text(
        "Бот запущен ✅\n\n"
        "Это проверка подключения. Меню уже работает, "
        "но заказы пока не сохраняются.\n\n"
        "Не отправляй сюда токены, cookies и API-ключи.",
        reply_markup=MENU,
    )


async def message(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    await update.message.reply_text(
        "Сообщение получил ✅\n"
        "Подключение к Telegram работает.\n\n"
        "Учёт смен и получение стоимости доставки "
        "ещё не подключены.",
        reply_markup=MENU,
    )


async def on_error(
    update: object,
    context: ContextTypes.DEFAULT_TYPE,
):
    # Не печатаем полный запрос: он может содержать секреты.
    print(
        "Ошибка:",
        type(context.error).__name__,
        "— проверь интернет и настройки бота.",
        flush=True,
    )


def main():
    token = os.getenv("BOT_TOKEN", "").strip()

    if not token or token == "сюда_вставь_токен_от_BotFather":
        print("Не найден BOT_TOKEN. Проверь файл .env рядом с bot.py.")
        return

    app = Application.builder().token(token).build()

    app.add_handler(
        CommandHandler(
            "start",
            start,
            filters=filters.ChatType.PRIVATE,
        )
    )
    app.add_handler(
        MessageHandler(
            filters.ChatType.PRIVATE & filters.TEXT & ~filters.COMMAND,
            message,
        )
    )
    app.add_error_handler(on_error)

    print(
        "Запускаю бота. Открой его в Telegram и отправь /start.\n"
        "Для остановки нажми Ctrl+C.",
        flush=True,
    )

    # Создаём цикл событий явно для новых версий Python.
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

    app.run_polling(
        allowed_updates=["message"],
        drop_pending_updates=True,
    )


if __name__ == "__main__":
    main()