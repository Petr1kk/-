"""Дневник тревоги: Telegram-бот + мини-апп в одном процессе.

- aiohttp раздаёт мини-апп (static/index.html) и API /api/...
- aiogram принимает сообщения бота (голосовые, текст, команды)
- фоновая задача шлёт напоминания
"""
import asyncio
import json
import logging
import os
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandStart
from aiogram.types import (BufferedInputFile, InlineKeyboardButton, InlineKeyboardMarkup,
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
        "• /reminders — включить или выключить напоминания.",
        reply_markup=open_kb(),
    )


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


async def api_state(request):
    uid = request["uid"]
    u = db.get_user(uid)
    return web.json_response({"entries": db.list_entries(uid), "quick": db.get_quick(uid),
                              "reminders": bool(u["reminders"])})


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


async def index(request):
    resp = web.FileResponse(STATIC / "index.html")
    resp.headers["Cache-Control"] = "no-cache"
    return resp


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
