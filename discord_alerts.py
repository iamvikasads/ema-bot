"""Discord incoming webhooks, with a small persistent outbound queue.

No Discord bot credentials or gateway connection required. URLs stay in
environment variables; queue entries contain only route names and messages.
"""
from __future__ import annotations

import hashlib
import logging
import math
import os
import re
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit

import requests

log = logging.getLogger("emabot.discord")
ROUTES = ("15M_1R", "15M_2R", "5M", "ALERTS", "BOS", "NEWS", "TRADES", "GENERAL")
_ENABLED = {"1", "true", "yes", "on"}
DEFAULT_PATH = Path(__file__).resolve().parent / "discord_outbox.sqlite3"


def webhook_url(route):
    if route not in ROUTES or os.getenv("DISCORD_ENABLED", "false").strip().lower() not in _ENABLED:
        return ""
    value = os.getenv(f"DISCORD_WEBHOOK_{route}", "").strip()
    if not value:
        return ""
    try:
        p = urlsplit(value)
        if (p.scheme == "https" and p.netloc in ("discord.com", "discordapp.com")
                and re.fullmatch(r"/api/(?:v\d+/)?webhooks/\d+/[A-Za-z0-9._-]+", p.path)
                and not p.query and not p.fragment):
            return value
    except ValueError:
        pass
    log.warning("Invalid Discord webhook configuration for %s (URL omitted)", route)
    return ""


def enabled(route):
    return bool(webhook_url(route))


def parts(text):
    # Leave headroom for Discord's 2000-character content limit (including
    # supplementary Unicode characters). Split on lines when possible.
    out = []
    current = ""
    for line in str(text).splitlines(keepends=True):
        while len(line.encode("utf-16-le")) // 2 > 1800:
            if current:
                out.append(current)
                current = ""
            out.append(line[:900])
            line = line[900:]
        if len((current + line).encode("utf-16-le")) // 2 > 1800:
            out.append(current)
            current = ""
        current += line
    if current:
        out.append(current)
    return out


def post_part(route, message):
    """Return (success, retry_seconds). None retry means permanent failure."""
    url = webhook_url(route)
    if not url:
        return False, None
    try:
        response = requests.post(url, params={"wait": "true"},
                                 json={"content": message, "allowed_mentions": {"parse": []}},
                                 timeout=(3, 6))
        if 200 <= response.status_code < 300:
            return True, None
        log.warning("Discord %s delivery HTTP %d (URL omitted)", route, response.status_code)
        if response.status_code == 429:
            try:
                delay = float(response.json().get("retry_after", 5))
                return False, max(1, min(delay, 3600)) if math.isfinite(delay) else 5
            except (ValueError, TypeError, AttributeError):
                return False, 5
        if response.status_code >= 500 or response.status_code == 408:
            return False, 10
        return False, None
    except requests.RequestException as exc:
        log.warning("Discord %s delivery failed (%s)", route, type(exc).__name__)
        return False, 10


def send_now(route, text):
    """For time-sensitive news, no backlog; monitor handles timely retries."""
    chunks = parts(text)
    return bool(chunks) and all(post_part(route, p)[0] for p in chunks)


def connect(path):
    db = sqlite3.connect(path, timeout=5)
    db.execute("""CREATE TABLE IF NOT EXISTS outbox (
        id TEXT PRIMARY KEY, route TEXT, message TEXT, created REAL,
        due REAL, attempts INTEGER DEFAULT 0, done INTEGER DEFAULT 0)""")
    return db


def enqueue(route, text, event_key=None, path=DEFAULT_PATH):
    """Durably enqueue one logical notification. Stable keys deduplicate replay."""
    if not enabled(route):
        return False
    chunks = parts(text)
    if not chunks:
        return False
    key = event_key or uuid.uuid4().hex
    now = time.time()
    try:
        with connect(path) as db:
            for i, chunk in enumerate(chunks):
                ident = hashlib.sha256(f"{route}|{key}|{i}".encode()).hexdigest()
                db.execute("INSERT OR IGNORE INTO outbox(id,route,message,created,due) VALUES(?,?,?,?,?)",
                           (ident, route, chunk, now, now))
        return True
    except sqlite3.Error as exc:
        log.warning("Discord local queue unavailable (%s)", type(exc).__name__)
        return False


def drain_one(path=DEFAULT_PATH, now=None):
    now = time.time() if now is None else now
    with connect(path) as db:
        db.execute("DELETE FROM outbox WHERE created < ?", (now - 86400,))
        row = db.execute("SELECT id,route,message,attempts FROM outbox "
                         "WHERE done=0 AND due<=? ORDER BY created,rowid LIMIT 1", (now,)).fetchone()
    if not row:
        return False
    ident, route, message, attempts = row
    ok, delay = post_part(route, message)
    with connect(path) as db:
        if ok or delay is None:
            db.execute("UPDATE outbox SET done=1 WHERE id=?", (ident,))
            if not ok:
                log.warning("Discord notification dropped for %s; check webhook permissions/configuration", route)
        else:
            delay = max(delay, min(300, 2 ** min(attempts + 1, 8)))
            db.execute("UPDATE outbox SET attempts=attempts+1,due=? WHERE id=?", (now+delay, ident))
    return True


def start_worker(stop_event, path=DEFAULT_PATH):
    active = [route for route in ROUTES if enabled(route)]
    if not active:
        return None
    def run():
        log.info("Discord webhook worker started | routes: %s", ", ".join(active))
        while not stop_event.is_set():
            try:
                worked = drain_one(path)
            except Exception as exc:
                log.warning("Discord worker failed (%s)", type(exc).__name__)
                worked = False
            stop_event.wait(.4 if worked else 2)
    thread = threading.Thread(target=run, name="discord-outbox", daemon=True)
    thread.start()
    return thread


def main():
    """Check configuration, or explicitly send one test to each configured channel."""
    import argparse
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().parent / ".env")
    parser = argparse.ArgumentParser(description="Check Discord webhook configuration without exposing URLs")
    parser.add_argument("--test", action="store_true", help="Send a test notification to each configured channel")
    args = parser.parse_args()
    failed = False
    for route in ROUTES:
        if not enabled(route):
            print(f"{route}: not configured/enabled")
            failed = True
        elif args.test:
            ok = send_now(route, f"✅ EMA-ST webhook test — {route}")
            print(f"{route}: {'DELIVERED' if ok else 'FAILED'}")
            failed |= not ok
        else:
            print(f"{route}: configured")
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
