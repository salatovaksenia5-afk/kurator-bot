import os
import re
import json
import random
import calendar
import asyncio
import logging
from html import escape
from datetime import datetime, timedelta, timezone, date

import aiohttp
from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import CommandStart, Command
from aiogram.types import (
    Message, CallbackQuery, BotCommand,
    InlineKeyboardMarkup, InlineKeyboardButton,
    ReplyKeyboardMarkup, KeyboardButton,
    BufferedInputFile, InputMediaDocument,
)

logging.basicConfig(level=logging.INFO)

# ============== КЛЮЧЕВЫЕ НАСТРОЙКИ (как раньше) ==============
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
if not BOT_TOKEN:
    raise RuntimeError("Нет BOT_TOKEN. Добавь переменную окружения BOT_TOKEN на Render.")

ADMIN_ID = int(os.getenv("ADMIN_ID", "0") or "0")  # твой телеграм ID
PORT = int(os.getenv("PORT", "10000"))

# ============== НОВЫЕ НАСТРОЙКИ ==============
PARTNER_ID = int(os.getenv("PARTNER_ID", "819654039") or "0")  # ID парня
BRITE_TOKEN = os.getenv("BRITE_TOKEN", "").strip()               # токен Brite (только на Render!)
BRITE_URL = "https://britetodo.com/api/v1.php"
BRITE_TZ = "Asia/Yekaterinburg"

TZ = timezone(timedelta(hours=5))  # МСК+2 (Екатеринбург)
MORNING_TIME = os.getenv("MORNING_TIME", "09:00")  # план на день тебе
CAT_TIME = os.getenv("CAT_TIME", "10:00")          # котик парню

CLOSED_TEXT = "Бот больше не работает."
ALLOWED = {i for i in (ADMIN_ID, PARTNER_ID) if i}

bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher()


def now():
    return datetime.now(TZ)


# ============== ДАННЫЕ ==============
# Бесплатный Render стирает файлы при перезапуске, поэтому бот ещё хранит
# копию данных у тебя в чате (закреплённый файл bot_data.json) и восстанавливает её сам.
DATA_DIR = "data"
STATE_FILE = os.path.join(DATA_DIR, "state.json")
os.makedirs(DATA_DIR, exist_ok=True)
BACKUP_NAME = "bot_data.json"
BACKUP_CAPTION = "💾 Данные бота (список, напоминания, дедлайны). Не открепляй, пожалуйста 🙂"


def _empty_state():
    return {"shopping": [], "reminders": [], "deadlines": [], "dishes": [], "dates": [],
            "sent": {}, "next_id": 1, "backup_msg_id": None}


STATE = _empty_state()
DIRTY = False          # есть несохранённые в Telegram изменения
AWAIT = {}             # что бот ждёт от пользователя: list / rem / dl


def _write_local():
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(STATE, f, ensure_ascii=False, indent=1)
    os.replace(tmp, STATE_FILE)


def save_state():
    global DIRTY
    _write_local()
    DIRTY = True


def new_id():
    i = STATE["next_id"]
    STATE["next_id"] = i + 1
    return i


async def backup_to_telegram():
    if not ADMIN_ID:
        return
    data = json.dumps(STATE, ensure_ascii=False, indent=1).encode("utf-8")
    doc = BufferedInputFile(data, filename=BACKUP_NAME)
    msg_id = STATE.get("backup_msg_id")
    if msg_id:
        try:
            await bot.edit_message_media(
                chat_id=ADMIN_ID, message_id=msg_id,
                media=InputMediaDocument(media=doc, caption=BACKUP_CAPTION),
            )
            return
        except Exception as e:
            if "not modified" in str(e):
                return
            print("backup edit err:", e)
    m = await bot.send_document(ADMIN_ID, doc, caption=BACKUP_CAPTION, disable_notification=True)
    try:
        await bot.pin_chat_message(ADMIN_ID, m.message_id, disable_notification=True)
    except Exception as e:
        print("pin err:", e)
    STATE["backup_msg_id"] = m.message_id
    _write_local()


async def restore_state():
    global STATE
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            STATE = {**_empty_state(), **json.load(f)}
            print("Данные загружены из файла")
            return
    except Exception:
        pass
    if not ADMIN_ID:
        return
    try:
        chat = await bot.get_chat(ADMIN_ID)
        pm = chat.pinned_message
        if pm and pm.document and pm.document.file_name == BACKUP_NAME:
            buf = await bot.download(pm.document.file_id)
            STATE = {**_empty_state(), **json.loads(buf.read().decode("utf-8"))}
            STATE["backup_msg_id"] = pm.message_id
            _write_local()
            print("Данные восстановлены из Telegram")
    except Exception as e:
        print("restore err:", e)


# ============== BRITE ==============
async def brite(method, action, params=None, body=None):
    if not BRITE_TOKEN:
        raise RuntimeError("нет BRITE_TOKEN")
    q = {"action": action, **(params or {})}
    headers = {"Authorization": f"Bearer {BRITE_TOKEN}"}
    timeout = aiohttp.ClientTimeout(total=15)
    async with aiohttp.ClientSession(timeout=timeout) as s:
        async with s.request(method, BRITE_URL, params=q, json=body, headers=headers) as r:
            j = await r.json(content_type=None)
            if r.status >= 400 or (isinstance(j, dict) and "error" in j):
                raise RuntimeError(f"Brite {r.status}: {j}")
            return j


def _entries(j):
    """Ищет в ответе Brite первый список записей, где бы он ни лежал."""
    queue = [j]
    while queue:
        x = queue.pop(0)
        if isinstance(x, list):
            if x and all(isinstance(i, dict) for i in x):
                return x
            queue.extend(x)
        elif isinstance(x, dict):
            queue.extend(x.values())
    return []


def _title(e):
    for k in ("title", "tm_title", "name", "text"):
        if e.get(k):
            return str(e[k])
    return "Без названия"


def _time(e):
    for k in ("time", "tm_time", "start", "tm_date_start", "date", "tm_date"):
        m = re.search(r"\b(\d{1,2}:\d{2})", str(e.get(k) or ""))
        if m and m.group(1) != "00:00":
            return m.group(1).zfill(5)
    return ""


def _date(e):
    for k in ("date", "tm_date", "date_start", "tm_date_start", "start"):
        m = re.match(r"(\d{4}-\d{2}-\d{2})", str(e.get(k) or ""))
        if m:
            return m.group(1)
    return None


def _line(e, with_date=False):
    done = str(e.get("status", "")) == "completed"
    t = _time(e)
    d = ""
    if with_date and _date(e):
        d = fmt_date(date.fromisoformat(_date(e))) + " "
    return f"{'✅' if done else '▫️'} {d}{t + ' ' if t else ''}{escape(_title(e))}"


async def brite_today_lines():
    """Берёт задачи и события из Brite и сама раскладывает их по датам
    (запрос 'today' у Brite бывает пустым, даже когда задачи есть)."""
    today = now().date()
    items, seen = [], set()
    for action, params in (("today", {"tz": BRITE_TZ}), ("tasks", None), ("events", None)):
        try:
            for e in _entries(await brite("GET", action, params)):
                key = e.get("id") or json.dumps(e, sort_keys=True, ensure_ascii=False)
                if key not in seen:
                    seen.add(key)
                    items.append(e)
        except Exception as ex:
            print(f"brite {action} err:", ex)

    todays, overdue, upcoming, nodate = [], [], [], 0
    for e in items:
        status = str(e.get("status", "active"))
        if status == "removed":
            continue
        d = _date(e)
        if not d:
            if status != "completed":
                nodate += 1
            continue
        dd = date.fromisoformat(d)
        if dd == today:
            todays.append(e)
        elif status == "completed":
            continue
        elif dd < today:
            overdue.append(e)
        elif dd <= today + timedelta(days=7):
            upcoming.append(e)

    by_time = lambda e: (_date(e) or "", _time(e) or "99:99")
    lines = []
    if todays:
        lines += [_line(e) for e in sorted(todays, key=by_time)]
    else:
        lines.append("На сегодня задач нет 🌿")
    if overdue:
        lines += ["", "⚠️ <b>Просрочено:</b>"] + [_line(e, True) for e in sorted(overdue, key=by_time)[:10]]
    if upcoming:
        lines += ["", "🔜 <b>Ближайшие 7 дней:</b>"] + [_line(e, True) for e in sorted(upcoming, key=by_time)[:7]]
    if nodate:
        lines += ["", f"📝 Задач без даты: {nodate}"]
    return lines


async def brite_add_task(title, d: date):
    await brite("POST", "entries", body={"type": "task", "title": title, "date": d.isoformat()})


# ============== РАЗБОР ДАТ ==============
DATE_RE = r"(?:(сегодня|завтра|послезавтра)|(\d{1,2})\.(\d{1,2})(?:\.(\d{2,4}))?)"
WORD_DAYS = {"сегодня": 0, "завтра": 1, "послезавтра": 2}


def _resolve_date(word, dd, mm, yy, today: date):
    if word:
        return today + timedelta(days=WORD_DAYS[word.lower()]), True
    if not dd:
        return today, False
    year = int(yy) + (2000 if yy and len(yy) == 2 else 0) if yy else today.year
    d = date(year, int(mm), int(dd))
    if not yy and d < today:
        d = date(year + 1, int(mm), int(dd))
    return d, True


def parse_reminder(text, cur: datetime):
    """'10:00 текст', 'завтра 10:00 текст', '05.12 18:30 текст'"""
    m = re.match(rf"^\s*(?:{DATE_RE}\s+)?(\d{{1,2}}):(\d{{2}})\s+(.+)$", text, re.I | re.S)
    if not m:
        return None
    word, dd, mm, yy, hh, mi, body = m.groups()
    try:
        d, explicit = _resolve_date(word, dd, mm, yy, cur.date())
        at = datetime(d.year, d.month, d.day, int(hh), int(mi), tzinfo=TZ)
    except ValueError:
        return None
    if at <= cur:
        if explicit:
            return "past"
        at += timedelta(days=1)
    return at, body.strip()


def parse_deadline(text, today: date):
    """'15.12 сдать курсовую', 'завтра отчёт'"""
    m = re.match(rf"^\s*{DATE_RE}\s+(.+)$", text, re.I | re.S)
    if not m:
        return None
    word, dd, mm, yy, body = m.groups()
    try:
        d, _ = _resolve_date(word, dd, mm, yy, today)
    except ValueError:
        return None
    return d, body.strip()


def fmt_date(d: date):
    return d.strftime("%d.%m")


# ---- Повторяющиеся напоминания ----
WEEKDAYS = {"понедельник": 0, "вторник": 1, "сред": 2, "четверг": 3, "пятниц": 4, "суббот": 5, "воскресень": 6}
WEEKDAY_PLURAL = ["по понедельникам", "по вторникам", "по средам", "по четвергам",
                  "по пятницам", "по субботам", "по воскресеньям"]


def _weekday(word):
    for k, v in WEEKDAYS.items():
        if word.startswith(k):
            return v
    return None


def _month_day(year, month, day):
    return min(day, calendar.monthrange(year, month)[1])


def next_repeat(rep, hhmm, after: datetime):
    """Следующее время срабатывания повторяющегося напоминания (строго после after)."""
    hh, mi = map(int, hhmm.split(":"))
    start = after.date()
    for i in range(0, 400):
        day = start + timedelta(days=i)
        cand = datetime(day.year, day.month, day.day, hh, mi, tzinfo=TZ)
        if cand <= after:
            continue
        k = rep["kind"]
        if (k == "daily"
                or (k == "weekdays" and day.weekday() < 5)
                or (k == "weekly" and day.weekday() == rep["wd"])
                or (k == "monthly" and day.day == _month_day(day.year, day.month, rep["day"]))):
            return cand
    return None


def repeat_label(rep):
    k = rep["kind"]
    if k == "daily":
        return "каждый день"
    if k == "weekdays":
        return "по будням"
    if k == "weekly":
        return WEEKDAY_PLURAL[rep["wd"]]
    return f"каждое {rep['day']} число"


def parse_repeat(text, cur: datetime):
    """'каждый день 9:00 …', 'по будням 8:00 …', 'каждый понедельник 9:00 …',
    'каждую среду 19:00 …', 'каждое 1 число 10:00 …', 'каждый месяц 15 числа 12:00 …'"""
    m = re.match(
        r"^\s*(?:(ежедневно|каждый\s+день)|(по\s+будням)|кажд\w*\s+([а-яё]+)|"
        r"кажд\w*\s+(?:месяц\s+)?(\d{1,2})(?:-?(?:го|е|ое))?\s+числ\w*)"
        r"\s+(\d{1,2}):(\d{2})\s+(.+)$",
        text, re.I | re.S,
    )
    if not m:
        return None
    daily, weekdays, wd_word, mday, hh, mi, body = m.groups()
    if daily:
        rep = {"kind": "daily"}
    elif weekdays:
        rep = {"kind": "weekdays"}
    elif wd_word:
        wd = _weekday(wd_word.lower())
        if wd is None:
            return None
        rep = {"kind": "weekly", "wd": wd}
    else:
        day = int(mday)
        if not 1 <= day <= 31:
            return None
        rep = {"kind": "monthly", "day": day}
    if not (0 <= int(hh) <= 23 and 0 <= int(mi) <= 59):
        return None
    hhmm = f"{int(hh):02d}:{mi}"
    return rep, hhmm, next_repeat(rep, hhmm, cur), body.strip()


# ---- Важные даты (каждый год) ----
def parse_important(text):
    """'15.03 День рождения мамы' или '15.03.1970 День рождения мамы'"""
    m = re.match(r"^\s*(\d{1,2})\.(\d{1,2})(?:\.(\d{4}))?\s+(.+)$", text, re.S)
    if not m:
        return None
    dd, mm, yy, body = m.groups()
    try:
        date(2000, int(mm), int(dd))  # 2000 — високосный, 29.02 тоже можно
    except ValueError:
        return None
    return int(dd), int(mm), (int(yy) if yy else None), body.strip()


def next_occurrence(dd, mm, today: date):
    for y in (today.year, today.year + 1):
        try:
            d = date(y, mm, dd)
        except ValueError:      # 29.02 в невисокосный год
            d = date(y, 2, 28)
        if d >= today:
            return d
    return None


# ============== КЛАВИАТУРЫ ==============
BTN_LIST = "🛒 Список"
BTN_REM = "⏰ Напоминание"
BTN_DL = "📅 Дедлайны"
BTN_TODAY = "🗓 Сегодня"
BTN_COOK = "🍳 Что приготовить"
BTN_DATES = "🎂 Важные даты"


def kb_main(uid):
    rows = [
        [KeyboardButton(text=BTN_LIST), KeyboardButton(text=BTN_REM)],
        [KeyboardButton(text=BTN_COOK), KeyboardButton(text=BTN_DATES)],
    ]
    if uid == ADMIN_ID:
        rows.append([KeyboardButton(text=BTN_DL), KeyboardButton(text=BTN_TODAY)])
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True)


def list_view():
    items = STATE["shopping"]
    if items:
        body = "\n".join(f"• {escape(i['text'])}" for i in items)
    else:
        body = "Пусто ✨"
    rows = [[InlineKeyboardButton(text=f"✅ {i['text'][:40]}", callback_data=f"done:{i['id']}")] for i in items]
    rows.append([InlineKeyboardButton(text="➕ Добавить", callback_data="list:add")])
    if items:
        rows.append([InlineKeyboardButton(text="🧹 Очистить всё", callback_data="list:clear")])
    return f"🛒 <b>Общий список</b>\n\n{body}", InlineKeyboardMarkup(inline_keyboard=rows)


def reminders_view(uid):
    mine = sorted((r for r in STATE["reminders"] if r["chat_id"] == uid), key=lambda r: r["at"])
    text = (
        "⏰ <b>Напоминание</b>\n\nНапиши, когда и о чём напомнить:\n"
        "<code>18:30 позвонить маме</code>\n"
        "<code>завтра 10:00 записаться к врачу</code>\n"
        "<code>12.12 09:00 оплатить интернет</code>\n\n"
        "🔁 <b>Повторяющиеся:</b>\n"
        "<code>каждый день 22:00 выпить витамины</code>\n"
        "<code>по будням 8:00 зарядка</code>\n"
        "<code>каждый понедельник 9:00 план на неделю</code>\n"
        "<code>каждое 1 число 10:00 оплатить интернет</code>"
    )
    rows = []
    if mine:
        text += "\n\n<b>Уже запланировано:</b>"
        for r in mine:
            if r.get("repeat"):
                when = f"🔁 {repeat_label(r['repeat'])} {r['time']}"
            else:
                when = datetime.fromisoformat(r["at"]).strftime("%d.%m %H:%M")
            text += f"\n• {when} — {escape(r['text'])}"
            rows.append([InlineKeyboardButton(text=f"❌ {when} {r['text'][:25]}",
                                              callback_data=f"rem:del:{r['id']}")])
    return text, InlineKeyboardMarkup(inline_keyboard=rows) if rows else None


def deadlines_view():
    dls = sorted(STATE["deadlines"], key=lambda d: d["date"])
    text = (
        "📅 <b>Дедлайны</b>\n\nЧтобы добавить, напиши дату и что сдать:\n"
        "<code>15.12 сдать курсовую</code>\n"
        "Я добавлю задачу в Brite и напомню за день и в сам день."
    )
    rows = []
    if dls:
        text += "\n\n<b>Ближайшие:</b>"
        for d in dls:
            dd = date.fromisoformat(d["date"])
            text += f"\n• {fmt_date(dd)} — {escape(d['text'])}"
            rows.append([InlineKeyboardButton(text=f"❌ {fmt_date(dd)} {d['text'][:25]}",
                                              callback_data=f"dl:del:{d['id']}")])
    return text, InlineKeyboardMarkup(inline_keyboard=rows) if rows else None


LAST_DISH = {"id": None}


def cook_view():
    dishes = STATE["dishes"]
    add_btn = InlineKeyboardButton(text="➕ Добавить блюда", callback_data="cook:add")
    if not dishes:
        text = ("🍳 <b>Что приготовить</b>\n\nПока нет ни одного блюда. "
                "Добавь ваши любимые, и я буду подсказывать, когда не можете выбрать 😋")
        return text, InlineKeyboardMarkup(inline_keyboard=[[add_btn]])
    pool = [d for d in dishes if d["id"] != LAST_DISH["id"]] or dishes
    d = random.choice(pool)
    LAST_DISH["id"] = d["id"]
    text = f"🍳 Как насчёт…\n\n<b>{escape(d['text'])}</b>?"
    rows = [
        [InlineKeyboardButton(text="🎲 Другой вариант", callback_data="cook:next")],
        [add_btn, InlineKeyboardButton(text="📋 Все блюда", callback_data="cook:all")],
    ]
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


def cook_all_view():
    dishes = STATE["dishes"]
    text = f"📋 <b>Все блюда ({len(dishes)})</b>\n\n" + "\n".join(f"• {escape(d['text'])}" for d in dishes)
    rows = [[InlineKeyboardButton(text=f"❌ {d['text'][:40]}", callback_data=f"cook:del:{d['id']}")]
            for d in dishes]
    rows.append([InlineKeyboardButton(text="🎲 Выбрать случайное", callback_data="cook:next")])
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


def dates_view(uid):
    today = now().date()
    mine = [d for d in STATE["dates"] if d["owner"] == uid]
    mine.sort(key=lambda d: next_occurrence(d["day"], d["month"], today))
    text = (
        "🎂 <b>Важные даты</b>\n\nНапиши дату и что за событие:\n"
        "<code>15.03 День рождения мамы</code>\n"
        "<code>20.07.2024 Наша годовщина</code> (с годом я посчитаю, сколько лет)\n\n"
        "Напомню за неделю, за день и в сам день утром."
    )
    rows = []
    if mine:
        text += "\n\n<b>Ближайшие:</b>"
        for d in mine:
            nxt = next_occurrence(d["day"], d["month"], today)
            days = (nxt - today).days
            left = "сегодня 🎉" if days == 0 else f"через {days} дн."
            years = f", {nxt.year - d['year']} лет" if d.get("year") else ""
            text += f"\n• {fmt_date(nxt)} — {escape(d['text'])}{years} ({left})"
            rows.append([InlineKeyboardButton(text=f"❌ {fmt_date(nxt)} {d['text'][:25]}",
                                              callback_data=f"date:del:{d['id']}")])
    return text, InlineKeyboardMarkup(inline_keyboard=rows) if rows else None


def dates_digest(uid, today: date):
    """Сообщение о важных датах на сегодня / завтра / через неделю (или None)."""
    lines = []
    for d in STATE["dates"]:
        if d["owner"] != uid:
            continue
        nxt = next_occurrence(d["day"], d["month"], today)
        days = (nxt - today).days
        years = f" ({nxt.year - d['year']} лет)" if d.get("year") else ""
        name = escape(d["text"]) + years
        if days == 0:
            lines.append(f"🎉 <b>Сегодня:</b> {name}")
        elif days == 1:
            lines.append(f"⏳ <b>Завтра:</b> {name}")
        elif days == 7:
            lines.append(f"📆 <b>Через неделю ({fmt_date(nxt)}):</b> {name}")
    if not lines:
        return None
    return "🎂 <b>Важные даты</b>\n\n" + "\n".join(lines)


async def today_text(header):
    lines = [header, ""]
    if BRITE_TOKEN:
        try:
            items = await brite_today_lines()
            lines += items or ["В Brite на сегодня пусто 🌿"]
        except Exception as e:
            print("brite today err:", e)
            lines.append("⚠️ Не получилось загрузить план из Brite")
    today = now().date()
    soon = [d for d in STATE["deadlines"] if date.fromisoformat(d["date"]) <= today + timedelta(days=1)]
    if soon:
        lines += ["", "📅 <b>Дедлайны:</b>"]
        for d in sorted(soon, key=lambda d: d["date"]):
            when = "сегодня" if date.fromisoformat(d["date"]) == today else "завтра"
            lines.append(f"❗ {when}: {escape(d['text'])}")
    if STATE["shopping"]:
        lines += ["", f"🛒 В списке покупок: {len(STATE['shopping'])}"]
    return "\n".join(lines)


# ============== МИЛОЕ ДЛЯ ПАРНЯ ==============
CUTE = [
    "Доброе утро! Это тебе 💛",
    "Хорошего дня, ты лучший 🫶",
    "Котик дня, чтобы утро было мягче ☀️",
    "Просто напоминаю, что о тебе думают 💌",
    "Улыбнись, у тебя всё получится ✨",
    "Обнимашки на весь день 🤗",
    "Заряд милоты доставлен 📦",
    "Пусть сегодня всё будет легко 🍀",
    "Ты молодец. Даже если сегодня понедельник 😌",
    "Не забудь поесть и попить водички 💧",
    "Маленький пушистый привет 🐾",
    "Хорошего настроения тебе в подарок 🎁",
]

ANIMAL_SOURCES = [
    ("https://api.thecatapi.com/v1/images/search", lambda j: j[0]["url"]),
    ("https://dog.ceo/api/breeds/image/random", lambda j: j["message"]),
]


async def send_cute(chat_id):
    caption = random.choice(CUTE)
    sources = ANIMAL_SOURCES[:]
    sources = [sources[0], sources[0], sources[1]]  # котики чаще собачек
    random.shuffle(sources)
    timeout = aiohttp.ClientTimeout(total=10)
    for url, pick in sources:
        try:
            async with aiohttp.ClientSession(timeout=timeout) as s:
                async with s.get(url) as r:
                    img = pick(await r.json(content_type=None))
            await bot.send_photo(chat_id, img, caption=caption)
            return
        except Exception as e:
            print("cute err:", e)
    await bot.send_message(chat_id, caption + " 🐱")


# ============== ОБРАБОТЧИКИ (только для вас двоих) ==============
allowed = F.from_user.id.in_(ALLOWED)


@dp.message(CommandStart(), allowed)
async def start(message: Message):
    AWAIT.pop(message.from_user.id, None)
    who = "Привет! 💛" if message.from_user.id == ADMIN_ID else "Привет! Тебе тут будут приходить котики каждое утро 🐱"
    await message.answer(f"{who}\nВыбирай кнопку внизу 👇", reply_markup=kb_main(message.from_user.id))


@dp.message(Command("cat"), allowed)
async def cat_now(message: Message):
    await send_cute(message.chat.id)


@dp.message(Command("brite"), F.from_user.id == ADMIN_ID)
async def brite_debug(message: Message):
    """Показывает, что именно присылает Brite (для настройки)."""
    for action, params in (("today", {"tz": BRITE_TZ}), ("tasks", None)):
        try:
            raw = json.dumps(await brite("GET", action, params), ensure_ascii=False, indent=1)
        except Exception as e:
            raw = f"Ошибка: {e}"
        await message.answer(f"<b>{action}</b>:\n<pre>{escape(raw[:3500])}</pre>")


@dp.message(F.text == BTN_LIST, allowed)
async def show_list(message: Message):
    AWAIT.pop(message.from_user.id, None)
    text, kb = list_view()
    await message.answer(text, reply_markup=kb)


@dp.message(F.text == BTN_REM, allowed)
async def show_rem(message: Message):
    AWAIT[message.from_user.id] = "rem"
    text, kb = reminders_view(message.from_user.id)
    await message.answer(text, reply_markup=kb)


@dp.message(F.text == BTN_DL, F.from_user.id == ADMIN_ID)
async def show_dl(message: Message):
    AWAIT[message.from_user.id] = "dl"
    text, kb = deadlines_view()
    await message.answer(text, reply_markup=kb)


@dp.message(F.text == BTN_TODAY, F.from_user.id == ADMIN_ID)
async def show_today(message: Message):
    AWAIT.pop(message.from_user.id, None)
    await message.answer(await today_text("🗓 <b>Сегодня</b>"))


@dp.message(F.text == BTN_COOK, allowed)
async def show_cook(message: Message):
    AWAIT.pop(message.from_user.id, None)
    text, kb = cook_view()
    await message.answer(text, reply_markup=kb)


@dp.message(F.text == BTN_DATES, allowed)
async def show_dates(message: Message):
    AWAIT[message.from_user.id] = "date"
    text, kb = dates_view(message.from_user.id)
    await message.answer(text, reply_markup=kb)


@dp.callback_query(F.data == "cook:next", allowed)
async def cb_cook_next(cb: CallbackQuery):
    await cb.answer()
    text, kb = cook_view()
    try:
        await cb.message.edit_text(text, reply_markup=kb)
    except Exception:
        pass


@dp.callback_query(F.data == "cook:all", allowed)
async def cb_cook_all(cb: CallbackQuery):
    await cb.answer()
    text, kb = cook_all_view()
    try:
        await cb.message.edit_text(text, reply_markup=kb)
    except Exception:
        pass


@dp.callback_query(F.data == "cook:add", allowed)
async def cb_cook_add(cb: CallbackQuery):
    AWAIT[cb.from_user.id] = "cook"
    await cb.answer()
    await cb.message.answer("Напиши блюда, каждое с новой строки 🍝\nНапример:\nПаста карбонара\nПлов\nСырники")


@dp.callback_query(F.data.startswith("cook:del:"), allowed)
async def cb_cook_del(cb: CallbackQuery):
    did = int(cb.data.split(":")[2])
    STATE["dishes"] = [d for d in STATE["dishes"] if d["id"] != did]
    save_state()
    await cb.answer("Убрала")
    text, kb = cook_all_view() if STATE["dishes"] else cook_view()
    try:
        await cb.message.edit_text(text, reply_markup=kb)
    except Exception:
        pass


@dp.callback_query(F.data.startswith("date:del:"), allowed)
async def cb_date_del(cb: CallbackQuery):
    did = int(cb.data.split(":")[2])
    STATE["dates"] = [d for d in STATE["dates"] if not (d["id"] == did and d["owner"] == cb.from_user.id)]
    save_state()
    await cb.answer("Дата удалена")
    text, kb = dates_view(cb.from_user.id)
    try:
        await cb.message.edit_text(text, reply_markup=kb)
    except Exception:
        pass


@dp.callback_query(F.data == "list:add", allowed)
async def cb_list_add(cb: CallbackQuery):
    AWAIT[cb.from_user.id] = "list"
    await cb.answer()
    await cb.message.answer("Напиши, что добавить. Можно несколько пунктов, каждый с новой строки 📝")


@dp.callback_query(F.data == "list:clear", allowed)
async def cb_list_clear(cb: CallbackQuery):
    STATE["shopping"] = []
    save_state()
    await cb.answer("Список очищен 🧹")
    text, kb = list_view()
    try:
        await cb.message.edit_text(text, reply_markup=kb)
    except Exception:
        pass


@dp.callback_query(F.data.startswith("done:"), allowed)
async def cb_done(cb: CallbackQuery):
    iid = int(cb.data.split(":")[1])
    STATE["shopping"] = [i for i in STATE["shopping"] if i["id"] != iid]
    save_state()
    await cb.answer("Готово ✅")
    text, kb = list_view()
    try:
        await cb.message.edit_text(text, reply_markup=kb)
    except Exception:
        pass


@dp.callback_query(F.data.startswith("rem:del:"), allowed)
async def cb_rem_del(cb: CallbackQuery):
    rid = int(cb.data.split(":")[2])
    STATE["reminders"] = [r for r in STATE["reminders"] if r["id"] != rid]
    save_state()
    await cb.answer("Напоминание удалено")
    text, kb = reminders_view(cb.from_user.id)
    try:
        await cb.message.edit_text(text, reply_markup=kb)
    except Exception:
        pass


@dp.callback_query(F.data.startswith("dl:del:"), F.from_user.id == ADMIN_ID)
async def cb_dl_del(cb: CallbackQuery):
    did = int(cb.data.split(":")[2])
    STATE["deadlines"] = [d for d in STATE["deadlines"] if d["id"] != did]
    save_state()
    await cb.answer("Дедлайн удалён (в Brite задача остаётся)")
    text, kb = deadlines_view()
    try:
        await cb.message.edit_text(text, reply_markup=kb)
    except Exception:
        pass


@dp.message(F.text & ~F.text.startswith("/"), allowed)
async def handle_text(message: Message):
    uid = message.from_user.id
    text = message.text.strip()
    mode = AWAIT.get(uid)

    if mode == "list":
        AWAIT.pop(uid, None)
        new = [t.strip(" -•\t") for t in text.split("\n") if t.strip(" -•\t")]
        for t in new:
            STATE["shopping"].append({"id": new_id(), "text": t})
        save_state()
        await message.answer(f"Добавлено: {len(new)} ✅")
        t, kb = list_view()
        await message.answer(t, reply_markup=kb)
        # сообщаем второму человеку
        other = PARTNER_ID if uid == ADMIN_ID else ADMIN_ID
        if other:
            name = escape(message.from_user.first_name or "")
            try:
                await bot.send_message(other, f"🛒 {name} добавил(а) в список: {escape(', '.join(new))}",
                                       disable_notification=True)
            except Exception:
                pass
        return

    if mode == "cook":
        AWAIT.pop(uid, None)
        new = [t.strip(" -•\t") for t in text.split("\n") if t.strip(" -•\t")]
        for t in new:
            STATE["dishes"].append({"id": new_id(), "text": t})
        save_state()
        await message.answer(f"Добавила блюд: {len(new)} 😋")
        t, kb = cook_view()
        await message.answer(t, reply_markup=kb)
        return

    if mode == "date":
        res = parse_important(text)
        if res is None:
            await message.answer("Не поняла 🙈 Пример: <code>15.03 День рождения мамы</code>")
            return
        AWAIT.pop(uid, None)
        dd, mm, yy, body = res
        STATE["dates"].append({"id": new_id(), "owner": uid, "day": dd, "month": mm, "year": yy, "text": body})
        save_state()
        nxt = next_occurrence(dd, mm, now().date())
        await message.answer(f"Запомнила: {fmt_date(nxt)} — «{escape(body)}» 🎂\n"
                             f"Напомню за неделю, за день и в сам день.")
        return

    if mode == "rem":
        rep = parse_repeat(text, now())
        if rep:
            AWAIT.pop(uid, None)
            rule, hhmm, at, body = rep
            STATE["reminders"].append({"id": new_id(), "chat_id": uid, "at": at.isoformat(),
                                       "text": body, "repeat": rule, "time": hhmm})
            save_state()
            await message.answer(f"Хорошо! Буду напоминать {repeat_label(rule)} в {hhmm} 🔁\n"
                                 f"«{escape(body)}»\nПервый раз: {at.strftime('%d.%m')}")
            return
        res = parse_reminder(text, now())
        if res is None:
            await message.answer("Не поняла 🙈 Пример: <code>завтра 10:00 позвонить маме</code>")
            return
        if res == "past":
            await message.answer("Это время уже прошло 🙂 Напиши другое.")
            return
        AWAIT.pop(uid, None)
        at, body = res
        STATE["reminders"].append({"id": new_id(), "chat_id": uid, "at": at.isoformat(), "text": body})
        save_state()
        await message.answer(f"Хорошо! Напомню {at.strftime('%d.%m в %H:%M')} ⏰\n«{escape(body)}»")
        return

    if mode == "dl" and uid == ADMIN_ID:
        res = parse_deadline(text, now().date())
        if res is None:
            await message.answer("Не поняла 🙈 Пример: <code>15.12 сдать курсовую</code>")
            return
        AWAIT.pop(uid, None)
        d, body = res
        STATE["deadlines"].append({"id": new_id(), "date": d.isoformat(), "text": body})
        save_state()
        note = ""
        if BRITE_TOKEN:
            try:
                await brite_add_task(f"📅 {body}", d)
                note = "\nИ добавила задачу в Brite ✅"
            except Exception as e:
                print("brite add err:", e)
                note = "\n⚠️ В Brite добавить не получилось, но я всё равно напомню"
        await message.answer(f"Дедлайн {fmt_date(d)}: «{escape(body)}» сохранён 📅{note}")
        return

    await message.answer("Выбери кнопку внизу 👇", reply_markup=kb_main(uid))


# ============== ВСЕ ОСТАЛЬНЫЕ ==============
@dp.message(~allowed)
async def others_message(message: Message):
    await message.answer(CLOSED_TEXT)


@dp.callback_query(~allowed)
async def others_callback(cb: CallbackQuery):
    await cb.answer(CLOSED_TEXT, show_alert=True)
    try:
        await cb.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass


# ============== РАСПИСАНИЕ (котик, утренний план, напоминания) ==============
def _due_daily(key, hhmm, cur):
    """Пора ли отправить ежедневное сообщение (в течение 3 часов после нужного времени)."""
    today = cur.date().isoformat()
    if STATE["sent"].get(key) == today:
        return False
    h, m = map(int, hhmm.split(":"))
    start = cur.replace(hour=h, minute=m, second=0, microsecond=0)
    return start <= cur < start + timedelta(hours=3)


async def scheduler():
    global DIRTY
    while True:
        try:
            cur = now()
            today = cur.date()

            # Напоминания
            due = [r for r in STATE["reminders"] if datetime.fromisoformat(r["at"]) <= cur]
            for r in due:
                icon = "🔁" if r.get("repeat") else "⏰"
                try:
                    await bot.send_message(r["chat_id"], f"{icon} <b>Напоминание:</b>\n{escape(r['text'])}")
                except Exception as e:
                    print("reminder err:", e)
                nxt = next_repeat(r["repeat"], r["time"], cur) if r.get("repeat") else None
                if nxt:
                    r["at"] = nxt.isoformat()
                else:
                    STATE["reminders"].remove(r)
            if due:
                save_state()

            # Важные даты (утром, каждому свои)
            for uid in ALLOWED:
                key = f"dates:{uid}"
                if _due_daily(key, MORNING_TIME, cur):
                    STATE["sent"][key] = today.isoformat()
                    save_state()
                    msg = dates_digest(uid, today)
                    if msg:
                        try:
                            await bot.send_message(uid, msg)
                        except Exception as e:
                            print("dates err:", e)

            # Старые дедлайны убираем
            before = len(STATE["deadlines"])
            STATE["deadlines"] = [d for d in STATE["deadlines"] if date.fromisoformat(d["date"]) >= today]
            if len(STATE["deadlines"]) != before:
                save_state()

            # Утренний план тебе
            if ADMIN_ID and _due_daily("morning", MORNING_TIME, cur):
                STATE["sent"]["morning"] = today.isoformat()
                save_state()
                await bot.send_message(ADMIN_ID, await today_text("☀️ <b>Доброе утро! План на сегодня:</b>"))

            # Котик парню
            if PARTNER_ID and _due_daily("cat", CAT_TIME, cur):
                STATE["sent"]["cat"] = today.isoformat()
                save_state()
                await send_cute(PARTNER_ID)

            # Копия данных в Telegram
            if DIRTY:
                DIRTY = False
                await backup_to_telegram()
        except Exception as e:
            print("scheduler err:", e)
        await asyncio.sleep(20)


# ============== ВЕБ-СЕРВЕР ДЛЯ RENDER (как раньше) ==============
async def handle_root(request):
    return web.Response(text="kurator-bot ok")  # как в старом коде — для Uptime-мониторинга


async def handle_health(request):
    return web.json_response({"status": "ok", "ts": now().isoformat()})


async def start_web_app():
    app = web.Application()
    app.add_routes([
        web.get("/", handle_root),
        web.get("/health", handle_health),
    ])
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()


# ============== MAIN ==============
async def main():
    print("Бот запускается...")
    await start_web_app()  # чтобы Render видел открытый порт
    await restore_state()
    try:
        await bot.set_my_commands([
            BotCommand(command="start", description="Меню"),
            BotCommand(command="cat", description="Котик прямо сейчас"),
        ])
    except Exception as e:
        print("commands err:", e)
    asyncio.create_task(scheduler())
    await dp.start_polling(bot)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Exception:
        import traceback
        print("❌ Ошибка при запуске:")
        traceback.print_exc()

























































































































