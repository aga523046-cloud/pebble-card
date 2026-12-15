import os
import random
import sqlite3
import logging
from datetime import time, datetime
from zoneinfo import ZoneInfo

from telegram import Update
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    ConversationHandler,
    ContextTypes,
    filters,
)

# ---------- НАСТРОЙКИ ----------

BOT_TOKEN = os.getenv("BOT_TOKEN", "ВСТАВЬ_СЮДА_ТОКЕН_БОТА")
ADMIN_ID = 7783222972

DB_PATH = "pebble_cards.db"
COOLDOWN_SECONDS = 2 * 60 * 60
TWISTED_CHANCE = 8.98  # проценты
MOSCOW_TZ = ZoneInfo("Europe/Moscow")

RARITY_WEIGHTS = {
    "TOON": 89.75,
    "MAIN": 9.0,
    "LETHAL": 1.25,
}

RARITY_NAMES = {
    "TOON": "TOON",
    "MAIN": "MAIN",
    "LETHAL": "LETHAL",
}

# Состояния создания карты
PHOTO, DESCRIPTION, RARITY, TWISTED_PHOTO, TWISTED_DESCRIPTION = range(5)

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)


# ---------- БАЗА ДАННЫХ ----------

def db_connect():
    return sqlite3.connect(DB_PATH)


def init_db():
    with db_connect() as db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                last_card REAL NOT NULL DEFAULT 0
            )
        """)
        db.execute("""
            CREATE TABLE IF NOT EXISTS cards (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                photo_id TEXT NOT NULL,
                description TEXT NOT NULL,
                rarity TEXT NOT NULL,
                twisted_photo_id TEXT,
                twisted_description TEXT
            )
        """)
        db.execute("""
            CREATE TABLE IF NOT EXISTS collection (
                user_id INTEGER NOT NULL,
                card_id INTEGER NOT NULL,
                twisted INTEGER NOT NULL DEFAULT 0,
                amount INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (user_id, card_id, twisted)
            )
        """)
        db.execute("""
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT
            )
        """)


def register_user(user_id: int):
    with db_connect() as db:
        db.execute(
            "INSERT OR IGNORE INTO users (user_id, last_card) VALUES (?, 0)",
            (user_id,),
        )


def get_user_last_card(user_id: int) -> float:
    with db_connect() as db:
        row = db.execute(
            "SELECT last_card FROM users WHERE user_id = ?", (user_id,)
        ).fetchone()
        return row[0] if row else 0


def set_user_last_card(user_id: int, timestamp: float):
    with db_connect() as db:
        db.execute(
            "UPDATE users SET last_card = ? WHERE user_id = ?",
            (timestamp, user_id),
        )


def get_cards(rarity=None):
    with db_connect() as db:
        if rarity:
            rows = db.execute(
                """SELECT id, photo_id, description, rarity,
                          twisted_photo_id, twisted_description
                   FROM cards WHERE rarity = ?""",
                (rarity,),
            ).fetchall()
        else:
            rows = db.execute(
                """SELECT id, photo_id, description, rarity,
                          twisted_photo_id, twisted_description
                   FROM cards"""
            ).fetchall()
    return rows


def add_card(photo_id, description, rarity, twisted_photo_id, twisted_description):
    with db_connect() as db:
        db.execute(
            """INSERT INTO cards
               (photo_id, description, rarity, twisted_photo_id, twisted_description)
               VALUES (?, ?, ?, ?, ?)""",
            (photo_id, description, rarity, twisted_photo_id, twisted_description),
        )


def add_to_collection(user_id: int, card_id: int, twisted: bool):
    with db_connect() as db:
        db.execute(
            """INSERT INTO collection (user_id, card_id, twisted, amount)
               VALUES (?, ?, ?, 1)
               ON CONFLICT(user_id, card_id, twisted)
               DO UPDATE SET amount = amount + 1""",
            (user_id, card_id, int(twisted)),
        )


def get_collection(user_id: int):
    with db_connect() as db:
        return db.execute(
            """SELECT cards.description, cards.rarity, collection.twisted,
                      collection.amount
               FROM collection
               JOIN cards ON cards.id = collection.card_id
               WHERE collection.user_id = ?
               ORDER BY cards.rarity, cards.description""",
            (user_id,),
        ).fetchall()


def get_setting(key):
    with db_connect() as db:
        row = db.execute(
            "SELECT value FROM settings WHERE key = ?", (key,)
        ).fetchone()
        return row[0] if row else None


def set_setting(key, value):
    with db_connect() as db:
        db.execute(
            """INSERT INTO settings (key, value) VALUES (?, ?)
               ON CONFLICT(key) DO UPDATE SET value = excluded.value""",
            (key, value),
        )


def get_all_user_ids():
    with db_connect() as db:
        return [
            row[0]
            for row in db.execute("SELECT user_id FROM users").fetchall()
        ]


# ---------- ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ ----------

def format_time(seconds: int) -> str:
    seconds = max(0, int(seconds))
    hours = seconds // 3600
    minutes = (seconds % 3600) // 60
    return f"{hours:02d}ч. {minutes:02d}мин."


def choose_card(cards):
    """Выбирает карту равновероятно, кроме COTD внутри её редкости."""
    # COTD действует только в течение текущего московского дня.
    today = datetime.now(MOSCOW_TZ).date().isoformat()
    cotd_id = get_setting("cotd_card_id") if get_setting("cotd_date") == today else None
    cotd_id = int(cotd_id) if cotd_id else None

    if not cards:
        return None

    if not cotd_id:
        return random.choice(cards)

    cotd_card = next((card for card in cards if card[0] == cotd_id), None)
    if cotd_card is None:
        return random.choice(cards)

    # COTD получает x1.25 от обычного веса.
    # Остальные карты пропорционально уменьшаются так, чтобы сумма
    # вероятностей внутри редкости осталась прежней.
    n = len(cards)
    if n == 1:
        return cards[0]

    other_factor = (n - 1.25) / (n - 1)
    weights = [
        1.25 if card[0] == cotd_id else other_factor
        for card in cards
    ]
    return random.choices(cards, weights=weights, k=1)[0]


def draw_card():
    """Сначала выбирает редкость, затем карту этой редкости."""
    available = {
        rarity: get_cards(rarity)
        for rarity in RARITY_WEIGHTS
    }

    # Не выбираем редкость, если в ней пока нет ни одной карты.
    rarities = [
        rarity for rarity, cards in available.items()
        if cards
    ]
    if not rarities:
        return None

    rarity_weights = [RARITY_WEIGHTS[r] for r in rarities]
    selected_rarity = random.choices(
        rarities, weights=rarity_weights, k=1
    )[0]

    return choose_card(available[selected_rarity])


def get_twisted_variant(card):
    """Возвращает True, если выпала Twisted-версия и она задана админом."""
    twisted_photo_id = card[4]
    twisted_description = card[5]

    if not twisted_photo_id or not twisted_description:
        return False

    return random.random() < TWISTED_CHANCE / 100


# ---------- КОМАНДЫ ----------

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    register_user(user_id)

    remaining = COOLDOWN_SECONDS - (datetime.now().timestamp() - get_user_last_card(user_id))

    if remaining <= 0:
        status = "Карта уже готова!"
    else:
        status = f"⏳ До карты {format_time(remaining)}"

    await update.message.reply_text(
        "🪨 🌈 PEBBLE CARDS 🌈 🪨\n"
        "Добро пожаловать! " + status + "\n\n"
        "Используй /card чтобы получить случайную карту каждые 2 часа!\n"
        "Используй /help чтобы посмотреть список команд!\n\n"
        "⚙️ v0.0.1 BBeta"
    )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "📺 АКТУАЛЬНЫЕ КОМАНДЫ\n\n"
        "• /card получить карту\n"
        "• /me посмотреть свои карты\n"
        "• /help вызов данного меню"
    )


async def card_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    register_user(user_id)

    now = datetime.now().timestamp()
    last_card = get_user_last_card(user_id)
    remaining = COOLDOWN_SECONDS - (now - last_card)

    if remaining > 0:
        await update.message.reply_text(
            "⚡️ Не так быстро! Перезарядись.\n"
            f"⏳ Еще {format_time(remaining)}"
        )
        return

    card = draw_card()
    if card is None:
        await update.message.reply_text(
            "Пока в базе нет карт. Загляни позже!"
        )
        return

    card_id, photo_id, description, rarity, twisted_photo_id, twisted_description = card
    twisted = get_twisted_variant(card)

    if twisted:
        photo_to_send = twisted_photo_id
        description_to_send = twisted_description
        mutation_text = "\n\n🌀 TWISTED"
    else:
        photo_to_send = photo_id
        description_to_send = description
        mutation_text = ""

    # Ставим кулдаун только после успешного выбора карты.
    set_user_last_card(user_id, now)
    add_to_collection(user_id, card_id, twisted)

    await update.message.reply_photo(
        photo=photo_to_send,
        caption=(
            f"🃏 {description_to_send}\n"
            f"💎 Редкость: {rarity}{mutation_text}"
        ),
    )


async def me_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    register_user(user_id)
    collection = get_collection(user_id)

    if not collection:
        await update.message.reply_text(
            "📚 Твоя коллекция пока пуста.\nИспользуй /card, чтобы получить первую карту!"
        )
        return

    lines = ["📚 ТВОЯ КОЛЛЕКЦИЯ\n"]
    for description, rarity, twisted, amount in collection:
        mutation = " 🌀 TWISTED" if twisted else ""
        lines.append(
            f"• {description} [{rarity}]{mutation} ×{amount}"
        )

    await update.message.reply_text("\n".join(lines))


# ---------- СОЗДАНИЕ КАРТЫ (ТОЛЬКО АДМИН) ----------

def is_admin(update: Update) -> bool:
    return update.effective_user and update.effective_user.id == ADMIN_ID


async def createcard_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        await update.message.reply_text("⛔ Эта команда доступна только администратору.")
        return ConversationHandler.END

    context.user_data["new_card"] = {}
    await update.message.reply_text(
        "📸 Отправь фотографию обычной карточки.\n"
        "Для отмены используй /cancel."
    )
    return PHOTO


async def receive_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message.photo:
        await update.message.reply_text("Нужно отправить фотографию.")
        return PHOTO

    context.user_data["new_card"]["photo_id"] = update.message.photo[-1].file_id
    await update.message.reply_text("📝 Теперь отправь описание карточки.")
    return DESCRIPTION


async def receive_description(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data["new_card"]["description"] = update.message.text.strip()
    await update.message.reply_text(
        "💎 Укажи редкость карты: TOON, MAIN или LETHAL."
    )
    return RARITY


async def receive_rarity(update: Update, context: ContextTypes.DEFAULT_TYPE):
    rarity = update.message.text.strip().upper()
    if rarity not in RARITY_WEIGHTS:
        await update.message.reply_text(
            "Неизвестная редкость. Напиши TOON, MAIN или LETHAL."
        )
        return RARITY

    context.user_data["new_card"]["rarity"] = rarity
    await update.message.reply_text(
        "🌀 Отправь фотографию TWISTED-версии.\n"
        "Если её нет, отправь /skip."
    )
    return TWISTED_PHOTO


async def receive_twisted_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message.photo:
        await update.message.reply_text("Отправь фотографию или используй /skip.")
        return TWISTED_PHOTO

    context.user_data["new_card"]["twisted_photo_id"] = update.message.photo[-1].file_id
    await update.message.reply_text("📝 Отправь описание TWISTED-версии.")
    return TWISTED_DESCRIPTION


async def receive_twisted_description(update: Update, context: ContextTypes.DEFAULT_TYPE):
    data = context.user_data["new_card"]
    data["twisted_description"] = update.message.text.strip()

    add_card(
        data["photo_id"],
        data["description"],
        data["rarity"],
        data.get("twisted_photo_id"),
        data.get("twisted_description"),
    )

    await update.message.reply_text(
        "✅ Карточка добавлена в базу PEBBLE CARDS!"
    )
    context.user_data.pop("new_card", None)
    return ConversationHandler.END


async def skip_twisted(update: Update, context: ContextTypes.DEFAULT_TYPE):
    data = context.user_data["new_card"]
    add_card(
        data["photo_id"],
        data["description"],
        data["rarity"],
        None,
        None,
    )
    await update.message.reply_text(
        "✅ Карточка добавлена без TWISTED-версии!"
    )
    context.user_data.pop("new_card", None)
    return ConversationHandler.END


async def cancel_createcard(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.pop("new_card", None)
    await update.message.reply_text("Создание карточки отменено.")
    return ConversationHandler.END


# ---------- CARD OF THE DAY ----------

async def choose_cotd(context: ContextTypes.DEFAULT_TYPE):
    today = datetime.now(MOSCOW_TZ).date().isoformat()
    if get_setting("cotd_date") == today:
        return

    eligible_cards = get_cards("MAIN") + get_cards("LETHAL")
    if not eligible_cards:
        logger.info("COTD пропущен: пока нет карт MAIN или LETHAL.")
        set_setting("cotd_date", today)
        return

    selected = random.choice(eligible_cards)
    card_id, photo_id, description, rarity, twisted_photo_id, twisted_description = selected

    set_setting("cotd_card_id", str(card_id))
    set_setting("cotd_date", today)

    caption = (
        "🃏 КАРТА ДНЯ ВЫБРАНА!\n\n"
        f"📺 {description}"
    )

    for user_id in get_all_user_ids():
        try:
            await context.bot.send_photo(
                chat_id=user_id,
                photo=photo_id,
                caption=caption,
            )
        except Exception as exc:
            logger.warning("Не удалось отправить COTD пользователю %s: %s", user_id, exc)


async def cotd_job(context: ContextTypes.DEFAULT_TYPE):
    await choose_cotd(context)


# ---------- ЗАПУСК ----------

def main():
    if not BOT_TOKEN or BOT_TOKEN == "ВСТАВЬ_СЮДА_ТОКЕН_БОТА":
        raise RuntimeError(
            "Укажи токен бота в переменной окружения BOT_TOKEN "
            "или в начале main.py."
        )

    init_db()

    app = Application.builder().token(BOT_TOKEN).build()

    createcard_conversation = ConversationHandler(
        entry_points=[CommandHandler("createcard", createcard_start)],
        states={
            PHOTO: [MessageHandler(filters.PHOTO, receive_photo)],
            DESCRIPTION: [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_description)],
            RARITY: [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_rarity)],
            TWISTED_PHOTO: [
                MessageHandler(filters.PHOTO, receive_twisted_photo),
                CommandHandler("skip", skip_twisted),
            ],
            TWISTED_DESCRIPTION: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, receive_twisted_description)
            ],
        },
        fallbacks=[CommandHandler("cancel", cancel_createcard)],
        allow_reentry=True,
    )

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CommandHandler("card", card_command))
    app.add_handler(CommandHandler("me", me_command))
    app.add_handler(createcard_conversation)

    # Каждый день в 22:00 по московскому времени.
    app.job_queue.run_daily(
        cotd_job,
        time=time(hour=22, minute=0, tzinfo=MOSCOW_TZ),
        name="card_of_the_day",
    )

    logger.info("PEBBLE CARDS запущен.")
    app.run_polling()


if __name__ == "__main__":
    main()
