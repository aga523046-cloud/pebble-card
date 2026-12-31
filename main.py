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

BOT_TOKEN = (
    os.getenv("TELEGRAM_BOT_TOKEN")
    or os.getenv("BOT_TOKEN")
    or os.getenv("TELEGRAM_TOKEN")
    or os.getenv("TOKEN")
    or "ВСТАВЬ_СЮДА_ТОКЕН_БОТА"
)
ADMIN_ID = int(os.getenv("ADMIN_ID", "7783222972"))
DB_PATH = "pebble_cards.db"
MOSCOW_TZ = ZoneInfo("Europe/Moscow")

# Редкости и шансы
RARITY_WEIGHTS = {
    "COMMON": 62.5,
    "RARE": 27.0,
    "MAIN": 9.0,
    "LETHAL": 1.5,
}
RARITY_ORDER = ["COMMON", "RARE", "MAIN", "LETHAL"]

# Шансы на TWISTED-версию (%)
TWISTED_CHANCE_BY_RARITY = {
    "COMMON": 3.0,
    "RARE": 6.0,
    "MAIN": 9.0,
    "LETHAL": 18.0,
}
COTD_TWISTED_MULTIPLIER = 3.0   # шанс twisted для карты дня x3
COTD_WEIGHT_MULTIPLIER = 2.0    # вес карты дня x2

# Кулдауны
COOLDOWN_WEEKDAY = int(2.5 * 3600)  # пн–чт: 2ч30м
COOLDOWN_WEEKEND = 2 * 3600         # пт 07:00 – пн 07:00: 2ч

# Пропуск кулдауна
SKIP_COOLDOWN_PRICE = 50
SKIP_OFFER_COOLDOWN = 24 * 3600     # предложение раз в 24 часа

# Состояния создания карты
(C_NAME, C_PHOTO, C_DESCRIPTION, C_RARITY,
 C_TWISTED_NAME, C_TWISTED_PHOTO, C_TWISTED_DESCRIPTION) = range(7)
# Состояния редактирования
E_CARD, E_FIELD, E_VALUE = range(7, 10)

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
                ichor_earned INTEGER NOT NULL DEFAULT 0,
                username TEXT,
                first_name TEXT,
                last_skip_offer REAL NOT NULL DEFAULT 0
            )
        """)
        user_cols = _columns(db, "users")
        for col, ddl in (
            ("ichor_balance", "ALTER TABLE users ADD COLUMN ichor_balance INTEGER NOT NULL DEFAULT 0"),
            ("ichor_earned", "ALTER TABLE users ADD COLUMN ichor_earned INTEGER NOT NULL DEFAULT 0"),
            ("username", "ALTER TABLE users ADD COLUMN username TEXT"),
            ("first_name", "ALTER TABLE users ADD COLUMN first_name TEXT"),
            ("last_skip_offer", "ALTER TABLE users ADD COLUMN last_skip_offer REAL NOT NULL DEFAULT 0"),
        ):
            if col not in user_cols:
                db.execute(ddl)

        db.execute("""
            CREATE TABLE IF NOT EXISTS cards (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                photo_id TEXT NOT NULL,
                description TEXT NOT NULL,
                rarity TEXT NOT NULL,
                twisted_photo_id TEXT,
                twisted_description TEXT,
                name TEXT,
                twisted_name TEXT,
                available INTEGER NOT NULL DEFAULT 1
            )
        """)
        card_cols = _columns(db, "cards")
        for col, ddl in (
            ("name", "ALTER TABLE cards ADD COLUMN name TEXT"),
            ("twisted_name", "ALTER TABLE cards ADD COLUMN twisted_name TEXT"),
            ("available", "ALTER TABLE cards ADD COLUMN available INTEGER NOT NULL DEFAULT 1"),
        ):
            if col not in card_cols:
                db.execute(ddl)

        # Миграция TOON -> COMMON
        db.execute("UPDATE cards SET rarity = 'COMMON' WHERE rarity = 'TOON'")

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
        db.execute("""
            CREATE TABLE IF NOT EXISTS skip_offers (
                user_id INTEGER PRIMARY KEY,
                last_offer_at REAL NOT NULL DEFAULT 0
            )
        """)
        db.execute("CREATE INDEX IF NOT EXISTS idx_collection_user ON collection(user_id)")


def register_user(user_id: int, username=None, first_name=None):
    with db_connect() as db:
        db.execute("INSERT OR IGNORE INTO users (user_id) VALUES (?)", (user_id,))
        db.execute(
            "UPDATE users SET username = COALESCE(?, username), first_name = COALESCE(?, first_name) WHERE user_id = ?",
            (username, first_name, user_id),
        )


def get_user(user_id: int):
    with db_connect() as db:
        return db.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()


def get_user_by_username(username: str):
    with db_connect() as db:
        return db.execute(
            "SELECT * FROM users WHERE username = ? COLLATE NOCASE", (username.lstrip("@"),)
        ).fetchone()


def get_cards(rarity=None, only_available=False):
    with db_connect() as db:
        query = "SELECT * FROM cards"
        conds, args = [], []
        if rarity:
            conds.append("rarity = ?")
            args.append(rarity)
        if only_available:
            conds.append("available = 1")
        if conds:
            query += " WHERE " + " AND ".join(conds)
        query += " ORDER BY id"
        return db.execute(query, tuple(args)).fetchall()


def get_card(card_id: int):
    with db_connect() as db:
        return db.execute("SELECT * FROM cards WHERE id = ?", (card_id,)).fetchone()


def insert_card(photo_id, description, rarity,
                twisted_photo_id=None, twisted_description=None,
                name=None, twisted_name=None):
    with db_connect() as db:
        cur = db.execute(
            """INSERT INTO cards
               (photo_id, description, rarity, twisted_photo_id, twisted_description, name, twisted_name)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (photo_id, description, rarity, twisted_photo_id, twisted_description, name, twisted_name),
        )
        return cur.lastrowid


def update_card(card_id: int, field: str, value):
    allowed = {
        "photo_id", "description", "rarity",
        "twisted_photo_id", "twisted_description",
        "name", "twisted_name", "available",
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


def card_display_name(card, twisted=False):
    if twisted:
        if not card["twisted_description"]:
            return None
        return card["twisted_name"] or card["twisted_description"].splitlines()[0]
    return card["name"] or card["description"].splitlines()[0]


def award_ichor(user_id: int, card_id: int, rarity: str, twisted: bool, grant_reward: bool = True):
    rewards = {
        "COMMON": (5, 2),
        "RARE": (15, 6),
        "MAIN": (30, 12),
        "LETHAL": (50, 20),
    }
    first_reward, repeat_reward = rewards.get(rarity, (5, 2))
    with db_connect() as db:
        previous = db.execute(
            "SELECT COALESCE(SUM(amount), 0) FROM collection WHERE user_id = ? AND card_id = ?",
            (user_id, card_id),
        ).fetchone()[0]
        first_discovery = previous == 0
        reward = (first_reward if first_discovery else repeat_reward) if grant_reward else 0
        db.execute(
            """INSERT INTO collection (user_id, card_id, twisted, amount)
               VALUES (?, ?, ?, 1)
               ON CONFLICT(user_id, card_id, twisted)
               DO UPDATE SET amount = amount + 1""",
            (user_id, card_id, int(twisted)),
        )
        if reward:
            db.execute(
                "UPDATE users SET ichor_balance = ichor_balance + ?, ichor_earned = ichor_earned + ? WHERE user_id = ?",
                (reward, reward, user_id),
            )
    return reward, first_discovery


def get_top_rows():
    with db_connect() as db:
        return db.execute(
            "SELECT user_id, ichor_earned FROM users ORDER BY ichor_earned DESC, user_id ASC"
        ).fetchall()


# ========================= ШАНСЫ И ВРЕМЯ =========================

def cooldown_seconds(now=None):
    """Пн–Чт: 2ч30м. Пт 07:00 – Пн 07:00 МСК: 2ч."""
    now = now or datetime.now(MOSCOW_TZ)
    weekday = now.weekday()
    weekend_tariff = (
        (weekday == 4 and now.hour >= 7) or
        weekday in (5, 6) or
        (weekday == 0 and now.hour < 7)
    )
    return COOLDOWN_WEEKEND if weekend_tariff else COOLDOWN_WEEKDAY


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
    # Карта дня получает вес x2, остальные делят остаток так,
    # чтобы сумма весов осталась равной количеству карт.
    total_weight = len(cards) - 1 + COTD_WEIGHT_MULTIPLIER
    other_weight = (total_weight - COTD_WEIGHT_MULTIPLIER) / (len(cards) - 1)
    weights = [
        COTD_WEIGHT_MULTIPLIER if c["id"] == featured_id else other_weight
        for c in cards
    ]
    return random.choices(cards, weights=weights, k=1)[0]


def draw_card():
    available = {rarity: get_cards(rarity, only_available=True) for rarity in RARITY_WEIGHTS}
    active = [r for r, cards in available.items() if cards]
    if not active:
        return None
    rarity = random.choices(active, weights=[RARITY_WEIGHTS[r] for r in active], k=1)[0]
    return weighted_card_from_rarity(available[rarity])


def twisted_chance_for(card):
    """Шанс twisted в процентах. Для карты дня x3."""
    base = TWISTED_CHANCE_BY_RARITY.get(card["rarity"], 0.0)
    if card["id"] == cotd_card_id():
        return base * COTD_TWISTED_MULTIPLIER
    return base


def should_be_twisted(card):
    if not (card["twisted_photo_id"] and card["twisted_description"]):
        return False
    chance = twisted_chance_for(card)
    return random.random() < chance / 100.0


# ========================= ПРОПУСК КУЛДАУНА =========================

def can_offer_skip(user_id: int) -> bool:
    """Предложение показывается не чаще раза в 24 часа."""
    with db_connect() as db:
        row = db.execute(
            "SELECT last_offer_at FROM skip_offers WHERE user_id = ?", (user_id,)
        ).fetchone()
        if not row:
            return True
        return (datetime.now(MOSCOW_TZ).timestamp() - row["last_offer_at"]) >= SKIP_OFFER_COOLDOWN


def mark_skip_offer(user_id: int):
    with db_connect() as db:
        db.execute(
            """INSERT INTO skip_offers (user_id, last_offer_at) VALUES (?, ?)
               ON CONFLICT(user_id) DO UPDATE SET last_offer_at = excluded.last_offer_at""",
            (user_id, datetime.now(MOSCOW_TZ).timestamp()),
        )


async def skip_offer_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    action, owner_raw = query.data.split(":", 2)[1], query.data.split(":", 2)[2]
    owner_id = int(owner_raw)
    if query.from_user.id != owner_id:
        await query.answer("Это предложение не для тебя.", show_alert=True)
        return
    if action == "no":
        await query.edit_message_text("Ок, жди перезарядку. ⏳")
        return
    # action == "yes"
    user = get_user(owner_id)
    if user["ichor_balance"] < SKIP_COOLDOWN_PRICE:
        await query.answer("Недостаточно ICHOR.", show_alert=True)
        return
    with db_connect() as db:
        db.execute(
            "UPDATE users SET ichor_balance = ichor_balance - ? WHERE user_id = ?",
            (SKIP_COOLDOWN_PRICE, owner_id),
        )
        db.execute("UPDATE users SET last_card = 0 WHERE user_id = ?", (owner_id,))
    await query.edit_message_text(
        f"✅ Кулдаун сброшен за {SKIP_COOLDOWN_PRICE} ICHOR. Напиши /card ещё раз!"
    )


# ========================= ОБЩИЕ КОМАНДЫ =========================

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    register_user(uid, update.effective_user.username, update.effective_user.first_name)
    user = get_user(uid)
    remaining = cooldown_seconds() - (datetime.now(MOSCOW_TZ).timestamp() - user["last_card"])
    status = "Карта уже готова!" if remaining <= 0 else f"⏳ До карты {format_duration(remaining)}"
    await update.message.reply_text(
        "🪨 🌈 PEBBLE CARDS 🌈 🪨\n"
        f"Добро пожаловать! {status}\n\n"
        "Используй /card чтобы получить случайную карту!\n"
        "Используй /help чтобы посмотреть список команд!\n\n"
        "⚙️ Актуальная версия и девлог доступны в группе MDRP | Version may not compare to actual"
    )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "📺 АКТУАЛЬНЫЕ КОМАНДЫ\n\n"
        "• /card получить карту\n"
        "• /me посмотреть статистику и баланс\n"
        "• /journal открыть журнал карт\n"
        "• /top топ игроков по заработанному ихору\n"
        "• /help вызов данного меню"
    )


async def card_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    register_user(uid, update.effective_user.username, update.effective_user.first_name)
    user = get_user(uid)
    now_ts = datetime.now(MOSCOW_TZ).timestamp()
    wait = cooldown_seconds() - (now_ts - user["last_card"])

    if wait > 0:
        if can_offer_skip(uid):
            mark_skip_offer(uid)
            keyboard = InlineKeyboardMarkup([[
                InlineKeyboardButton("Да", callback_data=f"skip:yes:{uid}"),
                InlineKeyboardButton("Нет", callback_data=f"skip:no:{uid}"),
            ]])
            await update.message.reply_text(
                "⚡️ ПЕРЕЗАРЯДКА!\n"
                f"⏳ Еще {format_duration(wait)}\n\n"
                f"Но, тебе доступно уникальное предложение — пропусти кулдаун один раз за {SKIP_COOLDOWN_PRICE} ICHOR",
                reply_markup=keyboard,
            )
        else:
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
        name = card_display_name(card, twisted=True) or description.splitlines()[0]
    else:
        photo = card["photo_id"]
        description = card["description"]
        name = card_display_name(card, twisted=False)

    reward, first = award_ichor(uid, card["id"], card["rarity"], twisted)
    with db_connect() as db:
        db.execute("UPDATE users SET last_card = ? WHERE user_id = ?", (now_ts, uid))

    caption = (
        f"🃏 {name}\n"
        f"{description}\n\n"
        f"💎 Редкость: {card['rarity']}" + ("\n🌀 TWISTED" if twisted else "") +
        f"\n🧪 Получено ICHOR: +{reward}" +
        ("\n✨ Новое открытие!" if first else "")
    )
    await update.message.reply_photo(photo=photo, caption=caption)


async def me_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    register_user(uid, update.effective_user.username, update.effective_user.first_name)
    user = get_user(uid)
    counts = {r: 0 for r in RARITY_ORDER}
    with db_connect() as db:
        found = db.execute(
            """SELECT DISTINCT cards.id, cards.rarity FROM cards
               JOIN collection ON collection.card_id = cards.id
               WHERE collection.user_id = ?""", (uid,)
        ).fetchall()
    for row in found:
        counts[row["rarity"]] = counts.get(row["rarity"], 0) + 1
    total = len(found)
    display_name = f"@{update.effective_user.username}" if update.effective_user.username else (update.effective_user.first_name or "Игрок")
    await update.message.reply_text(
        f"👤 {display_name}\n\n"
        f"🧪 БАЛАНС: {user['ichor_balance']} ICHOR\n"
        f"🏆 ЗАРАБОТАНО ВСЕГО: {user['ichor_earned']} ICHOR\n\n"
        f"📚 Найдено персонажей: {total}\n"
        f"💡 COMMON: {counts['COMMON']}\n"
        f"🔹 RARE: {counts['RARE']}\n"
        f"💎 MAIN: {counts['MAIN']}\n"
        f"⚡️ LETHAL: {counts['LETHAL']}\n\n"
        "Полную коллекцию смотри через /journal."
    )


# ========================= ЖУРНАЛ КОЛЛЕКЦИИ =========================

JOURNAL_SECTIONS = [
    ("COMMON", "📕 РАЗДЕЛ I: COMMON"),
    ("RARE", "📗 РАЗДЕЛ II: RARE"),
    ("MAIN", "📘 РАЗДЕЛ III: MAIN"),
    ("LETHAL", "📙 РАЗДЕЛ IV: LETHAL"),
]


def journal_keyboard(owner_id: int, section_index: int, offset: int, cards):
    rows = []
    page_cards = cards[offset:offset + 5]
    for card in page_cards:
        owned = card["copies"] > 0
        label = (card["name"] or card["description"].splitlines()[0])[:48] if owned else "???"
        rows.append([InlineKeyboardButton(label, callback_data=f"jc:{owner_id}:{card['id']}")])
    nav = []
    if section_index > 0:
        nav.append(InlineKeyboardButton("⬅️", callback_data=f"js:{owner_id}:{section_index-1}:0"))
    if len(cards) > 5:
        if offset > 0:
            nav.append(InlineKeyboardButton("⬆️", callback_data=f"js:{owner_id}:{section_index}:{max(0, offset-5)}"))
        if offset + 5 < len(cards):
            nav.append(InlineKeyboardButton("⬇️", callback_data=f"js:{owner_id}:{section_index}:{offset+5}"))
    if section_index < len(JOURNAL_SECTIONS) - 1:
        nav.append(InlineKeyboardButton("➡️", callback_data=f"js:{owner_id}:{section_index+1}:0"))
    if nav:
        rows.append(nav)
    rows.append([InlineKeyboardButton("⬅️ К журналу", callback_data=f"jr:{owner_id}")])
    return InlineKeyboardMarkup(rows)


def journal_catalog_for_user(user_id: int, rarity: str):
    with db_connect() as db:
        return db.execute(
            """SELECT cards.*, COALESCE(SUM(collection.amount), 0) AS copies
               FROM cards LEFT JOIN collection
                 ON collection.card_id = cards.id AND collection.user_id = ?
               WHERE cards.rarity = ? GROUP BY cards.id ORDER BY cards.id""",
            (user_id, rarity),
        ).fetchall()


def journal_summary_text(user_id: int, username: str | None, first_name: str | None):
    with db_connect() as db:
        found = db.execute(
            """SELECT DISTINCT cards.id, cards.rarity FROM cards JOIN collection
               ON collection.card_id = cards.id WHERE collection.user_id = ?""", (user_id,)
        ).fetchall()
    counts = {r: 0 for r in RARITY_ORDER}
    for row in found:
        counts[row["rarity"]] = counts.get(row["rarity"], 0) + 1
    title = f"@{username}" if username else (first_name or "Игрок")
    return (
        f"📔 ЖУРНАЛ {title}\n\n"
        f"📺 Общее количество карт: {len(found)}\n"
        f"💡 COMMON: {counts['COMMON']}\n"
        f"🔹 RARE: {counts['RARE']}\n"
        f"💎 MAIN: {counts['MAIN']}\n"
        f"⚡️ LETHAL: {counts['LETHAL']}\n\n"
        "⬇️ СМОТРЕТЬ КАРТЫ ⬇️"
    )


async def journal_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    register_user(uid, update.effective_user.username, update.effective_user.first_name)
    keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("⬇️ СМОТРЕТЬ КАРТЫ ⬇️", callback_data=f"js:{uid}:0:0")]])
    await update.message.reply_text(
        journal_summary_text(uid, update.effective_user.username, update.effective_user.first_name),
        reply_markup=keyboard,
    )


async def journal_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    parts = query.data.split(":")
    owner_id = int(parts[1])
    if query.from_user.id != owner_id:
        await query.answer("Это чужой журнал. Открой свой через /journal.", show_alert=True)
        return
    await query.answer()

    if parts[0] == "jr":
        await query.edit_message_text(
            journal_summary_text(owner_id, query.from_user.username, query.from_user.first_name),
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬇️ СМОТРЕТЬ КАРТЫ ⬇️", callback_data=f"js:{owner_id}:0:0")]]),
        )
        return

    if parts[0] == "jb":
        section_index, offset = int(parts[2]), int(parts[3])
        try:
            await query.message.delete()
        except Exception:
            pass
        rarity, heading = JOURNAL_SECTIONS[section_index]
        cards = journal_catalog_for_user(owner_id, rarity)
        text = heading + "\n\n"
        if not cards:
            text += "В этом разделе пока нет карт."
        else:
            for card_item in cards[offset:offset+5]:
                label = (card_item["name"] or card_item["description"].splitlines()[0]) if card_item["copies"] else "???"
                text += f"• {label}\n"
            text += f"\nСтраница {offset // 5 + 1} из {max(1, (len(cards)+4)//5)}"
        await context.bot.send_message(
            chat_id=query.message.chat_id, text=text,
            reply_markup=journal_keyboard(owner_id, section_index, offset, cards),
        )
        return

    if parts[0] == "js":
        section_index, offset = int(parts[2]), int(parts[3])
        rarity, heading = JOURNAL_SECTIONS[section_index]
        cards = journal_catalog_for_user(owner_id, rarity)
        text = heading + "\n\n"
        if not cards:
            text += "В этом разделе пока нет карт."
        else:
            for card in cards[offset:offset+5]:
                label = (card["name"] or card["description"].splitlines()[0]) if card["copies"] else "???"
                text += f"• {label}\n"
            text += f"\nСтраница {offset // 5 + 1} из {max(1, (len(cards)+4)//5)}"
        await query.edit_message_text(text, reply_markup=journal_keyboard(owner_id, section_index, offset, cards))
        return

    if parts[0] == "jc":
        card_id = int(parts[2])
        card = get_card(card_id)
        if not card:
            await query.answer("Карта больше не существует.", show_alert=True)
            return
        with db_connect() as db:
            row = db.execute(
                "SELECT COALESCE(SUM(amount),0) AS copies FROM collection WHERE user_id=? AND card_id=?",
                (owner_id, card_id),
            ).fetchone()
        copies = row["copies"]
        if not copies:
            await query.answer("Сначала обнаружь эту карту через /card!", show_alert=True)
            return
        name = card["name"] or card["description"].splitlines()[0]
        text = (
            f"🃏 {name}\n"
            f"{card['description']}\n\n"
            f"💎 РЕДКОСТЬ: {card['rarity']}\n"
            f"👤 ДУБЛИКАТЫ: {max(0, copies-1)}"
        )
        if card["twisted_description"]:
            with db_connect() as db:
                twisted_count = db.execute(
                    "SELECT amount FROM collection WHERE user_id=? AND card_id=? AND twisted=1",
                    (owner_id, card_id),
                ).fetchone()
            text += "\n🌀 TWISTED: доступна" + (f" · ×{twisted_count['amount']}" if twisted_count else "")
        section_index = RARITY_ORDER.index(card["rarity"])
        keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Назад в раздел", callback_data=f"jb:{owner_id}:{section_index}:0")]])
        chat_id = query.message.chat_id
        try:
            await query.message.delete()
        except Exception:
            pass
        await context.bot.send_photo(chat_id=chat_id, photo=card["photo_id"], caption=text, reply_markup=keyboard)


async def top_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    register_user(uid, update.effective_user.username, update.effective_user.first_name)
    rows = get_top_rows()
    lines = ["🏆 ТОП-10 ПО ЗАРАБОТКУ ICHOR\n"]
    for index, row in enumerate(rows[:10], start=1):
        marker = " 👈" if row["user_id"] == uid else ""
        user_row = get_user(row["user_id"])
        display = f"@{user_row['username']}" if user_row and user_row["username"] else (user_row["first_name"] if user_row and user_row["first_name"] else "Игрок")
        lines.append(f"{index}. {display} — {row['ichor_earned']} ICHOR{marker}")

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
    await update.message.reply_text("📝 Отправь имя карты (первая строка, отображается в журнале).\n/cancel — отмена.")
    return C_NAME


async def create_name(update: Update, context: ContextTypes.DEFAULT_TYPE):
    name = update.message.text.strip()
    if not name:
        await update.message.reply_text("Имя не должно быть пустым.")
        return C_NAME
    context.user_data["new_card"]["name"] = name
    await update.message.reply_text("📸 Отправь фотографию обычной карточки.")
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
    keyboard = [[InlineKeyboardButton(r, callback_data=f"create_rarity:{r}")] for r in RARITY_ORDER]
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
    return C_TWISTED_NAME


async def create_twisted_choice(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    if query.data.endswith(":no"):
        data = context.user_data.pop("new_card")
        card_id = insert_card(data["photo_id"], data["description"], data["rarity"], name=data.get("name"))
        await query.edit_message_text(f"✅ Карта #{card_id} добавлена в PEBBLE CARDS!\nНомер в ростере: #{card_id}")
        return ConversationHandler.END
    await query.edit_message_text("📝 Отправь имя TWISTED-версии.")
    return C_TWISTED_NAME


async def create_twisted_name(update: Update, context: ContextTypes.DEFAULT_TYPE):
    name = update.message.text.strip()
    if not name:
        await update.message.reply_text("Имя не должно быть пустым.")
        return C_TWISTED_NAME
    context.user_data["new_card"]["twisted_name"] = name
    await update.message.reply_text("📸 Отправь фотографию TWISTED-версии.")
    return C_TWISTED_PHOTO


async def create_twisted_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message.photo:
        await update.message.reply_text("Отправь именно фотографию TWISTED-версии.")
        return C_TWISTED_PHOTO
    context.user_data["new_card"]["twisted_photo_id"] = update.message.photo[-1].file_id
    await update.message.reply_text("📝 Отправь описание TWISTED-версии.")
    return C_TWISTED_DESCRIPTION


async def create_twisted_description(update: Update, context: ContextTypes.DEFAULT_TYPE):
    data = context.user_data.pop("new_card")
    card_id = insert_card(
        data["photo_id"], data["description"], data["rarity"],
        data.get("twisted_photo_id"), update.message.text.strip(),
        name=data.get("name"), twisted_name=data.get("twisted_name"),
    )
    await update.message.reply_text(f"✅ Карта #{card_id} добавлена вместе с TWISTED-версией!\nНомер в ростере: #{card_id}")
    return ConversationHandler.END


# ========================= РЕДАКТИРОВАНИЕ КАРТЫ =========================

EDIT_FIELDS = {
    "name": ("Имя карты", "name"),
    "photo": ("Обычная фотография", "photo_id"),
    "description": ("Описание", "description"),
    "rarity": ("Редкость", "rarity"),
    "twisted_name": ("Имя TWISTED", "twisted_name"),
    "twisted_photo": ("TWISTED-фотография", "twisted_photo_id"),
    "twisted_description": ("TWISTED-описание", "twisted_description"),
    "available": ("Доступна в /card (yes/no)", "available"),
}


def card_picker_keyboard(cards, prefix):
    rows = []
    for card in cards:
        label_name = card["name"] or card["description"].splitlines()[0]
        label = f"#{card['id']} · {label_name[:28]} ({card['rarity']})"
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
    name = card["name"] or card["description"].splitlines()[0]
    await query.edit_message_text(
        f"🛠 Редактирование карты #{card_id}\n{name}\n\nЧто изменить?",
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
        keyboard = [[InlineKeyboardButton(r, callback_data=f"editrarity:{r}")] for r in RARITY_ORDER]
        await query.edit_message_text("Выбери новую редкость:", reply_markup=InlineKeyboardMarkup(keyboard))
        return E_VALUE
    if key == "available":
        keyboard = [[
            InlineKeyboardButton("Да, доступна", callback_data="editavailable:1"),
            InlineKeyboardButton("Нет, скрыть", callback_data="editavailable:0"),
        ]]
        await query.edit_message_text("Доступна ли карта в /card?", reply_markup=InlineKeyboardMarkup(keyboard))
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


async def editcard_available(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    val = int(query.data.split(":", 1)[1])
    update_card(context.user_data["edit_card_id"], "available", val)
    state = "доступна" if val else "скрыта"
    await query.edit_message_text(f"✅ Карта теперь {state} в /card.")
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
    update_card(card_id, "twisted_name", None)
    await query.edit_message_text(f"✅ TWISTED-версия карты #{card_id} удалена.")


async def cancel_conversation(update: Update, context: ContextTypes.DEFAULT_TYPE):
    for key in ("new_card", "edit_card_id", "edit_field"):
        context.user_data.pop(key, None)
    await update.message.reply_text("Действие отменено.")
    return ConversationHandler.END


# ========================= GIVECARD =========================

async def givecard_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        await update.message.reply_text("⛔ Эта команда доступна только администратору.")
        return
    args = context.args
    if len(args) < 2:
        await update.message.reply_text("Использование: /givecard <номер_карты> <@username>")
        return
    try:
        card_id = int(args[0])
    except ValueError:
        await update.message.reply_text("Номер карты должен быть числом.")
        return
    username = args[1].lstrip("@")
    card = get_card(card_id)
    if not card:
        await update.message.reply_text(f"Карта #{card_id} не найдена.")
        return
    target = get_user_by_username(username)
    if not target:
        await update.message.reply_text(
            f"Пользователь @{username} не найден в базе. Он должен хотя бы раз запустить бота."
        )
        return
    target_uid = target["user_id"]
    reward, first = award_ichor(target_uid, card_id, card["rarity"], twisted=False)
    name = card["name"] or card["description"].splitlines()[0]
    await update.message.reply_text(
        f"✅ Карта #{card_id} ({name}) выдана @{username}.\n"
        f"Награда: +{reward} ICHOR" + (" (новое открытие)" if first else "")
    )


# ========================= CARD OF THE DAY =========================

async def choose_and_broadcast_cotd(context: ContextTypes.DEFAULT_TYPE):
    now = datetime.now(MOSCOW_TZ)
    date_key = now.date().isoformat()
    if get_setting("cotd_date") == date_key:
        return

    eligible = []
    for rarity in ("RARE", "MAIN", "LETHAL"):
        eligible.extend(get_cards(rarity, only_available=True))
    if not eligible:
        logger.info("COTD пропущен: нет доступных карт RARE/MAIN/LETHAL.")
        set_setting("cotd_date", date_key)
        return

    selected = random.choice(eligible)
    set_setting("cotd_card_id", selected["id"])
    set_setting("cotd_date", date_key)

    has_twisted = bool(selected["twisted_photo_id"] and selected["twisted_description"])
    if has_twisted:
        photo = selected["twisted_photo_id"]
        name = selected["twisted_name"] or selected["twisted_description"].splitlines()[0]
        description = selected["twisted_description"]
        twisted_mark = "\n🌀 TWISTED"
    else:
        photo = selected["photo_id"]
        name = selected["name"] or selected["description"].splitlines()[0]
        description = selected["description"]
        twisted_mark = ""

    caption = (
        f"🃏 КАРТА ДНЯ ВЫБРАНА!\n\n"
        f"{name}\n"
        f"{description}{twisted_mark}\n\n"
        f"💎 Редкость: {selected['rarity']}"
    )

    for uid in get_all_user_ids():
        try:
            await context.bot.send_photo(chat_id=uid, photo=photo, caption=caption)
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
            C_NAME: [MessageHandler(filters.TEXT & ~filters.COMMAND, create_name)],
            C_PHOTO: [MessageHandler(filters.PHOTO, create_photo)],
            C_DESCRIPTION: [MessageHandler(filters.TEXT & ~filters.COMMAND, create_description)],
            C_RARITY: [CallbackQueryHandler(create_rarity_callback, pattern=r"^create_rarity:")],
            C_TWISTED_NAME: [
                CallbackQueryHandler(create_twisted_choice, pattern=r"^create_twisted:"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, create_twisted_name),
            ],
            C_TWISTED_PHOTO: [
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
                CallbackQueryHandler(editcard_available, pattern=r"^editavailable:"),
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
    app.add_handler(CommandHandler("journal", journal_command))
    app.add_handler(MessageHandler(filters.Regex(r"(?i)^журнал$"), journal_command))
    app.add_handler(CallbackQueryHandler(journal_callback, pattern=r"^(js|jc|jr|jb):"))
    app.add_handler(CommandHandler("top", top_command))
    app.add_handler(CommandHandler("givecard", givecard_command))
    app.add_handler(CommandHandler("removetwisted", remove_twisted))
    app.add_handler(CallbackQueryHandler(admin_only_callback, pattern=r"^removetwisted:\d+$"))
    app.add_handler(CallbackQueryHandler(skip_offer_callback, pattern=r"^skip:(yes|no):\d+$"))
    app.add_handler(create_conv)
    app.add_handler(edit_conv)

    app.job_queue.run_daily(
        cotd_job,
        time=time(hour=7, minute=0, tzinfo=MOSCOW_TZ),
        name="card_of_the_day",
    )

    logger.info("PEBBLE CARDS v0.5.0 запущен.")
    app.run_polling()


if __name__ == "__main__":
    main()
