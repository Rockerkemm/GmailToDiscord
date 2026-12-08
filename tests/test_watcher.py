import asyncio
import json
import socket

import discord
import httplib2
from googleapiclient.errors import HttpError

from alerts import Alerter
from auth import AuthRequired
from gmail_watcher import GmailWatcher


def http_error(status, reason=None):
    body = {"error": {"code": status, "errors": [{"reason": reason}] if reason else []}}
    return HttpError(httplib2.Response({"status": status}), json.dumps(body).encode())


class _Call:
    def __init__(self, fn):
        self._fn = fn

    def execute(self):
        return self._fn()


class FakeGmail:
    """Just enough of the Gmail API client for the watcher."""

    def __init__(self):
        self.history_id = 100
        self.store = {}  # id -> labels
        self.records = []  # (history_id, message_id, labels)
        self.history_expired = False
        self.fail_with = None
        self.email = "me@x.com"

    def add(self, mid, labels=("INBOX",)):
        self.history_id += 1
        self.store[mid] = list(labels)
        self.records.append((self.history_id, mid, list(labels)))

    # client surface
    def users(self):
        return self

    def getProfile(self, userId):
        return _Call(lambda: {"historyId": str(self.history_id), "emailAddress": self.email})

    def history(self):
        return self

    def messages(self):
        return self

    def list(self, userId, startHistoryId, historyTypes, pageToken=None):
        def run():
            if self.fail_with:
                raise self.fail_with
            if self.history_expired:
                raise http_error(404)
            records = [
                {"id": str(h), "messagesAdded": [{"message": {"id": m, "labelIds": l}}]}
                for h, m, l in self.records
                if h > int(startHistoryId)
            ]
            # two records per page, to exercise paging
            start = int(pageToken or 0)
            page = records[start : start + 2]
            resp = {"historyId": str(self.history_id), "history": page}
            if start + 2 < len(records):
                resp["nextPageToken"] = str(start + 2)
            return resp

        return _Call(run)

    def get(self, userId, id, format, metadataHeaders):
        def run():
            if id not in self.store:
                raise http_error(404)
            return {
                "id": id,
                "labelIds": self.store[id],
                "internalDate": "1700000000000",
                "payload": {"headers": [
                    {"name": "From", "value": "a@x.com"},
                    {"name": "To", "value": "me@x.com"},
                    {"name": "Subject", "value": f"subject {id}"},
                ]},
            }

        return _Call(run)


class FakeAuth:
    def __init__(self):
        self.ok = True
        self.creds = object()

    def get_credentials(self):
        if not self.ok:
            raise AuthRequired("Gmail isn't connected yet.")
        return self.creds


class Discord:
    def __init__(self):
        self.embeds = []
        self.alerts = []
        self.down = False

    async def post_embed(self, embed):
        if self.down:
            raise ConnectionError("discord down")
        self.embeds.append(embed)

    async def post_alert(self, title, text, color):
        if self.down:
            raise ConnectionError("discord down")
        self.alerts.append(title)


def setup(tmp_path):
    fake, auth, dc = FakeGmail(), FakeAuth(), Discord()
    alerts = Alerter(str(tmp_path / "alerts.json"), dc.post_alert)
    watcher = GmailWatcher(
        state_path=str(tmp_path / "state.json"),
        pending_path=str(tmp_path / "pending.json"),
        interval=10,
        auth=auth,
        alerts=alerts,
        post_embed=dc.post_embed,
        service_factory=lambda creds: fake,
    )
    return fake, auth, dc, watcher


def subjects(dc):
    return [e.description.split("**Subject:** ")[1].split("\n")[0] for e in dc.embeds]


def run(coro):
    return asyncio.run(coro)


def test_first_run_posts_nothing_then_new_mail_in_order(tmp_path):
    fake, auth, dc, w = setup(tmp_path)
    fake.add("old1")
    run(w.cycle())
    assert dc.embeds == []  # first run only records the current position

    for mid in ("a", "b", "c", "d", "e"):
        fake.add(mid)
    fake.add("draft", labels=("DRAFT",))
    fake.add("sent", labels=("SENT",))
    run(w.cycle())
    assert subjects(dc) == [f"subject {m}" for m in ("a", "b", "c", "d", "e", "sent")]
    assert "✈️" in dc.embeds[-1].title

    run(w.cycle())  # nothing new, nothing re-sent
    assert len(dc.embeds) == 6


def test_deleted_message_does_not_flood(tmp_path):
    fake, auth, dc, w = setup(tmp_path)
    for i in range(50):
        fake.add(f"old{i}")
    run(w.cycle())
    fake.add("x")
    run(w.cycle())
    del fake.store["x"]  # the user deletes the last email
    fake.add("y")
    run(w.cycle())
    assert subjects(dc) == ["subject x", "subject y"]


def test_message_deleted_before_fetch_is_skipped(tmp_path):
    fake, auth, dc, w = setup(tmp_path)
    run(w.cycle())
    fake.add("gone")
    del fake.store["gone"]
    fake.add("kept")
    run(w.cycle())
    assert subjects(dc) == ["subject kept"]


def test_discord_outage_keeps_emails_and_alerts_once(tmp_path):
    fake, auth, dc, w = setup(tmp_path)
    run(w.cycle())
    dc.down = True
    fake.add("m1")
    run(w.cycle())
    fake.add("m2")
    for _ in range(20):
        run(w.cycle())
    assert dc.embeds == [] and len(w.pending.items) == 2
    dc.down = False
    run(w.cycle())
    assert subjects(dc) == ["subject m1", "subject m2"]
    assert w.pending.items == []
    assert dc.alerts == ["✅ Recovered"]


def test_rejected_message_dropped_after_retries(tmp_path):
    fake, auth, dc, w = setup(tmp_path)
    run(w.cycle())

    class Resp:
        status = 400
        reason = "Bad Request"

    async def reject(embed):
        raise discord.HTTPException(Resp(), "Invalid Form Body")

    w._post_embed = reject
    fake.add("bad")
    for _ in range(3):
        run(w.cycle())
    assert w.pending.items == []
    assert dc.alerts == ["⚠️ Email notification dropped"]


def test_gmail_network_outage_backs_off_and_recovers(tmp_path):
    fake, auth, dc, w = setup(tmp_path)
    run(w.cycle())
    fake.fail_with = ConnectionError("no route to host")
    delays = [run(w.cycle()) for _ in range(8)]
    assert delays[:5] == [20, 40, 80, 160, 300] and max(delays) == 300
    assert dc.alerts == ["⚠️ Can't reach Gmail (network problem)"]
    fake.fail_with = None
    fake.add("after")
    assert run(w.cycle()) == 10
    assert dc.alerts[-1] == "✅ Recovered"
    assert subjects(dc) == ["subject after"]


def test_expired_history_resets_with_notice(tmp_path):
    fake, auth, dc, w = setup(tmp_path)
    run(w.cycle())
    fake.history_expired = True
    run(w.cycle())
    fake.history_expired = False
    assert dc.alerts == ["ℹ️ Gmail position reset"]
    assert w.state["history_id"] == str(fake.history_id)


def test_auth_required_alerts_once_and_recovers_on_connect(tmp_path):
    fake, auth, dc, w = setup(tmp_path)
    auth.ok = False
    assert run(w.cycle()) == 300
    run(w.cycle())
    assert dc.alerts == ["⚠️ Gmail needs authorising"]
    auth.ok = True
    email = run(w.handle_connected())
    assert email == "me@x.com"
    assert dc.alerts == ["⚠️ Gmail needs authorising", "🔗 Gmail connected"]
    run(w.cycle())
    assert len(dc.alerts) == 2  # no separate "recovered" message


def test_restart_does_not_resend(tmp_path):
    fake, auth, dc, w = setup(tmp_path)
    run(w.cycle())
    fake.add("m1")
    run(w.cycle())
    _, _, dc2, w2 = setup(tmp_path)
    w2._service_factory = lambda creds: fake
    run(w2.cycle())
    assert len(dc.embeds) == 1 and dc2.embeds == []


def test_connect_messages_connected_reconnected_switched(tmp_path):
    fake, auth, dc, w = setup(tmp_path)
    run(w.handle_connected())
    run(w.handle_connected())
    fake.email = "other@x.com"
    run(w.handle_connected())
    assert dc.alerts == ["🔗 Gmail connected", "🔗 Gmail reconnected", "🔗 Gmail account switched"]
    assert w.state["email"] == "other@x.com"


def test_permission_errors_ask_for_connect(tmp_path):
    for error in (http_error(401), http_error(403, "insufficientPermissions")):
        fake, auth, dc, w = setup(tmp_path / str(id(error)))
        run(w.cycle())
        fake.fail_with = error
        assert run(w.cycle()) == 300
        assert dc.alerts == ["⚠️ Gmail needs authorising"]


def test_other_403_and_rate_limit_are_not_auth(tmp_path):
    from gmail_watcher import classify_error, is_auth_error
    assert not is_auth_error(http_error(403, "rateLimitExceeded"))
    assert classify_error(http_error(403, "rateLimitExceeded"))[0] == "gmail_rate_limited"
    assert classify_error(http_error(403, "somethingElse"))[0] == "gmail_api_403"


def test_timeout_counts_as_network(tmp_path):
    fake, auth, dc, w = setup(tmp_path)
    run(w.cycle())
    fake.fail_with = socket.timeout("timed out")
    for _ in range(3):
        run(w.cycle())
    assert dc.alerts == ["⚠️ Can't reach Gmail (network problem)"]


def test_real_service_factory_sets_timeout():
    from google.oauth2.credentials import Credentials
    from gmail_watcher import HTTP_TIMEOUT, default_service_factory
    service = default_service_factory(Credentials(token="t"))
    assert service._http.http.timeout == HTTP_TIMEOUT


def test_large_backlog_is_one_summary(tmp_path):
    fake, auth, dc, w = setup(tmp_path)
    run(w.cycle())
    dc.down = True
    for i in range(30):
        fake.add(f"m{i}")
    run(w.cycle())
    dc.down = False
    run(w.cycle())
    assert len(dc.embeds) == 1
    assert dc.embeds[0].title == "📥 30 emails arrived while the bot couldn't post"
    assert "…and 5 more" in dc.embeds[0].description
    assert len(dc.embeds[0].description) <= 4096
    assert w.pending.items == []
    fake.add("next")
    run(w.cycle())
    assert len(dc.embeds) == 2 and "subject next" in dc.embeds[1].description


def test_small_backlog_posts_individually(tmp_path):
    fake, auth, dc, w = setup(tmp_path)
    run(w.cycle())
    dc.down = True
    for i in range(5):
        fake.add(f"m{i}")
    run(w.cycle())
    dc.down = False
    run(w.cycle())
    assert subjects(dc) == [f"subject m{i}" for i in range(5)]
