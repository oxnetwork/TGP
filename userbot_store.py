# -*- coding: utf-8 -*-
"""Isolated config/stats for the third (user-facing) bot.

Stored in /data/userbot_meta.db so restoring main bot_data.db does NOT wipe
token, admins, webhook, user language, or user counters.
"""
from __future__ import annotations

import json
import os
import sqlite3
import time
from typing import Any, Dict, List, Optional

DATA_DIR = os.environ.get("DATA_DIR") or os.path.dirname(
    os.environ.get("DB_FILE", "/data/bot_data.db")
)
if not DATA_DIR or DATA_DIR.endswith(".db"):
    DATA_DIR = "/data"
os.makedirs(DATA_DIR, exist_ok=True)

META_DB = os.environ.get("USERBOT_META_DB", os.path.join(DATA_DIR, "userbot_meta.db"))
JSON_FALLBACK = os.path.join(DATA_DIR, "userbot_config.json")


def _conn():
    c = sqlite3.connect(META_DB, timeout=30)
    c.row_factory = sqlite3.Row
    return c


def init():
    with _conn() as c:
        c.executescript(
            """
            CREATE TABLE IF NOT EXISTS meta (
                key TEXT PRIMARY KEY,
                value TEXT
            );
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                first_seen REAL,
                last_seen REAL,
                requests INTEGER DEFAULT 0,
                lang TEXT DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS admins (
                user_id INTEGER PRIMARY KEY
            );
            CREATE TABLE IF NOT EXISTS sub_hits (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                kind TEXT NOT NULL,
                ts REAL NOT NULL,
                day TEXT NOT NULL,
                hour INTEGER NOT NULL,
                ip TEXT DEFAULT '',
                ua TEXT DEFAULT ''
            );
            CREATE INDEX IF NOT EXISTS idx_sub_hits_day ON sub_hits(day);
            CREATE INDEX IF NOT EXISTS idx_sub_hits_kind_day ON sub_hits(kind, day);
            """
        )
        # migrate lang column if old DB
        cols = [r["name"] for r in c.execute("PRAGMA table_info(users)").fetchall()]
        if "lang" not in cols:
            try:
                c.execute("ALTER TABLE users ADD COLUMN lang TEXT DEFAULT ''")
            except Exception:
                pass
        c.commit()


def get(key: str, default: Optional[str] = None) -> Optional[str]:
    init()
    with _conn() as c:
        row = c.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default


def set_(key: str, value: str) -> None:
    init()
    with _conn() as c:
        c.execute(
            "INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )
        c.commit()


def get_token() -> str:
    return (get("token") or "").strip()


def set_token(token: str) -> None:
    set_("token", (token or "").strip())


def get_admins() -> List[int]:
    init()
    ids = []
    with _conn() as c:
        for r in c.execute("SELECT user_id FROM admins"):
            ids.append(int(r["user_id"]))
    return ids


def add_admin(user_id: int) -> None:
    init()
    with _conn() as c:
        c.execute("INSERT OR IGNORE INTO admins(user_id) VALUES(?)", (int(user_id),))
        c.commit()


def remove_admin(user_id: int) -> None:
    init()
    with _conn() as c:
        c.execute("DELETE FROM admins WHERE user_id=?", (int(user_id),))
        c.commit()


def touch_user(user_id: int, username: str = "") -> None:
    init()
    now = time.time()
    with _conn() as c:
        row = c.execute("SELECT user_id FROM users WHERE user_id=?", (int(user_id),)).fetchone()
        if row:
            c.execute(
                "UPDATE users SET username=?, last_seen=?, requests=requests+1 WHERE user_id=?",
                (username or "", now, int(user_id)),
            )
        else:
            c.execute(
                "INSERT INTO users(user_id,username,first_seen,last_seen,requests,lang) VALUES(?,?,?,?,1,'')",
                (int(user_id), username or "", now, now),
            )
        c.commit()


def get_user_lang(user_id: int) -> str:
    """Return 'fa' / 'en' / '' if not set."""
    init()
    with _conn() as c:
        row = c.execute("SELECT lang FROM users WHERE user_id=?", (int(user_id),)).fetchone()
        if not row:
            return ""
        lang = (row["lang"] or "").strip().lower()
        if lang in ("fa", "en"):
            return lang
        return ""


def set_user_lang(user_id: int, lang: str) -> None:
    lang = (lang or "").strip().lower()
    if lang not in ("fa", "en", ""):
        return
    init()
    now = time.time()
    with _conn() as c:
        row = c.execute("SELECT user_id FROM users WHERE user_id=?", (int(user_id),)).fetchone()
        if row:
            c.execute("UPDATE users SET lang=?, last_seen=? WHERE user_id=?", (lang, now, int(user_id)))
        else:
            c.execute(
                "INSERT INTO users(user_id,username,first_seen,last_seen,requests,lang) VALUES(?,?,?,?,0,?)",
                (int(user_id), "", now, now, lang),
            )
        c.commit()


def record_sub_hit(kind: str = "config", ip: str = "", ua: str = "") -> None:
    """kind: config | proxy"""
    init()
    now = time.time()
    day = time.strftime("%Y-%m-%d", time.gmtime(now))
    hour = int(time.strftime("%H", time.gmtime(now)))
    kind = (kind or "config").strip().lower()
    with _conn() as c:
        c.execute(
            "INSERT INTO sub_hits(kind,ts,day,hour,ip,ua) VALUES(?,?,?,?,?,?)",
            (kind, now, day, hour, (ip or "")[:64], (ua or "")[:180]),
        )
        # prune older than 30 days
        c.execute("DELETE FROM sub_hits WHERE ts < ?", (now - 30 * 86400,))
        c.commit()


def sub_stats(kind: str = "config") -> Dict[str, Any]:
    init()
    kind = (kind or "config").strip().lower()
    day = time.strftime("%Y-%m-%d", time.gmtime())
    with _conn() as c:
        today = c.execute(
            "SELECT COUNT(*) AS n FROM sub_hits WHERE kind=? AND day=?",
            (kind, day),
        ).fetchone()["n"]
        total = c.execute(
            "SELECT COUNT(*) AS n FROM sub_hits WHERE kind=?",
            (kind,),
        ).fetchone()["n"]
        by_hour = c.execute(
            "SELECT hour, COUNT(*) AS n FROM sub_hits WHERE kind=? AND day=? GROUP BY hour ORDER BY hour",
            (kind, day),
        ).fetchall()
        # last 7 days
        days = c.execute(
            "SELECT day, COUNT(*) AS n FROM sub_hits WHERE kind=? AND ts > ? GROUP BY day ORDER BY day DESC LIMIT 7",
            (kind, time.time() - 7 * 86400),
        ).fetchall()
        uniq_today = c.execute(
            "SELECT COUNT(DISTINCT ip) AS n FROM sub_hits WHERE kind=? AND day=? AND ip!=''",
            (kind, day),
        ).fetchone()["n"]
    hours = {int(r["hour"]): int(r["n"]) for r in by_hour}
    return {
        "kind": kind,
        "today": int(today),
        "total": int(total),
        "unique_ip_today": int(uniq_today),
        "by_hour_today": hours,
        "last_7_days": [(r["day"], int(r["n"])) for r in days],
    }


def stats() -> Dict[str, Any]:
    init()
    with _conn() as c:
        total = c.execute("SELECT COUNT(*) AS n FROM users").fetchone()["n"]
        active_24h = c.execute(
            "SELECT COUNT(*) AS n FROM users WHERE last_seen > ?",
            (time.time() - 86400,),
        ).fetchone()["n"]
        reqs = c.execute("SELECT COALESCE(SUM(requests),0) AS n FROM users").fetchone()["n"]
        fa = c.execute("SELECT COUNT(*) AS n FROM users WHERE lang='fa'").fetchone()["n"]
        en = c.execute("SELECT COUNT(*) AS n FROM users WHERE lang='en'").fetchone()["n"]
        adm = c.execute("SELECT COUNT(*) AS n FROM admins").fetchone()["n"]
    token = get_token()
    tail = ("…" + token[-8:]) if token and len(token) > 8 else (token or "(empty)")
    return {
        "users_total": total,
        "users_24h": active_24h,
        "requests_total": reqs,
        "users_fa": fa,
        "users_en": en,
        "admins": adm,
        "token_tail": tail,
        "webhook": get("webhook_url") or "",
        "meta_db": META_DB,
    }


def set_webhook_url(url: str) -> None:
    set_("webhook_url", (url or "").strip())


def get_webhook_info(token=None):
    import urllib.request
    import urllib.parse
    token = (token or get_token() or "").strip()
    if not token:
        return {"ok": False, "description": "no token"}
    api = f"https://api.telegram.org/bot{token}/getWebhookInfo"
    try:
        with urllib.request.urlopen(api, timeout=15) as resp:
            return json.loads(resp.read().decode("utf-8", errors="ignore"))
    except Exception as e:
        return {"ok": False, "description": str(e)}


def suggest_webhook_url() -> str:
    domain = (
        os.environ.get("WEBHOOK_BASE_URL")
        or os.environ.get("RAILWAY_PUBLIC_DOMAIN")
        or os.environ.get("RAILWAY_STATIC_URL")
        or ""
    ).strip()
    if domain and not domain.startswith("http"):
        domain = "https://" + domain
    base = domain.rstrip("/")
    if not base:
        return ""
    path = (os.environ.get("USER_BOT_WEBHOOK_PATH") or "/userbot/webhook").strip()
    if not path.startswith("/"):
        path = "/" + path
    return base + path
