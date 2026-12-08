import asyncio

from alerts import Alerter


class Clock:
    def __init__(self):
        self.now = 1_000_000.0

    def __call__(self):
        return self.now


class Poster:
    def __init__(self):
        self.posts = []
        self.down = False

    async def __call__(self, title, text, color):
        if self.down:
            raise ConnectionError("discord unreachable")
        self.posts.append((title, text))

    @property
    def titles(self):
        return [t for t, _ in self.posts]


def make(tmp_path):
    clock, poster = Clock(), Poster()
    return Alerter(str(tmp_path / "alerts.json"), poster, clock), clock, poster


def flush(alerter):
    asyncio.run(alerter.flush())


def test_short_blip_is_silent(tmp_path):
    alerter, clock, poster = make(tmp_path)
    alerter.report("network", "Can't reach Gmail", "boom")
    flush(alerter)
    clock.now += 10
    alerter.resolve("network")
    flush(alerter)
    assert poster.posts == []


def test_long_outage_gives_one_alert_and_one_summary(tmp_path):
    alerter, clock, poster = make(tmp_path)
    for _ in range(500):  # one failure per cycle over ~40 minutes
        alerter.report("network", "Can't reach Gmail", "boom")
        flush(alerter)
        clock.now += 5
    alerter.resolve("network")
    flush(alerter)
    assert poster.titles == ["⚠️ Can't reach Gmail", "✅ Recovered"]
    assert "499 repeat errors suppressed" in poster.posts[-1][1]


def test_simultaneous_problems_are_combined(tmp_path):
    alerter, clock, poster = make(tmp_path)
    for _ in range(3):
        alerter.report("network", "Can't reach Gmail", "no route")
        alerter.report("discord", "Can't post to Discord", "timeout")
        flush(alerter)
        clock.now += 10
    assert poster.titles == ["⚠️ 2 problems detected"]
    assert "Can't reach Gmail" in poster.posts[0][1] and "Can't post to Discord" in poster.posts[0][1]

    alerter.resolve("network")
    alerter.resolve("discord")
    flush(alerter)
    assert poster.titles[-1] == "✅ Recovered"
    assert len(poster.posts) == 2
    assert "Can't reach Gmail" in poster.posts[-1][1] and "Can't post to Discord" in poster.posts[-1][1]


def test_problem_appearing_later_gets_its_own_alert(tmp_path):
    alerter, clock, poster = make(tmp_path)
    alerter.report("auth", "Gmail needs authorising", "run /connect", immediate=True)
    flush(alerter)
    alerter.report("discord", "Can't post to Discord", "timeout")
    clock.now += 61
    alerter.report("discord", "Can't post to Discord", "timeout")
    flush(alerter)
    assert poster.titles == ["⚠️ Gmail needs authorising", "⚠️ Can't post to Discord"]


def test_hourly_reminder_is_combined(tmp_path):
    alerter, clock, poster = make(tmp_path)
    alerter.report("auth", "Gmail needs authorising", "x", immediate=True)
    alerter.report("network", "Can't reach Gmail", "y", immediate=True)
    flush(alerter)
    clock.now += 3601
    alerter.report("network", "Can't reach Gmail", "y")
    flush(alerter)
    flush(alerter)  # no second reminder straight away
    assert poster.titles == ["⚠️ 2 problems detected", "⚠️ Still failing"]


def test_discord_down_whole_time_gives_single_summary(tmp_path):
    alerter, clock, poster = make(tmp_path)
    poster.down = True
    for _ in range(200):
        alerter.report("network", "Can't reach Gmail", "boom")
        alerter.report("discord", "Can't post to Discord", "down")
        flush(alerter)
        clock.now += 30
    alerter.resolve("network")
    alerter.resolve("discord")
    flush(alerter)  # still down: the summary waits
    poster.down = False
    flush(alerter)
    assert poster.titles == ["✅ Recovered"]
    assert "200 errors" in poster.posts[0][1] and "Can't post to Discord" in poster.posts[0][1]


def test_quiet_resolve_posts_nothing(tmp_path):
    alerter, clock, poster = make(tmp_path)
    alerter.report("auth", "Gmail needs authorising", "x", immediate=True)
    flush(alerter)
    alerter.resolve("auth", quiet=True)
    flush(alerter)
    assert poster.titles == ["⚠️ Gmail needs authorising"]
    assert not alerter.is_open("auth")


def test_persistence_and_old_format(tmp_path):
    alerter, clock, poster = make(tmp_path)
    alerter.report("auth", "Gmail needs authorising", "run /connect", immediate=True)
    flush(alerter)
    # A restart must not re-send the alert.
    restarted = Alerter(str(tmp_path / "alerts.json"), poster, clock)
    restarted.report("auth", "Gmail needs authorising", "run /connect", immediate=True)
    asyncio.run(restarted.flush())
    assert len(poster.posts) == 1 and restarted.is_open("auth")

    # The previous version stored incidents as a flat dict.
    import json
    old = tmp_path / "old.json"
    old.write_text(json.dumps({"network": {**restarted._incidents["auth"], "title": "Can't reach Gmail"}}))
    legacy = Alerter(str(old), poster, clock)
    assert legacy.is_open("network")
