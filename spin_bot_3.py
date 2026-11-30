import asyncio
import logging
import os
import secrets
import sqlite3
import time
from datetime import datetime, timedelta, timezone

from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.filters import Command
from aiogram.types import (
    BotCommand,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

# Источник случайности: энтропия ОС (os.urandom), не псевдослучайный Mersenne Twister
rng = secrets.SystemRandom()

BOT_TOKEN = os.getenv("BOT_TOKEN", "PASTE_YOUR_TOKEN_HERE")
# ID админов через запятую, например: export ADMIN_IDS="123456789,987654321"
# Свой ID можно узнать командой /myid
ADMIN_IDS = {int(x) for x in os.getenv("ADMIN_IDS", "").replace(" ", "").split(",") if x}

START_BALANCE = 1000
BONUS_AMOUNT = 500
BET_OPTIONS = [10, 50, 100, 500]
FRAME_DELAY = 0.2   # смена смайликов каждые 0.2 сек
FRAMES = 12         # ~2.4 сек вращения (личка)
FRAMES_GROUP = 5          # в группах Telegram жёстко режет частоту правок,
FRAME_DELAY_GROUP = 0.7   # поэтому там кадров меньше и они реже
TOP_SIZE = 10
TZ_OFFSET = int(os.getenv("TZ_OFFSET", "4"))   # часовой пояс для логов (UTC+4 по умолчанию)

# Магазин: ключ -> (смайлик, название, цена)
SHOP = {
    "bear": ("🧸", "Мишка", 5000),
    "heart": ("❤️", "Сердечко", 5000),
}

RED, BLACK, GREEN = "🔴", "\u26ab", "🟢"
POOL = [RED] * 5 + [BLACK] * 5 + [GREEN]          # 5 + 5 + 1
MULT = {RED: 2, BLACK: 2, GREEN: 5}
NAMES = {"red": RED, "black": BLACK, "green": GREEN}

# ---------- база данных (баланс общий для пользователя во всех чатах) ----------
db = sqlite3.connect(os.getenv("DB_PATH", "spin_bot.db"))  # на Render: /data/spin_bot.db (диск)
db.execute(
    "CREATE TABLE IF NOT EXISTS users ("
    "id INTEGER PRIMARY KEY, balance INTEGER, bet INTEGER)"
)
for col in ("name TEXT", "username TEXT"):   # миграция для старых баз
    try:
        db.execute(f"ALTER TABLE users ADD COLUMN {col}")
    except sqlite3.OperationalError:
        pass
db.commit()


db.execute(
    "CREATE TABLE IF NOT EXISTS logs ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER, uid INTEGER, name TEXT, "
    "action TEXT, details TEXT)"
)
db.execute(
    "CREATE TABLE IF NOT EXISTS inventory ("
    "uid INTEGER, item TEXT, qty INTEGER, PRIMARY KEY (uid, item))"
)
db.commit()


def log_event(uid: int, name, action: str, details: str = ""):
    """Пишем событие в базу (для /logs у владельца) и в консоль Render."""
    db.execute(
        "INSERT INTO logs (ts, uid, name, action, details) VALUES (?,?,?,?,?)",
        (int(time.time()), uid, name, action, details),
    )
    db.commit()
    logging.info("[%s] %s (%s): %s", action, name, uid, details)


def add_item(uid: int, item: str):
    db.execute(
        "INSERT INTO inventory (uid, item, qty) VALUES (?,?,1) "
        "ON CONFLICT(uid, item) DO UPDATE SET qty = qty + 1",
        (uid, item),
    )
    db.commit()


def get_inventory(uid: int):
    return db.execute(
        "SELECT item, qty FROM inventory WHERE uid=? AND qty>0", (uid,)
    ).fetchall()


def get_user(uid: int):
    row = db.execute("SELECT balance, bet FROM users WHERE id=?", (uid,)).fetchone()
    if row is None:
        db.execute("INSERT INTO users (id, balance, bet) VALUES (?,?,?)", (uid, START_BALANCE, 10))
        db.commit()
        return START_BALANCE, 10
    return row


def remember(user) -> None:
    """Запоминаем имя и username (нужны для топа и выдачи по @username)."""
    get_user(user.id)
    db.execute(
        "UPDATE users SET name=?, username=? WHERE id=?",
        (user.full_name, (user.username or "").lower() or None, user.id),
    )
    db.commit()


def set_balance(uid: int, balance: int):
    db.execute("UPDATE users SET balance=? WHERE id=?", (balance, uid))
    db.commit()


def add_balance(uid: int, delta: int) -> int:
    get_user(uid)
    db.execute("UPDATE users SET balance = MAX(balance + ?, 0) WHERE id=?", (delta, uid))
    db.commit()
    return get_user(uid)[0]


def set_bet(uid: int, bet: int):
    db.execute("UPDATE users SET bet=? WHERE id=?", (bet, uid))
    db.commit()


def display_name(uid: int, name, limit: int = 20) -> str:
    return (name or f"id{uid}")[:limit]


# ---------- интерфейс ----------
def menu_text(name: str, balance: int, bet: int) -> str:
    return (
        f"🎰 Вращайте барабан, {name}!\n\n"
        f"💰 Баланс: {balance}\n"
        f"🎯 Ставка: {bet}\n\n"
        "Выберите цвет, чтобы начать:\n"
        "🔴 / ⚫ — x2, 🟢 — x5"
    )


def menu_kb(bet: int, balance: int, owner: int) -> InlineKeyboardMarkup:
    # в callback_data зашит id владельца меню - чужие нажатия в группе игнорируются
    bets = [
        InlineKeyboardButton(
            text=("✅ " if b == bet else "") + str(b), callback_data=f"bet:{b}:{owner}"
        )
        for b in BET_OPTIONS
    ]
    allin = InlineKeyboardButton(
        text=("✅ " if bet == balance else "") + "Ва-банк",
        callback_data=f"bet:all:{owner}",
    )
    colors = [
        InlineKeyboardButton(text="🔴 Красное", callback_data=f"spin:red:{owner}"),
        InlineKeyboardButton(text="⚫ Чёрное", callback_data=f"spin:black:{owner}"),
        InlineKeyboardButton(text="🟢 Зелёное", callback_data=f"spin:green:{owner}"),
    ]
    return InlineKeyboardMarkup(inline_keyboard=[bets, [allin], colors])


def reel_text(strip: list[str], header: str) -> str:
    return f"{header}\n\n{' '.join(strip)}\n{'  ' * (len(strip) // 2)}🔼"


async def safe_edit(msg: Message, text: str, kb=None, final: bool = False) -> bool:
    """False = Telegram включил флуд-лимит и кадр не показан."""
    for _ in range(3 if final else 1):
        try:
            await msg.edit_text(text, reply_markup=kb)
            return True
        except TelegramRetryAfter as e:
            if not final:
                return False           # промежуточный кадр не стоит ожидания
            await asyncio.sleep(min(e.retry_after, 30) + 0.5)
        except TelegramBadRequest:
            return True
    return False


async def check_owner(call: CallbackQuery, owner: int) -> bool:
    if call.from_user.id != owner:
        await call.answer("Это чужое меню. Напишите /spin, чтобы играть самому 🎰", show_alert=True)
        return False
    return True


# ---------- бот ----------
dp = Dispatcher()
spinning_users: set[int] = set()
spinning_chats: set[int] = set()   # один спин за раз в чате (защита от флуд-лимитов группы)


@dp.message.outer_middleware()
async def remember_message_user(handler, event: Message, data):
    if event.from_user and not event.from_user.is_bot:
        remember(event.from_user)
    return await handler(event, data)


@dp.callback_query.outer_middleware()
async def remember_callback_user(handler, event: CallbackQuery, data):
    remember(event.from_user)
    return await handler(event, data)


# ----- игра -----
@dp.message(Command("start"))
@dp.message(Command("spin"))
async def cmd_start(message: Message):
    uid = message.from_user.id
    balance, bet = get_user(uid)
    bet = min(bet, balance) if balance > 0 else bet
    await message.answer(
        menu_text(message.from_user.first_name, balance, bet),
        reply_markup=menu_kb(bet, balance, uid),
    )


@dp.message(Command("balance"))
async def cmd_balance(message: Message):
    balance, _ = get_user(message.from_user.id)
    await message.answer(f"💰 {message.from_user.first_name}, ваш баланс: {balance}")


@dp.message(Command("bonus"))
async def cmd_bonus(message: Message):
    balance, _ = get_user(message.from_user.id)
    if balance >= BET_OPTIONS[0]:
        await message.answer("Бонус доступен, только когда баллы закончились 😉")
        return
    set_balance(message.from_user.id, BONUS_AMOUNT)
    log_event(message.from_user.id, message.from_user.full_name, "bonus", f"+{BONUS_AMOUNT}")
    await message.answer(f"🎁 Вам начислено {BONUS_AMOUNT} баллов! Жмите /spin")


@dp.message(Command("myid"))
async def cmd_myid(message: Message):
    await message.answer(f"Ваш Telegram ID: {message.from_user.id}")


# ----- топ (доступен всем) -----
@dp.message(Command("top"))
async def cmd_top(message: Message):
    rows = db.execute(
        "SELECT id, name, balance FROM users ORDER BY balance DESC, id ASC LIMIT ?",
        (TOP_SIZE,),
    ).fetchall()
    medals = ["🥇", "🥈", "🥉"]
    lines = ["🏆 Топ игроков по балансу\n"]
    for i, (uid, name, balance) in enumerate(rows):
        place = medals[i] if i < 3 else f"{i + 1}."
        lines.append(f"{place} {display_name(uid, name)} — {balance}")

    me = message.from_user.id
    if me not in [r[0] for r in rows]:
        my_balance = get_user(me)[0]
        rank = db.execute(
            "SELECT COUNT(*) FROM users WHERE balance > ?", (my_balance,)
        ).fetchone()[0] + 1
        lines.append(f"\n👤 Вы: {rank} место — {my_balance}")
    await message.answer("\n".join(lines))


# ----- админ-команды -----
def parse_admin_args(message: Message):
    """/give <сумма> (ответом на сообщение) или /give <@username|id> <сумма>.
    Возвращает (target_id, target_name, amount) или строку с ошибкой."""
    args = (message.text or "").split()[1:]
    reply = message.reply_to_message

    if reply and reply.from_user and not reply.from_user.is_bot:
        if len(args) != 1:
            return "Ответьте на сообщение игрока: /give 500"
        target_id, target_name = reply.from_user.id, reply.from_user.full_name
        amount_str = args[0]
    else:
        if len(args) != 2:
            return "Формат: /give @username 500 или /give 123456789 500 (или ответом на сообщение: /give 500)"
        who, amount_str = args
        if who.startswith("@"):
            row = db.execute(
                "SELECT id, name FROM users WHERE username=?", (who[1:].lower(),)
            ).fetchone()
            if row is None:
                return "Игрок с таким username не найден (он должен хотя бы раз написать боту)."
            target_id, target_name = row
        elif who.lstrip("-").isdigit():
            target_id = int(who)
            row = db.execute("SELECT name FROM users WHERE id=?", (target_id,)).fetchone()
            target_name = row[0] if row else None
        else:
            return "Укажите @username или числовой ID."

    if not amount_str.isdigit() or int(amount_str) <= 0:
        return "Сумма должна быть положительным числом."
    return target_id, target_name, int(amount_str)


@dp.message(Command("give"))
async def cmd_give(message: Message):
    if message.from_user.id not in ADMIN_IDS:
        await message.answer("⛔ Команда только для администраторов бота.")
        return
    parsed = parse_admin_args(message)
    if isinstance(parsed, str):
        await message.answer(parsed)
        return
    target_id, target_name, amount = parsed
    new_balance = add_balance(target_id, amount)
    log_event(
        message.from_user.id, message.from_user.full_name, "give",
        f"+{amount} -> {display_name(target_id, target_name)} ({target_id}), баланс {new_balance}",
    )
    await message.answer(
        f"🎁 Админ выдал {amount} фишек игроку {display_name(target_id, target_name)}\n"
        f"💰 Новый баланс: {new_balance}"
    )


@dp.message(Command("take"))
async def cmd_take(message: Message):
    if message.from_user.id not in ADMIN_IDS:
        await message.answer("⛔ Команда только для администраторов бота.")
        return
    parsed = parse_admin_args(message)
    if isinstance(parsed, str):
        await message.answer(parsed.replace("/give", "/take"))
        return
    target_id, target_name, amount = parsed
    new_balance = add_balance(target_id, -amount)
    log_event(
        message.from_user.id, message.from_user.full_name, "take",
        f"-{amount} <- {display_name(target_id, target_name)} ({target_id}), баланс {new_balance}",
    )
    await message.answer(
        f"➖ Админ забрал {amount} фишек у игрока {display_name(target_id, target_name)}\n"
        f"💰 Новый баланс: {new_balance}"
    )


# ----- логи (только владелец/админы) -----
@dp.message(Command("logs"))
async def cmd_logs(message: Message):
    if message.from_user.id not in ADMIN_IDS:
        await message.answer("⛔ Команда только для владельца бота.")
        return

    limit, target = 15, None
    for arg in (message.text or "").split()[1:]:
        if arg.startswith("@"):
            row = db.execute("SELECT id FROM users WHERE username=?", (arg[1:].lower(),)).fetchone()
            if row is None:
                await message.answer("Игрок с таким username не найден.")
                return
            target = row[0]
        elif arg.lstrip("-").isdigit():
            if len(arg) <= 3:
                limit = max(1, min(int(arg), 40))
            else:
                target = int(arg)

    if target is None:
        rows = db.execute(
            "SELECT ts, name, action, details FROM logs ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
    else:
        rows = db.execute(
            "SELECT ts, name, action, details FROM logs WHERE uid=? OR details LIKE ? "
            "ORDER BY id DESC LIMIT ?",
            (target, f"%({target})%", limit),
        ).fetchall()

    if not rows:
        await message.answer("Логов пока нет.")
        return

    tz = timezone(timedelta(hours=TZ_OFFSET))
    lines = [f"📜 Последние события (UTC{TZ_OFFSET:+d}):\n"]
    for ts, name, action, details in rows:
        t = datetime.fromtimestamp(ts, tz).strftime("%d.%m %H:%M:%S")
        lines.append(f"{t} | {(name or '?')[:15]} | {action}\n   {details}")
    text = "\n".join(lines)
    await message.answer(text[:4000])


# ----- магазин и инвентарь -----
def shop_text(balance: int) -> str:
    lots = "\n".join(f"{e} {n} — {price}" for e, n, price in SHOP.values())
    return f"🛒 Магазин\n\n💰 Баланс: {balance}\n\n{lots}\n\nВыберите лот:"


def shop_kb(owner: int) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(text=f"{e} {n} — {price}", callback_data=f"shop:buy:{key}:{owner}")]
        for key, (e, n, price) in SHOP.items()
    ]
    return InlineKeyboardMarkup(inline_keyboard=rows)


@dp.message(Command("shop"))
async def cmd_shop(message: Message):
    uid = message.from_user.id
    balance, _ = get_user(uid)
    await message.answer(shop_text(balance), reply_markup=shop_kb(uid))


@dp.message(Command("inv"))
async def cmd_inv(message: Message):
    items = get_inventory(message.from_user.id)
    if not items:
        await message.answer("🎒 Ваш инвентарь пуст. Загляните в /shop")
        return
    lines = [f"{SHOP[k][0]} {SHOP[k][1]} ×{q}" for k, q in items if k in SHOP]
    await message.answer(f"🎒 Инвентарь {message.from_user.first_name}:\n\n" + "\n".join(lines))


@dp.callback_query(F.data.startswith("shop:"))
async def shop_actions(call: CallbackQuery):
    parts = call.data.split(":")          # shop:<действие>[:<лот>]:<владелец>
    if not await check_owner(call, int(parts[-1])):
        return
    uid = call.from_user.id
    action = parts[1]
    balance, _ = get_user(uid)

    if action == "back":
        await safe_edit(call.message, shop_text(balance), shop_kb(uid), final=True)
        await call.answer()
        return

    key = parts[2]
    if key not in SHOP:
        await call.answer("Лот не найден", show_alert=True)
        return
    emoji, name, price = SHOP[key]

    if action == "buy":     # экран подтверждения
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="✅ Купить", callback_data=f"shop:ok:{key}:{uid}"),
            InlineKeyboardButton(text="❌ Назад", callback_data=f"shop:back:{uid}"),
        ]])
        await safe_edit(
            call.message,
            f"Купить {emoji} {name} за {price}?\n\n💰 Ваш баланс: {balance}",
            kb, final=True,
        )
        await call.answer()
        return

    if action == "ok":      # покупка
        if uid in spinning_users:
            await call.answer("Дождитесь конца вращения барабана ⏳", show_alert=True)
            return
        if balance < price:
            await call.answer(f"Не хватает {price - balance} фишек", show_alert=True)
            return
        new_balance = add_balance(uid, -price)
        add_item(uid, key)
        log_event(uid, call.from_user.full_name, "buy", f"{emoji} {name} за {price}, баланс {new_balance}")
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="🛒 В магазин", callback_data=f"shop:back:{uid}"),
        ]])
        await safe_edit(
            call.message,
            f"✅ Покупка совершена: {emoji} {name}\n💰 Баланс: {new_balance}\n\nИнвентарь: /inv",
            kb, final=True,
        )
        await call.answer("Готово!")


# ----- кнопки игры -----
@dp.callback_query(F.data.startswith("bet:"))
async def choose_bet(call: CallbackQuery):
    _, value, owner = call.data.split(":")
    if not await check_owner(call, int(owner)):
        return
    uid = call.from_user.id
    if uid in spinning_users:
        await call.answer("Барабан крутится...")
        return
    balance, _b = get_user(uid)
    bet = balance if value == "all" else int(value)
    if bet > balance or bet <= 0:
        await call.answer("Недостаточно баллов", show_alert=True)
        return
    set_bet(uid, bet)
    await safe_edit(
        call.message,
        menu_text(call.from_user.first_name, balance, bet),
        menu_kb(bet, balance, uid),
    )
    await call.answer()


@dp.callback_query(F.data.startswith("spin:"))
async def do_spin(call: CallbackQuery):
    _, color, owner = call.data.split(":")
    if not await check_owner(call, int(owner)):
        return

    uid = call.from_user.id
    chat_id = call.message.chat.id
    if uid in spinning_users:
        await call.answer("Барабан уже крутится!")
        return
    if chat_id in spinning_chats:
        await call.answer("В чате уже идёт спин, подождите пару секунд ⏳", show_alert=True)
        return

    balance, bet = get_user(uid)
    if bet > balance:
        await call.answer("Недостаточно баллов для такой ставки", show_alert=True)
        return

    choice = NAMES[color]
    spinning_users.add(uid)
    spinning_chats.add(chat_id)
    await call.answer()

    try:
        # результат из криптографического источника ОС (5/11 красное, 5/11 чёрное, 1/11 зелёное)
        result = rng.choice(POOL)

        in_private = call.message.chat.type == "private"
        frames, delay = (FRAMES, FRAME_DELAY) if in_private else (FRAMES_GROUP, FRAME_DELAY_GROUP)

        # анимация: смайлики меняются местами
        strip = POOL.copy()
        for _ in range(frames):
            rng.shuffle(strip)
            shown = await safe_edit(
                call.message,
                reel_text(strip, f"🎰 {call.from_user.first_name}: ставка {bet} на {choice}"),
            )
            if not shown:      # флуд-лимит: прекращаем анимацию и сразу показываем итог
                break
            await asyncio.sleep(delay)

        # финальный кадр: под стрелкой (центр) - выпавший результат
        rng.shuffle(strip)
        center = len(strip) // 2
        idx = strip.index(result)
        strip[center], strip[idx] = strip[idx], strip[center]

        # баланс меняется только сейчас: если бот перезапустится посреди спина, ставка не пропадёт
        if result == choice:
            prize = bet * MULT[result]
            new_balance = add_balance(uid, prize - bet)
            log_event(uid, call.from_user.full_name, "spin",
                      f"ставка {bet} на {choice} -> {result} WIN +{prize - bet}, баланс {new_balance}")
            outcome = (
                f"✅ {call.from_user.first_name}, победа! Выпало {result}\n"
                f"🏆 Ставка x{MULT[result]}: +{prize} (чистыми +{prize - bet})"
            )
        else:
            new_balance = add_balance(uid, -bet)
            log_event(uid, call.from_user.full_name, "spin",
                      f"ставка {bet} на {choice} -> {result} LOSE -{bet}, баланс {new_balance}")
            outcome = f"❌ Выпало {result}. Ставка {bet} сгорела 🔥"

        next_bet = min(bet, new_balance) if new_balance > 0 else bet
        set_bet(uid, next_bet)

        kb = InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="🔁 Ещё раз", callback_data=f"again:{uid}")]]
        )
        await safe_edit(
            call.message,
            reel_text(strip, outcome) + f"\n\n💰 Баланс: {new_balance}",
            kb,
            final=True,
        )
    finally:
        spinning_users.discard(uid)
        spinning_chats.discard(chat_id)


@dp.callback_query(F.data.startswith("again:"))
async def again(call: CallbackQuery):
    owner = int(call.data.split(":")[1])
    if not await check_owner(call, owner):
        return
    uid = call.from_user.id
    balance, bet = get_user(uid)
    if balance < BET_OPTIONS[0]:
        await safe_edit(call.message, "💸 Баллы закончились! Получите бонус: /bonus")
        await call.answer()
        return
    bet = min(bet, balance)
    set_bet(uid, bet)
    await safe_edit(
        call.message,
        menu_text(call.from_user.first_name, balance, bet),
        menu_kb(bet, balance, uid),
    )
    await call.answer()


async def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    if not ADMIN_IDS:
        print("⚠️ ADMIN_IDS не задан: /give и /take никому не доступны. Узнайте ID через /myid.")
    bot = Bot(BOT_TOKEN)
    await bot.set_my_commands(
        [
            BotCommand(command="spin", description="Крутить барабан"),
            BotCommand(command="balance", description="Мой баланс"),
            BotCommand(command="top", description="Топ по балансу"),
            BotCommand(command="shop", description="Магазин"),
            BotCommand(command="inv", description="Мой инвентарь"),
            BotCommand(command="bonus", description="Бонус, если баллы закончились"),
            BotCommand(command="myid", description="Узнать свой Telegram ID"),
        ]
    )
    # мини-веб-сервер: Render (Web Service) требует открытый порт, UptimeRobot пингует его
    app = web.Application()
    app.add_routes([web.get("/", lambda r: web.Response(text="Spin bot is alive 🎰"))])
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", int(os.getenv("PORT", "10000"))).start()

    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
