
import logging
import os
import secrets
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
from dotenv import load_dotenv
from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ReplyKeyboardMarkup,
    Update,
)
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

load_dotenv()

TOKEN = os.getenv("BOT_TOKEN", "").strip()
DB_PATH = os.getenv("DB_PATH", "data/courier.sqlite3")
OWNER_ID = os.getenv("OWNER_ID", "").strip()

TZ = ZoneInfo("Europe/Moscow")
BASE_URL = "https://seberoll.ru"
PAGE_SIZE = 6

OPEN = "🟢 Начать смену"
ADD = "➕ Добавить заказ"
CURRENT = "💰 Текущая смена"
ORDERS = "📦 Заказы"
STATS = "📊 Статистика"
CLOSE = "🏁 Завершить смену"
CANCEL = "Отмена"

MENU = ReplyKeyboardMarkup(
    [
        [OPEN, ADD],
        [CURRENT, ORDERS],
        [STATS, CLOSE],
        [CANCEL],
    ],
    resize_keyboard=True,
)


class SafeFormatter(logging.Formatter):
    def format(self, record):
        text = super().format(record)
        return text.replace(TOKEN, "[TOKEN СКРЫТ]") if TOKEN else text


handler = logging.StreamHandler()
handler.setFormatter(
    SafeFormatter("%(asctime)s | %(levelname)s | %(message)s")
)
logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

log = logging.getLogger("courier")


class SiteError(Exception):
    pass


def now():
    return datetime.now(TZ).isoformat(timespec="seconds")


def money(kopecks):
    value = Decimal(kopecks) / 100
    return f"{value:.2f}".replace(".", ",") + " ₽"


def parse_money(value):
    """Рубли -> целое количество копеек, без округления."""
    if value is None or isinstance(value, bool):
        raise ValueError("Нет корректной суммы")

    try:
        amount = Decimal(str(value).strip().replace(",", "."))
    except InvalidOperation as exc:
        raise ValueError("Нужна сумма числом") from exc

    if not amount.is_finite() or not 0 <= amount <= 100000:
        raise ValueError("Допустима сумма от 0 до 100000 ₽")

    kopecks = amount * 100
    if kopecks != kopecks.to_integral_value():
        raise ValueError("После запятой допускается не больше двух цифр")

    return int(kopecks)


@contextmanager
def database():
    with closing(sqlite3.connect(DB_PATH, timeout=10)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        with conn:
            yield conn


def one(sql, params=()):
    with database() as conn:
        return conn.execute(sql, params).fetchone()


def many(sql, params=()):
    with database() as conn:
        return conn.execute(sql, params).fetchall()


def init_database():
    Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)

    with database() as conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS shifts (
                id INTEGER PRIMARY KEY,
                user_id INTEGER NOT NULL,
                opened_at TEXT NOT NULL,
                closed_at TEXT
            );

            CREATE UNIQUE INDEX IF NOT EXISTS one_open_shift
            ON shifts(user_id)
            WHERE closed_at IS NULL;

            CREATE TABLE IF NOT EXISTS orders (
                id INTEGER PRIMARY KEY,
                user_id INTEGER NOT NULL,
                shift_id INTEGER NOT NULL REFERENCES shifts(id),
                address TEXT NOT NULL,
                lat REAL NOT NULL,
                lon REAL NOT NULL,
                amount INTEGER NOT NULL CHECK(amount >= 0),
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS orders_by_user
            ON orders(user_id, id);

            CREATE INDEX IF NOT EXISTS orders_by_shift
            ON orders(shift_id);
        """)


def active_shift(user_id):
    return one(
        "SELECT * FROM shifts "
        "WHERE user_id = ? AND closed_at IS NULL",
        (user_id,),
    )


def owned_order(user_id, order_id):
    return one(
        "SELECT * FROM orders WHERE id = ? AND user_id = ?",
        (order_id, user_id),
    )
def shift_summary(shift_id, user_id):
    row = one(
        "SELECT COUNT(*) AS n, COALESCE(SUM(amount), 0) AS total "
        "FROM orders WHERE shift_id = ? AND user_id = ?",
        (shift_id, user_id),
    )
    return (
        f"Заказов: {row['n']}\n"
        f"Заработок: {money(row['total'])}"
    )


# ---------- Работа с сайтом ----------

def parse_suggestions(payload):
    """
    Приводит ответ сайта к списку адресов.
    Принимает только адреса Краснодара с корректными координатами.
    """
    list_keys = (
        "result", "suggestions", "addresses",
        "results", "data", "items",
    )
    items = payload

    if isinstance(payload, dict):
        items = None

        for key in list_keys:
            candidate = payload.get(key)

            if isinstance(candidate, list):
                items = candidate
                break

            if isinstance(candidate, dict):
                for nested_key in list_keys:
                    nested = candidate.get(nested_key)
                    if isinstance(nested, list):
                        items = nested
                        break

                if items is not None:
                    break

    if not isinstance(items, list):
        raise SiteError(
            "Сайт вернул незнакомый формат списка адресов. "
            "Заказ не сохранён."
        )

    def clean_text(value):
        if isinstance(value, str):
            return value.strip()
        return ""

    def normalize_city(value):
        return (
            clean_text(value)
            .casefold()
            .removeprefix("г. ")
            .removeprefix("г ")
            .strip()
        )

    result = []
    seen = set()

    for item in items:
        if not isinstance(item, dict):
            continue

        details = item.get("data")
        if not isinstance(details, dict):
            details = {}

        city = (
            clean_text(item.get("city"))
            or clean_text(details.get("city"))
        )

        # Сначала пробуем готовую строку адреса.
        address = ""
        for field in (
            "unrestricted_value", "value", "address", "label"
        ):
            address = clean_text(item.get(field))
            if address:
                break

        # Если готовой строки нет, собираем её из частей.
        if not address:
            street = (
                clean_text(item.get("street"))
                or clean_text(details.get("street"))
            )

            house = item.get("house")
            if house is None:
                house = details.get("house")

            if isinstance(house, (str, int)) and not isinstance(house, bool):
                house = str(house).strip()
            else:
                house = ""

            if not city or not street or not house:
                continue

            address = f"{city}, {street}, {house}"

        # city_id не используем для проверки города.
        if city:
            is_krasnodar = normalize_city(city) == "краснодар"
        else:
            is_krasnodar = any(
                normalize_city(part) == "краснодар"
                for part in address.split(",")
            )

        if not is_krasnodar:
            continue

        lat = item.get("lat")
        lon = item.get("lon")

        if lat is None:
            lat = item.get("latitude")
        if lon is None:
            lon = item.get("longitude")
        if lat is None:
            lat = details.get("geo_lat")
        if lon is None:
            lon = details.get("geo_lon")
        if lat is None:
            lat = details.get("lat")
        if lon is None:
            lon = details.get("lon")

        if isinstance(lat, bool) or isinstance(lon, bool):
            continue

        try:
            lat = float(lat)
            lon = float(lon)
        except (ValueError, TypeError, OverflowError):
            continue

        # Эта проверка также отбрасывает NaN и бесконечность.
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            continue

        key = (address.casefold(), lat, lon)
        if key in seen:
            continue
        seen.add(key)

        result.append({
            "address": address,
            "lat": lat,
            "lon": lon,
        })

    if items and not result:
        raise SiteError(
            "Не удалось получить адрес в Краснодаре "
            "с понятными координатами. "
            "Попробуй написать улицу и номер дома точнее. "
            "Если это повторяется, нужно проверить формат ответа сайта."
        )

    return result[:8]


async def site_request(context, method, path, **kwargs):
    client = context.application.bot_data["http"]

    try:
        response = await client.request(
            method,
            BASE_URL + path,
            **kwargs,
        )
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        log.warning(
            "Сайт вернул HTTP %s",
            exc.response.status_code,
        )
        raise SiteError(
            "Сайт не принял запрос. "
            "Заказ не сохранён — попробуй немного позже."
        ) from exc
    except httpx.RequestError as exc:
        log.warning("Сетевая ошибка сайта: %s", type(exc).__name__)
        raise SiteError(
            "Не удалось связаться с сайтом. "
            "Заказ не сохранён — попробуй ещё раз позже."
        ) from exc

    try:
        return response.json()
    except ValueError as exc:
        raise SiteError(
            "Вместо данных сайт вернул непонятный ответ. "
            "Заказ не сохранён."
        ) from exc


async def find_addresses(context, address):
    payload = await site_request(
        context,
        "POST",
        "/api/geo/suggest",
        json={
            "city_id": 1,
            "sub_city": "Краснодар",
            "address": address,
        },
    )
    return parse_suggestions(payload)


async def delivery_price(context, lat, lon):
    payload = await site_request(
        context,
        "GET",
        "/api/geo/priceTime",
        params={"lat": lat, "lon": lon},
    )

    if not isinstance(payload, dict):
        raise SiteError("Не удалось прочитать стоимость доставки.")

    if "price" not in payload:
        nested = payload.get("data")
        if isinstance(nested, dict):
            payload = nested

    if "price" not in payload:
        raise SiteError(
            "Сайт не сообщил стоимость доставки. Заказ не сохранён."
        )

    try:
        return parse_money(payload["price"])
    except ValueError as exc:
        raise SiteError(
            "Сайт вернул некорректную стоимость. Заказ не сохранён."
        ) from exc


# ---------- Доступ и сообщения ----------

async def allowed(update):
    user = update.effective_user
    chat = update.effective_chat

    if user is None or chat is None:
        return False

    if chat.type != "private":
        if update.callback_query:
            await update.callback_query.answer(
                "Открой личный чат с ботом.",
                show_alert=True,
            )
        elif update.effective_message:
            await update.effective_message.reply_text(
                "Работаю только в личном чате."
            )
        return False

    if OWNER_ID and user.id != int(OWNER_ID):
        if update.callback_query:
            await update.callback_query.answer(
                "Это личный бот курьера.",
                show_alert=True,
            )
        elif update.effective_message:
            await update.effective_message.reply_text(
                "Это личный бот курьера."
            )
        return False

    return True


async def say(update, text, markup=None):
    await update.effective_message.reply_text(
        text,
        reply_markup=MENU if markup is None else markup,
    )


def reset_flow(context):
    context.user_data.pop("flow", None)


def make_flow(context, **fields):
    flow = {"token": secrets.token_hex(4), **fields}
    context.user_data["flow"] = flow
    return flow


async def start(update, context):
    if not await allowed(update):
        return

    reset_flow(context)
    await say(
        update,
        "Считаю заработок по доставкам Себеролла.\n\n"
        "Нажми «🟢 Начать смену», затем «➕ Добавить заказ».\n"
        "Стоимость доставки целиком идёт в заработок.\n\n"
        "Команда /id покажет твой Telegram ID "
        "для ограничения доступа к боту.",
    )


async def show_id(update, context):
    if not await allowed(update):
        return
    await say(
        update,
        f"Твой Telegram ID: {update.effective_user.id}\n"
        "Можно указать его в переменной OWNER_ID на хостинге.",
    )


# ---------- Смены ----------

async def open_shift(update, context):
    reset_flow(context)
    user_id = update.effective_user.id

    with database() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO shifts(user_id, opened_at) "
            "VALUES (?, ?)",
            (user_id, now()),
        )

    shift = active_shift(user_id)
    await say(
        update,
        "Смена открыта.\n"
        + shift_summary(shift["id"], user_id)
        + "\n\nЧтобы записать доставку, нажми «➕ Добавить заказ».",
    )


async def current_shift(update, context):
    reset_flow(context)
    user_id = update.effective_user.id
    shift = active_shift(user_id)

    if not shift:
        await say(update, "Открытой смены нет. Нажми «🟢 Начать смену».")
        return

    opened = datetime.fromisoformat(shift["opened_at"])
    await say(
        update,
        f"Смена с {opened:%d.%m.%Y %H:%M}\n"
        + shift_summary(shift["id"], user_id),
    )


async def ask_close_shift(update, context):
    user_id = update.effective_user.id
    shift = active_shift(user_id)

    if not shift:
        reset_flow(context)
        await say(update, "Сейчас нет открытой смены.")
        return

    flow = make_flow(
        context,
        mode="close",
        shift_id=shift["id"],
    )
    markup = InlineKeyboardMarkup([
        [InlineKeyboardButton(
            "🏁 Завершить",
            callback_data=f"close:{flow['token']}",
        )],
        [InlineKeyboardButton(
            "Отмена",
            callback_data=f"cancel:{flow['token']}",
        )],
    ])
    await say(
        update,
        shift_summary(shift["id"], user_id)
        + "\n\nЗавершить смену?",
        markup,
    )


async def finish_shift(update, context, flow):
    user_id = update.effective_user.id

    with database() as conn:
        cursor = conn.execute(
            "UPDATE shifts SET closed_at = ? "
            "WHERE id = ? AND user_id = ? AND closed_at IS NULL",
            (now(), flow["shift_id"], user_id),
        )
        changed = cursor.rowcount

    reset_flow(context)

    if not changed:
        await say(update, "Эта смена уже завершена.")
        return

    await say(
        update,
        "Смена завершена ✅\n"
        + shift_summary(flow["shift_id"], user_id),
    )


# ---------- Добавление и изменение заказов ----------

async def ask_address(update, context, order_id=None):
    user_id = update.effective_user.id

    if order_id is None:
        shift = active_shift(user_id)
        if not shift:
            reset_flow(context)
            await say(update, "Сначала нажми «🟢 Начать смену».")
            return
        shift_id = shift["id"]
    else:
        order = owned_order(user_id, order_id)
        if not order:
            await say(update, "Заказ не найден.")
            return
        shift_id = order["shift_id"]

    make_flow(
        context,
        mode="address",
        shift_id=shift_id,
        order_id=order_id,
    )
    await say(
        update,
        "Введи улицу и номер дома в Краснодаре.\n"
        "Например: Черкасская 55.\n\n"
        "Квартиру и телефон клиента вводить не нужно.",
    )


async def search_address(update, context, text, flow):
    if len(text) < 3 or len(text) > 250:
        await say(update, "Введи адрес длиной от 3 до 250 символов.")
        return

    await say(update, "Ищу адрес…")

    try:
        choices = await find_addresses(context, text)
    except SiteError as exc:
        await say(update, str(exc))
        return

    if not choices:
        await say(update, "Адрес не найден. Попробуй другое написание.")
        return

    flow.update(
        mode="pick",
        token=secrets.token_hex(4),
        choices=choices,
    )

    rows = []
    for index, address in enumerate(choices):
        label = address["address"]
        if len(label) > 75:
            label = label[:72] + "…"
        rows.append([InlineKeyboardButton(
            label,
            callback_data=f"pick:{flow['token']}:{index}",
        )])

    rows.append([InlineKeyboardButton(
        "Отмена",
        callback_data=f"cancel:{flow['token']}",
    )])

    await say(
        update,
        "Выбери точный адрес с номером дома.\n"
        "Если нужного нет — просто введи адрес заново.",
        InlineKeyboardMarkup(rows),
    )


async def pick_address(update, context, flow, index):
    choices = flow.get("choices", [])
    if not 0 <= index < len(choices):
        await say(update, "Этот вариант больше недоступен.")
        return

    address = choices[index]
    await say(update, "Проверяю стоимость доставки…")

    try:
        amount = await delivery_price(
            context,
            address["lat"],
            address["lon"],
        )
    except SiteError as exc:
        await say(update, str(exc))
        return

    flow.update(
        mode="confirm",
        token=secrets.token_hex(4),
        selected=address,
        amount=amount,
    )

    action = (
        "Сохранить изменения"
        if flow.get("order_id") is not None
        else "Добавить заказ"
    )

    markup = InlineKeyboardMarkup([
        [InlineKeyboardButton(
            f"✅ {action}",
            callback_data=f"save:{flow['token']}",
        )],
        [InlineKeyboardButton(
            "Отмена",
            callback_data=f"cancel:{flow['token']}",
        )],
    ])

    await say(
        update,
        f"{address['address']}\n"
        f"Стоимость доставки / твой заработок: {money(amount)}\n\n"
        "Проверь адрес и сумму перед сохранением.",
        markup,
    )


async def save_order(update, context, flow):
    user_id = update.effective_user.id
    selected = flow["selected"]
    timestamp = now()
    order_id = flow.get("order_id")
    error = None

    with database() as conn:
        if order_id is None:
            shift = conn.execute(
                "SELECT id FROM shifts "
                "WHERE id = ? AND user_id = ? AND closed_at IS NULL",
                (flow["shift_id"], user_id),
            ).fetchone()

            if not shift:
                error = "Смена уже закрыта. Сначала открой новую."
            else:
                cursor = conn.execute(
                    "INSERT INTO orders "
                    "(user_id, shift_id, address, lat, lon, amount, "
                    "created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        user_id,
                        flow["shift_id"],
                        selected["address"],
                        selected["lat"],
                        selected["lon"],
                        flow["amount"],
                        timestamp,
                        timestamp,
                    ),
                )
                order_id = cursor.lastrowid
        else:
            cursor = conn.execute(
                "UPDATE orders SET address = ?, lat = ?, lon = ?, "
                "amount = ?, updated_at = ? "
                "WHERE id = ? AND user_id = ?",
                (
                    selected["address"],
                    selected["lat"],
                    selected["lon"],
                    flow["amount"],
                    timestamp,
                    order_id,
                    user_id,
                ),
            )
            if not cursor.rowcount:
                error = "Заказ уже удалён."

    reset_flow(context)

    if error:
        await say(update, error)
        return

    await say(
        update,
        f"Сохранено ✅ Заказ №{order_id}\n"
        f"{selected['address']}\n"
        f"Заработок за заказ: {money(flow['amount'])}\n\n"
        "Итог этой смены:\n"
        + shift_summary(flow["shift_id"], user_id),
    )


async def ask_amount(update, context, order_id):
    order = owned_order(update.effective_user.id, order_id)
    if not order:
        await say(update, "Заказ не найден.")
        return

    make_flow(context, mode="amount", order_id=order_id)
    await say(
        update,
        f"Заказ №{order_id}\n"
        f"{order['address']}\n"
        f"Сейчас: {money(order['amount'])}\n\n"
        "Введи новую сумму в рублях, например: 250 или 250,50.",
    )


async def save_amount(update, context, text, flow):
    try:
        amount = parse_money(text)
    except ValueError as exc:
        await say(update, str(exc))
        return

    user_id = update.effective_user.id
    order_id = flow["order_id"]

    with database() as conn:
        cursor = conn.execute(
            "UPDATE orders SET amount = ?, updated_at = ? "
            "WHERE id = ? AND user_id = ?",
            (amount, now(), order_id, user_id),
        )
        changed = cursor.rowcount

    reset_flow(context)

    if not changed:
        await say(update, "Заказ уже удалён.")
        return

    await say(
        update,
        f"Сумма заказа №{order_id} изменена: {money(amount)}.",
    )
    await show_order(update, context, order_id)


# ---------- Список и карточки заказов ----------

async def list_orders(update, context, page=0):
    reset_flow(context)
    user_id = update.effective_user.id

    count = one(
        "SELECT COUNT(*) AS n FROM orders WHERE user_id = ?",
        (user_id,),
    )["n"]

    if not count:
        await say(update, "Заказов пока нет.")
        return

    last_page = (count - 1) // PAGE_SIZE
    page = max(0, min(page, last_page))

    orders = many(
        "SELECT * FROM orders WHERE user_id = ? "
        "ORDER BY id DESC LIMIT ? OFFSET ?",
        (user_id, PAGE_SIZE, page * PAGE_SIZE),
    )

    lines = [f"Все заказы · страница {page + 1}/{last_page + 1}"]
    buttons = []

    for order in orders:
        created = datetime.fromisoformat(order["created_at"])
        lines.append(
            f"\n№{order['id']} · {created:%d.%m %H:%M}\n"
            f"{order['address']}\n"
            f"{money(order['amount'])}"
        )
        buttons.append([InlineKeyboardButton(
            f"Открыть заказ №{order['id']}",
            callback_data=f"order:{order['id']}",
        )])

    navigation = []
    if page > 0:
        navigation.append(InlineKeyboardButton(
            "← Назад",
            callback_data=f"orders:{page - 1}",
        ))
    if page < last_page:
        navigation.append(InlineKeyboardButton(
            "Далее →",
            callback_data=f"orders:{page + 1}",
        ))
    if navigation:
        buttons.append(navigation)

    await say(
        update,
        "\n".join(lines),
        InlineKeyboardMarkup(buttons),
    )


async def show_order(update, context, order_id):
    order = owned_order(update.effective_user.id, order_id)

    if not order:
        await say(update, "Заказ не найден или уже удалён.")
        return

    created = datetime.fromisoformat(order["created_at"])
    markup = InlineKeyboardMarkup([
        [InlineKeyboardButton(
            "📍 Изменить адрес и пересчитать стоимость",
            callback_data=f"address:{order_id}",
        )],
        [InlineKeyboardButton(
            "✏️ Изменить сумму вручную",
            callback_data=f"amount:{order_id}",
        )],
        [InlineKeyboardButton(
            "🗑 Удалить",
            callback_data=f"delete:{order_id}",
        )],
        [InlineKeyboardButton(
            "← Все заказы",
            callback_data="orders:0",
        )],
    ])

    await say(
        update,
        f"Заказ №{order_id}\n"
        f"Создан: {created:%d.%m.%Y %H:%M}\n"
        f"{order['address']}\n"
        f"Заработок: {money(order['amount'])}",
        markup,
    )


async def ask_delete(update, context, order_id):
    order = owned_order(update.effective_user.id, order_id)
    if not order:
        await say(update, "Заказ уже удалён.")
        return

    flow = make_flow(context, mode="delete", order_id=order_id)
    markup = InlineKeyboardMarkup([
        [InlineKeyboardButton(
            "Да, удалить",
            callback_data=f"remove:{flow['token']}",
        )],
        [InlineKeyboardButton(
            "Отмена",
            callback_data=f"cancel:{flow['token']}",
        )],
    ])

    await say(
        update,
        f"Удалить заказ №{order_id}?\n"
        f"{order['address']}\n"
        f"{money(order['amount'])}\n\n"
        "Сумма будет вычтена из итогов.",
        markup,
    )


async def delete_order(update, context, flow):
    with database() as conn:
        cursor = conn.execute(
            "DELETE FROM orders WHERE id = ? AND user_id = ?",
            (flow["order_id"], update.effective_user.id),
        )
        changed = cursor.rowcount

    reset_flow(context)
    await say(
        update,
        "Заказ удалён." if changed else "Заказ уже был удалён.",
    )


# ---------- Статистика ----------

async def statistics(update, context):
    reset_flow(context)
    user_id = update.effective_user.id
    current = datetime.now(TZ)
    today = current.replace(hour=0, minute=0, second=0, microsecond=0)
    tomorrow = today + timedelta(days=1)
    week = today - timedelta(days=today.weekday())
    month = today.replace(day=1)

    periods = [
        ("Сегодня", today),
        ("Текущая неделя, с понедельника", week),
        ("Текущий месяц", month),
    ]

    lines = ["📊 Статистика"]
    end = tomorrow.isoformat(timespec="seconds")

    for title, beginning in periods:
        row = one(
            "SELECT COUNT(*) AS n, COALESCE(SUM(amount), 0) AS total "
            "FROM orders "
            "WHERE user_id = ? AND created_at >= ? AND created_at < ?",
            (
                user_id,
                beginning.isoformat(timespec="seconds"),
                end,
            ),
        )
        lines.append(
            f"\n{title}\n"
            f"Заказов: {row['n']} · {money(row['total'])}"
        )

    total = one(
        "SELECT COUNT(*) AS n, COALESCE(SUM(amount), 0) AS total "
        "FROM orders WHERE user_id = ?",
        (user_id,),
    )
    lines.append(
        f"\nЗа всё время\n"
        f"Заказов: {total['n']} · {money(total['total'])}"
    )
    lines.append(
        "\nРасчёт по времени добавления заказа, часовой пояс — Москва. "
        "Исправления и удаления учитываются и в прошлых периодах."
    )

    await say(update, "\n".join(lines))


# ---------- Обработка сообщений ----------

async def cancel_command(update, context):
    if not await allowed(update):
        return
    reset_flow(context)
    await say(update, "Действие отменено.")


async def on_text(update, context):
    if not await allowed(update):
        return

    text = update.effective_message.text.strip()

    if text == CANCEL:
        reset_flow(context)
        await say(update, "Действие отменено.")
        return

    menu_actions = {
        OPEN: open_shift,
        ADD: ask_address,
        CURRENT: current_shift,
        ORDERS: list_orders,
        STATS: statistics,
        CLOSE: ask_close_shift,
    }

    action = menu_actions.get(text)
    if action:
        await action(update, context)
        return

    flow = context.user_data.get("flow")
    if not flow:
        await say(update, "Выбери действие на клавиатуре под сообщением.")
        return

    mode = flow.get("mode")

    if mode in ("address", "pick"):
        # Сразу делаем старые кнопки выбора адреса недействительными.
        flow.update(mode="address", token=secrets.token_hex(4))
        flow.pop("choices", None)
        await search_address(update, context, text, flow)
    elif mode == "amount":
        await save_amount(update, context, text, flow)
    else:
        await say(
            update,
            "Подтверди действие кнопкой под сообщением "
            "или нажми «Отмена».",
        )


async def on_callback(update, context):
    if not await allowed(update):
        return

    query = update.callback_query
    await query.answer()

    parts = (query.data or "").split(":")
    action = parts[0]

    # Кнопки навигации не зависят от текущего диалога,
    # но принадлежность каждого заказа проверяется отдельно.
    navigation = {"orders", "order", "address", "amount", "delete"}

    if action in navigation:
        if len(parts) != 2:
            return
        try:
            value = int(parts[1])
        except ValueError:
            return
        if value < 0:
            return

        reset_flow(context)

        if action == "orders":
            await list_orders(update, context, value)
        elif action == "order":
            await show_order(update, context, value)
        elif action == "address":
            await ask_address(update, context, order_id=value)
        elif action == "amount":
            await ask_amount(update, context, value)
        elif action == "delete":
            await ask_delete(update, context, value)
        return

    flow = context.user_data.get("flow")
    if (
        not flow
        or len(parts) < 2
        or parts[1] != flow.get("token")
    ):
        await say(
            update,
            "Эта кнопка устарела. Выбери действие в меню заново.",
        )
        return

    if action == "cancel":
        reset_flow(context)
        await say(update, "Действие отменено.")
        return

    expected_modes = {
        "pick": "pick",
        "save": "confirm",
        "close": "close",
        "remove": "delete",
    }

    if (
        action not in expected_modes
        or flow.get("mode") != expected_modes[action]
    ):
        await say(update, "Это действие уже недоступно.")
        return

    if action == "pick":
        if len(parts) != 3:
            return
        try:
            index = int(parts[2])
        except ValueError:
            return
        await pick_address(update, context, flow, index)
    elif action == "save":
        await save_order(update, context, flow)
    elif action == "close":
        await finish_shift(update, context, flow)
    elif action == "remove":
        await delete_order(update, context, flow)


# ---------- Запуск и обработка ошибок ----------

async def on_error(update, context):
    error = context.error
    # Не пишем в журнал содержимое сообщений и полные URL запросов.
    log.error("Ошибка обработчика: %s", type(error).__name__)

    if isinstance(update, Update) and update.effective_message:
        try:
            await update.effective_message.reply_text(
                "Не удалось завершить действие. "
                "Перед повторным добавлением проверь «📦 Заказы»: "
                "запись могла сохраниться, даже если ответ не пришёл.",
                reply_markup=MENU,
            )
        except Exception:
            log.warning("Не удалось отправить уведомление об ошибке")


async def post_init(application):
    application.bot_data["http"] = httpx.AsyncClient(
        timeout=httpx.Timeout(20.0, connect=10.0),
        follow_redirects=False,
        headers={"Accept": "application/json"},
    )
    await application.bot.set_my_commands([
        ("start", "Открыть меню"),
        ("cancel", "Отменить текущее действие"),
        ("id", "Показать мой Telegram ID"),
    ])


async def post_shutdown(application):
    client = application.bot_data.pop("http", None)
    if client is not None:
        await client.aclose()


def main():
    if not TOKEN:
        raise SystemExit(
            "Не задан BOT_TOKEN. Добавь его в .env "
            "или переменные окружения хостинга."
        )

    if OWNER_ID and (not OWNER_ID.isdecimal() or int(OWNER_ID) <= 0):
        raise SystemExit("OWNER_ID должен быть положительным числом.")

    if not OWNER_ID:
        log.warning(
            "OWNER_ID не задан: бот доступен любому пользователю "
            "в личном чате. Данные пользователей разделены."
        )

    init_database()

    application = (
        Application.builder()
        .token(TOKEN)
        .concurrent_updates(False)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )

    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("id", show_id))
    application.add_handler(CommandHandler("cancel", cancel_command))
    application.add_handler(CallbackQueryHandler(on_callback))
    application.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, on_text)
    )
    application.add_error_handler(on_error)

    log.info("Запуск бота")
    application.run_polling(
        allowed_updates=["message", "callback_query"],
        drop_pending_updates=False,
    )


if __name__ == "__main__":
    main()

