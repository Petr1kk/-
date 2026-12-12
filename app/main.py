"""Дневник тревоги: Telegram-бот + мини-апп в одном процессе.

- aiohttp раздаёт мини-апп (static/index.html) и API /api/...
- aiogram принимает сообщения бота (голосовые, текст, команды)
- фоновая задача шлёт напоминания
"""
import asyncio
import html
import json
import secrets
import logging
import os
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandStart
from aiogram.types import (BufferedInputFile, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup,
                           MenuButtonWebApp, Message, WebAppInfo)
from aiohttp import web

from auth import validate_init_data
from db import DB

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("diary")
logging.getLogger("aiogram").setLevel(logging.WARNING)  # не пишем в логи, кто и что присылал
logging.getLogger("aiohttp.access").setLevel(logging.WARNING)

BOT_TOKEN = os.environ["BOT_TOKEN"]
WEBAPP_URL = os.environ.get("WEBAPP_URL", "").rstrip("/")
ALLOWED = {int(x) for x in os.environ.get("ALLOWED_USERS", "").replace(" ", "").split(",") if x}
ADMINS = {int(x) for x in os.environ.get("ADMIN_IDS", "").replace(" ", "").split(",") if x}
STATS_HOUR = int(os.environ.get("STATS_HOUR", "12"))
DB_PATH = os.environ.get("DB_PATH", "/data/diary.db")
TZ = ZoneInfo(os.environ.get("TZ_NAME", "Europe/Kyiv"))
REMIND_HOUR = int(os.environ.get("REMIND_HOUR", "21"))
NUDGE_AFTER_MIN = int(os.environ.get("NUDGE_AFTER_MIN", "120"))
PORT = int(os.environ.get("PORT", "8080"))
STATIC = Path(__file__).parent / "static"
MAX_BODY = 512 * 1024

db = DB(DB_PATH, os.environ.get("MASTER_KEY", ""))
bot = Bot(BOT_TOKEN)
dp = Dispatcher()


BOT_USERNAME = ""

TRUST_RULES = (
    "Как поступать, если тебя попросят код:\n"
    "1. Никогда не отправляй код в ответ на сообщение в чате — даже если пишут с аккаунта этого человека. "
    "Телефон могли украсть.\n"
    "2. Сначала убедись, что это действительно он: позвони голосом или встреться лично. "
    "Можно договориться о контрольном вопросе, ответ на который знаете только вы двое.\n"
    "3. Только после этого продиктуй код (лучше голосом).\n"
    "4. Храни это сообщение. Если код поменяется, бот пришлёт новый, старый перестанет работать."
)


def help_url() -> str:
    return f"{WEBAPP_URL}/help" if WEBAPP_URL else ""


def allowed(uid: int) -> bool:
    return not ALLOWED or uid in ALLOWED


def open_kb(text: str = "Открыть дневник") -> InlineKeyboardMarkup | None:
    if not WEBAPP_URL:
        return None
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=text, web_app=WebAppInfo(url=WEBAPP_URL))]])


def touch(uid: int) -> None:
    """Отмечаем, что человек сегодня пользовался ботом (для статистики)."""
    db.mark_active(uid, datetime.now(TZ).strftime("%Y-%m-%d"))


def now_ms() -> int:
    return int(time.time() * 1000)


def new_id() -> str:
    return "e" + uuid.uuid4().hex[:12]


def short(s: str, n: int = 40) -> str:
    s = (s or "").strip().replace("\n", " ")
    return s if len(s) <= n else s[: n - 1] + "…"


# ---------------------------------------------------------------- бот

@dp.message(CommandStart(deep_link=True, magic=F.args.startswith("trust_")))
async def cmd_start_trust(m: Message):
    token = m.text.split(maxsplit=1)[1][len("trust_"):][:64]
    inv = db.find_invite(token)
    if not inv:
        return await m.answer("Приглашение недействительно или устарело. Попроси прислать новое.")
    if inv["uid"] == m.from_user.id:
        return await m.answer("Это приглашение нужно отправить другому человеку, а не себе 🙂")
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Согласиться", callback_data="trust_ok:" + token),
        InlineKeyboardButton(text="Отказаться", callback_data="trust_no:" + token)]])
    await m.answer(
        "Тебя просят стать доверенным человеком для личного дневника.\n\n"
        "Что это значит: ты будешь хранить код восстановления. Если владелец забудет PIN-код, "
        "он попросит у тебя этот код. Сами записи тебе не приходят и недоступны.\n\n" + TRUST_RULES,
        reply_markup=kb)


@dp.callback_query(F.data.startswith("trust_"))
async def cb_trust(c: CallbackQuery):
    action, token = c.data.split(":", 1)
    inv = db.find_invite(token)
    if not inv:
        await c.message.edit_text("Приглашение недействительно или устарело.")
        return await c.answer()
    if action == "trust_no":
        await c.message.edit_text("Ты отказался(ась). Ничего не сохранено.")
        try:
            await bot.send_message(inv["uid"], "Человек отказался быть доверенным. Можно пригласить кого-то другого.")
        except Exception:
            pass
        return await c.answer()
    name = (c.from_user.first_name or "Без имени")[:64]
    db.set_trusted(inv["uid"], c.from_user.id, name)
    code = db.recovery_code(inv["uid"])
    await c.message.edit_text("Готово, ты доверенный человек. Код восстановления — в следующем сообщении.")
    if code:
        await bot.send_message(c.from_user.id, f"🔐 Код восстановления: <code>{code}</code>\n\n" + TRUST_RULES,
                               parse_mode="HTML")
    try:
        await bot.send_message(inv["uid"], f"✅ {name} теперь твой доверенный человек и хранит копию кода восстановления.")
    except Exception:
        pass
    await c.answer()


async def notify_trusted(uid: int, text: str) -> None:
    t = db.get_trusted(uid)
    if t:
        try:
            await bot.send_message(t["chat"], text, parse_mode="HTML")
        except Exception:
            log.warning("trusted notify failed")


@dp.message(CommandStart())
async def cmd_start(m: Message):
    if not allowed(m.from_user.id):
        return await m.answer("Это личный дневник, доступ закрыт.")
    db.ensure_user(m.from_user.id)
    touch(m.from_user.id)
    await m.answer(
        "Привет! Это твой дневник тревоги.\n\n"
        "• Открой дневник кнопкой ниже или через кнопку меню слева от поля ввода.\n"
        "• Голосовую можно просто отправить сюда: она прикрепится к записи «в процессе» "
        "(или создаст новую).\n"
        "• Текст, отправленный сюда, тоже станет быстрой записью.\n"
        "• /reminders — включить или выключить напоминания.\n"
        "• /help — как всё устроено и политика конфиденциальности.",
        reply_markup=open_kb(),
    )


@dp.message(Command("resetpin"))
async def cmd_resetpin(m: Message):
    await m.answer(
        "Сбросить PIN можно только кодом восстановления — так никто, у кого в руках твой телефон, "
        "не откроет и не удалит записи.\n\n"
        "Открой дневник → на экране PIN нажми «Забыл PIN» → введи код.\n"
        "Нет кода? Попроси его у доверенного человека — голосом или лично.\n"
        "Нет ни кода, ни доверенного — записи остаются закрытыми, но никуда не деваются.",
        reply_markup=open_kb())


@dp.message(Command("help", "privacy"))
async def cmd_help(m: Message):
    url = help_url()
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="Как всё устроено", url=url)]]) if url else None
    await m.answer("Как работает дневник, PIN, код восстановления, доверенный человек, доступ для психолога "
                   "и что происходит с данными — всё на одной странице.", reply_markup=kb)


@dp.message(Command("stats"))
async def cmd_stats(m: Message):
    if m.from_user.id not in ADMINS:
        return
    await m.answer(stats_text(datetime.now(TZ), today=True))


def stats_text(now: datetime, today: bool = False) -> str:
    """Сводка за сегодня (для /stats) или за вчера (ежедневная рассылка)."""
    day0 = now.replace(hour=0, minute=0, second=0, microsecond=0)
    if not today:
        day0 -= timedelta(days=1)
    day1 = day0 + timedelta(days=1)
    s = db.stats(day0.strftime("%Y-%m-%d"), (day0 - timedelta(days=6)).strftime("%Y-%m-%d"),
                 int(day0.timestamp() * 1000), int(day1.timestamp() * 1000), ADMINS)
    title = "Сегодня" if today else "Вчера"
    return (f"📊 Статистика · {title}, {day0.strftime('%d.%m')}\n\n"
            f"Пользователей всего: {s['users']}\n"
            f"Новых: {s['new']}\n"
            f"Активных за день: {s['dau']}\n"
            f"Активных за 7 дней: {s['wau']}\n"
            f"Записей за день: {s['entries']}\n"
            f"Записей всего: {s['entries_total']} (в процессе: {s['open']})")


@dp.message(Command("reminders"))
async def cmd_reminders(m: Message):
    if not allowed(m.from_user.id):
        return
    db.ensure_user(m.from_user.id)
    on = not bool(db.get_user(m.from_user.id)["reminders"])
    db.set_reminders(m.from_user.id, on)
    await m.answer("Напоминания включены 🔔" if on else "Напоминания выключены 🔕")


async def attach_to_open(uid: int, field: str, value) -> tuple[dict, bool]:
    """Добавляет голос/текст к последней открытой записи или создаёт новую открытую."""
    touch(uid)
    entry = db.latest_open(uid)
    created = entry is None
    if created:
        entry = {"id": new_id(), "ts": now_ms(), "open": True, "level": None}
    eid = entry.pop("id")
    if field == "voice":
        entry["voice"] = [*(v for v in entry.get("voice", []) if isinstance(v, dict)), value]
    else:
        key = "sit" if created else "note"
        entry[key] = ", ".join(x for x in [entry.get(key, ""), value] if x)
    db.put_entry(uid, eid, entry)
    entry["id"] = eid
    return entry, created


@dp.message(F.voice | F.audio | F.video_note)
async def on_voice(m: Message):
    if not allowed(m.from_user.id):
        return
    media = m.voice or m.audio or m.video_note
    kind = "voice" if m.voice else "audio" if m.audio else "video_note"
    entry, created = await attach_to_open(
        m.from_user.id, "voice", {"tg": media.file_id, "kind": kind, "dur": getattr(media, "duration", 0) or 0}
    )
    if created:
        text = "Создал новую запись «в процессе» и прикрепил голосовую. Дополни её и подведи итог, когда отпустит."
    else:
        text = f"Прикрепил к записи «{short(entry.get('sit') or 'без названия')}»."
    await m.reply(text, reply_markup=open_kb())


@dp.message(F.text & ~F.text.startswith("/"))
async def on_text(m: Message):
    if not allowed(m.from_user.id):
        return
    entry, created = await attach_to_open(m.from_user.id, "text", m.text.strip()[:4000])
    text = ("Записал как новую запись «в процессе» (в «Ситуацию»)." if created
            else f"Добавил в комментарий к записи «{short(entry.get('sit') or 'без названия')}».")
    await m.reply(text, reply_markup=open_kb())


# ---------------------------------------------------------------- API

# Разблокировка PIN-кодом: токен сессии живёт в памяти 15 минут с последнего действия.
SESSIONS: dict[str, tuple[str, float]] = {}
SESSION_IDLE = 15 * 60
PIN_FREE = {"/api/state", "/api/pin/unlock", "/api/pin/recover"}


def session_ok(request) -> bool:
    tok = request.headers.get("X-Pin-Token", "")
    s = SESSIONS.get(tok)
    if not s or s[0] != db.h(request["uid"]) or s[1] < time.time():
        return False
    SESSIONS[tok] = (s[0], time.time() + SESSION_IDLE)
    return True


def drop_sessions(h: str) -> None:
    for k in [k for k, v in SESSIONS.items() if v[0] == h]:
        SESSIONS.pop(k, None)


@web.middleware
async def auth_mw(request: web.Request, handler):
    if not request.path.startswith("/api/"):
        return await handler(request)
    user = validate_init_data(request.headers.get("X-Telegram-Init-Data", ""), BOT_TOKEN)
    if not user:
        return web.json_response({"error": "unauthorized"}, status=401)
    if not allowed(user["id"]):
        return web.json_response({"error": "forbidden"}, status=403)
    request["uid"] = user["id"]
    db.ensure_user(user["id"])
    touch(user["id"])
    request["locked"] = db.has_pin(user["id"]) and not session_ok(request)
    if request["locked"] and request.path not in PIN_FREE:
        return web.json_response({"error": "locked"}, status=423)
    return await handler(request)


async def read_json(request: web.Request):
    if request.content_length and request.content_length > MAX_BODY:
        raise web.HTTPRequestEntityTooLarge(max_size=MAX_BODY, actual_size=request.content_length)
    try:
        return await request.json()
    except json.JSONDecodeError:
        raise web.HTTPBadRequest(text="bad json")


def clean_entry(d: dict) -> dict:
    if not isinstance(d, dict):
        raise web.HTTPBadRequest(text="entry must be object")
    if len(json.dumps(d, ensure_ascii=False)) > 100_000:
        raise web.HTTPRequestEntityTooLarge(max_size=100_000, actual_size=0)
    return d


def valid_id(eid: str) -> str:
    if not eid or len(eid) > 64 or not all(c.isalnum() or c in "-_" for c in eid):
        raise web.HTTPBadRequest(text="bad id")
    return eid


def share_view(x: dict) -> dict:
    x = dict(x)
    x["url"] = f"{WEBAPP_URL}/s/{x.pop('token')}"
    return x


async def api_state(request):
    uid = request["uid"]
    if request["locked"]:
        return web.json_response({"locked": True})
    u = db.get_user(uid)
    return web.json_response({"entries": db.list_entries(uid), "quick": db.get_quick(uid),
                              "reminders": bool(u["reminders"]), "pin": bool(u["pin"]), "retain": u["retain"],
                              "trusted": (db.get_trusted(uid) or {}).get("name"),
                              "invite": bool(u["invite"] and (u["invite_exp"] or 0) > time.time()),
                              "shares": [share_view(x) for x in db.list_shares(uid)]})


async def api_pin_unlock(request):
    body = await read_json(request)
    ok, wait = db.check_pin(request["uid"], str(body.get("pin", ""))[:12])
    if not ok:
        return web.json_response({"error": "wrong", "wait": wait}, status=403)
    tok = secrets.token_urlsafe(24)
    SESSIONS[tok] = (db.h(request["uid"]), time.time() + SESSION_IDLE)
    return web.json_response({"token": tok})


async def api_pin_set(request):
    uid = request["uid"]
    pin = str((await read_json(request)).get("pin", ""))
    if not (pin.isdigit() and 4 <= len(pin) <= 8):
        raise web.HTTPBadRequest(text="PIN: 4–8 цифр")
    code = db.set_pin(uid, pin)
    drop_sessions(db.h(uid))
    tok = secrets.token_urlsafe(24)
    SESSIONS[tok] = (db.h(uid), time.time() + SESSION_IDLE)
    await notify_trusted(uid, f"🔐 Код восстановления обновился. Новый код: <code>{code}</code>\n"
                              "Старый больше не работает.\n\n" + TRUST_RULES)
    return web.json_response({"ok": True, "token": tok, "code": code})


async def api_pin_delete(request):
    uid = request["uid"]
    db.set_pin(uid, None)
    drop_sessions(db.h(uid))
    await notify_trusted(uid, "PIN-код в дневнике выключен — код восстановления больше не нужен, его можно удалить. "
                              "Ты больше не доверенный человек.")
    db.clear_trusted(uid)
    return web.json_response({"ok": True})


async def api_pin_recover(request):
    uid = request["uid"]
    code = str((await read_json(request)).get("code", ""))[:40]
    ok, wait = db.check_recovery(uid, code)
    if not ok:
        return web.json_response({"error": "wrong", "wait": wait}, status=403)
    db.set_pin(uid, None)
    drop_sessions(db.h(uid))
    await notify_trusted(uid, "ℹ️ PIN-код в дневнике сбросили кодом восстановления. Если тебе позвонят и попросят код — "
                              "старый уже не работает, новый придёт, когда PIN поставят снова.")
    db.clear_trusted(uid)
    try:
        await bot.send_message(uid, "🔓 PIN-код сброшен кодом восстановления. Если это был не ты — "
                                    "срочно поставь новый PIN в настройках дневника.")
    except Exception:
        pass
    return web.json_response({"ok": True})


async def api_delete_me(request):
    uid = request["uid"]
    await notify_trusted(uid, "Владелец удалил свой дневник. Сохранённый код восстановления больше не нужен.")
    db.delete_user(uid)
    drop_sessions(db.h(uid))
    return web.json_response({"ok": True})


async def api_trust_invite(request):
    uid = request["uid"]
    if not db.has_pin(uid):
        raise web.HTTPBadRequest(text="Сначала включи PIN")
    if not BOT_USERNAME:
        raise web.HTTPServiceUnavailable(text="bot username unknown")
    tok = secrets.token_urlsafe(18)
    db.create_invite(uid, tok)
    return web.json_response({"ok": True, "link": f"https://t.me/{BOT_USERNAME}?start=trust_{tok}"})


async def api_trust_delete(request):
    uid = request["uid"]
    await notify_trusted(uid, "Тебя убрали из доверенных людей для дневника. Сохранённый код можно удалить.")
    db.clear_trusted(uid)
    return web.json_response({"ok": True})


async def api_share_create(request):
    if not WEBAPP_URL:
        raise web.HTTPServiceUnavailable(text="WEBAPP_URL не задан")
    body = await read_json(request)
    days = int(body.get("days", 30))
    exp_days = int(body.get("expires_days", 30))
    if days not in (7, 14, 30, 90, 0) or exp_days not in (1, 7, 30, 90, 0):
        raise web.HTTPBadRequest(text="bad period")
    if len(db.list_shares(request["uid"])) >= 10:
        raise web.HTTPBadRequest(text="too many links")
    tok = secrets.token_urlsafe(24)
    db.add_share(request["uid"], tok, days, int(time.time()) + exp_days * 86400 if exp_days else None)
    return web.json_response({"ok": True, "url": f"{WEBAPP_URL}/s/{tok}"})


async def api_share_delete(request):
    db.delete_share(request["uid"], request.match_info["id"][:16])
    return web.json_response({"ok": True})


async def api_share_send(request):
    """Бот присылает ссылку в чат — её удобно переслать психологу."""
    sid = request.match_info["id"][:16]
    x = next((x for x in db.list_shares(request["uid"]) if x["id"] == sid), None)
    if not x:
        raise web.HTTPNotFound()
    period = f"последние {x['days']} дней" if x["days"] else "все записи"
    await bot.send_message(request["uid"], f"Ссылка на дневник для психолога ({period}), только просмотр:\n{share_view(x)['url']}",
                           disable_web_page_preview=True)
    return web.json_response({"ok": True})


async def api_put_entry(request):
    db.put_entry(request["uid"], valid_id(request.match_info["id"]), clean_entry(await read_json(request)))
    return web.json_response({"ok": True})


async def api_delete_entry(request):
    db.delete_entry(request["uid"], valid_id(request.match_info["id"]))
    return web.json_response({"ok": True})


async def api_put_quick(request):
    q = await read_json(request)
    if not isinstance(q, dict):
        raise web.HTTPBadRequest(text="quick must be object")
    db.set_quick(request["uid"], q)
    return web.json_response({"ok": True})


async def api_settings(request):
    body = await read_json(request)
    if "reminders" in body:
        db.set_reminders(request["uid"], bool(body["reminders"]))
    if "retain" in body:
        days = int(body["retain"])
        if days not in (0, 30, 90, 365):
            raise web.HTTPBadRequest(text="bad retain")
        db.set_retain(request["uid"], days)
    return web.json_response({"ok": True})


async def api_import(request):
    """Перенос из старой (веб) версии: JSON с entries и quick."""
    uid = request["uid"]
    body = await read_json(request)
    n = 0
    for e in body.get("entries", [])[:5000]:
        if not isinstance(e, dict):
            continue
        eid = str(e.get("id") or new_id())
        try:
            valid_id(eid)
        except web.HTTPBadRequest:
            eid = new_id()
        e = {k: v for k, v in e.items() if k not in ("id", "saved")}
        e["voice"] = [v for v in e.get("voice", []) if isinstance(v, dict)]  # старые аудио не переносятся
        db.put_entry(uid, eid, clean_entry(e))
        n += 1
    if isinstance(body.get("quick"), dict) and not db.get_quick(uid):
        db.set_quick(uid, body["quick"])
    return web.json_response({"ok": True, "imported": n})


async def api_send_report(request):
    """Мини-апп присылает PNG отчёта, бот отправляет его в чат."""
    uid = request["uid"]
    reader = await request.multipart()
    field = await reader.next()
    if field is None or field.name != "file":
        raise web.HTTPBadRequest(text="no file")
    data = await field.read(decode=False)
    if len(data) > 15 * 1024 * 1024:
        raise web.HTTPRequestEntityTooLarge(max_size=15 * 1024 * 1024, actual_size=len(data))
    name = field.filename or "report.png"
    caption = request.query.get("caption", "Дневник тревоги")[:200]
    # отправляем файлом, а не фото: так Telegram не пережимает и текст отчёта остаётся чётким
    await bot.send_document(uid, BufferedInputFile(data, name), caption=caption)
    return web.json_response({"ok": True})


async def api_send_voice(request):
    uid = request["uid"]
    entry = db.get_entry(uid, valid_id(request.match_info["id"]))
    try:
        v = (entry or {}).get("voice", [])[int(request.match_info["idx"])]
    except (IndexError, ValueError):
        raise web.HTTPNotFound()
    if not isinstance(v, dict) or not v.get("tg"):
        raise web.HTTPNotFound()
    when = datetime.fromtimestamp(entry["ts"] / 1000, TZ).strftime("%d.%m %H:%M")
    caption = f"Голосовая к записи {when}"
    kind = v.get("kind")
    if kind == "audio":
        await bot.send_audio(uid, v["tg"], caption=caption)
    elif kind == "video_note":
        await bot.send_video_note(uid, v["tg"])
    else:
        await bot.send_voice(uid, v["tg"], caption=caption)
    return web.json_response({"ok": True})


def fmt_dt(ms: int) -> str:
    d = datetime.fromtimestamp(ms / 1000, TZ)
    months = ["янв", "фев", "мар", "апр", "мая", "июн", "июл", "авг", "сен", "окт", "ноя", "дек"]
    return f"{d.day} {months[d.month - 1]}, {d:%H:%M}"


def fmt_dur(ms: int) -> str:
    m = max(0, round(ms / 60000))
    return "меньше минуты" if m < 1 else f"{m} мин" if m < 60 else f"{m // 60} ч" + (f" {m % 60} мин" if m % 60 else "")


UA_RU = {"Серцебиття": "Сердцебиение", "Дихання": "Дыхание", "Прогулянка": "Прогулка", "Музика": "Музыка"}


def val(e: dict, a: str, b: str) -> str:
    items = [UA_RU.get(x, x) for x in (e.get(a) or []) if isinstance(x, str)]
    return ", ".join([*items, *([e[b]] if e.get(b) else [])])


DAY_BG = {1: ("Нормально", "hsl(140 55% 40%)"), 2: ("Есть фоновая тревога", "hsl(38 85% 46%)"),
          3: ("Тяжело, тревога весь день", "hsl(8 70% 46%)")}
BODY_ZONES = {"head": "голова", "throat": "горло", "neck": "шея / затылок", "shoulders": "плечи", "chest": "грудь",
              "upperback": "верх спины", "stomach": "живот", "lowerback": "поясница", "arms": "руки", "hands": "кисти",
              "legs": "ноги"}


def body_val(e: dict) -> str:
    zones = ", ".join(BODY_ZONES[z] for z in (e.get("bodyMap") or []) if isinstance(z, str) and z in BODY_ZONES)
    return " — ".join(x for x in (zones, val(e, "body", "bodyT")) if x)


def level_color(l) -> str:
    if l is None:
        return "#9aa79f"
    return f"hsl({round(140 - l * 13)} {55 + l * 2}% {44 if l > 6 else 40}%)"


async def share_page(request):
    s = db.open_share(request.match_info["token"][:64])
    headers = {"Cache-Control": "no-store", "X-Robots-Tag": "noindex, nofollow", "Referrer-Policy": "no-referrer"}
    if not s:
        return web.Response(text=SHARE_HTML.replace("{BODY}", '<p class="empty">Ссылка недействительна или доступ закрыт.</p>')
                            .replace("{SUB}", ""), content_type="text/html", headers=headers, status=404)
    if s["first_view"]:
        try:
            await bot.send_message(s["uid"], "👀 Ссылку для психолога только что открыли впервые.")
        except Exception:
            pass
    rows = [e for e in db.list_entries(s["uid"])
            if not s["days"] or e.get("ts", 0) >= (time.time() - s["days"] * 86400) * 1000]
    esc = html.escape
    lv = [e["level"] for e in rows if isinstance(e.get("level"), int)]
    sub = (f"{'Последние ' + str(s['days']) + ' дней' if s['days'] else 'Все записи'} · записей: {sum(1 for e in rows if e.get('kind') != 'day')}"
           + (f" · средний уровень: {sum(lv) / len(lv):.1f}" if lv else "")
           + (lambda c: f" · фон дней: нормально {c[1]}, есть тревога {c[2]}, тяжело {c[3]}" if sum(c.values()) else "")(
               {k: sum(1 for e in rows if e.get("kind") == "day" and e.get("bg") == k) for k in (1, 2, 3)}))
    parts = []
    for e in rows:
        if e.get("kind") == "day":
            b = DAY_BG.get(e.get("bg"))
            if not b:
                continue
            y, mo, d = (str(e.get("day", "")).split("-") + ["", "", ""])[:3]
            txt = b[0] + (f" — {e['note']}" if e.get("note") else "")
            parts.append(f'<article><div class="b" style="background:{b[1]};font-size:14px">фон</div><div><div class="m">'
                         f'{esc(f"{d}.{mo}.{y}")} · фон дня</div><dl><dt>Как прошёл день</dt><dd>{esc(txt)}</dd></dl></div></article>')
            continue
        l0, l1 = e.get("level"), e.get("levelEnd")
        badge = f"{'–' if l0 is None else l0}→{l1}" if l1 is not None else ("–" if l0 is None else str(l0))
        meta = fmt_dt(e.get("ts", 0))
        if e.get("open"):
            meta += " · в процессе"
        elif e.get("endTs"):
            meta += " · длилось " + fmt_dur(e["endTs"] - e["ts"])
        fields = [("Ситуация / Триггер", val(e, "sitQ", "sit")), ("Что я чувствую в теле", body_val(e)),
                  ("Какие мысли были?", val(e, "thQ", "th")), ("Что помогло / Что я сделал?", val(e, "help", "helpT")),
                  ("Комментарий", val(e, "noteQ", "note")), ("Итог", e.get("summary") or "")]
        dl = "".join(f"<dt>{esc(k)}</dt><dd>{esc(str(v))}</dd>" for k, v in fields if v)
        if any(isinstance(v, dict) for v in e.get("voice", [])):
            dl += "<dt>Голосовая</dt><dd>есть (в дневнике владельца)</dd>"
        parts.append(f'<article><div class="b" style="background:{level_color(l1 if l1 is not None else l0)}">{esc(badge)}</div>'
                     f'<div><div class="m">{esc(meta)}</div><dl>{dl}</dl></div></article>')
    body = "".join(parts) or '<p class="empty">За этот период записей нет.</p>'
    return web.Response(text=SHARE_HTML.replace("{SUB}", esc(sub)).replace("{BODY}", body),
                        content_type="text/html", headers=headers)


SHARE_HTML = """<!DOCTYPE html><html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex,nofollow"><title>Дневник тревоги — просмотр</title>
<style>
:root{color-scheme:light dark;--bg:light-dark(#f4f7f3,#0c1510);--card:light-dark(#fff,#13201a);--ink:light-dark(#14201a,#e6efe8);--mut:light-dark(#5d6d63,#98aa9e);--g:light-dark(#0f4c25,#7fd09a);--line:light-dark(#cfdcd2,#33503f)}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:16px/1.5 system-ui,-apple-system,Segoe UI,Roboto,sans-serif}
header{background:var(--g);color:light-dark(#fff,#0c1510);padding:24px max(4vw,16px)}header div{max-width:760px;margin:0 auto}
h1{margin:0;font-size:28px}header p{margin:4px 0 0;opacity:.85;font-size:14px}
main{max-width:760px;margin:0 auto;padding:16px max(4vw,16px) 40px}
article{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:14px;margin-bottom:10px;display:grid;grid-template-columns:56px 1fr;gap:12px;break-inside:avoid}
.b{width:56px;height:48px;border-radius:12px;display:grid;place-items:center;color:#fff;font-weight:800}
.m{font-size:13px;color:var(--mut);font-weight:600;margin-bottom:6px}
dl{margin:0;display:grid;gap:6px}dt{font-size:12px;font-weight:700;color:var(--g);text-transform:none}dd{margin:0;overflow-wrap:anywhere}
.empty{color:var(--mut);text-align:center;padding:30px}.note{font-size:12px;color:var(--mut);text-align:center;margin-top:20px}
@media print{header{background:none;color:#000}article{border-color:#999}}
</style></head><body><header><div><h1>Дневник тревоги</h1><p>{SUB}</p></div></header>
<main>{BODY}<p class="note">Только просмотр. Доступ открыл владелец дневника и может закрыть его в любой момент.</p></main></body></html>"""


async def index(request):
    resp = web.FileResponse(STATIC / "index.html")
    resp.headers["Cache-Control"] = "no-cache"
    return resp


REPO_URL = "https://github.com/Petr1kk/anxiety-diary"
GIT_COMMIT = "".join(ch for ch in os.environ.get("GIT_COMMIT", "") if ch.isalnum())[:12]


async def help_page(request):
    ver = (f'<a href="{REPO_URL}/commit/{GIT_COMMIT}"><code>{GIT_COMMIT}</code></a>'
           if GIT_COMMIT else "неизвестна")
    text = (STATIC / "help.html").read_text(encoding="utf-8").replace("{{VERSION}}", ver)
    return web.Response(text=text, content_type="text/html", headers={"Cache-Control": "no-cache"})


async def health(request):
    return web.Response(text="ok")


def make_app() -> web.Application:
    app = web.Application(middlewares=[auth_mw], client_max_size=16 * 1024 * 1024)
    app.router.add_get("/", index)
    app.router.add_get("/health", health)
    app.router.add_get("/api/state", api_state)
    app.router.add_put("/api/entries/{id}", api_put_entry)
    app.router.add_delete("/api/entries/{id}", api_delete_entry)
    app.router.add_put("/api/quick", api_put_quick)
    app.router.add_put("/api/settings", api_settings)
    app.router.add_post("/api/import", api_import)
    app.router.add_post("/api/send/report", api_send_report)
    app.router.add_post("/api/voice/{id}/{idx}", api_send_voice)
    app.router.add_post("/api/pin/unlock", api_pin_unlock)
    app.router.add_put("/api/pin", api_pin_set)
    app.router.add_delete("/api/pin", api_pin_delete)
    app.router.add_post("/api/shares", api_share_create)
    app.router.add_delete("/api/shares/{id}", api_share_delete)
    app.router.add_post("/api/shares/{id}/send", api_share_send)
    app.router.add_get("/s/{token}", share_page)
    app.router.add_post("/api/pin/recover", api_pin_recover)
    app.router.add_post("/api/trust/invite", api_trust_invite)
    app.router.add_delete("/api/trust", api_trust_delete)
    app.router.add_get("/help", help_page)
    app.router.add_delete("/api/me", api_delete_me)
    return app


# ---------------------------------------------------------------- напоминания

async def reminders_loop():
    while True:
        try:
            await check_reminders()
        except Exception:
            log.exception("reminders failed")
        await asyncio.sleep(300)


async def check_reminders():
    # 1) открытая запись висит долго — спросить, отпустило ли
    for r in db.open_to_nudge(now_ms() - NUDGE_AFTER_MIN * 60_000):
        uid = r["uid"]
        if not r["reminders"]:
            db.mark_nudged(uid, r["id"])
            continue
        sit = short(r["data"].get("sit") or "без названия")
        try:
            await bot.send_message(uid, f"Запись «{sit}» всё ещё «в процессе». Отпустило? Можно подвести итог.",
                                   reply_markup=open_kb("Подвести итог"))
        except Exception:
            log.warning("nudge failed")
        db.mark_nudged(uid, r["id"])

    now = datetime.now(TZ)

    # раз в день: удалить записи старше срока, который выбрал пользователь
    if db.get_meta("purge_day") != now.strftime("%Y-%m-%d"):
        db.set_meta("purge_day", now.strftime("%Y-%m-%d"))
        n = db.purge_old()
        if n:
            log.info("purged %d old entries", n)

    # 2) статистика админам раз в день
    today = now.strftime("%Y-%m-%d")
    if ADMINS and now.hour >= STATS_HOUR and db.get_meta("stats_sent") != today:
        db.set_meta("stats_sent", today)
        text = stats_text(now)
        for aid in ADMINS:
            try:
                await bot.send_message(aid, text)
            except Exception:
                log.warning("stats to admin failed (он нажал /start в боте?)")

    # 3) вечером: если за день не было ни одной записи
    if now.hour != REMIND_HOUR:
        return
    day_start = int(now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp() * 1000)
    for u in db.all_users():
        uid = u["uid"]
        if not u["reminders"] or u["last_remind"] == today or not allowed(uid):
            continue
        db.set_last_remind(uid, today)
        if db.count_since(uid, day_start):
            continue
        try:
            await bot.send_message(uid, "Как прошёл день? Если была тревога — запиши пару слов, пока помнишь.",
                                   reply_markup=open_kb())
        except Exception:
            log.warning("reminder failed")


# ---------------------------------------------------------------- запуск

async def main():
    global BOT_USERNAME
    try:
        BOT_USERNAME = (await bot.get_me()).username or ""
    except Exception:
        log.warning("get_me failed")
    if WEBAPP_URL:
        try:
            await bot.set_chat_menu_button(menu_button=MenuButtonWebApp(text="Дневник", web_app=WebAppInfo(url=WEBAPP_URL)))
        except Exception:
            log.warning("could not set menu button")
    runner = web.AppRunner(make_app())
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()
    log.info("web on :%s, webapp url %s", PORT, WEBAPP_URL or "(не задан)")
    asyncio.create_task(reminders_loop())
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
