"""Batch B fixes from the 2026-12-16 review."""

import asyncio
import sqlite3
import time

import aiohttp
import pytest

import bot
from conftest import FakeSession


def run(coro):
    return asyncio.run(coro)


# ---------- scheduled loops survive errors ----------

async def _boom(*args, **kwargs):
    raise RuntimeError("boom")


@pytest.mark.parametrize("loop_name, failing", [
    ("daily_check", "_sync_high_profile"),
    ("weekly_watchlist", "_sync_high_profile"),
    ("launch_monitor", "_announce_launches"),
    ("review_monitor", "_announce_review_milestones"),
])
def test_a_loop_round_that_fails_is_logged_not_raised(monkeypatch, caplog, loop_name, failing):
    monkeypatch.setattr(bot, failing, _boom)
    run(getattr(bot, loop_name).coro())
    assert "boom" in caplog.text


def test_unlock_refresh_survives_a_database_error(monkeypatch, caplog):
    monkeypatch.setattr(bot, "DB_PATH", "/nonexistent-dir/games.db")
    run(bot.refresh_unlock_times.coro())
    assert "refresh_unlock_times" in caplog.text


def test_starting_loops_twice_is_safe():
    async def go():
        bot.start_background_loops()
        bot.start_background_loops()    # on_ready fires again after a reconnect
        for loop in bot.BACKGROUND_LOOPS:
            loop.cancel()
    run(go())


# ---------- LAN raw samples never outlive the event ----------

NOW = int(time.time())
DAY = 86400


def _db():
    return sqlite3.connect(bot.DB_PATH)


def _event(event_id, start, end, finalized_at=None):
    with _db() as con:
        con.execute("INSERT INTO lan_events (event_id, title, start_ts, end_ts, finalized_at) VALUES (?, ?, ?, ?, ?)",
                    (event_id, f"LAN {event_id}", start, end, finalized_at))


def _sample(event_id, ts, user="111", game="Mech Havoc"):
    with _db() as con:
        con.execute("INSERT INTO lan_samples (event_id, sample_ts, user_id, game) VALUES (?, ?, ?, ?)",
                    (event_id, ts, user, game))


def _samples(event_id):
    with _db() as con:
        return con.execute("SELECT COUNT(*) FROM lan_samples WHERE event_id=?", (event_id,)).fetchone()[0]


@pytest.fixture
def pushes(monkeypatch):
    sent = []

    async def fake_push(session, event_id, games):
        sent.append((event_id, games))
        return False   # the site is unreachable

    monkeypatch.setattr(bot, "push_lan_activity", fake_push)
    monkeypatch.setattr(bot, "_lan_events_fetched", NOW + DAY)   # no fetch from the site
    return sent


def test_a_finalized_event_is_not_sampled_again(monkeypatch, pushes):
    _event(7, NOW - DAY, NOW + DAY, finalized_at=NOW - 60)    # extended after it was finalized
    monkeypatch.setattr(bot, "_lan_events_cache",
                        [{"id": 7, "title": "LAN 7", "start": NOW - DAY, "end": NOW + DAY, "attendee_ids": {"111"}}])
    monkeypatch.setattr(bot, "current_attendee_games", lambda ids: (1, [("111", "Mech Havoc")]))
    for _ in range(3):
        run(bot.lan_tracker.coro())
    assert _samples(7) == 0
    assert pushes == []


def test_old_raw_samples_are_deleted_when_the_final_push_keeps_failing(monkeypatch, pushes):
    _event(8, NOW - 6 * DAY, NOW - 4 * DAY)
    _sample(8, NOW - 5 * DAY)
    run(bot.lan_tracker.coro())
    assert _samples(8) == 0


def test_recent_raw_samples_are_kept_for_another_try(monkeypatch, pushes):
    _event(9, NOW - 2 * DAY, NOW - 3600)
    _sample(9, NOW - DAY)
    run(bot.lan_tracker.coro())
    assert _samples(9) == 1


def test_old_raw_samples_are_deleted_even_with_tracking_off(monkeypatch, pushes):
    monkeypatch.setattr(bot, "LAN_TRACKING", False)
    _event(10, NOW - 6 * DAY, NOW - 4 * DAY)
    _sample(10, NOW - 5 * DAY)
    run(bot.lan_tracker.coro())
    assert _samples(10) == 0


# ---------- IGDB replies ----------

@pytest.fixture
def igdb_token(monkeypatch):
    monkeypatch.setattr(bot, "_igdb_token", "token")
    monkeypatch.setattr(bot, "_igdb_token_expiry", time.time() + 3600)


def test_igdb_rate_limit_is_retried(igdb_token):
    session = FakeSession((429, [{"title": "Too Many Requests", "status": 429}]), (200, [{"id": 1, "name": "X"}]))
    assert run(bot.igdb_query(session, "games", "fields name;")) == [{"id": 1, "name": "X"}]
    assert len(session.calls) == 2


def test_igdb_error_object_does_not_crash_cover_lookup(igdb_token):
    session = FakeSession((401, {"message": "authorization failed"}), (401, {"message": "authorization failed"}))
    assert run(bot.fetch_cover_url(session, 123)) is None


def test_igdb_server_error_is_retried_then_reported_as_an_error(igdb_token):
    session = FakeSession(*[(500, {"message": "oops"})] * 4)
    assert not bot._igdb_ok(run(bot.igdb_query(session, "games", "fields name;")))
    assert len(session.calls) == 4


# ---------- Twitch credentials stay out of URLs ----------

def test_twitch_secret_is_sent_in_the_body(monkeypatch):
    monkeypatch.setattr(bot, "_igdb_token", None)
    session = FakeSession((200, {"access_token": "abc", "expires_in": 3600}))
    assert run(bot.igdb_token(session)) == "abc"
    url, kwargs = session.calls[0]
    assert "client_secret" not in url and "client_secret" not in str(kwargs.get("params") or "")
    assert kwargs["data"]["client_secret"] == "test-client-secret"


def test_twitch_token_failure_does_not_echo_the_secret(monkeypatch):
    monkeypatch.setattr(bot, "_igdb_token", None)
    session = FakeSession((400, {"message": "invalid client secret"}))
    with pytest.raises(RuntimeError) as err:
        run(bot.igdb_token(session))
    assert "test-client-secret" not in str(err.value)


# ---------- /unwatch picks one exact game ----------

WATCH = [{"igdb_id": 1, "name": "Metro 2039"}, {"igdb_id": 2, "name": "Emberville"},
         {"igdb_id": 3, "name": "Ananta"}, {"igdb_id": 4, "name": "Until Dawn 2"}]


def test_unwatch_needs_an_exact_name():
    exact, candidates = bot.match_watched_game(WATCH, "n")
    assert exact is None
    assert [g["name"] for g in candidates] == ["Ananta", "Until Dawn 2"]


def test_unwatch_matches_a_name_ignoring_case():
    exact, _ = bot.match_watched_game(WATCH, "emberville")
    assert exact["igdb_id"] == 2


# ---------- a failed sync doesn't cancel the rest of the round ----------

async def _network_down(*args, **kwargs):
    raise aiohttp.ClientConnectionError("IGDB unreachable")


def test_daily_check_still_announces_when_the_sync_fails(monkeypatch):
    calls = []

    async def announce(*args, **kwargs):
        calls.append("announce")

    async def push():
        calls.append("push")

    monkeypatch.setattr(bot, "_sync_high_profile", _network_down)
    monkeypatch.setattr(bot, "_announce_launches", announce)
    monkeypatch.setattr(bot, "push_watchlist_to_website", push)
    run(bot.daily_check.coro())
    assert calls == ["announce", "push"]


def test_weekly_post_still_goes_out_when_the_sync_fails(monkeypatch):
    posted = []

    async def post(channel):
        posted.append(channel)

    async def push():
        return None

    with _db() as con:
        con.execute("INSERT INTO config (guild_id, channel_id) VALUES ('1', '42')")
    monkeypatch.setattr(bot, "_sync_high_profile", _network_down)
    monkeypatch.setattr(bot, "_post_watchlist", post)
    monkeypatch.setattr(bot, "push_watchlist_to_website", push)
    monkeypatch.setattr(bot.bot, "get_channel", lambda cid: f"channel-{cid}")
    run(bot.weekly_watchlist.coro())
    assert posted == ["channel-42"]


def test_unwatch_can_pick_a_game_by_its_id():
    exact, _ = bot.match_watched_game(WATCH, "3")
    assert exact["name"] == "Ananta"


def test_samples_are_finalized_before_they_are_purged(monkeypatch):
    sent = []

    async def ok_push(session, event_id, games):
        sent.append((event_id, games))
        return True

    monkeypatch.setattr(bot, "push_lan_activity", ok_push)
    monkeypatch.setattr(bot, "_lan_events_fetched", NOW + DAY)
    monkeypatch.setattr(bot, "_lan_events_cache", [])
    _event(11, NOW - 6 * DAY, NOW - 4 * DAY)     # bot was down for days after this LAN
    _sample(11, NOW - 5 * DAY)
    run(bot.lan_tracker.coro())
    assert sent == [(11, [{"name": "Mech Havoc", "players": 1, "minutes": bot.LAN_SAMPLE_MINUTES}])]
    assert _samples(11) == 0
