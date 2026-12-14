"""Хранилище состояния: SQLite (настройки, хэштеги, лог действий)."""
import sqlite3
import threading
import time
from datetime import date

import config

_lock = threading.Lock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS credentials (
    id       INTEGER PRIMARY KEY CHECK (id = 1),
    username TEXT NOT NULL,
    password TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS tags (
    tag TEXT PRIMARY KEY
);
CREATE TABLE IF NOT EXISTS action_log (
    pk       TEXT PRIMARY KEY,
    username TEXT,
    kind     TEXT,
    ts       INTEGER
);
"""


def _conn():
    conn = sqlite3.connect(config.DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def init():
    with _lock, _conn() as conn:
        conn.executescript(SCHEMA)


# ------------------------------------------------------------------ settings

def get_setting(key, default=None):
    with _lock, _conn() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return row["value"] if row is not None else default


def set_setting(key, value):
    with _lock, _conn() as conn:
        conn.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, str(value)),
        )


# --------------------------------------------------------------- credentials

def set_credentials(username, password):
    with _lock, _conn() as conn:
        conn.execute(
            "INSERT INTO credentials (id, username, password) VALUES (1, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET username = excluded.username, password = excluded.password",
            (username, password),
        )


def get_credentials():
    with _lock, _conn() as conn:
        row = conn.execute("SELECT username, password FROM credentials WHERE id = 1").fetchone()
        return (row["username"], row["password"]) if row else None


def clear_credentials():
    with _lock, _conn() as conn:
        conn.execute("DELETE FROM credentials")


# ---------------------------------------------------------------------- tags

def tags_list():
    with _lock, _conn() as conn:
        return [row["tag"] for row in conn.execute("SELECT tag FROM tags ORDER BY tag")]


def tag_add(tag):
    with _lock, _conn() as conn:
        conn.execute("INSERT OR IGNORE INTO tags (tag) VALUES (?)", (tag,))


def tag_remove(tag):
    with _lock, _conn() as conn:
        conn.execute("DELETE FROM tags WHERE tag = ?", (tag,))


def tags_clear():
    with _lock, _conn() as conn:
        conn.execute("DELETE FROM tags")


# ---------------------------------------------------------------- action_log

def action_add(pk, username, kind):
    with _lock, _conn() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO action_log (pk, username, kind, ts) VALUES (?, ?, ?, ?)",
            (pk, username, kind, int(time.time())),
        )


def action_pks():
    with _lock, _conn() as conn:
        return {row["pk"] for row in conn.execute("SELECT pk FROM action_log")}


def action_count():
    with _lock, _conn() as conn:
        return conn.execute("SELECT COUNT(*) AS n FROM action_log").fetchone()["n"]


# --------------------------------------------------------------------- day

def ensure_today():
    """Новый день — сбрасываем дневные счётчики (кроме стартовых подписчиков)."""
    today = date.today().isoformat()
    if get_setting("today") != today:
        set_setting("today", today)
        set_setting("today_count", "0")
        set_setting("notified_limit", "")
        set_setting("day_start_followers", "")
    return today
