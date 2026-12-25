"""Independent, cached Forex Factory USD high-impact reminder worker."""
from __future__ import annotations

import json
import logging
import math
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

from extras import send

CALENDAR_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
CALENDAR_PAGE = "https://www.forexfactory.com/calendar"
REFRESH_SECONDS = 3600
MAX_CACHE_AGE = 2 * REFRESH_SECONDS
LEAD_SECONDS = 15 * 60
CHECK_SECONDS = 5
SEND_RETRY_SECONDS = 60
DIGEST_HOURS = (9, 21)
DIGEST_GRACE_SECONDS = 15 * 60
IST = ZoneInfo("Asia/Kolkata")
log = logging.getLogger("emabot.news")


def parse_calendar(payload: object) -> list[dict]:
    """Accept the FF weekly JSON export; retain only timed USD/High events."""
    if not isinstance(payload, list):
        raise ValueError("Calendar response is not a JSON array")
    events = {}
    for row in payload:
        if not isinstance(row, dict):
            continue
        if str(row.get("country", "")).strip().upper() != "USD":
            continue
        if str(row.get("impact", "")).strip().lower() != "high":
            continue
        title = " ".join(str(row.get("title") or "").split())
        if not title:
            continue
        # Explicit tentative/all-day entries have no usable scheduled time.
        label = str(row.get("time", "")).strip().lower().replace("-", " ")
        if label in {"tentative", "all day", "to be announced", "tba"}:
            continue
        try:
            raw = str(row.get("date", "")).strip()
            if raw.endswith("Z"):
                raw = raw[:-1] + "+00:00"  # Python 3.10 support
            dt = datetime.fromisoformat(raw)
            if dt.tzinfo is None or dt.utcoffset() is None:
                continue
            # The export can encode unscheduled events at local midnight.
            # Skip midnight placeholders rather than issue a false timed reminder.
            if (dt.hour, dt.minute, dt.second) == (0, 0, 0) and not label:
                continue
            at = int(dt.timestamp())
        except (ValueError, TypeError, OverflowError, OSError):
            continue
        events[(at, title)] = {"title": title, "at": at}
    return sorted(events.values(), key=lambda e: (e["at"], e["title"]))


def fetch_calendar() -> list[dict]:
    """Use the public calendar export, not scraping, without automatic retries."""
    response = requests.get(CALENDAR_URL, timeout=(5, 8))
    response.raise_for_status()
    return parse_calendar(response.json())


def news_message(event: dict, now: float) -> str:
    left = max(1, min(15, math.ceil((event["at"] - now) / 60)))
    release = datetime.fromtimestamp(event["at"], IST)
    return (
        f"🔴 USD HIGH IMPACT NEWS\n\n"
        f"Event: {event['title']}\n"
        f"Currency: USD\n"
        f"Impact: High 🔴\n"
        f"Scheduled: {release:%d %b, %I:%M %p} IST\n"
        f"Release in: ~{left} minute{'s' if left != 1 else ''}\n"
        f"Source: Forex Factory\n{CALENDAR_PAGE}"
    )


def digest_window(now: float) -> tuple[datetime, datetime] | None:
    """09:00 and 21:00 IST, with a short retry/restart grace period."""
    local = datetime.fromtimestamp(now, IST)
    if local.hour not in DIGEST_HOURS:
        return None
    slot = local.replace(minute=0, second=0, microsecond=0)
    if not 0 <= now - slot.timestamp() < DIGEST_GRACE_SECONDS:
        return None
    tomorrow = (slot + timedelta(days=1)).replace(hour=0)
    cutoff = tomorrow if slot.hour == 9 else tomorrow.replace(hour=9)
    return slot, cutoff


def digest_message(events: list[dict], now: float, slot: datetime,
                   cutoff: datetime, fresh: bool) -> str:
    header = f"📅 USD HIGH IMPACT NEWS — {slot:%d %b, %I:%M %p} IST"
    scope = "Upcoming today" if slot.hour == 9 else "Upcoming tonight / before 9 AM"
    if not fresh:
        body = "⚠️ Calendar unavailable or outdated. Please check Forex Factory directly."
    else:
        upcoming = sorted((e for e in events if now < e["at"] < cutoff.timestamp()),
                          key=lambda e: (e["at"], e["title"]))
        if upcoming:
            lines = [f"🔴 {e['title']} — {datetime.fromtimestamp(e['at'], IST):%d %b, %I:%M %p} IST"
                     for e in upcoming]
            body = scope + "\n\n" + "\n".join(lines) + f"\n\nTotal upcoming events: {len(upcoming)}"
        else:
            body = f"✅ No upcoming USD high-impact events listed for this period."
    return header + "\n\n" + body + "\n\nSource: Forex Factory\n" + CALENDAR_PAGE


class NewsMonitor:
    """A separate clock and state file avoid interfering with trading scans."""

    def __init__(self, state_path: Path, token: str, chat_ids: list[str],
                 allow_groups: bool = False, clock=time.time,
                 fetch=fetch_calendar, deliver=send, discord=False):
        self.path = Path(state_path)
        self.token = token
        # Private chat IDs are positive. Group/channel sharing is explicitly opt-in.
        self.chats = list(dict.fromkeys(
            str(chat) for chat in chat_ids
            if (str(chat).isdigit() and int(chat) > 0)
            or (allow_groups and str(chat).startswith("-")
                and str(chat)[1:].isdigit() and int(chat) < 0)
        ))
        self.discord = bool(discord)
        if self.discord:
            self.chats.append("discord:news")
        self.clock = clock
        self.fetch = fetch
        self.deliver = deliver
        self.state = self._load()
        self.retry_after: dict[str, float] = {}

    def _load(self) -> dict:
        initial = {"last_attempt": 0, "last_success": 0, "events": [], "sent": {}}
        try:
            saved = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(saved, dict):
                raise ValueError("Invalid news state")
            for key in ("last_attempt", "last_success"):
                value = saved.get(key, 0)
                if not isinstance(value, (float, int)) or not math.isfinite(value):
                    raise ValueError("Invalid time in news state")
                initial[key] = value
            events = saved.get("events", [])
            sent = saved.get("sent", {})
            if not isinstance(events, list) or not isinstance(sent, dict):
                raise ValueError("Invalid events or sent state")
            initial["events"] = [
                e for e in events if isinstance(e, dict)
                and isinstance(e.get("title"), str)
                and isinstance(e.get("at"), int)
            ]
            initial["sent"] = {
                k: v for k, v in sent.items()
                if isinstance(k, str) and isinstance(v, (int, float)) and math.isfinite(v)
            }
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError):
            log.warning("News cache unreadable; starting with empty cache")
            initial = {"last_attempt": 0, "last_success": 0, "events": [], "sent": {}}
        return initial

    def _save(self) -> None:
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(self.state, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.path)

    def refresh(self, now: float) -> None:
        # Persist the attempt BEFORE the call: restarts cannot cause fast polling.
        since_attempt = now - self.state["last_attempt"]
        if self.state["last_attempt"] and 0 <= since_attempt < REFRESH_SECONDS:
            return
        self.state["last_attempt"] = now
        self._save()
        try:
            events = self.fetch()
        except (requests.RequestException, ValueError, TypeError) as exc:
            # Do not log response bodies or secrets.
            log.warning("Forex Factory calendar refresh failed (%s); next retry in 1h",
                        type(exc).__name__)
            return
        self.state["events"] = events
        self.state["last_success"] = self.clock()
        self.state["sent"] = {
            k: v for k, v in self.state["sent"].items() if v >= now - 8 * 86400
        }
        self._save()
        log.info("Forex Factory calendar refreshed | USD high-impact timed events: %d",
                 len(events))

    def deliver_to(self, chat, message):
        if chat == "discord:news":
            from discord_alerts import send_now
            return send_now("NEWS", message)
        return self.deliver(self.token, chat, message)

    def send_digest(self, now: float, fresh: bool) -> None:
        window = digest_window(now)
        if window is None:
            return
        slot, cutoff = window
        for chat in self.chats:
            key = json.dumps(["digest", chat, int(slot.timestamp())])
            if key in self.state["sent"] or self.retry_after.get(key, 0) > now:
                continue
            message = digest_message(self.state["events"], now, slot, cutoff, fresh)
            try:
                delivered = self.deliver_to(chat, message)
            except (requests.RequestException, ValueError, TypeError):
                delivered = False
            if delivered:
                self.state["sent"][key] = int(slot.timestamp())
                self._save()
                log.info("USD high-impact news digest sent (%s IST)", slot.strftime("%H:%M"))
            else:
                self.retry_after[key] = now + SEND_RETRY_SECONDS
                log.warning("News digest delivery failed; retry in 60 seconds")

    def tick(self) -> None:
        if not self.chats or (not self.token and not self.discord):
            return
        now = self.clock()
        self.refresh(now)
        now = self.clock()
        age = now - self.state["last_success"]
        fresh = bool(self.state["last_success"] and 0 <= age <= MAX_CACHE_AGE)
        self.retry_after = {k: v for k, v in self.retry_after.items() if v > now}
        # Digests use the same recipients and cached feed; never imply "no news"
        # when the calendar could not be loaded.
        if not fresh:
            self.send_digest(now, False)
            return
        for event in self.state["events"]:
            for chat in self.chats:
                now = self.clock()
                if not 0 < event["at"] - now <= LEAD_SECONDS:
                    continue  # Never send a late reminder after release.
                key = json.dumps([chat, event["at"], event["title"]], ensure_ascii=False)
                if key in self.state["sent"] or key in self.retry_after:
                    continue
                try:
                    delivered = self.deliver_to(chat, news_message(event, now))
                except (requests.RequestException, ValueError, TypeError):
                    delivered = False
                if delivered:
                    self.state["sent"][key] = event["at"]
                    self._save()
                    log.info("USD high-impact news reminder sent | %s | %s IST",
                             event["title"], datetime.fromtimestamp(event["at"], IST).strftime("%H:%M"))
                else:
                    self.retry_after[key] = now + SEND_RETRY_SECONDS
                    log.warning("News reminder delivery failed; retry in 60 seconds")
        self.send_digest(self.clock(), True)


def start_news_worker(stop_event: threading.Event, state_path: Path,
                      token: str, chat_ids: list[str],
                      allow_groups: bool = False, discord: bool = False) -> threading.Thread:
    monitor = NewsMonitor(state_path, token, chat_ids if token else [], allow_groups, discord=discord)

    def run():
        log.info("USD high-impact news worker started | 15m lead + 09:00/21:00 IST digests | %d destination(s)",
                 len(monitor.chats))
        if not monitor.chats:
            log.warning("No eligible news destinations; private chat IDs are enabled by default")
            return
        while not stop_event.is_set():
            try:
                monitor.tick()
            except Exception as exc:
                # A calendar/network/state problem must not kill the market scanner.
                log.warning("News worker skipped a cycle (%s)", type(exc).__name__)
            stop_event.wait(CHECK_SECONDS)

    thread = threading.Thread(target=run, name="usd-news-alerts", daemon=True)
    thread.start()
    return thread
