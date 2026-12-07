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
            "wishes": [], "countdowns": [], "moods": {},
            "names": {}, "sent": {}, "next_id": 1, "backup_msg_id": None}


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
BTN_BRITE = "✍️ Задача в Brite"
BTN_US = "💛 Для нас"
BTN_PLANS = "🗓 Мои планы"

PARTNER_NAME = os.getenv("PARTNER_NAME", "Миша")


def name_of(uid):
    if uid == PARTNER_ID:
        return PARTNER_NAME
    return STATE.get("names", {}).get(str(uid)) or "твоя девушка"


def other_of(uid):
    return PARTNER_ID if uid == ADMIN_ID else ADMIN_ID


def kb_main(uid):
    rows = [[KeyboardButton(text=BTN_LIST), KeyboardButton(text=BTN_REM)]]
    if uid == ADMIN_ID:
        rows.append([KeyboardButton(text=BTN_US), KeyboardButton(text=BTN_PLANS)])
    else:
        rows.append([KeyboardButton(text=BTN_US)])
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True)


def _btn(text, data):
    return InlineKeyboardButton(text=text, callback_data=data)


def us_menu(uid=None):
    rows = [
        [_btn("💛 Скучаю", "miss:send"), _btn("😏 Го sex", "sex:ask")],
        [_btn("🚗 Еду домой", "menu:eta"), _btn("💭 Настроение", "menu:mood")],
        [_btn("🎁 Вишлисты", "menu:wish"), _btn("⏳ Отсчёты", "menu:count")],
        [_btn("🎲 Рулетка", "menu:roul"), _btn("🎂 Важные даты", "menu:dates")],
        [_btn("🍳 Что приготовить", "menu:cook"), _btn("🐱 Котик", "menu:cat")],
    ]
    text = "💛 <b>Для нас</b>"
    moods = [f"{escape(name_of(u))} {m}" for u in (ADMIN_ID, PARTNER_ID) if u and (m := mood_of(u))]
    if moods:
        text += "\n\n💭 Настроение: " + " · ".join(moods)
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


# ---- Настроение ----
MOODS = {
    "😊": "всё хорошо",
    "🥰": "влюблённое настроение",
    "😌": "спокойно",
    "😴": "устал(а)",
    "🤯": "завал, много дел",
    "😢": "грустно, нужна поддержка",
    "😤": "злюсь, лучше не трогать",
    "🤒": "приболел(а)",
}


def mood_of(uid):
    m = STATE.get("moods", {}).get(str(uid))
    if m and m.get("date") == now().date().isoformat():
        return m["emoji"]
    return None


def mood_view(uid):
    cur = mood_of(uid)
    other = other_of(uid)
    om = mood_of(other)
    text = "💭 <b>Настроение дня</b>\n\n"
    text += f"У тебя: {cur + ' ' + MOODS[cur] if cur else 'не выбрано'}\n"
    text += f"У {escape(name_of(other))}: {om + ' ' + MOODS[om] if om else 'не выбрано'}\n\n"
    text += "Выбери, как ты сегодня. Настроение сбросится само в полночь."
    emojis = list(MOODS)
    rows = [[_btn(e, f"mood:set:{e}") for e in emojis[i:i + 4]] for i in range(0, len(emojis), 4)]
    rows.append([_btn("🧹 Убрать", "mood:clear"), _btn("⬅️ Назад", "menu:us")])
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


# ---- Еду домой ----
ETA_OPTIONS = [10, 20, 30, 45, 60]


def eta_view():
    rows = [[_btn(f"{m} мин" if m < 60 else "1 час", f"eta:{m}") for m in ETA_OPTIONS[:3]],
            [_btn("45 мин", "eta:45"), _btn("1 час", "eta:60")],
            [_btn("🏠 Я дома", "eta:home")],
            [_btn("⬅️ Назад", "menu:us")]]
    return "🚗 <b>Еду домой</b>\n\nЧерез сколько будешь?", InlineKeyboardMarkup(inline_keyboard=rows)


# ---- Рулетка ----
ROULETTE = [
    "Кто моет посуду? 🍽",
    "Кто выбирает, что заказать? 🍕",
    "Кто идёт в магазин? 🛒",
    "Кто выбирает фильм? 🎬",
    "Кто выносит мусор? 🗑",
    "Кто готовит ужин? 👩‍🍳",
]


def roul_view():
    rows = [[_btn(q, f"roul:{i}")] for i, q in enumerate(ROULETTE)]
    rows.append([_btn("✍️ Свой вопрос", "roul:own")])
    rows.append([_btn("⬅️ Назад", "menu:us")])
    return "🎲 <b>Рулетка</b>\n\nСпорный вопрос? Пусть решит кубик 😄", InlineKeyboardMarkup(inline_keyboard=rows)


async def spin_roulette(chat_id, uid, question):
    """Кидает кубик: 1–3 — один, 4–6 — другой. Результат видят оба."""
    first, second = (ADMIN_ID, PARTNER_ID)
    try:
        dice = await bot.send_dice(chat_id, emoji="🎲")
        value = dice.dice.value
        await asyncio.sleep(3.5)  # ждём, пока докрутится анимация
    except Exception:
        value = random.randint(1, 6)
    winner = first if value <= 3 else second
    text = (f"🎲 <b>{escape(question)}</b>\n\n"
            f"Выпало {value} → <b>{escape(name_of(winner))}</b>! 🎉\n"
            f"<i>(1–3 — {escape(name_of(first))}, 4–6 — {escape(name_of(second))})</i>")
    kb = InlineKeyboardMarkup(inline_keyboard=[[_btn("🎲 Ещё раз", "menu:roul")]])
    await bot.send_message(chat_id, text, reply_markup=kb)
    other = other_of(uid)
    if other:
        try:
            await bot.send_message(other, f"{escape(name_of(uid))} крутанул(а) рулетку\n\n{text}")
        except Exception:
            pass


def plans_menu():
    rows = [
        [_btn("🗓 Сегодня", "menu:today")],
        [_btn("📅 Дедлайны", "menu:dl"), _btn("✍️ Задача в Brite", "menu:brite")],
    ]
    return "🗓 <b>Мои планы</b>", InlineKeyboardMarkup(inline_keyboard=rows)


BRITE_HELP = (
    "✍️ <b>Задача в Brite</b>\n\nНапиши задачу, я сразу добавлю её в Brite:\n"
    "<code>купить подарок маме</code> — на сегодня\n"
    "<code>завтра позвонить в банк</code>\n"
    "<code>15.12 сдать отчёт</code>\n\n"
    "Можно несколько задач, каждую с новой строки."
)


# ---- Вишлисты ----
def wish_menu(uid):
    rows = [
        [_btn("📝 Мой вишлист", "wish:mine")],
        [_btn(f"👀 Вишлист: {name_of(other_of(uid))}", "wish:other")],
        [_btn("⬅️ Назад", "menu:us")],
    ]
    text = ("🎁 <b>Вишлисты</b>\n\nЗаписывайте, что хочется: текст, ссылку или фото. "
            "В вишлисте друг друга можно отметить «🎁 Я подарю», и хозяин вишлиста этого не увидит 🤫")
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


def wish_list_view(owner, viewer):
    items = [w for w in STATE["wishes"] if w["owner"] == owner]
    mine = owner == viewer
    title = "📝 <b>Мой вишлист</b>" if mine else f"👀 <b>Вишлист: {escape(name_of(owner))}</b>"
    if not items:
        body = "Пока пусто — добавь, что хочется 💫" if mine else "Пока пусто 🙈"
    else:
        lines = []
        for n, w in enumerate(items, 1):
            mark = ""
            if not mine and w.get("reserved_by") == viewer:
                mark = " — 🎁 ты даришь"
            lines.append(f"{n}. {'🖼 ' if w.get('photo') else ''}{escape(w['text'][:80])}{mark}")
        body = "\n".join(lines) + "\n\nНажми на желание, чтобы открыть его 👇"
    rows = [[_btn(f"{n}. {w['text'][:35]}", f"wish:show:{w['id']}")] for n, w in enumerate(items, 1)]
    if mine:
        rows.append([_btn("➕ Добавить желание", "wish:add")])
    rows.append([_btn("⬅️ Назад", "menu:wish")])
    return f"{title}\n\n{body}", InlineKeyboardMarkup(inline_keyboard=rows)


def wish_detail(w, viewer):
    mine = w["owner"] == viewer
    text = f"🎁 {escape(w['text'])}"
    rows = []
    if mine:
        rows.append([_btn("❌ Удалить из вишлиста", f"wish:del:{w['id']}")])
        back = "wish:mine"
    else:
        r = w.get("reserved_by")
        if r == viewer:
            text += "\n\n🎁 <i>Ты отметил(а), что подаришь это</i>"
            rows.append([_btn("↩️ Передумал(а)", f"wish:res:{w['id']}")])
        else:
            rows.append([_btn("🎁 Я подарю", f"wish:res:{w['id']}")])
        back = "wish:other"
    rows.append([_btn("⬅️ К вишлисту", back)])
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


# ---- Скучаю ----
MISS_PHRASES = [
    "{n} скучает по тебе 💛",
    "{n} думает о тебе прямо сейчас 💭💛",
    "Тебе прилетело обнимашко от {n} 🤗",
    "{n} передаёт: скучаю 🥺💛",
    "{n} нажал(а) кнопку «Скучаю». Ну всё, это серьёзно 💘",
    "Срочная доставка любви от {n} 📦💛",
]
MISS_BACK = "{n} тоже скучает 💛"


# ---- Отсчёты ----
COUNT_MILESTONES = {30, 14, 7, 3, 1, 0}


def _days_word(n):
    n = abs(n)
    if n % 10 == 1 and n % 100 != 11:
        return "день"
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return "дня"
    return "дней"


def countdown_line(c, today):
    d = date.fromisoformat(c["date"])
    left = (d - today).days
    if left == 0:
        return f"🎉 <b>{escape(c['text'])}</b> — сегодня!"
    return f"⏳ До «{escape(c['text'])}» — <b>{left} {_days_word(left)}</b> ({fmt_date(d)})"


def count_view():
    today = now().date()
    items = sorted(STATE["countdowns"], key=lambda c: c["date"])
    text = (
        "⏳ <b>Отсчёты</b>\n\nНапиши дату и событие, и я буду считать дни:\n"
        "<code>31.12 Новый год</code>\n"
        "<code>15.01.2027 Отпуск</code>\n\n"
        "Отсчёты общие, напомню вам обоим за месяц, 2 недели, неделю, 3 дня, день и в сам день."
    )
    rows = []
    if items:
        text += "\n\n" + "\n".join(countdown_line(c, today) for c in items)
        rows = [[_btn(f"❌ {c['text'][:35]}", f"count:del:{c['id']}")] for c in items]
    rows.append([_btn("⬅️ Назад", "menu:us")])
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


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
    await message.answer(
        f"{who}\n\n🛒 Список — общий список покупок\n⏰ Напоминание — напомню о чём угодно\n"
        f"💛 Для нас — «Скучаю», «Еду домой», настроение, вишлисты, рулетка и другое"
        + ("\n🗓 Мои планы — Brite, дедлайны и план на день" if message.from_user.id == ADMIN_ID else ""),
        reply_markup=kb_main(message.from_user.id),
    )


@dp.update.outer_middleware()
async def remember_names(handler, event, data):
    """Запоминает имена из Telegram, чтобы писать «Вишлист: Имя»."""
    u = data.get("event_from_user")
    if u and u.id in ALLOWED and u.first_name and STATE["names"].get(str(u.id)) != u.first_name:
        STATE["names"][str(u.id)] = u.first_name
        save_state()
    return await handler(event, data)


@dp.message(Command("cat"), allowed)
async def cat_now(message: Message):
    await send_cute(message.chat.id)


@dp.message(Command("brite"), F.from_user.id == ADMIN_ID)
async def brite_debug(message: Message):
    """Показывает, что именно присылает Brite (для настройки): по одной задаче в сообщении,
    включая выполненные."""
    try:
        j = await brite("GET", "entries", {"type": "task", "status": "all", "limit": 8})
    except Exception as e:
        await message.answer(f"Ошибка: <pre>{escape(str(e)[:3500])}</pre>")
        return
    items = _entries(j)
    await message.answer(f"Brite прислал задач: {len(items)} (показываю до 8, сначала новые)")
    for e in items[:8]:
        raw = json.dumps(e, ensure_ascii=False, indent=1)
        await message.answer(f"<pre>{escape(raw[:3800])}</pre>")
    if not items:
        raw = json.dumps(j, ensure_ascii=False, indent=1)
        await message.answer(f"<pre>{escape(raw[:3800])}</pre>")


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


@dp.message(F.text == BTN_BRITE, F.from_user.id == ADMIN_ID)
async def show_brite_add(message: Message):
    AWAIT[message.from_user.id] = "brite"
    await message.answer(BRITE_HELP)


# ============== МЕНЮ «ДЛЯ НАС» И «МОИ ПЛАНЫ» ==============
async def _show(cb: CallbackQuery, text, kb=None):
    """Меняет текущее сообщение; если нельзя (например, это фото) — шлёт новое."""
    try:
        await cb.message.edit_text(text, reply_markup=kb)
    except Exception:
        await cb.message.answer(text, reply_markup=kb)


@dp.message(F.text == BTN_US, allowed)
async def open_us(message: Message):
    AWAIT.pop(message.from_user.id, None)
    text, kb = us_menu(message.from_user.id)
    await message.answer(text, reply_markup=kb)


@dp.message(F.text == BTN_PLANS, F.from_user.id == ADMIN_ID)
async def open_plans(message: Message):
    AWAIT.pop(message.from_user.id, None)
    text, kb = plans_menu()
    await message.answer(text, reply_markup=kb)


@dp.callback_query(F.data.startswith("menu:"), allowed)
async def cb_menu(cb: CallbackQuery):
    uid = cb.from_user.id
    what = cb.data.split(":")[1]
    AWAIT.pop(uid, None)
    if what in ("today", "dl", "brite") and uid != ADMIN_ID:
        await cb.answer()
        return
    if what == "cat":
        await cb.answer("Лови 🐱")
        await send_cute(cb.message.chat.id)
        return
    await cb.answer()
    if what == "us":
        await _show(cb, *us_menu(uid))
    elif what == "wish":
        await _show(cb, *wish_menu(uid))
    elif what == "cook":
        await _show(cb, *cook_view())
    elif what == "mood":
        await _show(cb, *mood_view(uid))
    elif what == "eta":
        await _show(cb, *eta_view())
    elif what == "roul":
        await _show(cb, *roul_view())
    elif what == "count":
        AWAIT[uid] = "count"
        await _show(cb, *count_view())
    elif what == "dates":
        AWAIT[uid] = "date"
        await _show(cb, *dates_view(uid))
    elif what == "today":
        await _show(cb, await today_text("🗓 <b>Сегодня</b>"))
    elif what == "dl":
        AWAIT[uid] = "dl"
        await _show(cb, *deadlines_view())
    elif what == "brite":
        AWAIT[uid] = "brite"
        await _show(cb, BRITE_HELP)


# ============== ВИШЛИСТЫ ==============
def _wish(wid):
    return next((w for w in STATE["wishes"] if w["id"] == wid), None)


async def send_wish(chat_id, w, viewer):
    text, kb = wish_detail(w, viewer)
    if w.get("photo"):
        await bot.send_photo(chat_id, w["photo"], caption=text[:1000], reply_markup=kb)
    else:
        await bot.send_message(chat_id, text, reply_markup=kb)


@dp.callback_query(F.data.in_({"wish:mine", "wish:other"}), allowed)
async def cb_wish_list(cb: CallbackQuery):
    uid = cb.from_user.id
    owner = uid if cb.data == "wish:mine" else other_of(uid)
    await cb.answer()
    await _show(cb, *wish_list_view(owner, uid))


@dp.callback_query(F.data == "wish:add", allowed)
async def cb_wish_add(cb: CallbackQuery):
    AWAIT[cb.from_user.id] = "wish"
    await cb.answer()
    await cb.message.answer(
        "🎁 Пришли желание одним сообщением:\n"
        "• просто текст: <code>Плед с рукавами</code>\n"
        "• текст со ссылкой: <code>Кроссовки https://...</code>\n"
        "• или фото с подписью 📸"
    )


@dp.callback_query(F.data.startswith("wish:show:"), allowed)
async def cb_wish_show(cb: CallbackQuery):
    w = _wish(int(cb.data.split(":")[2]))
    if not w or cb.from_user.id not in (w["owner"], other_of(w["owner"])):
        await cb.answer("Этого желания уже нет")
        return
    await cb.answer()
    await send_wish(cb.message.chat.id, w, cb.from_user.id)


@dp.callback_query(F.data.startswith("wish:del:"), allowed)
async def cb_wish_del(cb: CallbackQuery):
    wid = int(cb.data.split(":")[2])
    STATE["wishes"] = [w for w in STATE["wishes"] if not (w["id"] == wid and w["owner"] == cb.from_user.id)]
    save_state()
    await cb.answer("Удалила из вишлиста")
    try:
        await cb.message.delete()
    except Exception:
        pass
    text, kb = wish_list_view(cb.from_user.id, cb.from_user.id)
    await cb.message.answer(text, reply_markup=kb)


@dp.callback_query(F.data.startswith("wish:res:"), allowed)
async def cb_wish_reserve(cb: CallbackQuery):
    uid = cb.from_user.id
    w = _wish(int(cb.data.split(":")[2]))
    if not w or w["owner"] == uid:
        await cb.answer()
        return
    if w.get("reserved_by") == uid:
        w["reserved_by"] = None
        await cb.answer("Бронь снята")
    else:
        w["reserved_by"] = uid
        await cb.answer("Отмечено! Это секрет 🤫")
    save_state()
    text, kb = wish_detail(w, uid)
    try:
        if w.get("photo"):
            await cb.message.edit_caption(caption=text[:1000], reply_markup=kb)
        else:
            await cb.message.edit_text(text, reply_markup=kb)
    except Exception:
        pass


async def save_wish(message: Message, text, photo=None):
    uid = message.from_user.id
    AWAIT.pop(uid, None)
    STATE["wishes"].append({"id": new_id(), "owner": uid, "text": text, "photo": photo, "reserved_by": None})
    save_state()
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [_btn("➕ Ещё желание", "wish:add"), _btn("📝 Мой вишлист", "wish:mine")]
    ])
    await message.answer("Добавила в твой вишлист 🎁", reply_markup=kb)
    other = other_of(uid)
    if other:
        try:
            await bot.send_message(
                other, f"🎁 {escape(name_of(uid))} добавил(а) новое желание в вишлист",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[_btn("👀 Посмотреть", "wish:other")]]),
                disable_notification=True,
            )
        except Exception:
            pass


# ============== НАСТРОЕНИЕ ==============
@dp.callback_query(F.data.startswith("mood:"), allowed)
async def cb_mood(cb: CallbackQuery):
    uid = cb.from_user.id
    moods = STATE.setdefault("moods", {})
    if cb.data == "mood:clear":
        moods.pop(str(uid), None)
        save_state()
        await cb.answer("Убрала")
    else:
        emoji = cb.data.split(":", 2)[2]
        if emoji not in MOODS:
            await cb.answer()
            return
        changed = mood_of(uid) != emoji
        moods[str(uid)] = {"emoji": emoji, "date": now().date().isoformat()}
        save_state()
        await cb.answer(f"{emoji} {MOODS[emoji]}")
        other = other_of(uid)
        if changed and other:
            try:
                await bot.send_message(other, f"💭 У {escape(name_of(uid))} сейчас: {emoji} {MOODS[emoji]}",
                                       disable_notification=True)
            except Exception:
                pass
    await _show(cb, *mood_view(uid))


# ============== ЕДУ ДОМОЙ ==============
@dp.callback_query(F.data.startswith("eta:"), allowed)
async def cb_eta(cb: CallbackQuery):
    uid = cb.from_user.id
    other = other_of(uid)
    n = escape(name_of(uid))
    val = cb.data.split(":")[1]
    if val == "home":
        text = f"🏠 {n} дома!"
    else:
        mins = int(val)
        arrive = (now() + timedelta(minutes=mins)).strftime("%H:%M")
        dur = "1 час" if mins == 60 else f"{mins} минут"
        text = f"🚗 {n} выходит и будет дома через ~{dur} (примерно в {arrive})"
    try:
        await bot.send_message(other, text)
        await cb.answer("Отправила 🚗")
        await _show(cb, f"Отправила {escape(name_of(other))}:\n{text}",
                    InlineKeyboardMarkup(inline_keyboard=[[_btn("⬅️ Назад", "menu:us")]]))
    except Exception as e:
        print("eta err:", e)
        await cb.answer(f"Не получилось: {name_of(other)} ещё не нажал(а) /start", show_alert=True)


# ============== РУЛЕТКА ==============
@dp.callback_query(F.data.startswith("roul:"), allowed)
async def cb_roul(cb: CallbackQuery):
    what = cb.data.split(":")[1]
    if what == "own":
        AWAIT[cb.from_user.id] = "roul"
        await cb.answer()
        await cb.message.answer("Напиши свой вопрос, например: <code>Кто первый идёт в душ?</code>")
        return
    await cb.answer("Кручу… 🎲")
    q = ROULETTE[int(what)] if what.isdigit() and int(what) < len(ROULETTE) else "Кто?"
    await spin_roulette(cb.message.chat.id, cb.from_user.id, q)


# ============== ГО SEX ==============
SEX_ASKS = [
    "😏 {n}: го sex?",
    "😏 {n}: го sex",
    "🔥 {n} предлагает: го sex?",
    "😈 {n}: го sex, а?",
    "💋 {n}: есть предложение… го sex?",
    "🛏 {n}: го sex? Кровать уже ждёт",
]

# кнопка ответа -> (текст на кнопке, варианты ответа)
SEX_ANSWERS = {
    "yes": ("🔥 Го", ["🔥 {n}: ГО!", "🔥 {n}: го го го", "🔥 {n}: уже бегу", "😈 {n}: ещё спрашиваешь"]),
    "hour": ("⏰ Через часик", ["⏰ {n}: го, но через часик 😏", "⏰ {n}: держи мысль, через час"]),
    "shower": ("🚿 После душа", ["🚿 {n}: го, только сначала в душ 😏", "🚿 {n}: дай пять минут на душ"]),
    "tease": ("😏 Уговори", ["😏 {n}: уговори меня", "😏 {n}: а что мне за это будет?"]),
    "no": ("😴 Не сегодня", ["😴 {n}: не сегодня, но я тебя люблю 💛",
                             "😴 {n}: сил ноль, давай завтра? 💛",
                             "😴 {n}: сегодня только обнимашки 🤗"]),
}


def sex_kb():
    keys = list(SEX_ANSWERS)
    rows = [[_btn(SEX_ANSWERS[k][0], f"sex:{k}") for k in keys[i:i + 2]] for i in range(0, len(keys), 2)]
    return InlineKeyboardMarkup(inline_keyboard=rows)


@dp.callback_query(F.data.startswith("sex:"), allowed)
async def cb_sex(cb: CallbackQuery):
    uid = cb.from_user.id
    other = other_of(uid)
    n = escape(name_of(uid))
    what = cb.data.split(":")[1]
    if what == "ask":
        text = random.choice(SEX_ASKS).format(n=n)
        kb = sex_kb()
        done = "Отправила 😏"
    elif what in SEX_ANSWERS:
        text = random.choice(SEX_ANSWERS[what][1]).format(n=n)
        # на «уговори» можно снова позвать
        kb = InlineKeyboardMarkup(inline_keyboard=[[_btn("😏 Го sex", "sex:ask")]]) if what == "tease" else None
        done = "Ответ отправлен"
        try:
            await cb.message.edit_reply_markup(reply_markup=None)  # убираем кнопки, чтобы не жать дважды
        except Exception:
            pass
    else:
        await cb.answer()
        return
    try:
        await bot.send_message(other, text, reply_markup=kb)
        await cb.answer(done)
    except Exception as e:
        print("sex err:", e)
        await cb.answer(f"Не получилось: {name_of(other)} ещё не нажал(а) /start", show_alert=True)


# ============== СКУЧАЮ ==============
@dp.callback_query(F.data.in_({"miss:send", "miss:back"}), allowed)
async def cb_miss(cb: CallbackQuery):
    uid = cb.from_user.id
    other = other_of(uid)
    n = escape(name_of(uid))
    if cb.data == "miss:send":
        text = random.choice(MISS_PHRASES).format(n=n)
        kb = InlineKeyboardMarkup(inline_keyboard=[[_btn("💛 Я тоже", "miss:back")]])
    else:
        text = MISS_BACK.format(n=n)
        kb = InlineKeyboardMarkup(inline_keyboard=[[_btn("💛 Скучаю", "miss:send")]])
    try:
        await bot.send_message(other, text, reply_markup=kb)
        await cb.answer("Отправила 💛")
    except Exception as e:
        print("miss err:", e)
        await cb.answer(f"Не получилось: {name_of(other)} ещё не нажал(а) /start в боте", show_alert=True)


# ============== ОТСЧЁТЫ ==============
@dp.callback_query(F.data.startswith("count:del:"), allowed)
async def cb_count_del(cb: CallbackQuery):
    cid = int(cb.data.split(":")[2])
    STATE["countdowns"] = [c for c in STATE["countdowns"] if c["id"] != cid]
    save_state()
    await cb.answer("Отсчёт удалён")
    await _show(cb, *count_view())


@dp.message(F.photo, allowed)
async def handle_photo(message: Message):
    mode = AWAIT.get(message.from_user.id)
    if mode == "wish":
        await save_wish(message, (message.caption or "Без описания").strip(), message.photo[-1].file_id)
    else:
        await message.answer("Если это для вишлиста: 💛 Для нас → 🎁 Вишлисты → Мой вишлист → ➕ Добавить",
                             reply_markup=kb_main(message.from_user.id))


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

    if mode == "wish":
        await save_wish(message, text)
        return

    if mode == "roul":
        AWAIT.pop(uid, None)
        await spin_roulette(message.chat.id, uid, text)
        return

    if mode == "count":
        res = parse_deadline(text, now().date())
        if res is None:
            await message.answer("Не поняла 🙈 Пример: <code>31.12 Новый год</code>")
            return
        AWAIT.pop(uid, None)
        d, body = res
        c = {"id": new_id(), "date": d.isoformat(), "text": body}
        STATE["countdowns"].append(c)
        save_state()
        line = countdown_line(c, now().date())
        await message.answer(f"Добавила отсчёт!\n{line}")
        other = other_of(uid)
        if other:
            try:
                await bot.send_message(other, f"⏳ {escape(name_of(uid))} добавил(а) отсчёт:\n{line}",
                                       disable_notification=True)
            except Exception:
                pass
        return

    if mode == "brite" and uid == ADMIN_ID:
        AWAIT.pop(uid, None)
        today = now().date()
        ok, fail = [], []
        for line in [t.strip(" -•\t") for t in text.split("\n") if t.strip(" -•\t")]:
            parsed = parse_deadline(line, today)
            d, title = parsed if parsed else (today, line)
            try:
                await brite_add_task(title, d)
                when = "сегодня" if d == today else fmt_date(d)
                ok.append(f"✅ {when}: {escape(title)}")
            except Exception as e:
                print("brite add err:", e)
                fail.append(f"⚠️ {escape(title)}")
        msg = "Добавила в Brite:\n" + "\n".join(ok) if ok else ""
        if fail:
            msg += ("\n\n" if msg else "") + "Не получилось добавить:\n" + "\n".join(fail)
        await message.answer(msg)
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

            # Отсчёты для двоих (утром, раз в день)
            if _due_daily("together", MORNING_TIME, cur):
                STATE["sent"]["together"] = today.isoformat()
                STATE["countdowns"] = [c for c in STATE["countdowns"]
                                       if date.fromisoformat(c["date"]) >= today]
                save_state()
                lines = [countdown_line(c, today) for c in sorted(STATE["countdowns"], key=lambda c: c["date"])
                         if (date.fromisoformat(c["date"]) - today).days in COUNT_MILESTONES]
                if lines:
                    for uid in ALLOWED:
                        try:
                            await bot.send_message(uid, "\n".join(lines))
                        except Exception as e:
                            print("together err:", e)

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









