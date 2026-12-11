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
from texts import MOODS, t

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
NUDGE_AFTER_MIN = int(os.environ.get("NUDGE_AFTER_MIN", "120"))
PORT = int(os.environ.get("PORT", "8080"))
STATIC = Path(__file__).parent / "static"
MAX_BODY = 512 * 1024

db = DB(DB_PATH, os.environ.get("MASTER_KEY", ""))
bot = Bot(BOT_TOKEN)
dp = Dispatcher()


BOT_USERNAME = ""


def help_url(lang: str = "ru") -> str:
    return f"{WEBAPP_URL}/help" + ("?lang=uk" if lang == "uk" else "") if WEBAPP_URL else ""


def allowed(uid: int) -> bool:
    return not ALLOWED or uid in ALLOWED


def init_user(uid: int, lang_code: str | None = None) -> None:
    """Создаёт пользователя; при первом контакте берёт язык из Telegram."""
    db.ensure_user(uid)
    if not db.has_prefs(uid):
        p = db.get_prefs(uid)
        p["lang"] = "uk" if (lang_code or "").startswith("uk") else "ru"
        db.set_prefs(uid, p)


def lang_of(uid: int) -> str:
    return db.get_prefs(uid).get("lang", "ru")


def open_kb(lang: str = "ru", key: str = "open") -> InlineKeyboardMarkup | None:
    if not WEBAPP_URL:
        return None
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=t(lang, key), web_app=WebAppInfo(url=WEBAPP_URL))]])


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


def sit_of(e: dict, lang: str) -> str:
    parts = [x for x in (e.get("sitQ") or []) if isinstance(x, str)] + ([e["sit"]] if e.get("sit") else [])
    return short(", ".join(parts) or t(lang, "untitled"))


# ---------------------------------------------------------------- бот

@dp.message(CommandStart(deep_link=True, magic=F.args.startswith("trust_")))
async def cmd_start_trust(m: Message):
    token = m.text.split(maxsplit=1)[1][len("trust_"):][:64]
    inv = db.find_invite(token)
    lang = "uk" if (m.from_user.language_code or "").startswith("uk") else "ru"
    if not inv:
        return await m.answer(t(lang, "trust_invalid"))
    if inv["uid"] == m.from_user.id:
        return await m.answer(t(lang, "trust_self"))
    lang = lang_of(inv["uid"])
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=t(lang, "trust_yes"), callback_data="trust_ok:" + token),
        InlineKeyboardButton(text=t(lang, "trust_no"), callback_data="trust_no:" + token)]])
    await m.answer(t(lang, "trust_ask") + t(lang, "trust_rules"), reply_markup=kb)


@dp.callback_query(F.data.startswith("trust_"))
async def cb_trust(c: CallbackQuery):
    action, token = c.data.split(":", 1)
    inv = db.find_invite(token)
    if not inv:
        await c.message.edit_text(t("ru", "trust_invalid"))
        return await c.answer()
    lang = lang_of(inv["uid"])
    if action == "trust_no":
        await c.message.edit_text(t(lang, "trust_declined"))
        try:
            await bot.send_message(inv["uid"], t(lang, "trust_declined_owner"))
        except Exception:
            pass
        return await c.answer()
    name = (c.from_user.first_name or t(lang, "no_name"))[:64]
    db.set_trusted(inv["uid"], c.from_user.id, name)
    code = db.recovery_code(inv["uid"])
    await c.message.edit_text(t(lang, "trust_done"))
    if code:
        await bot.send_message(c.from_user.id, t(lang, "trust_code", code=code) + t(lang, "trust_rules"), parse_mode="HTML")
    try:
        await bot.send_message(inv["uid"], t(lang, "trust_owner_ok", name=name))
    except Exception:
        pass
    await c.answer()


async def notify_trusted(uid: int, key: str, **kw) -> None:
    tr = db.get_trusted(uid)
    if tr:
        lang = lang_of(uid)
        text = t(lang, key, **kw) + (t(lang, "trust_rules") if key == "trust_new_code" else "")
        try:
            await bot.send_message(tr["chat"], text, parse_mode="HTML")
        except Exception:
            log.warning("trusted notify failed")


@dp.message(CommandStart())
async def cmd_start(m: Message):
    if not allowed(m.from_user.id):
        return await m.answer(t("ru", "closed"))
    init_user(m.from_user.id, m.from_user.language_code)
    touch(m.from_user.id)
    lang = lang_of(m.from_user.id)
    await m.answer(t(lang, "start"), reply_markup=open_kb(lang))


@dp.message(Command("resetpin"))
async def cmd_resetpin(m: Message):
    lang = lang_of(m.from_user.id)
    await m.answer(t(lang, "resetpin"), reply_markup=open_kb(lang))


@dp.message(Command("help", "privacy"))
async def cmd_help(m: Message):
    lang = lang_of(m.from_user.id)
    url = help_url(lang)
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=t(lang, "help_btn"), url=url)]]) if url else None
    await m.answer(t(lang, "help"), reply_markup=kb)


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
    init_user(m.from_user.id, m.from_user.language_code)
    p = db.get_prefs(m.from_user.id)
    any_on = p["morning"]["on"] or p["evening"]["on"] or p["nudge"]
    if any_on:
        p["morning"]["on"] = p["evening"]["on"] = p["nudge"] = False
    else:
        p["evening"]["on"] = p["nudge"] = True
    db.set_prefs(m.from_user.id, p)
    await m.answer(t(p["lang"], "rem_off" if any_on else "rem_on"))


def sleep_kb(lang: str, day: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=lbl, callback_data=f"ci:s:{i + 1}:{day}") for i, lbl in enumerate(t(lang, "sleep"))]])


def mood_kb(day: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=e, callback_data=f"ci:m:{i + 1}:{day}") for i, e in enumerate(MOODS)]])


@dp.callback_query(F.data.startswith("ci:"))
async def cb_checkin(c: CallbackQuery):
    uid = c.from_user.id
    if not allowed(uid):
        return await c.answer()
    _, kind, val, day = c.data.split(":", 3)
    lang = lang_of(uid)
    v = int(val)
    if kind == "s" and 1 <= v <= 3:
        db.set_checkin(uid, day, {"sleep": v})
        touch(uid)
        await c.message.edit_text(t(lang, "mood_q"), reply_markup=mood_kb(day))
    elif kind == "m" and 1 <= v <= 5:
        ci = db.set_checkin(uid, day, {"mood": v})
        sleep = t(lang, "sleep")[ci["sleep"] - 1].split(" ", 1)[0] if ci.get("sleep") else "—"
        await c.message.edit_text(t(lang, "ci_done", sleep=sleep, mood=MOODS[v - 1]))
    await c.answer()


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
    init_user(m.from_user.id, m.from_user.language_code)
    lang = lang_of(m.from_user.id)
    media = m.voice or m.audio or m.video_note
    kind = "voice" if m.voice else "audio" if m.audio else "video_note"
    entry, created = await attach_to_open(
        m.from_user.id, "voice", {"tg": media.file_id, "kind": kind, "dur": getattr(media, "duration", 0) or 0}
    )
    text = t(lang, "voice_new") if created else t(lang, "voice_add", sit=sit_of(entry, lang))
    await m.reply(text, reply_markup=open_kb(lang))


@dp.message(F.text & ~F.text.startswith("/"))
async def on_text(m: Message):
    if not allowed(m.from_user.id):
        return
    init_user(m.from_user.id, m.from_user.language_code)
    lang = lang_of(m.from_user.id)
    entry, created = await attach_to_open(m.from_user.id, "text", m.text.strip()[:4000])
    text = t(lang, "text_new") if created else t(lang, "text_add", sit=sit_of(entry, lang))
    await m.reply(text, reply_markup=open_kb(lang))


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
        resp = await handler(request)
        if request.path.startswith("/static/"):
            resp.headers["Cache-Control"] = "no-cache"
        return resp
    user = validate_init_data(request.headers.get("X-Telegram-Init-Data", ""), BOT_TOKEN)
    if not user:
        return web.json_response({"error": "unauthorized"}, status=401)
    if not allowed(user["id"]):
        return web.json_response({"error": "forbidden"}, status=403)
    request["uid"] = user["id"]
    init_user(user["id"], user.get("language_code"))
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
                              "prefs": db.get_prefs(uid), "checkins": db.get_checkins(uid),
                              "pin": bool(u["pin"]), "retain": u["retain"],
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
    await notify_trusted(uid, "trust_new_code", code=code)
    return web.json_response({"ok": True, "token": tok, "code": code})


async def api_pin_delete(request):
    uid = request["uid"]
    db.set_pin(uid, None)
    drop_sessions(db.h(uid))
    await notify_trusted(uid, "trust_pin_off")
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
    await notify_trusted(uid, "trust_pin_reset")
    db.clear_trusted(uid)
    try:
        await bot.send_message(uid, t(lang_of(uid), "pin_reset_owner"))
    except Exception:
        pass
    return web.json_response({"ok": True})


async def api_delete_me(request):
    uid = request["uid"]
    await notify_trusted(uid, "trust_wiped")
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
    await notify_trusted(uid, "trust_removed")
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
    lang = lang_of(request["uid"])
    period = t(lang, "period_days", n=x["days"]) if x["days"] else t(lang, "period_all")
    await bot.send_message(request["uid"], t(lang, "share_sent", period=period, url=share_view(x)["url"]),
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


CHEER_THEMES = {"cats", "dogs", "nature", "space", "food", "music", "anime", "memes"}


def clean_prefs(cur: dict, body: dict) -> dict:
    """Принимает только известные настройки с допустимыми значениями."""
    p = json.loads(json.dumps(cur))
    if body.get("lang") in ("ru", "uk"):
        p["lang"] = body["lang"]
    if body.get("theme") in ("auto", "light", "dark"):
        p["theme"] = body["theme"]
    if body.get("accent") in ("green", "blue", "violet", "orange", "rose"):
        p["accent"] = body["accent"]
    if "onboarded" in body:
        p["onboarded"] = bool(body["onboarded"])
    for k, lo, hi in (("morning", 5, 12), ("evening", 17, 23)):
        v = body.get(k)
        if isinstance(v, dict):
            if "on" in v:
                p[k]["on"] = bool(v["on"])
            if isinstance(v.get("h"), int) and lo <= v["h"] <= hi:
                p[k]["h"] = v["h"]
            if v.get("m") in (0, 15, 30, 45):
                p[k]["m"] = v["m"]
    if "nudge" in body:
        p["nudge"] = bool(body["nudge"])
    c = body.get("cheer")
    if isinstance(c, dict):
        if "on" in c:
            p["cheer"]["on"] = bool(c["on"])
        if isinstance(c.get("themes"), list):
            p["cheer"]["themes"] = [x for x in c["themes"] if x in CHEER_THEMES][:8] or ["cats"]
        if c.get("tone") in ("soft", "fun"):
            p["cheer"]["tone"] = c["tone"]
        if "mat" in c:
            p["cheer"]["mat"] = bool(c["mat"])
    if isinstance(body.get("helps"), list):
        p["helps"] = [str(x).strip()[:140] for x in body["helps"] if str(x).strip()][:20]
    return p


async def api_prefs(request):
    uid = request["uid"]
    p = clean_prefs(db.get_prefs(uid), await read_json(request))
    db.set_prefs(uid, p)
    return web.json_response({"ok": True, "prefs": p})


async def api_checkin(request):
    body = await read_json(request)
    day = str(body.get("day", ""))
    try:
        datetime.strptime(day, "%Y-%m-%d")
    except ValueError:
        raise web.HTTPBadRequest(text="bad day")
    patch = {}
    if isinstance(body.get("sleep"), int) and 1 <= body["sleep"] <= 3:
        patch["sleep"] = body["sleep"]
    if isinstance(body.get("mood"), int) and 1 <= body["mood"] <= 5:
        patch["mood"] = body["mood"]
    return web.json_response({"ok": True, "checkin": db.set_checkin(request["uid"], day, patch)})


async def api_settings(request):
    body = await read_json(request)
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
    caption = t(lang_of(uid), "voice_caption", when=when)
    kind = v.get("kind")
    if kind == "audio":
        await bot.send_audio(uid, v["tg"], caption=caption)
    elif kind == "video_note":
        await bot.send_video_note(uid, v["tg"])
    else:
        await bot.send_voice(uid, v["tg"], caption=caption)
    return web.json_response({"ok": True})


def fmt_dt(ms: int, lang: str) -> str:
    d = datetime.fromtimestamp(ms / 1000, TZ)
    return f"{d.day} {t(lang, 'months')[d.month - 1]}, {d:%H:%M}"


def fmt_dur(ms: int, lang: str) -> str:
    m = max(0, round(ms / 60000))
    mn, hh = t(lang, "min"), t(lang, "h")
    return t(lang, "dur_lt") if m < 1 else f"{m} {mn}" if m < 60 else f"{m // 60} {hh}" + (f" {m % 60} {mn}" if m % 60 else "")


def val(e: dict, a: str, b: str) -> str:
    items = [x for x in (e.get(a) or []) if isinstance(x, str)]
    return ", ".join([*items, *([e[b]] if e.get(b) else [])])


def level_color(lv) -> str:
    if lv is None:
        return "#9aa79f"
    return f"hsl({round(140 - lv * 13)} {55 + lv * 2}% {44 if lv > 6 else 40}%)"


def share_html(lang: str, sub: str, body: str) -> str:
    return (SHARE_HTML.replace("{LANG}", lang).replace("{TITLE}", t(lang, "sh_title")).replace("{H1}", t(lang, "sh_h1"))
            .replace("{NOTE}", t(lang, "sh_note")).replace("{SUB}", sub).replace("{BODY}", body))


async def share_page(request):
    s = db.open_share(request.match_info["token"][:64])
    headers = {"Cache-Control": "no-store", "X-Robots-Tag": "noindex, nofollow", "Referrer-Policy": "no-referrer"}
    esc = html.escape
    if not s:
        return web.Response(text=share_html("ru", "", f'<p class="empty">{t("ru", "sh_invalid")}</p>'),
                            content_type="text/html", headers=headers, status=404)
    lang = lang_of(s["uid"])
    if s["first_view"]:
        try:
            await bot.send_message(s["uid"], t(lang, "share_opened"))
        except Exception:
            pass
    rows = [e for e in db.list_entries(s["uid"])
            if not s["days"] or e.get("ts", 0) >= (time.time() - s["days"] * 86400) * 1000]
    lv = [e["level"] for e in rows if isinstance(e.get("level"), int)]
    sub = " · ".join(x for x in [t(lang, "sh_last", n=s["days"]) if s["days"] else t(lang, "sh_all"),
                                 t(lang, "sh_count", n=len(rows)),
                                 t(lang, "sh_avg", v=f"{sum(lv) / len(lv):.1f}") if lv else ""] if x)
    parts = []
    for e in rows:
        l0, l1 = e.get("level"), e.get("levelEnd")
        badge = f"{'–' if l0 is None else l0}→{l1}" if l1 is not None else ("–" if l0 is None else str(l0))
        meta = fmt_dt(e.get("ts", 0), lang)
        if e.get("open"):
            meta += " · " + t(lang, "sh_open")
        elif e.get("endTs"):
            meta += " · " + t(lang, "sh_dur", d=fmt_dur(e["endTs"] - e["ts"], lang))
        body_parts = [x for x in (e.get("bodyMap") or []) if isinstance(x, str)]
        fields = [("f_sit", val(e, "sitQ", "sit")),
                  ("f_body", ", ".join(x for x in [", ".join(body_parts), val(e, "body", "bodyT")] if x)),
                  ("f_th", val(e, "thQ", "th")), ("f_help", val(e, "help", "helpT")),
                  ("f_note", val(e, "noteQ", "note")), ("f_sum", e.get("summary") or "")]
        dl = "".join(f"<dt>{esc(t(lang, k))}</dt><dd>{esc(str(v))}</dd>" for k, v in fields if v)
        if any(isinstance(v, dict) for v in e.get("voice", [])):
            dl += f"<dt>{t(lang, 'sh_voice')}</dt><dd>{t(lang, 'sh_voice_v')}</dd>"
        parts.append(f'<article><div class="b" style="background:{level_color(l1 if l1 is not None else l0)}">{esc(badge)}</div>'
                     f'<div><div class="m">{esc(meta)}</div><dl>{dl}</dl></div></article>')
    body = "".join(parts) or f'<p class="empty">{t(lang, "sh_empty")}</p>'
    return web.Response(text=share_html(lang, esc(sub), body), content_type="text/html", headers=headers)


SHARE_HTML = """<!DOCTYPE html><html lang="{LANG}"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex,nofollow"><title>{TITLE}</title>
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
</style></head><body><header><div><h1>{H1}</h1><p>{SUB}</p></div></header>
<main>{BODY}<p class="note">{NOTE}</p></main></body></html>"""


async def index(request):
    resp = web.FileResponse(STATIC / "index.html")
    resp.headers["Cache-Control"] = "no-cache"
    return resp


async def help_page(request):
    name = "help_uk.html" if request.query.get("lang") == "uk" else "help.html"
    resp = web.FileResponse(STATIC / name)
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
    app.router.add_put("/api/prefs", api_prefs)
    app.router.add_put("/api/checkin", api_checkin)
    app.router.add_static("/static/", STATIC)
    return app


# ---------------------------------------------------------------- напоминания

async def reminders_loop():
    while True:
        try:
            await check_reminders()
        except Exception:
            log.exception("reminders failed")
        await asyncio.sleep(300)


def in_window(now: datetime, h: int, m: int, hours: int = 3) -> bool:
    start = now.replace(hour=h, minute=m, second=0, microsecond=0)
    return start <= now < start + timedelta(hours=hours)


async def check_reminders():
    now = datetime.now(TZ)
    today = now.strftime("%Y-%m-%d")

    # 1) открытая запись висит долго — спросить, отпустило ли
    for r in db.open_to_nudge(now_ms() - NUDGE_AFTER_MIN * 60_000):
        uid = r["uid"]
        p = db.get_prefs(uid)
        if p["nudge"] and allowed(uid):
            try:
                await bot.send_message(uid, t(p["lang"], "nudge", sit=sit_of(r["data"], p["lang"])),
                                       reply_markup=open_kb(p["lang"], "open_finish"))
            except Exception:
                log.warning("nudge failed")
        db.mark_nudged(uid, r["id"])

    # раз в день: удалить записи старше срока, который выбрал пользователь
    if db.get_meta("purge_day") != today:
        db.set_meta("purge_day", today)
        n = db.purge_old()
        if n:
            log.info("purged %d old entries", n)

    # 2) статистика админам раз в день
    if ADMINS and now.hour >= STATS_HOUR and db.get_meta("stats_sent") != today:
        db.set_meta("stats_sent", today)
        text = stats_text(now)
        for aid in ADMINS:
            try:
                await bot.send_message(aid, text)
            except Exception:
                log.warning("stats to admin failed (он нажал /start в боте?)")

    # 3) утренняя отметка и вечернее напоминание — в выбранное пользователем время
    day_start = int(now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp() * 1000)
    for u in db.all_users():
        uid, p = u["uid"], u["prefs"]
        if not allowed(uid):
            continue
        lang = p.get("lang", "ru")
        mo, ev = p["morning"], p["evening"]
        if mo["on"] and u["morning_sent"] != today and in_window(now, mo["h"], mo["m"]):
            db.set_morning_sent(uid, today)
            if not db.get_checkins(uid).get(today, {}).get("mood"):
                try:
                    await bot.send_message(uid, t(lang, "morning"), reply_markup=sleep_kb(lang, today))
                except Exception:
                    log.warning("morning failed")
        if ev["on"] and u["last_remind"] != today and in_window(now, ev["h"], ev["m"]):
            db.set_last_remind(uid, today)
            if not db.count_since(uid, day_start):
                try:
                    await bot.send_message(uid, t(lang, "evening"), reply_markup=open_kb(lang))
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
            await bot.set_chat_menu_button(menu_button=MenuButtonWebApp(text=t("ru", "menu"), web_app=WebAppInfo(url=WEBAPP_URL)))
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
