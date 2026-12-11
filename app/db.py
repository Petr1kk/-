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
CREATE TABLE IF NOT EXISTS checkins (
    h    TEXT NOT NULL,
    day  TEXT NOT NULL,
    data TEXT NOT NULL,                    -- зашифровано: сон, настроение
    PRIMARY KEY (h, day)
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
        for col in ("pin TEXT", "pin_fails INTEGER NOT NULL DEFAULT 0", "pin_until INTEGER NOT NULL DEFAULT 0",
                    "rec TEXT", "rec_enc TEXT", "retain INTEGER NOT NULL DEFAULT 0",
                    "trust_chat TEXT", "trust_name TEXT", "invite TEXT", "invite_exp INTEGER",
                    "prefs TEXT", "morning_sent TEXT"):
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
        """Для рассылки напоминаний: расшифровывает chat id и настройки."""
        out = []
        for r in self.conn.execute("SELECT * FROM users").fetchall():
            try:
                out.append({**dict(r), "uid": self._dec(r["chat"], "chat:" + r["h"]), "prefs": self._prefs_of(r)})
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

    @staticmethod
    def _kdf(secret: str, salt: bytes) -> str:
        return hashlib.scrypt(secret.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32).hex()

    @staticmethod
    def norm_code(code: str) -> str:
        return "".join(ch for ch in code.upper() if ch.isalnum())

    def set_pin(self, uid: int, pin: str | None) -> str | None:
        """Ставит/снимает PIN. При установке возвращает новый код восстановления (показать один раз)."""
        self.ensure_user(uid)
        h = self.h(uid)
        pin_val = rec_val = rec_enc = code = None
        if pin:
            salt = os.urandom(16)
            pin_val = salt.hex() + ":" + self._kdf(pin, salt)
            alphabet = "ABCDEFGHJKMNPQRSTVWXYZ23456789"  # без похожих O/0, I/1, L, U
            raw = "".join(alphabet[b % len(alphabet)] for b in os.urandom(12))
            code = "-".join(raw[i:i + 4] for i in range(0, 12, 4))
            salt2 = os.urandom(16)
            rec_val = salt2.hex() + ":" + self._kdf(raw, salt2)
            rec_enc = self._enc(code, "rec:" + h)  # чтобы отправить копию доверенному человеку
        self.conn.execute("UPDATE users SET pin=?, rec=?, rec_enc=?, pin_fails=0, pin_until=0 WHERE h=?",
                          (pin_val, rec_val, rec_enc, h))
        self.conn.commit()
        return code

    def recovery_code(self, uid: int) -> str | None:
        h = self.h(uid)
        r = self.conn.execute("SELECT rec_enc FROM users WHERE h=?", (h,)).fetchone()
        return self._dec(r["rec_enc"], "rec:" + h) if r and r["rec_enc"] else None

    def _attempt(self, uid: int, field: str, secret: str) -> tuple[bool, int]:
        h = self.h(uid)
        r = self.conn.execute(f"SELECT {field} AS v, pin_fails, pin_until FROM users WHERE h=?", (h,)).fetchone()
        if not r or not r["v"]:
            return False, 0
        now = int(time.time())
        if r["pin_until"] > now:
            return False, r["pin_until"] - now
        salt, dk = r["v"].split(":")
        if hmac.compare_digest(self._kdf(secret, bytes.fromhex(salt)), dk):
            self.conn.execute("UPDATE users SET pin_fails=0, pin_until=0 WHERE h=?", (h,))
            self.conn.commit()
            return True, 0
        fails = r["pin_fails"] + 1
        wait = 0 if fails < 5 else min(60 * 2 ** (fails - 5), 24 * 3600)
        self.conn.execute("UPDATE users SET pin_fails=?, pin_until=? WHERE h=?", (fails, now + wait if wait else 0, h))
        self.conn.commit()
        return False, wait

    def check_recovery(self, uid: int, code: str) -> tuple[bool, int]:
        return self._attempt(uid, "rec", self.norm_code(code))

    def check_pin(self, uid: int, pin: str) -> tuple[bool, int]:
        """(верно?, сколько секунд ждать). После 5 ошибок — пауза, каждая следующая ошибка её удваивает."""
        if not self.has_pin(uid):
            return True, 0
        return self._attempt(uid, "pin", pin)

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

    # --- доверенный человек (хранит копию кода восстановления, не записи)
    def create_invite(self, uid: int, token: str) -> None:
        self.ensure_user(uid)
        self.conn.execute("UPDATE users SET invite=?, invite_exp=? WHERE h=?",
                          (hashlib.sha256(token.encode()).hexdigest(), int(time.time()) + 7 * 86400, self.h(uid)))
        self.conn.commit()

    def find_invite(self, token: str) -> dict | None:
        r = self.conn.execute("SELECT h, chat, invite_exp FROM users WHERE invite=?",
                              (hashlib.sha256(token.encode()).hexdigest(),)).fetchone()
        if not r or (r["invite_exp"] or 0) < time.time():
            return None
        return {"h": r["h"], "uid": self._dec(r["chat"], "chat:" + r["h"])}

    def set_trusted(self, owner_uid: int, chat: int, name: str) -> None:
        h = self.h(owner_uid)
        self.conn.execute("UPDATE users SET trust_chat=?, trust_name=?, invite=NULL, invite_exp=NULL WHERE h=?",
                          (self._enc(int(chat), "tchat:" + h), self._enc(name, "tname:" + h), h))
        self.conn.commit()

    def get_trusted(self, uid: int) -> dict | None:
        h = self.h(uid)
        r = self.conn.execute("SELECT trust_chat, trust_name FROM users WHERE h=?", (h,)).fetchone()
        if not r or not r["trust_chat"]:
            return None
        return {"chat": self._dec(r["trust_chat"], "tchat:" + h), "name": self._dec(r["trust_name"], "tname:" + h)}

    def clear_trusted(self, uid: int) -> None:
        self.conn.execute("UPDATE users SET trust_chat=NULL, trust_name=NULL, invite=NULL, invite_exp=NULL WHERE h=?",
                          (self.h(uid),))
        self.conn.commit()

    # --- срок хранения записей
    def set_retain(self, uid: int, days: int) -> None:
        self.ensure_user(uid)
        self.conn.execute("UPDATE users SET retain=? WHERE h=?", (int(days), self.h(uid)))
        self.conn.commit()

    def purge_old(self) -> int:
        """Удаляет записи старше выбранного пользователем срока и старую статистику активности."""
        n = 0
        now_ms = int(time.time() * 1000)
        for r in self.conn.execute("SELECT h, retain FROM users WHERE retain>0").fetchall():
            n += self.conn.execute("DELETE FROM entries WHERE h=? AND open=0 AND ts<?",
                                   (r["h"], now_ms - r["retain"] * 86400_000)).rowcount
            day_cut = time.strftime("%Y-%m-%d", time.gmtime(time.time() - r["retain"] * 86400))
            self.conn.execute("DELETE FROM checkins WHERE h=? AND day<?", (r["h"], day_cut))
        cutoff = time.strftime("%Y-%m-%d", time.gmtime(time.time() - 60 * 86400))
        self.conn.execute("DELETE FROM activity WHERE day<?", (cutoff,))
        self.conn.commit()
        return n

    def delete_user(self, uid: int) -> None:
        """Полное удаление: записи, ссылки, активность, настройки."""
        h = self.h(uid)
        for t in ("entries", "shares", "activity", "checkins", "users"):
            self.conn.execute(f"DELETE FROM {t} WHERE h=?", (h,))
        self.conn.commit()

    # --- настройки пользователя (зашифрованы)
    DEFAULT_PREFS = {
        "lang": "ru", "theme": "auto", "accent": "green", "onboarded": False,
        "morning": {"on": False, "h": 9, "m": 0},
        "evening": {"on": True, "h": 21, "m": 0},
        "nudge": True,
        "cheer": {"on": False, "themes": ["cats", "dogs", "nature"], "tone": "soft", "mat": False},
        "helps": [],
    }

    def _prefs_of(self, row) -> dict:
        p = json.loads(json.dumps(self.DEFAULT_PREFS))
        if row["prefs"]:
            try:
                saved = self._dec(row["prefs"], "prefs:" + row["h"])
                for k, v in saved.items():
                    if isinstance(v, dict) and isinstance(p.get(k), dict):
                        p[k].update(v)
                    else:
                        p[k] = v
            except Exception:
                pass
        return p

    def get_prefs(self, uid: int) -> dict:
        r = self.get_user(uid)
        return self._prefs_of(r) if r else json.loads(json.dumps(self.DEFAULT_PREFS))

    def set_prefs(self, uid: int, prefs: dict) -> None:
        self.ensure_user(uid)
        h = self.h(uid)
        self.conn.execute("UPDATE users SET prefs=? WHERE h=?", (self._enc(prefs, "prefs:" + h), h))
        self.conn.commit()

    def has_prefs(self, uid: int) -> bool:
        r = self.conn.execute("SELECT prefs FROM users WHERE h=?", (self.h(uid),)).fetchone()
        return bool(r and r["prefs"])

    def set_morning_sent(self, uid: int, day: str) -> None:
        self.conn.execute("UPDATE users SET morning_sent=? WHERE h=?", (day, self.h(uid)))
        self.conn.commit()

    # --- утренние отметки (сон, настроение)
    def get_checkins(self, uid: int) -> dict:
        h = self.h(uid)
        out = {}
        for r in self.conn.execute("SELECT day, data FROM checkins WHERE h=?", (h,)).fetchall():
            try:
                out[r["day"]] = self._dec(r["data"], f"ci:{h}:{r['day']}")
            except Exception:
                continue
        return out

    def set_checkin(self, uid: int, day: str, patch: dict) -> dict:
        self.ensure_user(uid)
        h = self.h(uid)
        cur = self.get_checkins(uid).get(day, {})
        cur.update({k: v for k, v in patch.items() if k in ("sleep", "mood")})
        self.conn.execute("INSERT OR REPLACE INTO checkins(h, day, data) VALUES(?,?,?)",
                          (h, day, self._enc(cur, f"ci:{h}:{day}")))
        self.conn.commit()
        return cur
