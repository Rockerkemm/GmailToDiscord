"""Watches Gmail for new messages via the History API and posts them to Discord.

The History API returns "everything that changed since historyId X". Deleting an old email
therefore can't make the bot lose its place, unlike the old "find the last message ID" approach.
"""

import asyncio
import json
import logging
import os
import socket
import time
from email.utils import getaddresses
from typing import Any, Awaitable, Callable

import discord
import httplib2
from google.auth.exceptions import RefreshError, TransportError
from google_auth_httplib2 import AuthorizedHttp
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

import storage
from alerts import Alerter
from auth import AuthManager, AuthRequired

log = logging.getLogger(__name__)

SKIP_LABELS = {"DRAFT", "SCHEDULED", "SPAM", "TRASH"}
METADATA_HEADERS = ["From", "To", "Subject", "Date"]
MAX_BACKOFF = 300
AUTH_RECHECK = 300
MAX_REJECTED_ATTEMPTS = 3  # Discord rejected the message itself (HTTP 400): give up after this many
RECENT_IDS_KEPT = 200
HTTP_TIMEOUT = 30  # seconds; without this a dropped connection can hang a Gmail call forever
BACKLOG_SUMMARY_THRESHOLD = 10  # more waiting emails than this are posted as one summary
BACKLOG_LINES = 25
POLL_ALERT_KEYS = {"network", "auth", "gmail_other"}
AUTH_REASONS = {"insufficientPermissions", "ACCESS_TOKEN_SCOPE_INSUFFICIENT", "authError"}
RATE_LIMIT_REASONS = {"rateLimitExceeded", "userRateLimitExceeded", "RATE_LIMIT_EXCEEDED"}

STYLES = {
    "incoming": {"emoji": "📬", "title": "New Email Received", "color": 0x3498DB, "label": "From"},
    "outgoing": {"emoji": "✈️", "title": "New Email Sent", "color": 0x43B581, "label": "To"},
}

PostEmbed = Callable[[discord.Embed], Awaitable[Any]]


# ----- formatting ------------------------------------------------------------------


def truncate(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def format_addresses(header: str, limit: int = 5) -> str:
    """'"Ann" <a@x.com>, b@y.com' -> 'Ann (a@x.com), b@y.com'."""
    if not header:
        return "Unknown"
    parts = []
    for name, addr in getaddresses([header]):
        if name and addr:
            parts.append(f"{name} ({addr})")
        elif addr or name:
            parts.append(addr or name)
    if not parts:
        return header
    shown = ", ".join(parts[:limit])
    if len(parts) > limit:
        shown += f" +{len(parts) - limit} more"
    return shown


def parse_message(msg: dict) -> dict | None:
    """Turn a Gmail metadata response into a queue item, or None if it should be skipped."""
    labels = set(msg.get("labelIds", []))
    if labels & SKIP_LABELS:
        return None
    headers = {h["name"].lower(): h["value"] for h in msg.get("payload", {}).get("headers", [])}
    return {
        "id": msg["id"],
        "kind": "outgoing" if "SENT" in labels else "incoming",
        "from": headers.get("from", ""),
        "to": headers.get("to", ""),
        "subject": headers.get("subject", "").strip() or "(no subject)",
        "timestamp": int(msg.get("internalDate", 0)) // 1000,
        "attempts": 0,
    }


def build_email_embed(item: dict) -> discord.Embed:
    style = STYLES[item["kind"]]
    contact = item["from"] if item["kind"] == "incoming" else item["to"]
    lines = [
        f"**{style['label']}:** {discord.utils.escape_markdown(truncate(format_addresses(contact), 1000))}",
        f"**Subject:** {discord.utils.escape_markdown(truncate(item['subject'], 250))}",
    ]
    if item.get("timestamp"):
        lines.append(f"**Time:** <t:{item['timestamp']}:f>")
    return discord.Embed(
        title=f"{style['emoji']} {style['title']}",
        description="\n".join(lines),
        color=style["color"],
    )


def build_backlog_embed(items: list[dict], reason: str = "while the bot couldn't post") -> discord.Embed:
    """One embed summarising many waiting emails, oldest first."""
    lines = []
    for item in items[:BACKLOG_LINES]:
        style = STYLES[item["kind"]]
        contact = item["from"] if item["kind"] == "incoming" else item["to"]
        who = discord.utils.escape_markdown(truncate(format_addresses(contact, limit=1), 60))
        subject = discord.utils.escape_markdown(truncate(item["subject"], 80))
        when = f"<t:{item['timestamp']}:f> " if item.get("timestamp") else ""
        lines.append(truncate(f"{style['emoji']} {when}{who}: {subject}", 150))
    if len(items) > BACKLOG_LINES:
        lines.append(f"…and {len(items) - BACKLOG_LINES} more")
    return discord.Embed(
        title=f"📥 {len(items)} emails arrived {reason}",
        description="\n".join(lines),
        color=STYLES["incoming"]["color"],
    )


# ----- Gmail calls (blocking: run in a thread) -------------------------------------


def http_status(error: HttpError) -> int:
    return int(getattr(error, "status_code", None) or error.resp.status)


def error_reason(error: HttpError) -> str:
    """The machine-readable reason Google gives for an API error, e.g. 'rateLimitExceeded'."""
    details = getattr(error, "error_details", None)
    if isinstance(details, list) and details and isinstance(details[0], dict) and details[0].get("reason"):
        return str(details[0]["reason"])
    try:
        err = json.loads(error.content).get("error", {})
    except (ValueError, TypeError, AttributeError):
        return ""
    for item in (err.get("errors") or []) + (err.get("details") or []):
        if isinstance(item, dict) and item.get("reason"):
            return str(item["reason"])
    return str(err.get("status", ""))


def is_auth_error(error: Exception) -> bool:
    """Errors only fixed by signing in again: a rejected token, or one missing Gmail access."""
    if isinstance(error, AuthRequired):
        return True
    if isinstance(error, RefreshError):
        # Raised from inside a Gmail call when the sign-in was revoked while the bot was running.
        return not getattr(error, "retryable", False)
    if not isinstance(error, HttpError):
        return False
    status = http_status(error)
    return status == 401 or (status == 403 and error_reason(error) in AUTH_REASONS)


def default_service_factory(creds):
    http = AuthorizedHttp(creds, http=httplib2.Http(timeout=HTTP_TIMEOUT))
    return build("gmail", "v1", http=http, cache_discovery=False)


def get_profile(service) -> dict:
    return service.users().getProfile(userId="me").execute()


def fetch_history(service, start_history_id: str) -> tuple[list[str], str]:
    """Return (new message IDs in arrival order, latest historyId)."""
    ids: list[str] = []
    seen: set[str] = set()
    latest = start_history_id
    page_token = None
    while True:
        kwargs = {"userId": "me", "startHistoryId": start_history_id, "historyTypes": ["messageAdded"]}
        if page_token:
            kwargs["pageToken"] = page_token
        resp = service.users().history().list(**kwargs).execute()
        latest = str(resp.get("historyId", latest))
        for record in resp.get("history", []):
            for added in record.get("messagesAdded", []):
                message = added.get("message", {})
                mid = message.get("id")
                if not mid or mid in seen:
                    continue
                seen.add(mid)
                if set(message.get("labelIds", [])) & SKIP_LABELS:
                    continue
                ids.append(mid)
        page_token = resp.get("nextPageToken")
        if not page_token:
            return ids, latest


def fetch_message(service, message_id: str) -> dict | None:
    try:
        msg = (
            service.users()
            .messages()
            .get(userId="me", id=message_id, format="metadata", metadataHeaders=METADATA_HEADERS)
            .execute()
        )
    except HttpError as e:
        if http_status(e) == 404:
            log.info("Message %s was deleted before it could be read; skipping", message_id)
            return None
        raise
    return parse_message(msg)


def classify_error(error: Exception) -> tuple[str, str]:
    """Map an exception to an (alert key, human title)."""
    if isinstance(error, HttpError):
        status = http_status(error)
        if status == 429 or (status == 403 and error_reason(error) in RATE_LIMIT_REASONS):
            return "gmail_rate_limited", "Gmail API rate limit hit"
        if status >= 500:
            return "gmail_api_5xx", "Gmail API is having problems"
        return f"gmail_api_{status}", f"Gmail API error {status}"
    if isinstance(error, (TransportError, ConnectionError, TimeoutError, socket.gaierror, OSError)):
        return "network", "Can't reach Gmail (network problem)"
    if type(error).__module__.startswith("httplib2"):
        return "network", "Can't reach Gmail (network problem)"
    return "gmail_other", "Unexpected error while checking Gmail"


def is_poll_key(key: str) -> bool:
    return key in POLL_ALERT_KEYS or key.startswith("gmail_api_") or key == "gmail_rate_limited"


# ----- persistent queue of emails waiting to be posted -----------------------------


class PendingQueue:
    def __init__(self, path: str):
        self._path = path
        data = storage.read_json(path, [])
        self.items: list[dict] = data if isinstance(data, list) else []

    def contains(self, message_id: str) -> bool:
        return any(i["id"] == message_id for i in self.items)

    def add(self, item: dict) -> bool:
        if self.contains(item["id"]):
            return False
        self.items.append(item)
        return True

    def remove(self, message_id: str) -> None:
        self.items = [i for i in self.items if i["id"] != message_id]

    def save(self) -> None:
        storage.write_json(self._path, self.items)

    def clear(self, delete_file: bool = False) -> None:
        self.items = []
        if delete_file:
            try:
                os.remove(self._path)
            except FileNotFoundError:
                pass
        else:
            self.save()


# ----- the watcher -----------------------------------------------------------------


class GmailWatcher:
    def __init__(
        self,
        *,
        state_path: str,
        pending_path: str,
        interval: int,
        auth: AuthManager,
        alerts: Alerter,
        post_embed: PostEmbed,
        service_factory: Callable = default_service_factory,
    ):
        self._state_path = state_path
        self._interval = interval
        self._auth = auth
        self._alerts = alerts
        self._post_embed = post_embed
        self._service_factory = service_factory
        self.pending = PendingQueue(pending_path)
        state = storage.read_json(state_path, {})
        self.state: dict = state if isinstance(state, dict) else {}
        self._creds = None
        self._service = None
        self._failures = 0
        self._resumed = False  # the next backlog summary is "while paused"
        self.last_success: float | None = None
        self._wake = asyncio.Event()
        self._lock = asyncio.Lock()

    def wake(self) -> None:
        """Run the next check now instead of waiting out the current delay."""
        self._wake.set()

    async def run(self) -> None:
        log.info("Gmail watcher started (checking every %ss)", self._interval)
        while True:
            delay = await self.cycle()
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=delay)
            except asyncio.TimeoutError:
                pass

    async def cycle(self) -> float:
        """One check and flush. Returns the number of seconds to wait before the next one."""
        self._wake.clear()
        async with self._lock:
            delay: float = self._interval
            if self.state.get("disconnected"):
                # Deliberately signed out with /disconnect or /reset: wait quietly for /connect.
                await self._alerts.flush()
                return AUTH_RECHECK
            try:
                await self.poll_once()
            except Exception as e:
                if is_auth_error(e):
                    self._auth.invalidate()
                    self._creds = self._service = None
                    if isinstance(e, AuthRequired):
                        reason = str(e)
                    elif isinstance(e, RefreshError):
                        reason = f"Google rejected the saved Gmail sign-in ({e}). It was probably revoked."
                    else:
                        reason = f"Gmail refused access (HTTP {http_status(e)}, {error_reason(e) or 'unauthorised'})."
                    self._alerts.report(
                        "auth",
                        "Gmail needs authorising",
                        f"{reason}\nRun /connect in Discord to sign in.",
                        immediate=True,
                    )
                    delay = AUTH_RECHECK
                else:
                    key, title = classify_error(e)
                    if key == "gmail_other":
                        log.exception("Unexpected error while checking Gmail")
                    self._failures += 1
                    self._alerts.report(key, title, f"{type(e).__name__}: {e}")
                    delay = min(self._interval * 2**self._failures, MAX_BACKOFF)
            else:
                self._failures = 0
                self.last_success = time.time()
                for key in sorted(self._alerts.open_keys):
                    if is_poll_key(key):
                        self._alerts.resolve(key)

            if not self.is_paused:
                await self.flush_pending()
            await self._alerts.flush()
            return delay

    @property
    def is_paused(self) -> bool:
        return bool(self.state.get("paused"))

    async def poll_once(self) -> None:
        creds = await asyncio.to_thread(self._auth.get_credentials)
        if creds is not self._creds or self._service is None:
            self._service = await asyncio.to_thread(self._service_factory, creds)
            self._creds = creds
        service = self._service

        history_id = self.state.get("history_id")
        if not history_id:
            await self._start_from_now(service)
            return

        try:
            ids, latest = await asyncio.to_thread(fetch_history, service, history_id)
        except HttpError as e:
            if http_status(e) != 404:
                raise
            # Gmail keeps about a week of history; if the bot was off longer, start over from now.
            await self._start_from_now(service)
            await self._alerts.notice(
                "ℹ️ Gmail position reset",
                "The bot's saved position in the mailbox was too old for Gmail to resume from "
                "(it was probably offline for more than a week). It is now following new mail again; "
                "anything that arrived while it was offline wasn't posted.",
            )
            return

        recent = set(self.state.get("recent_ids", []))
        queued = 0
        for mid in ids:
            if mid in recent or self.pending.contains(mid):
                continue
            item = await asyncio.to_thread(fetch_message, service, mid)
            if item:
                item["queued_at"] = time.time()
                self.pending.add(item)
                queued += 1
        if queued:
            log.info("Queued %d new email(s)", queued)
            self.pending.save()
        if latest != history_id:
            self._save_state(history_id=latest)

    async def _start_from_now(self, service) -> None:
        profile = await asyncio.to_thread(get_profile, service)
        self._save_state(history_id=str(profile["historyId"]), email=profile.get("emailAddress"))
        log.info("Following %s from now on (historyId %s)", profile.get("emailAddress"), profile["historyId"])

    async def flush_pending(self) -> None:
        if not self.pending.items:
            return
        if len(self.pending.items) > BACKLOG_SUMMARY_THRESHOLD and await self._post_backlog():
            return
        for item in list(self.pending.items):
            try:
                embed = build_email_embed(item)
            except Exception:
                log.exception("Couldn't build a Discord message for %s; dropping it", item.get("id"))
                self.pending.remove(item["id"])
                self.pending.save()
                continue
            try:
                await self._post_embed(embed)
            except discord.HTTPException as e:
                if e.status in (400, 413):
                    item["attempts"] = item.get("attempts", 0) + 1
                    if item["attempts"] >= MAX_REJECTED_ATTEMPTS:
                        self.pending.remove(item["id"])
                        await self._alerts.notice(
                            "⚠️ Email notification dropped",
                            f"Discord rejected the notification for *{discord.utils.escape_markdown(truncate(item['subject'], 200))}*: {e}",
                        )
                    self.pending.save()
                    continue
                await self._discord_failed(e)
                return
            except Exception as e:  # network or Discord outage: keep everything for later
                await self._discord_failed(e)
                return
            self.pending.remove(item["id"])
            self._remember_sent([item["id"]])
            self.pending.save()
            log.info("Posted %s email: %s", item["kind"], truncate(item["subject"], 60))
        self._resumed = False
        self._alerts.resolve("discord")

    async def _post_backlog(self) -> bool:
        """Post every waiting email as one summary. True if the queue was handled (sent or Discord down)."""
        items = list(self.pending.items)
        try:
            reason = "while notifications were paused" if self._resumed else "while the bot couldn't post"
            await self._post_embed(build_backlog_embed(items, reason))
        except discord.HTTPException as e:
            if e.status in (400, 413):
                log.warning("Discord rejected the backlog summary (%s); posting emails one by one", e)
                return False
            await self._discord_failed(e)
            return True
        except Exception as e:
            await self._discord_failed(e)
            return True
        sent = {i["id"] for i in items}
        self.pending.items = [i for i in self.pending.items if i["id"] not in sent]
        self._remember_sent([i["id"] for i in items])
        self.pending.save()
        log.info("Posted a summary of %d waiting emails", len(items))
        self._resumed = False
        self._alerts.resolve("discord")
        return True

    async def _discord_failed(self, error: Exception) -> None:
        self.pending.save()
        self._alerts.report(
            "discord",
            "Can't post to Discord",
            f"{type(error).__name__}: {error}\n{len(self.pending.items)} email(s) waiting; they'll be posted once it works again.",
        )

    async def handle_connected(self, actor: str | None = None) -> str:
        """Call after /connect: pick up the new token and return the connected address.

        ``actor`` (e.g. a Discord mention) is named in the channel notice so changes are visible.
        """
        async with self._lock:
            creds = await asyncio.to_thread(self._auth.get_credentials)
            service = await asyncio.to_thread(self._service_factory, creds)
            profile = await asyncio.to_thread(get_profile, service)
            self._creds, self._service = creds, service
            email = profile.get("emailAddress", "unknown")
            previous = self.state.get("email")
            self.state.pop("disconnected", None)
            if email != previous:
                # A different account (or the first one): start from its current position.
                paused = self.state.get("paused")
                self.state = {"paused": paused} if paused else {}
                if previous:
                    self.pending.clear()  # the old account's unsent emails
                self._save_state(history_id=str(profile["historyId"]), email=email)
            else:
                self._save_state()
            self._alerts.resolve("auth", quiet=True)

            if not previous:
                title, text = "🔗 Gmail connected", f"Now posting new emails for **{email}**."
            elif previous == email:
                title, text = "🔗 Gmail reconnected", f"Signed in again as **{email}**."
            else:
                title, text = "🔗 Gmail account switched", f"Now posting emails for **{email}** (was {previous})."
            if actor:
                text += f"\nConnected by {actor}."
            await self._alerts.notice(title, text)
        self.wake()
        return email

    # ----- commands -----------------------------------------------------------------

    def status(self) -> dict:
        state = self.state
        if state.get("disconnected"):
            mode = "disconnected"
        elif self._alerts.is_open("auth"):
            mode = "needs_auth"
        elif state.get("paused"):
            mode = "paused"
        else:
            mode = "running"
        return {
            "email": state.get("email"),
            "mode": mode,
            "paused": state.get("paused"),
            "last_success": self.last_success,
            "interval": self._interval,
            "waiting": len(self.pending.items),
            "client_secret": self._auth.has_client_secret(),
            "problems": self._alerts.open_titles(),
        }

    async def pause(self, actor: str) -> bool:
        """Hold notifications. Returns False if already paused."""
        async with self._lock:
            if self.is_paused:
                return False
            self._save_state(paused={"by": actor, "since": int(time.time())})
            await self._alerts.notice("⏸️ Notifications paused", f"Paused by {actor}. New emails are held until /resume.")
            return True

    async def resume(self, actor: str) -> int | None:
        """Post held notifications again. Returns how many are waiting, or None if not paused."""
        async with self._lock:
            if not self.is_paused:
                return None
            self.state.pop("paused", None)
            self._save_state()
            waiting = len(self.pending.items)
            self._resumed = waiting > 0
            text = f"Resumed by {actor}."
            if waiting:
                text += f" Posting {waiting} held email{'s' if waiting != 1 else ''}."
            await self._alerts.notice("▶️ Notifications resumed", text)
        self.wake()
        return waiting

    async def disconnect(self, actor: str) -> bool:
        """Sign out of Gmail. Returns whether Google confirmed the revocation."""
        async with self._lock:
            revoked = await self._disconnect_locked()
            await self._alerts.notice("🔌 Gmail disconnected", f"Disconnected by {actor}. Run /connect to sign in again.")
            return revoked

    async def reset(self, actor: str) -> bool:
        """Sign out and delete everything the bot has saved. Returns whether revocation was confirmed."""
        async with self._lock:
            revoked = await self._disconnect_locked()
            await asyncio.to_thread(self._auth.remove_client_secret)
            self.state = {"disconnected": True}
            self._save_state()
            self.pending.clear(delete_file=True)
            self._alerts.clear()
            self._resumed = False
            await self._alerts.notice(
                "♻️ Bot reset",
                f"Reset by {actor}. Run /connect with a client_secret.json attached to set it up again.",
            )
            return revoked

    async def _disconnect_locked(self) -> bool:
        revoked = await asyncio.to_thread(self._auth.disconnect)
        self._creds = self._service = None
        self.last_success = None
        paused = self.state.get("paused")
        self.state = {"disconnected": True, **({"paused": paused} if paused else {})}
        self._save_state()
        self.pending.clear()
        self._alerts.resolve("auth", quiet=True)
        return revoked

    def _remember_sent(self, message_ids: list[str]) -> None:
        recent = self.state.get("recent_ids", []) + list(message_ids)
        self._save_state(recent_ids=recent[-RECENT_IDS_KEPT:])

    def _save_state(self, **changes) -> None:
        self.state.update(changes)
        storage.write_json(self._state_path, self.state)
