import logging
import os
import sys

from dotenv import load_dotenv
from telegram import ReplyKeyboardMarkup, Update
from telegram.error import Conflict, InvalidToken, NetworkError, TimedOut
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)


load_dotenv()
TOKEN = os.getenv("BOT_TOKEN", "").strip()


class SafeFormatter(logging.Formatter):
    """Скрывает токен в сообщениях и трассировках ошибок."""

    def format(self, record):
        text = super().format(record)
        if TOKEN:
            text = text.replace(TOKEN, "[TOKEN СКРЫТ]")
        return text


def configure_logging():
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(
        SafeFormatter(
            "%(asctime)s | %(levelname)s | %(name)s | %(message)s"
        )
    )

    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(logging.INFO)

    # Не выводим HTTP-запросы, адреса которых могут содержать токен.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


configure_logging()
logger = logging.getLogger("delivery_bot")

KEYBOARD = ReplyKeyboardMarkup(
    [
        ["✅ Проверить связь"],
        ["ℹ️ Помощь"],
    ],
    resize_keyboard=True,
)


async def start(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    message = update.effective_message
    if message is None:
        return

    logger.info("Получена команда /start")

    await message.reply_text(
        "Привет! Бот на связи ✅\n\n"
        "Это проверочная версия бота «Мои доставки».\n"
        "Нажми «✅ Проверить связь», чтобы проверить ответ.",
        reply_markup=KEYBOARD,
    )

    logger.info("Ответ на /start отправлен")


async def ping(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    message = update.effective_message
    if message is None:
        return

    await message.reply_text(
        "Связь есть ✅\n"
        "Бот получил твоё сообщение и отправил ответ.",
        reply_markup=KEYBOARD,
    )


async def help_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    message = update.effective_message
    if message is None:
        return

    await message.reply_text(
        "Доступные команды:\n"
        "/start — открыть меню\n"
        "/ping — проверить связь\n"
        "/help — помощь\n\n"
        "Учёт заказов в этой версии ещё не подключён.",
        reply_markup=KEYBOARD,
    )


async def handle_text(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    message = update.effective_message
    if message is None:
        return

    text = (message.text or "").strip()

    if text == "✅ Проверить связь":
        await ping(update, context)
    elif text == "ℹ️ Помощь":
        await help_command(update, context)
    else:
        await message.reply_text(
            "Сообщение получено ✅\n"
            "Для проверки нажми кнопку ниже или отправь /ping.",
            reply_markup=KEYBOARD,
        )


async def unknown_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    message = update.effective_message
    if message is not None:
        await message.reply_text(
            "Такой команды пока нет. Отправь /start."
        )


async def after_initialization(application: Application):
    # Инициализация уже проверила токен через Telegram.
    bot = application.bot
    logger.info(
        "Telegram доступен. Токен принят. Бот: @%s",
        bot.username,
    )

    logger.info("Отключаем webhook для запуска через polling...")
    await bot.delete_webhook(drop_pending_updates=False)
    logger.info("Webhook отключён. Начинаем получение сообщений.")


async def handle_error(
    update: object,
    context: ContextTypes.DEFAULT_TYPE,
):
    error = context.error

    if isinstance(error, Conflict):
        logger.error(
            "Конфликт получения сообщений: проверь, не запущен ли "
            "этот же бот на компьютере или во втором экземпляре хостинга."
        )
    elif isinstance(error, TimedOut):
        logger.warning(
            "Telegram не ответил вовремя. Ошибка: %s", error
        )
    elif isinstance(error, NetworkError):
        logger.warning(
            "Ошибка соединения с Telegram: %s", error
        )
    elif error is not None:
        logger.error(
            "Ошибка обработки сообщения",
            exc_info=(type(error), error, error.__traceback__),
        )
    else:
        logger.error("Получено уведомление об ошибке без подробностей")


def main():
    if not TOKEN:
        logger.error(
            "BOT_TOKEN отсутствует или пуст. "
            "Проверь переменные окружения на хостинге."
        )
        return 1

    logger.info("Запускается проверочная версия delivery-bot v2")
    logger.info("Подключаемся к Telegram...")

    try:
        application = (
            Application.builder()
            .token(TOKEN)
            .connect_timeout(15)
            .read_timeout(20)
            .write_timeout(20)
            .pool_timeout(10)
            .get_updates_connect_timeout(15)
            .get_updates_read_timeout(35)
            .get_updates_write_timeout(20)
            .get_updates_pool_timeout(10)
            .post_init(after_initialization)
            .build()
        )

        application.add_handler(CommandHandler("start", start))
        application.add_handler(CommandHandler("ping", ping))
        application.add_handler(CommandHandler("help", help_command))

        application.add_handler(
            MessageHandler(
                filters.TEXT & ~filters.COMMAND,
                handle_text,
            )
        )
        application.add_handler(
            MessageHandler(filters.COMMAND, unknown_command)
        )
        application.add_error_handler(handle_error)

        application.run_polling(
            timeout=20,
            bootstrap_retries=0,
            drop_pending_updates=False,
            allowed_updates=["message"],
        )

    except InvalidToken:
        logger.error(
            "Telegram отклонил токен. "
            "Проверь BOT_TOKEN в настройках хостинга."
        )
        return 1
    except Conflict:
        logger.exception(
            "Конфликт запуска. Останови другие экземпляры этого бота."
        )
        return 1
    except TimedOut:
        logger.exception(
            "Истекло время ожидания Telegram при запуске."
        )
        return 1
    except NetworkError:
        logger.exception(
            "Не удалось подключиться к Telegram при запуске."
        )
        return 1
    except Exception:
        logger.exception("Бот остановился из-за ошибки запуска.")
        return 1

    logger.info("Бот остановлен.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
