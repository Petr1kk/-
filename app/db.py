"""Хранилище: один файл SQLite. Каждая запись дневника хранится как JSON."""
import json
import sqlite3
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id          INTEGER PRIMARY KEY,
    quick       TEXT,
    reminders   INTEGER NOT NULL DEFAULT 1,
    last_remind TEXT,
    created     INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS entries (
    user_id  INTEGER NOT NULL,
    id       TEXT    NOT NULL,
    ts       INTEGER NOT NULL,
    open     INTEGER NOT NULL DEFAULT 0,
    nudged   INTEGER NOT NULL DEFAULT 0,
    data     TEXT    NOT NULL,
    updated  INTEGER NOT NULL,
    PRIMARY KEY (user_id, id)
);
CREATE INDEX IF NOT EXISTS entries_user_ts ON entries(user_id, ts);
"""


class DB:
    def __init__(self, path: str):
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    # --- пользователи
    def ensure_user(self, uid: int) -> None:
        self.conn.execute("INSERT OR IGNORE INTO users(id, created) VALUES(?, ?)", (uid, int(time.time())))
        self.conn.commit()

    def get_user(self, uid: int) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()

    def all_users(self) -> list[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM users").fetchall()

    def get_quick(self, uid: int) -> dict | None:
        row = self.get_user(uid)
        return json.loads(row["quick"]) if row and row["quick"] else None

    def set_quick(self, uid: int, quick: dict) -> None:
        self.ensure_user(uid)
        self.conn.execute("UPDATE users SET quick=? WHERE id=?", (json.dumps(quick, ensure_ascii=False), uid))
        self.conn.commit()

    def set_reminders(self, uid: int, on: bool) -> None:
        self.ensure_user(uid)
        self.conn.execute("UPDATE users SET reminders=? WHERE id=?", (1 if on else 0, uid))
        self.conn.commit()

    def set_last_remind(self, uid: int, day: str) -> None:
        self.conn.execute("UPDATE users SET last_remind=? WHERE id=?", (day, uid))
        self.conn.commit()

    # --- записи
    def list_entries(self, uid: int) -> list[dict]:
        rows = self.conn.execute("SELECT id, data FROM entries WHERE user_id=? ORDER BY ts DESC", (uid,)).fetchall()
        return [{**json.loads(r["data"]), "id": r["id"]} for r in rows]

    def get_entry(self, uid: int, eid: str) -> dict | None:
        r = self.conn.execute("SELECT data FROM entries WHERE user_id=? AND id=?", (uid, eid)).fetchone()
        return {**json.loads(r["data"]), "id": eid} if r else None

    def put_entry(self, uid: int, eid: str, data: dict) -> None:
        self.ensure_user(uid)
        data = {k: v for k, v in data.items() if k != "id"}
        ts = int(data.get("ts") or time.time() * 1000)
        data["ts"] = ts
        is_open = 1 if data.get("open") else 0
        old = self.conn.execute("SELECT open, nudged FROM entries WHERE user_id=? AND id=?", (uid, eid)).fetchone()
        nudged = old["nudged"] if old and old["open"] and is_open else 0
        self.conn.execute(
            "INSERT OR REPLACE INTO entries(user_id, id, ts, open, nudged, data, updated) VALUES(?,?,?,?,?,?,?)",
            (uid, eid, ts, is_open, nudged, json.dumps(data, ensure_ascii=False), int(time.time())),
        )
        self.conn.commit()

    def delete_entry(self, uid: int, eid: str) -> None:
        self.conn.execute("DELETE FROM entries WHERE user_id=? AND id=?", (uid, eid))
        self.conn.commit()

    def latest_open(self, uid: int) -> dict | None:
        r = self.conn.execute(
            "SELECT id, data FROM entries WHERE user_id=? AND open=1 ORDER BY ts DESC LIMIT 1", (uid,)
        ).fetchone()
        return {**json.loads(r["data"]), "id": r["id"]} if r else None

    def open_to_nudge(self, older_than_ms: int) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT user_id, id, data FROM entries WHERE open=1 AND nudged=0 AND ts<?", (older_than_ms,)
        ).fetchall()

    def mark_nudged(self, uid: int, eid: str) -> None:
        self.conn.execute("UPDATE entries SET nudged=1 WHERE user_id=? AND id=?", (uid, eid))
        self.conn.commit()

    def count_since(self, uid: int, since_ms: int) -> int:
        return self.conn.execute(
            "SELECT COUNT(*) FROM entries WHERE user_id=? AND ts>=?", (uid, since_ms)
        ).fetchone()[0]
