"""Хранилище SQLite: диалоги, заказы и статистика для панели.

Номера телефонов не храним: вместо номера записывается короткий хеш.
"""
import hashlib
import json
import os
import sqlite3
import threading

from . import schedule

PATH = os.environ.get("DB_PATH", "bot.db")
_lock = threading.Lock()
_db = None


def _connect():
    global _db
    if _db is None:
        _db = sqlite3.connect(PATH, check_same_thread=False)
        _db.row_factory = sqlite3.Row
        _db.executescript("""
            CREATE TABLE IF NOT EXISTS sessions (user TEXT PRIMARY KEY, state TEXT);
            CREATE TABLE IF NOT EXISTS orders (number INTEGER PRIMARY KEY, user TEXT, created TEXT, data TEXT);
            CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY, created TEXT, kind TEXT, value TEXT);
            CREATE TABLE IF NOT EXISTS seen (id TEXT PRIMARY KEY);
        """)
    return _db


def _run(sql, *args):
    with _lock:
        db = _connect()
        rows = db.execute(sql, args)
        result = rows.fetchall() or rows.lastrowid
        db.commit()
        return result


def user_id(raw):
    return hashlib.sha256((os.environ.get("SECRET_KEY", "mk") + str(raw)).encode()).hexdigest()[:12]


def load(user):
    rows = _run("SELECT state FROM sessions WHERE user = ?", user)
    return json.loads(rows[0]["state"]) if isinstance(rows, list) and rows else {}


def save(user, state):
    _run("INSERT OR REPLACE INTO sessions VALUES (?, ?)", user, json.dumps(state, ensure_ascii=False))


def add_order(user, data):
    return _run("INSERT INTO orders (user, created, data) VALUES (?, ?, ?)", user, schedule.now().isoformat(),
                json.dumps(data, ensure_ascii=False))


def orders(user=None, limit=100):
    rows = _run("SELECT * FROM orders WHERE ? IS NULL OR user = ? ORDER BY number DESC LIMIT ?", user, user, limit)
    return [{"number": r["number"], "user": r["user"], "created": r["created"], **json.loads(r["data"])}
            for r in (rows if isinstance(rows, list) else [])]


def event(kind, value):
    """kind: want (что искали), missing (не нашли), operator (вопрос оператору)."""
    _run("INSERT INTO events (created, kind, value) VALUES (?, ?, ?)", schedule.now().isoformat(), kind, str(value).lower()[:120])


def top(kind, limit=10):
    rows = _run("SELECT value, COUNT(*) AS n FROM events WHERE kind = ? GROUP BY value ORDER BY n DESC, value LIMIT ?", kind, limit)
    return [(r["value"], r["n"]) for r in (rows if isinstance(rows, list) else [])]


def first_time(message_id):
    """WhatsApp иногда присылает одно сообщение дважды. Второй раз не отвечаем."""
    with _lock:
        db = _connect()
        added = db.execute("INSERT OR IGNORE INTO seen VALUES (?)", (message_id,)).rowcount
        db.commit()
        return bool(added)
