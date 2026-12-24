import os
import random
import sqlite3
import logging
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from telegram import (
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
)
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ConversationHandler,
    ContextTypes,
    filters,
)

# ========================= НАСТРОЙКИ =========================

BOT_TOKEN = os.getenv("BOT_TOKEN", "ВСТАВЬ_СЮДА_ТОКЕН_БОТА")
ADMIN_ID = 7783222972
DB_PATH = "pebble_cards.db"
MOSCOW_TZ = ZoneInfo("Europe/Moscow")
TWISTED_CHANCE = 8.98  # проценты

RARITY_WEIGHTS = {"TOON": 89.75, "MAIN": 9.0, "LETHAL": 1.25}
RARITY_LABELS = {"TOON": "TOON", "MAIN": "MAIN", "LETHAL": "LETHAL"}

# Состояния создания карты
C_PHOTO, C_DESCRIPTION, C_RARITY, C_TWISTED_PHOTO, C_TWISTED_DESCRIPTION = range(5)
# Состояния редактирования
E_CARD, E_FIELD, E_VALUE = range(5, 8)

logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("pebble_cards")


# ========================= SQLITE =========================

def db_connect():
    db = sqlite3.connect(DB_PATH, timeout=30)
    db.row_factory = sqlite3.Row
    return db


def _columns(db, table):
    return {row[1] for row in db.execute(f"PRAGMA table_info({table})").fetchall()}


def init_db():
    with db_connect() as db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                last_card REAL NOT NULL DEFAULT 0,
                ichor_balance INTEGER NOT NULL DEFAULT 0,
                ichor_earned INTEGER NOT NULL DEFAULT 0
            )
        """)
        # Миграция старой базы из предыдущей версии.
        user_cols = _columns(db, "users")
        if "ichor_balance" not in user_cols:
            db.execute("ALTER TABLE users ADD COLUMN ichor_balance INTEGER NOT NULL DEFAULT 0")
        if "ichor_earned" not in user_cols:
            db.execute("ALTER TABLE users ADD COLUMN ichor_earned INTEGER NOT NULL DEFAULT 0")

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
        db.execute("CREATE INDEX IF NOT EXISTS idx_collection_user ON collection(user_id)")


def register_user(user_id: int):
    with db_connect() as db:
        db.execute("INSERT OR IGNORE INTO users (user_id) VALUES (?)", (user_id,))


def get_user(user_id: int):
    with db_connect() as db:
        return db.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()


def get_cards(rarity=None):
    with db_connect() as db:
        query = "SELECT * FROM cards"
        args = ()
        if rarity:
            query += " WHERE rarity = ?"
            args = (rarity,)
        query += " ORDER BY id"
        return db.execute(query, args).fetchall()


def get_card(card_id: int):
    with db_connect() as db:
        return db.execute("SELECT * FROM cards WHERE id = ?", (card_id,)).fetchone()


def insert_card(photo_id, description, rarity, twisted_photo_id=None, twisted_description=None):
    with db_connect() as db:
        cur = db.execute(
            """INSERT INTO cards
               (photo_id, description, rarity, twisted_photo_id, twisted_description)
               VALUES (?, ?, ?, ?, ?)""",
            (photo_id, description, rarity, twisted_photo_id, twisted_description),
        )
        return cur.lastrowid


def update_card(card_id: int, field: str, value):
    allowed = {
        "photo_id", "description", "rarity",
        "twisted_photo_id", "twisted_description",
    }
    if field not in allowed:
        raise ValueError("Недопустимое поле карточки")
    with db_connect() as db:
        db.execute(f"UPDATE cards SET {field} = ? WHERE id = ?", (value, card_id))


def get_setting(key):
    with db_connect() as db:
        row = db.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None


def set_setting(key, value):
    with db_connect() as db:
        db.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, str(value)),
        )


def get_all_user_ids():
    with db_connect() as db:
        return [r[0] for r in db.execute("SELECT user_id FROM users").fetchall()]


def award_ichor(user_id: int, card_id: int, twisted: bool):
    """2 за каждую карту, +3 за первое обнаружение варианта, +5 за Twisted."""
    with db_connect() as db:
        previous = db.execute(
            "SELECT amount FROM collection WHERE user_id = ? AND card_id = ? AND twisted = ?",
            (user_id, card_id, int(twisted)),
        ).fetchone()
        first_discovery = previous is None or previous[0] == 0
        reward = 2 + (3 if first_discovery else 0) + (5 if twisted else 0)

        db.execute(
            """INSERT INTO collection (user_id, card_id, twisted, amount)
               VALUES (?, ?, ?, 1)
               ON CONFLICT(user_id, card_id, twisted)
               DO UPDATE SET amount = amount + 1""",
            (user_id, card_id, int(twisted)),
        )
        db.execute(
            """UPDATE users
               SET ichor_balance = ichor_balance + ?, ichor_earned = ichor_earned + ?
               WHERE user_id = ?""",
            (reward, reward, user_id),
        )
    return reward, first_discovery


def get_collection(user_id: int):
    with db_connect() as db:
        return db.execute(
            """SELECT cards.description, cards.rarity, collection.twisted, collection.amount
               FROM collection JOIN cards ON cards.id = collection.card_id
               WHERE collection.user_id = ?
               ORDER BY cards.rarity, cards.description""",
            (user_id,),
        ).fetchall()


def get_top_rows():
    with db_connect() as db:
        return db.execute(
            "SELECT user_id, ichor_earned FROM users ORDER BY ichor_earned DESC, user_id ASC"
        ).fetchall()


# ========================= ШАНСЫ И ВРЕМЯ =========================

def cooldown_seconds(now=None):
    """Пт 07:00 — Пн 06:59:59: 45 минут. Остальное время: 1 час.
    Переход тарифа происходит в пятницу и понедельник в 07:00 МСК.
    """
    now = now or datetime.now(MOSCOW_TZ)
    weekday = now.weekday()  # Пн=0 ... Вс=6
    weekend_tariff = (
        (weekday == 4 and now.hour >= 7) or  # пятница после 07:00
        weekday in (5, 6) or                 # суббота и воскресенье
        (weekday == 0 and now.hour < 7)      # понедельник до 07:00
    )
    return 45 * 60 if weekend_tariff else 60 * 60


def format_duration(seconds):
    seconds = max(0, int(seconds))
    hours, remainder = divmod(seconds, 3600)
    minutes = remainder // 60
    return f"{hours:02d}ч. {minutes:02d}мин."


def cotd_card_id():
    value = get_setting("cotd_card_id")
    return int(value) if value else None


def weighted_card_from_rarity(cards):
    if not cards:
        return None
    featured_id = cotd_card_id()
    featured = next((c for c in cards if c["id"] == featured_id), None)
    if not featured or len(cards) == 1:
        return random.choice(cards)

    # COTD получает x1.25 от базового веса. Остальные делят остаток,
    # сумма весов остаётся равной прежней сумме.
    other_weight = (len(cards) - 1.25) / (len(cards) - 1)
    weights = [1.25 if c["id"] == featured_id else other_weight for c in cards]
    return random.choices(cards, weights=weights, k=1)[0]


def draw_card():
    available = {rarity: get_cards(rarity) for rarity in RARITY_WEIGHTS}
    active = [r for r, cards in available.items() if cards]
    if not active:
        return None
    rarity = random.choices(active, weights=[RARITY_WEIGHTS[r] for r in active], k=1)[0]
    return weighted_card_from_rarity(available[rarity])


def should_be_twisted(card):
    return bool(card["twisted_photo_id"] and card["twisted_description"] and
                random.random() < TWISTED_CHANCE / 100)


# ========================= ОБЩИЕ КОМАНДЫ =========================

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    register_user(uid)
    user = get_user(uid)
    remaining = cooldown_seconds() - (datetime.now().timestamp() - user["last_card"])
    status = "Карта уже готова!" if remaining <= 0 else f"⏳ До карты {format_duration(remaining)}"
    await update.message.reply_text(
        "🪨 🌈 PEBBLE CARDS 🌈 🪨\n"
        f"Добро пожаловать! {status}\n\n"
        "Используй /card чтобы получить случайную карту!\n"
        "Используй /help чтобы посмотреть список команд!\n\n"
        "⚙️ v0.1.1 BBeta"
    )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "📺 АКТУАЛЬНЫЕ КОМАНДЫ\n\n"
        "• /card получить карту\n"
        "• /me посмотреть свои карты и ихор\n"
        "• /top топ игроков по заработанному ихору\n"
        "• /help вызов данного меню"
    )


async def card_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    register_user(uid)
    user = get_user(uid)
    now_ts = datetime.now().timestamp()
    wait = cooldown_seconds() - (now_ts - user["last_card"])
    if wait > 0:
        await update.message.reply_text(
            "⚡️ Не так быстро! Перезарядись.\n"
            f"⏳ Еще {format_duration(wait)}"
        )
        return

    card = draw_card()
    if card is None:
        await update.message.reply_text("Пока в базе нет карт. Загляни позже!")
        return

    twisted = should_be_twisted(card)
    if twisted:
        photo = card["twisted_photo_id"]
        description = card["twisted_description"]
    else:
        photo = card["photo_id"]
        description = card["description"]

    reward, first = award_ichor(uid, card["id"], twisted)
    with db_connect() as db:
        db.execute("UPDATE users SET last_card = ? WHERE user_id = ?", (now_ts, uid))

    caption = (
        f"🃏 {description}\n"
        f"💎 Редкость: {card['rarity']}" + ("\n🌀 TWISTED" if twisted else "") +
        f"\n\n🧪 Получено ICHOR: +{reward}" +
        ("\n✨ Новое открытие!" if first else "")
    )
    await update.message.reply_photo(photo=photo, caption=caption)


async def me_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    register_user(uid)
    user = get_user(uid)
    collection = get_collection(uid)
    if not collection:
        await update.message.reply_text(
            f"📚 Твоя коллекция пока пуста.\n🧪 Баланс: {user['ichor_balance']} ICHOR\n"
            "Используй /card, чтобы получить первую карту!"
        )
        return

    lines = [
        "📚 ТВОЯ КОЛЛЕКЦИЯ",
        f"🧪 Баланс: {user['ichor_balance']} ICHOR",
        f"🏆 Всего заработано: {user['ichor_earned']} ICHOR\n",
    ]
    for description, rarity, twisted, amount in collection:
        mutation = " 🌀 TWISTED" if twisted else ""
        lines.append(f"• {description} [{rarity}]{mutation} ×{amount}")
    await update.message.reply_text("\n".join(lines))


async def top_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    register_user(uid)
    rows = get_top_rows()
    lines = ["🏆 ТОП-10 ПО ЗАРАБОТКУ ICHOR\n"]
    for index, row in enumerate(rows[:10], start=1):
        marker = " 👈" if row["user_id"] == uid else ""
        lines.append(f"{index}. Игрок {row['user_id']} — {row['ichor_earned']} ICHOR{marker}")

    own_place = next((i for i, row in enumerate(rows, start=1) if row["user_id"] == uid), None)
    lines.append("\n━━━━━━━━━━━━━━")
    lines.append(f"Твое место — {own_place if own_place is not None else '—'}")
    await update.message.reply_text("\n".join(lines))


# ========================= СОЗДАНИЕ КАРТЫ =========================

async def createcard_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        await update.message.reply_text("⛔ Эта команда доступна только администратору.")
        return ConversationHandler.END
    context.user_data["new_card"] = {}
    await update.message.reply_text("📸 Отправь фотографию обычной карточки.\n/cancel — отмена.")
    return C_PHOTO


async def create_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message.photo:
        await update.message.reply_text("Отправь именно фотографию.")
        return C_PHOTO
    context.user_data["new_card"]["photo_id"] = update.message.photo[-1].file_id
    await update.message.reply_text("📝 Отправь описание карточки.")
    return C_DESCRIPTION


async def create_description(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data["new_card"]["description"] = update.message.text.strip()
    keyboard = [[InlineKeyboardButton(r, callback_data=f"create_rarity:{r}")] for r in RARITY_WEIGHTS]
    await update.message.reply_text("💎 Выбери редкость:", reply_markup=InlineKeyboardMarkup(keyboard))
    return C_RARITY


async def create_rarity_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    rarity = query.data.split(":", 1)[1]
    if rarity not in RARITY_WEIGHTS:
        await query.edit_message_text("Неизвестная редкость. Попробуй снова через /createcard.")
        return ConversationHandler.END
    context.user_data["new_card"]["rarity"] = rarity
    keyboard = [[
        InlineKeyboardButton("Добавить TWISTED", callback_data="create_twisted:yes"),
        InlineKeyboardButton("Пропустить", callback_data="create_twisted:no"),
    ]]
    await query.edit_message_text("🌀 Добавить TWISTED-версию?", reply_markup=InlineKeyboardMarkup(keyboard))
    return C_TWISTED_PHOTO


async def create_twisted_choice(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    if query.data.endswith(":no"):
        data = context.user_data.pop("new_card")
        card_id = insert_card(data["photo_id"], data["description"], data["rarity"])
        await query.edit_message_text(f"✅ Карта #{card_id} добавлена в PEBBLE CARDS!")
        return ConversationHandler.END
    await query.edit_message_text("📸 Отправь фотографию TWISTED-версии.")
    return C_TWISTED_PHOTO


async def create_twisted_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message.photo:
        await update.message.reply_text("Отправь именно фотографию TWISTED-версии.")
        return C_TWISTED_DESCRIPTION
    context.user_data["new_card"]["twisted_photo_id"] = update.message.photo[-1].file_id
    await update.message.reply_text("📝 Отправь описание TWISTED-версии.")
    return C_TWISTED_DESCRIPTION


async def create_twisted_description(update: Update, context: ContextTypes.DEFAULT_TYPE):
    data = context.user_data.pop("new_card")
    card_id = insert_card(
        data["photo_id"], data["description"], data["rarity"],
        data.get("twisted_photo_id"), update.message.text.strip(),
    )
    await update.message.reply_text(f"✅ Карта #{card_id} добавлена вместе с TWISTED-версией!")
    return ConversationHandler.END


# ========================= РЕДАКТИРОВАНИЕ КАРТЫ =========================

EDIT_FIELDS = {
    "photo": ("Обычная фотография", "photo_id"),
    "description": ("Описание", "description"),
    "rarity": ("Редкость", "rarity"),
    "twisted_photo": ("TWISTED-фотография", "twisted_photo_id"),
    "twisted_description": ("TWISTED-описание", "twisted_description"),
}


def card_picker_keyboard(cards, prefix):
    rows = []
    for card in cards:
        label = f"#{card['id']} · {card['description'][:28]} ({card['rarity']})"
        rows.append([InlineKeyboardButton(label, callback_data=f"{prefix}:{card['id']}")])
    return InlineKeyboardMarkup(rows)


async def editcard_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        await update.message.reply_text("⛔ Эта команда доступна только администратору.")
        return ConversationHandler.END
    cards = get_cards()
    if not cards:
        await update.message.reply_text("В базе пока нет карточек.")
        return ConversationHandler.END
    await update.message.reply_text("🛠 Выбери карточку для редактирования:", reply_markup=card_picker_keyboard(cards, "editcard"))
    return E_CARD


async def editcard_select(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    card_id = int(query.data.split(":", 1)[1])
    card = get_card(card_id)
    if not card:
        await query.edit_message_text("Карточка не найдена.")
        return ConversationHandler.END
    context.user_data["edit_card_id"] = card_id
    keyboard = [
        [InlineKeyboardButton(label, callback_data=f"editfield:{key}")]
        for key, (label, _) in EDIT_FIELDS.items()
    ]
    keyboard.append([InlineKeyboardButton("Готово", callback_data="editfield:done")])
    await query.edit_message_text(
        f"🛠 Редактирование карты #{card_id}\n{card['description']}\n\nЧто изменить?",
        reply_markup=InlineKeyboardMarkup(keyboard),
    )
    return E_FIELD


async def editcard_field(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    key = query.data.split(":", 1)[1]
    if key == "done":
        context.user_data.pop("edit_card_id", None)
        await query.edit_message_text("✅ Редактирование завершено.")
        return ConversationHandler.END
    context.user_data["edit_field"] = key
    label, _ = EDIT_FIELDS[key]
    if key == "rarity":
        keyboard = [[InlineKeyboardButton(r, callback_data=f"editrarity:{r}")] for r in RARITY_WEIGHTS]
        await query.edit_message_text("Выбери новую редкость:", reply_markup=InlineKeyboardMarkup(keyboard))
        return E_VALUE
    if key in ("photo", "twisted_photo"):
        await query.edit_message_text(f"📸 Отправь новую фотографию: {label}. Для удаления TWISTED-фото используй /removetwisted.")
    else:
        await query.edit_message_text(f"✏️ Отправь новое значение: {label}.")
    return E_VALUE


async def editcard_rarity(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    rarity = query.data.split(":", 1)[1]
    if rarity not in RARITY_WEIGHTS:
        await query.edit_message_text("Некорректная редкость.")
        return ConversationHandler.END
    update_card(context.user_data["edit_card_id"], "rarity", rarity)
    await query.edit_message_text(f"✅ Редкость изменена на {rarity}.")
    context.user_data.pop("edit_card_id", None)
    context.user_data.pop("edit_field", None)
    return ConversationHandler.END


async def editcard_value(update: Update, context: ContextTypes.DEFAULT_TYPE):
    field_key = context.user_data.get("edit_field")
    card_id = context.user_data.get("edit_card_id")
    if not field_key or not card_id:
        await update.message.reply_text("Сессия редактирования не найдена. Запусти /editcard заново.")
        return ConversationHandler.END
    db_field = EDIT_FIELDS[field_key][1]

    if field_key in ("photo", "twisted_photo"):
        if not update.message.photo:
            await update.message.reply_text("Нужно отправить фотографию.")
            return E_VALUE
        value = update.message.photo[-1].file_id
    else:
        value = update.message.text.strip()
        if not value:
            await update.message.reply_text("Значение не должно быть пустым.")
            return E_VALUE

    update_card(card_id, db_field, value)
    await update.message.reply_text("✅ Изменение сохранено в базе данных.")
    context.user_data.pop("edit_card_id", None)
    context.user_data.pop("edit_field", None)
    return ConversationHandler.END


async def remove_twisted(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        await update.message.reply_text("⛔ Эта команда доступна только администратору.")
        return
    cards = get_cards()
    if not cards:
        await update.message.reply_text("В базе пока нет карточек.")
        return
    await update.message.reply_text(
        "Выбери карту, у которой удалить TWISTED-версию:",
        reply_markup=card_picker_keyboard(cards, "removetwisted"),
    )


async def remove_twisted_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    card_id = int(query.data.split(":", 1)[1])
    update_card(card_id, "twisted_photo_id", None)
    update_card(card_id, "twisted_description", None)
    await query.edit_message_text(f"✅ TWISTED-версия карты #{card_id} удалена.")


async def cancel_conversation(update: Update, context: ContextTypes.DEFAULT_TYPE):
    for key in ("new_card", "edit_card_id", "edit_field"):
        context.user_data.pop(key, None)
    await update.message.reply_text("Действие отменено.")
    return ConversationHandler.END


# ========================= CARD OF THE DAY =========================

async def choose_and_broadcast_cotd(context: ContextTypes.DEFAULT_TYPE):
    now = datetime.now(MOSCOW_TZ)
    date_key = now.date().isoformat()
    if get_setting("cotd_date") == date_key:
        return

    eligible = get_cards("MAIN") + get_cards("LETHAL")
    if not eligible:
        logger.info("COTD пропущен: нет карт MAIN/LETHAL.")
        set_setting("cotd_date", date_key)
        return

    selected = random.choice(eligible)
    set_setting("cotd_card_id", selected["id"])
    set_setting("cotd_date", date_key)
    caption = f"🃏 КАРТА ДНЯ ВЫБРАНА!\n\n📺 {selected['description']}"

    for uid in get_all_user_ids():
        try:
            await context.bot.send_photo(chat_id=uid, photo=selected["photo_id"], caption=caption)
        except Exception as exc:
            logger.warning("COTD broadcast failed for %s: %s", uid, exc)


async def cotd_job(context: ContextTypes.DEFAULT_TYPE):
    await choose_and_broadcast_cotd(context)


# ========================= ОБРАБОТЧИКИ И ЗАПУСК =========================

async def admin_only_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        await update.callback_query.answer("Недостаточно прав.", show_alert=True)
        return
    await remove_twisted_callback(update, context)


def main():
    if not BOT_TOKEN or BOT_TOKEN == "ВСТАВЬ_СЮДА_ТОКЕН_БОТА":
        raise RuntimeError("Укажи токен бота в BOT_TOKEN в начале файла или в переменной окружения.")

    init_db()
    app = Application.builder().token(BOT_TOKEN).build()

    create_conv = ConversationHandler(
        entry_points=[CommandHandler("createcard", createcard_start)],
        states={
            C_PHOTO: [MessageHandler(filters.PHOTO, create_photo)],
            C_DESCRIPTION: [MessageHandler(filters.TEXT & ~filters.COMMAND, create_description)],
            C_RARITY: [CallbackQueryHandler(create_rarity_callback, pattern=r"^create_rarity:")],
            C_TWISTED_PHOTO: [
                CallbackQueryHandler(create_twisted_choice, pattern=r"^create_twisted:"),
                MessageHandler(filters.PHOTO, create_twisted_photo),
            ],
            C_TWISTED_DESCRIPTION: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, create_twisted_description),
            ],
        },
        fallbacks=[CommandHandler("cancel", cancel_conversation)],
        allow_reentry=True,
    )

    edit_conv = ConversationHandler(
        entry_points=[CommandHandler("editcard", editcard_start)],
        states={
            E_CARD: [CallbackQueryHandler(editcard_select, pattern=r"^editcard:\d+$")],
            E_FIELD: [CallbackQueryHandler(editcard_field, pattern=r"^editfield:")],
            E_VALUE: [
                CallbackQueryHandler(editcard_rarity, pattern=r"^editrarity:"),
                MessageHandler(filters.PHOTO, editcard_value),
                MessageHandler(filters.TEXT & ~filters.COMMAND, editcard_value),
            ],
        },
        fallbacks=[CommandHandler("cancel", cancel_conversation)],
        allow_reentry=True,
    )

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CommandHandler("card", card_command))
    app.add_handler(CommandHandler("me", me_command))
    app.add_handler(CommandHandler("top", top_command))
    app.add_handler(CommandHandler("removetwisted", remove_twisted))
    app.add_handler(CallbackQueryHandler(admin_only_callback, pattern=r"^removetwisted:\d+$"))
    app.add_handler(create_conv)
    app.add_handler(edit_conv)

    # COTD выбирается и рассылается каждый день в 07:00 по Москве.
    app.job_queue.run_daily(
        cotd_job,
        time=time(hour=7, minute=0, tzinfo=MOSCOW_TZ),
        name="card_of_the_day",
    )

    logger.info("PEBBLE CARDS v0.0.2 запущен.")
    app.run_polling()


if __name__ == "__main__":
    main()
