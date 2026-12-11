"""Хранилище: один файл SQLite, в котором нет ничего читаемого о людях.

Как защищено (если утечёт файл базы или бэкап):
- Telegram ID нигде не хранится открыто. Вместо него — «псевдоним»:
  HMAC-SHA256(секрет, telegram_id). По псевдониму нельзя узнать ID,
  а без секрета нельзя даже проверить догадку «это вот этот человек».
- Чтобы бот мог написать человеку (напоминание, отчёт), его chat id
  лежит в зашифрованном виде.
- Содержимое записей и быстрые ответы зашифрованы (AES-256-GCM).
  Каждая запись «привязана» к своему владельцу и id: подменить или
  переставить зашифрованные записи между людьми не получится.
- Открытыми остаются только время записи и флаг «в процессе» —
  они нужны серверу для сортировки, напоминаний и статистики.

Секрет — MASTER_KEY в .env. Он НЕ хранится в базе и не попадает в бэкапы.
Потеряешь MASTER_KEY — данные не расшифровать. Храни копию в менеджере паролей.
"""
import base64
import hashlib
import hmac
import json
import os
import sqlite3
import time

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    h           TEXT PRIMARY KEY,          -- псевдоним пользователя
    chat        TEXT NOT NULL,             -- зашифрованный chat id
    quick       TEXT,                      -- зашифрованные быстрые ответы
    reminders   INTEGER NOT NULL DEFAULT 1,
    last_remind TEXT,
    created     INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS entries (
    h        TEXT    NOT NULL,
    id       TEXT    NOT NULL,
    ts       INTEGER NOT NULL,
    open     INTEGER NOT NULL DEFAULT 0,
    nudged   INTEGER NOT NULL DEFAULT 0,
    data     TEXT    NOT NULL,             -- зашифрованная запись
    updated  INTEGER NOT NULL,
    PRIMARY KEY (h, id)
);
CREATE INDEX IF NOT EXISTS entries_h_ts ON entries(h, ts);
CREATE TABLE IF NOT EXISTS activity (
    h   TEXT NOT NULL,
    day TEXT NOT NULL,
    PRIMARY KEY (h, day)
);
CREATE TABLE IF NOT EXISTS shares (
    sid      TEXT PRIMARY KEY,             -- sha256 от токена ссылки (сам токен в базе не лежит открыто)
    h        TEXT NOT NULL,
    token    TEXT NOT NULL,                -- зашифрованный токен (чтобы владелец мог скопировать ссылку снова)
    days     INTEGER NOT NULL,             -- 0 = все записи, иначе последние N дней
    created  INTEGER NOT NULL,
    expires  INTEGER,                      -- unix-время или NULL = бессрочно
    views    INTEGER NOT NULL DEFAULT 0,
    last_view INTEGER
);
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);
"""


def _derive(master: str, label: bytes) -> bytes:
    return hmac.new(master.encode(), label, hashlib.sha256).digest()


class DB:
    def __init__(self, path: str, master_key: str):
        if not master_key or len(master_key) < 32:
            raise SystemExit("MASTER_KEY не задан или слишком короткий (нужно 32+ символа). См. README.")
        self._pepper = _derive(master_key, b"user-id-pseudonym")
        self._aead = AESGCM(_derive(master_key, b"data-encryption"))
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA secure_delete=ON")  # удалённое затирается в файле, а не просто помечается
        self.conn.executescript(SCHEMA)
        for col in ("pin TEXT", "pin_fails INTEGER NOT NULL DEFAULT 0", "pin_until INTEGER NOT NULL DEFAULT 0"):
            try:
                self.conn.execute(f"ALTER TABLE users ADD COLUMN {col}")
            except sqlite3.OperationalError:
                pass  # колонка уже есть
        self.conn.commit()
        self._check_key()

    # --- шифрование
    def h(self, uid: int) -> str:
        return hmac.new(self._pepper, str(int(uid)).encode(), hashlib.sha256).hexdigest()

    def _enc(self, obj, aad: str) -> str:
        nonce = os.urandom(12)
        ct = self._aead.encrypt(nonce, json.dumps(obj, ensure_ascii=False).encode(), aad.encode())
        return base64.b64encode(nonce + ct).decode()

    def _dec(self, blob: str, aad: str):
        raw = base64.b64decode(blob)
        return json.loads(self._aead.decrypt(raw[:12], raw[12:], aad.encode()))

    def _check_key(self) -> None:
        """Защита от запуска с другим ключом: иначе старые данные молча станут нечитаемыми."""
        probe = self.get_meta("key_check")
        if probe is None:
            self.set_meta("key_check", self._enc("ok", "key_check"))
            return
        try:
            self._dec(probe, "key_check")
        except Exception:
            raise SystemExit("MASTER_KEY не подходит к этой базе. Верни прежний ключ в .env.")

    # --- служебное
    def get_meta(self, key: str) -> str | None:
        r = self.conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return r["value"] if r else None

    def set_meta(self, key: str, value: str) -> None:
        self.conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES(?, ?)", (key, value))
        self.conn.commit()

    # --- пользователи
    def ensure_user(self, uid: int) -> None:
        h = self.h(uid)
        self.conn.execute("INSERT OR IGNORE INTO users(h, chat, created) VALUES(?, ?, ?)",
                          (h, self._enc(int(uid), "chat:" + h), int(time.time())))
        self.conn.commit()

    def get_user(self, uid: int) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM users WHERE h=?", (self.h(uid),)).fetchone()

    def all_users(self) -> list[dict]:
        """Для рассылки напоминаний: расшифровывает chat id."""
        out = []
        for r in self.conn.execute("SELECT * FROM users").fetchall():
            try:
                out.append({**dict(r), "uid": self._dec(r["chat"], "chat:" + r["h"])})
            except Exception:
                continue
        return out

    def get_quick(self, uid: int) -> dict | None:
        h = self.h(uid)
        r = self.conn.execute("SELECT quick FROM users WHERE h=?", (h,)).fetchone()
        return self._dec(r["quick"], "quick:" + h) if r and r["quick"] else None

    def set_quick(self, uid: int, quick: dict) -> None:
        self.ensure_user(uid)
        h = self.h(uid)
        self.conn.execute("UPDATE users SET quick=? WHERE h=?", (self._enc(quick, "quick:" + h), h))
        self.conn.commit()

    def set_reminders(self, uid: int, on: bool) -> None:
        self.ensure_user(uid)
        self.conn.execute("UPDATE users SET reminders=? WHERE h=?", (1 if on else 0, self.h(uid)))
        self.conn.commit()

    def set_last_remind(self, uid: int, day: str) -> None:
        self.conn.execute("UPDATE users SET last_remind=? WHERE h=?", (day, self.h(uid)))
        self.conn.commit()

    # --- записи
    def _aad(self, h: str, eid: str) -> str:
        return f"entry:{h}:{eid}"

    def list_entries(self, uid: int) -> list[dict]:
        h = self.h(uid)
        out = []
        for r in self.conn.execute("SELECT id, data FROM entries WHERE h=? ORDER BY ts DESC", (h,)).fetchall():
            try:
                out.append({**self._dec(r["data"], self._aad(h, r["id"])), "id": r["id"]})
            except Exception:
                continue
        return out

    def get_entry(self, uid: int, eid: str) -> dict | None:
        h = self.h(uid)
        r = self.conn.execute("SELECT data FROM entries WHERE h=? AND id=?", (h, eid)).fetchone()
        return {**self._dec(r["data"], self._aad(h, eid)), "id": eid} if r else None

    def put_entry(self, uid: int, eid: str, data: dict) -> None:
        self.ensure_user(uid)
        h = self.h(uid)
        data = {k: v for k, v in data.items() if k != "id"}
        ts = int(data.get("ts") or time.time() * 1000)
        data["ts"] = ts
        is_open = 1 if data.get("open") else 0
        old = self.conn.execute("SELECT open, nudged FROM entries WHERE h=? AND id=?", (h, eid)).fetchone()
        nudged = old["nudged"] if old and old["open"] and is_open else 0
        self.conn.execute(
            "INSERT OR REPLACE INTO entries(h, id, ts, open, nudged, data, updated) VALUES(?,?,?,?,?,?,?)",
            (h, eid, ts, is_open, nudged, self._enc(data, self._aad(h, eid)), int(time.time())),
        )
        self.conn.commit()

    def delete_entry(self, uid: int, eid: str) -> None:
        self.conn.execute("DELETE FROM entries WHERE h=? AND id=?", (self.h(uid), eid))
        self.conn.commit()

    def latest_open(self, uid: int) -> dict | None:
        h = self.h(uid)
        r = self.conn.execute("SELECT id, data FROM entries WHERE h=? AND open=1 ORDER BY ts DESC LIMIT 1",
                              (h,)).fetchone()
        return {**self._dec(r["data"], self._aad(h, r["id"])), "id": r["id"]} if r else None

    def open_to_nudge(self, older_than_ms: int) -> list[dict]:
        rows = self.conn.execute(
            "SELECT e.h, e.id, e.data, u.chat, u.reminders FROM entries e JOIN users u ON u.h=e.h "
            "WHERE e.open=1 AND e.nudged=0 AND e.ts<?", (older_than_ms,)
        ).fetchall()
        out = []
        for r in rows:
            try:
                out.append({"uid": self._dec(r["chat"], "chat:" + r["h"]), "id": r["id"], "reminders": r["reminders"],
                            "data": self._dec(r["data"], self._aad(r["h"], r["id"]))})
            except Exception:
                continue
        return out

    def mark_nudged(self, uid: int, eid: str) -> None:
        self.conn.execute("UPDATE entries SET nudged=1 WHERE h=? AND id=?", (self.h(uid), eid))
        self.conn.commit()

    def count_since(self, uid: int, since_ms: int) -> int:
        return self.conn.execute("SELECT COUNT(*) FROM entries WHERE h=? AND ts>=?",
                                 (self.h(uid), since_ms)).fetchone()[0]

    # --- статистика (только количества)
    def mark_active(self, uid: int, day: str) -> None:
        self.conn.execute("INSERT OR IGNORE INTO activity(h, day) VALUES(?, ?)", (self.h(uid), day))
        self.conn.commit()

    def stats(self, day: str, week_from: str, day_start: int, day_end: int, exclude: set[int]) -> dict:
        ex = [self.h(x) for x in exclude] or [""]
        marks = ",".join("?" * len(ex))

        def q(sql, *a):
            return self.conn.execute(sql.replace("{EX}", marks), (*ex, *a)).fetchone()[0]

        return {
            "users": q("SELECT COUNT(*) FROM users WHERE h NOT IN ({EX})"),
            "new": q("SELECT COUNT(*) FROM users WHERE h NOT IN ({EX}) AND created>=? AND created<?",
                     day_start // 1000, day_end // 1000),
            "dau": q("SELECT COUNT(DISTINCT h) FROM activity WHERE h NOT IN ({EX}) AND day=?", day),
            "wau": q("SELECT COUNT(DISTINCT h) FROM activity WHERE h NOT IN ({EX}) AND day>=? AND day<=?",
                     week_from, day),
            "entries": q("SELECT COUNT(*) FROM entries WHERE h NOT IN ({EX}) AND ts>=? AND ts<?", day_start, day_end),
            "entries_total": q("SELECT COUNT(*) FROM entries WHERE h NOT IN ({EX})"),
            "open": q("SELECT COUNT(*) FROM entries WHERE h NOT IN ({EX}) AND open=1"),
        }

    # --- PIN-код (хранится только хэш scrypt с солью)
    def has_pin(self, uid: int) -> bool:
        r = self.conn.execute("SELECT pin FROM users WHERE h=?", (self.h(uid),)).fetchone()
        return bool(r and r["pin"])

    def set_pin(self, uid: int, pin: str | None) -> None:
        self.ensure_user(uid)
        val = None
        if pin:
            salt = os.urandom(16)
            dk = hashlib.scrypt(pin.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32)
            val = salt.hex() + ":" + dk.hex()
        self.conn.execute("UPDATE users SET pin=?, pin_fails=0, pin_until=0 WHERE h=?", (val, self.h(uid)))
        self.conn.commit()

    def check_pin(self, uid: int, pin: str) -> tuple[bool, int]:
        """(верно?, сколько секунд ждать). После 5 ошибок — пауза, каждая следующая ошибка её удваивает."""
        h = self.h(uid)
        r = self.conn.execute("SELECT pin, pin_fails, pin_until FROM users WHERE h=?", (h,)).fetchone()
        if not r or not r["pin"]:
            return True, 0
        now = int(time.time())
        if r["pin_until"] > now:
            return False, r["pin_until"] - now
        salt, dk = r["pin"].split(":")
        calc = hashlib.scrypt(pin.encode(), salt=bytes.fromhex(salt), n=2**14, r=8, p=1, dklen=32).hex()
        if hmac.compare_digest(calc, dk):
            self.conn.execute("UPDATE users SET pin_fails=0, pin_until=0 WHERE h=?", (h,))
            self.conn.commit()
            return True, 0
        fails = r["pin_fails"] + 1
        wait = 0 if fails < 5 else min(60 * 2 ** (fails - 5), 24 * 3600)
        self.conn.execute("UPDATE users SET pin_fails=?, pin_until=? WHERE h=?", (fails, now + wait if wait else 0, h))
        self.conn.commit()
        return False, wait

    # --- ссылки для психолога
    def add_share(self, uid: int, token: str, days: int, expires: int | None) -> None:
        h = self.h(uid)
        sid = hashlib.sha256(token.encode()).hexdigest()
        self.conn.execute("INSERT INTO shares(sid, h, token, days, created, expires) VALUES(?,?,?,?,?,?)",
                          (sid, h, self._enc(token, "share:" + h), days, int(time.time()), expires))
        self.conn.commit()

    def list_shares(self, uid: int) -> list[dict]:
        h = self.h(uid)
        out = []
        for r in self.conn.execute("SELECT * FROM shares WHERE h=? ORDER BY created DESC", (h,)).fetchall():
            if r["expires"] and r["expires"] < time.time():
                continue
            out.append({"id": r["sid"][:16], "token": self._dec(r["token"], "share:" + h), "days": r["days"],
                        "created": r["created"], "expires": r["expires"], "views": r["views"],
                        "last_view": r["last_view"]})
        return out

    def delete_share(self, uid: int, short_id: str) -> None:
        self.conn.execute("DELETE FROM shares WHERE h=? AND substr(sid,1,16)=?", (self.h(uid), short_id))
        self.conn.commit()

    def open_share(self, token: str) -> dict | None:
        """По токену из ссылки: владелец (псевдоним + chat id), период. Отмечает просмотр."""
        sid = hashlib.sha256(token.encode()).hexdigest()
        r = self.conn.execute("SELECT s.*, u.chat FROM shares s JOIN users u ON u.h=s.h WHERE s.sid=?", (sid,)).fetchone()
        if not r or (r["expires"] and r["expires"] < time.time()):
            return None
        self.conn.execute("UPDATE shares SET views=views+1, last_view=? WHERE sid=?", (int(time.time()), sid))
        self.conn.commit()
        return {"h": r["h"], "uid": self._dec(r["chat"], "chat:" + r["h"]), "days": r["days"],
                "first_view": r["views"] == 0, "expires": r["expires"]}
