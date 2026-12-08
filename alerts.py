"""Groups errors into incidents and combines them, so an outage produces a couple of Discord
messages instead of hundreds.

* ``report`` and ``resolve`` only record what happened; they never post.
* ``flush`` (called once per watcher cycle) posts at most one message of each kind:
  - one "⚠️" alert listing every problem that has just become worth reporting
    (after a short grace period, so one-off blips stay quiet),
  - one hourly "still failing" reminder covering everything still open,
  - one "✅ Recovered" message covering everything that cleared.
* Nothing is posted twice and no backlog of error messages builds up. If Discord itself
  is unreachable, the counters keep growing and the next successful flush sums them up.
"""

import logging
import os
import time
from typing import Awaitable, Callable

import storage

log = logging.getLogger(__name__)

PostFn = Callable[[str, str, int], Awaitable[None]]

RED = 0xE74C3C
AMBER = 0xF1C40F
GREEN = 0x2ECC71
BLUE = 0x3498DB

GRACE_PERIOD = 60  # seconds an error must persist before alerting (unless immediate)
GRACE_COUNT = 3  # ...or this many occurrences
REMINDER_INTERVAL = 3600
DETAIL_LIMIT = 300
DESCRIPTION_LIMIT = 4000  # Discord allows 4096 in an embed description
MAX_RESOLVED_KEPT = 50


def format_duration(seconds: float) -> str:
    seconds = int(max(seconds, 0))
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    if days:
        return f"{days}d {hours}h"
    if hours:
        return f"{hours}h {minutes}m"
    if minutes:
        return f"{minutes}m"
    return f"{secs}s"


def _code_block(text: str, limit: int = DETAIL_LIMIT) -> str:
    text = (text or "").strip().replace("```", "'''")
    if not text:
        return ""
    if len(text) > limit:
        text = text[:limit] + "…"
    return f"```{text}```"


def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def _fit(parts: list[str], footer: str = "") -> str:
    """Join message parts, dropping the tail if it would exceed Discord's limit."""
    out: list[str] = []
    used = len(footer)
    for i, part in enumerate(parts):
        if used + len(part) + 2 > DESCRIPTION_LIMIT:
            out.append(f"…and {len(parts) - i} more")
            break
        out.append(part)
        used += len(part) + 2
    text = "\n\n".join(out)
    return f"{text}\n\n{footer}" if footer else text


class Alerter:
    def __init__(self, path: str, post: PostFn, clock: Callable[[], float] = time.time):
        self._path = path
        self._post = post
        self._clock = clock
        data = storage.read_json(path, {})
        if isinstance(data, dict) and isinstance(data.get("incidents"), dict):
            self._incidents: dict[str, dict] = data["incidents"]
            resolved = data.get("resolved", [])
            self._resolved: list[dict] = resolved if isinstance(resolved, list) else []
        else:  # first run, or the older flat format
            self._incidents = data if isinstance(data, dict) else {}
            self._resolved = []

    @property
    def open_keys(self) -> set[str]:
        return set(self._incidents)

    def is_open(self, key: str) -> bool:
        return key in self._incidents

    def open_titles(self) -> list[str]:
        return [inc["title"] for inc in self._incidents.values()]

    def clear(self) -> None:
        """Forget every open and recovered problem and delete the file (used by /reset)."""
        self._incidents = {}
        self._resolved = []
        try:
            os.remove(self._path)
        except FileNotFoundError:
            pass

    # ----- recording (no posting) --------------------------------------------------

    def report(self, key: str, title: str, detail: str = "", immediate: bool = False) -> None:
        now = self._clock()
        inc = self._incidents.get(key)
        if inc is None:
            self._incidents[key] = {
                "title": title,
                "detail": detail,
                "first_seen": now,
                "last_seen": now,
                "count": 1,
                "since_notified": 0,
                "notified": False,
                "last_notified": None,
                "delivery_failed": False,
                "immediate": immediate,
            }
            log.warning("New problem [%s] %s: %s", key, title, detail)
        else:
            inc["count"] += 1
            inc["since_notified"] += 1
            inc["last_seen"] = now
            inc["title"] = title
            inc["detail"] = detail
            inc["immediate"] = inc["immediate"] or immediate
            log.debug("Repeat problem [%s] (%d so far): %s", key, inc["count"], detail)
        self._save()

    def resolve(self, key: str, quiet: bool = False) -> None:
        inc = self._incidents.pop(key, None)
        if inc is None:
            return
        now = self._clock()
        inc["resolved_at"] = now
        log.info("Recovered [%s] after %s (%d occurrences)", key, format_duration(now - inc["first_seen"]), inc["count"])
        # Blips that were never alerted (and didn't fail to alert) need no recovery message.
        if not quiet and (inc["notified"] or inc["delivery_failed"]):
            self._resolved.append(inc)
            self._resolved = self._resolved[-MAX_RESOLVED_KEPT:]
        self._save()

    # ----- posting -----------------------------------------------------------------

    async def flush(self) -> None:
        """Post any due alert, reminder and recovery, each combined into a single message."""
        now = self._clock()
        await self._flush_new(now)
        await self._flush_reminder(now)
        await self._flush_recovered(now)
        self._save()

    async def _flush_new(self, now: float) -> None:
        due = [
            inc
            for inc in self._incidents.values()
            if not inc["notified"]
            and (inc["immediate"] or inc["count"] >= GRACE_COUNT or now - inc["first_seen"] >= GRACE_PERIOD)
        ]
        if not due:
            return
        parts = []
        for inc in due:
            line = f"**{inc['title']}**"
            if inc["count"] > 1:
                line += f": {_plural(inc['count'], 'occurrence')} since <t:{int(inc['first_seen'])}:R>"
            detail = _code_block(inc["detail"])
            parts.append(f"{line}\n{detail}" if detail else line)
        title = f"⚠️ {due[0]['title']}" if len(due) == 1 else f"⚠️ {len(due)} problems detected"
        text = _fit(parts, "Repeats are suppressed until it recovers.")
        if await self._safe_post(title, text, RED):
            for inc in due:
                inc["notified"] = True
                inc["last_notified"] = now
                inc["since_notified"] = 0
        else:
            for inc in due:
                inc["delivery_failed"] = True

    async def _flush_reminder(self, now: float) -> None:
        open_notified = [inc for inc in self._incidents.values() if inc["notified"]]
        if not open_notified or now - min(inc["last_notified"] for inc in open_notified) < REMINDER_INTERVAL:
            return
        parts = [
            f"**{inc['title']}**: ongoing for {format_duration(now - inc['first_seen'])}, "
            f"{_plural(inc['since_notified'], 'more occurrence')} since the last message.\n{_code_block(inc['detail'])}"
            for inc in open_notified
        ]
        title = "⚠️ Still failing" if len(open_notified) > 1 else f"⚠️ Still failing: {open_notified[0]['title']}"
        if await self._safe_post(title, _fit(parts), AMBER):
            for inc in open_notified:
                inc["last_notified"] = now
                inc["since_notified"] = 0

    async def _flush_recovered(self, now: float) -> None:
        if not self._resolved:
            return
        parts = []
        for inc in self._resolved:
            duration = format_duration(inc["resolved_at"] - inc["first_seen"])
            if inc["notified"]:
                line = f"**{inc['title']}**: cleared after {duration}."
                repeats = inc["count"] - 1
                if repeats:
                    line += f" {_plural(repeats, 'repeat error')} suppressed."
            else:
                line = (
                    f"**{inc['title']}**: <t:{int(inc['first_seen'])}:f> to <t:{int(inc['last_seen'])}:f> "
                    f"({duration}, {_plural(inc['count'], 'error')}). Discord couldn't be reached at the time.\n"
                    f"Last error: {_code_block(inc['detail'])}"
                )
            parts.append(line)
        if await self._safe_post("✅ Recovered", _fit(parts), GREEN):
            self._resolved = []

    async def notice(self, title: str, text: str, color: int = BLUE) -> None:
        """Post a one-off informational message right away (best effort, not grouped)."""
        await self._safe_post(title, text, color)

    async def _safe_post(self, title: str, text: str, color: int) -> bool:
        try:
            await self._post(title, text, color)
            return True
        except Exception as e:  # Discord down: keep counting and try again next flush
            log.warning("Could not post alert to Discord: %s", e)
            return False

    def _save(self) -> None:
        try:
            storage.write_json(self._path, {"incidents": self._incidents, "resolved": self._resolved})
        except OSError as e:
            log.warning("Could not save alert state: %s", e)
