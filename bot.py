import os
import asyncio
import functools
import aiohttp
import re
import sqlite3
import json
import logging
import urllib.parse
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo

import discord
from discord import app_commands
from discord.ext import commands, tasks
from dotenv import load_dotenv

load_dotenv()

DISCORD_TOKEN = os.getenv("DISCORD_TOKEN")
IGDB_CLIENT_ID = os.getenv("IGDB_CLIENT_ID")
IGDB_CLIENT_SECRET = os.getenv("IGDB_CLIENT_SECRET")

# Games with hype_count >= this are auto-tracked
HYPE_THRESHOLD = int(os.getenv("HYPE_THRESHOLD", "50"))

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger(__name__)

DB_PATH = os.getenv("DB_PATH", "games.db")

# Store and Steam/IGDB give date-only releases as midnight UTC, which is the
# previous evening in the US. Announce those at 8am Eastern on the launch
# day instead, so "is out today" is true for everyone in the US.
EASTERN = ZoneInfo("America/New_York")
DATE_ONLY_ANNOUNCE_HOUR_ET = 8


def date_only_ts(ts: int | None) -> int | None:
    """Shift a midnight-UTC (date-only) timestamp to 8am Eastern that day."""
    if ts is None:
        return None
    day = datetime.fromtimestamp((ts // 86400) * 86400, tz=timezone.utc)
    local = datetime(day.year, day.month, day.day, DATE_ONLY_ANNOUNCE_HOUR_ET, tzinfo=EASTERN)
    return int(local.timestamp())


# How exact a stored release date is. "day" is a real launch date. The others
# are placeholders (IGDB files a "2026" release as Dec 31, 2026), so they are
# stored at the END of their period: the watch list then sorts a year-only
# game after every dated game that year, and the launch announcer ignores
# them. NULL means a row from before precision was tracked; treat it as "day".
PRECISION_RANK = {"year": 0, "quarter": 1, "month": 2, "day": 3}
_IGDB_DATE_FORMATS = {
    "YYYYMMMMDD": "day", "YYYYMMMM": "month", "YYYY": "year",
    "YYYYQ1": "quarter", "YYYYQ2": "quarter", "YYYYQ3": "quarter", "YYYYQ4": "quarter",
    "TBD": "year",
}
# Deprecated release_dates.category ids, same order as the formats above
_IGDB_DATE_CATEGORIES = {0: "day", 1: "month", 2: "year", 3: "quarter", 4: "quarter",
                         5: "quarter", 6: "quarter", 7: "year"}


def is_exact(precision: str | None) -> bool:
    return precision in (None, "day")


def period_end_ts(ts: int, precision: str | None) -> int:
    """8am Eastern on the last day of the period `ts` falls in.

    A "day" (or unknown) precision just gets the usual date-only shift.
    """
    if is_exact(precision):
        return date_only_ts(ts)
    d = datetime.fromtimestamp(ts, tz=timezone.utc)
    if precision == "year":
        last_month = 12
    elif precision == "quarter":
        last_month = ((d.month - 1) // 3 + 1) * 3
    else:
        last_month = d.month
    nxt = datetime(d.year + (last_month == 12), last_month % 12 + 1, 1, tzinfo=timezone.utc)
    return date_only_ts(int((nxt - timedelta(days=1)).timestamp()))


def igdb_release(game: dict) -> tuple[int | None, str | None]:
    """(release_ts, precision) for an IGDB game row.

    Needs first_release_date and, for the precision, release_dates.date plus
    release_dates.date_format.format (or the older release_dates.category);
    release_dates.human ("2027", "Q1 2027", "Mar 18, 2027") is the backup.
    Rows without release_dates keep the old behaviour: an exact day.
    """
    first = game.get("first_release_date")
    if not first:
        return None, None
    dates = [r for r in (game.get("release_dates") or []) if isinstance(r, dict)]
    earliest = [r for r in dates if r.get("date") == first] or dates
    best = None
    for r in earliest:
        fmt = r.get("date_format")
        prec = _IGDB_DATE_FORMATS.get(fmt.get("format")) if isinstance(fmt, dict) else None
        if prec is None and isinstance(r.get("category"), int):
            prec = _IGDB_DATE_CATEGORIES.get(r["category"])
        if prec is None and r.get("human"):
            prec = parse_store_date(r["human"])[1]
        if prec and (best is None or PRECISION_RANK[prec] > PRECISION_RANK[best]):
            best = prec
    best = best or "day"
    return period_end_ts(int(first), best), best


_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], start=1)}


def parse_store_date(text: str | None) -> tuple[int | None, str | None]:
    """(release_ts, precision) from a Steam date string.

    "Mar 18, 2027" is exact; "March 2027", "Q1 2027" and "2027" (or "Early
    2027") keep only what they say. "Coming soon" / "To be announced" give
    (None, None).
    """
    from dateutil import parser as dateparser
    text = (text or "").strip()
    if not text:
        return None, None
    year_m = re.search(r"\b(19|20)\d{2}\b", text)
    if not year_m:
        return None, None
    year = int(year_m.group(0))
    q = re.search(r"\bQ([1-4])\b", text, re.I)
    if q:
        return period_end_ts(int(datetime(year, int(q.group(1)) * 3, 1, tzinfo=timezone.utc).timestamp()),
                             "quarter"), "quarter"
    try:
        # Parse twice with different defaults: a field that changes with the
        # default wasn't in the text.
        a = dateparser.parse(text, default=datetime(2000, 1, 1))
        b = dateparser.parse(text, default=datetime(2000, 2, 2))
    except (ValueError, OverflowError):
        a = b = None
    if a and b and a.year == year:
        if a.month == b.month and a.day == b.day:
            return date_only_ts(int(a.replace(tzinfo=timezone.utc).timestamp())), "day"
        if a.month == b.month:
            return period_end_ts(int(a.replace(tzinfo=timezone.utc).timestamp()), "month"), "month"
    word = re.match(r"([A-Za-z]{3})", text)
    if word and word.group(1).lower() in _MONTHS and not re.search(r"\d{1,2},", text):
        month = _MONTHS[word.group(1).lower()]
        return period_end_ts(int(datetime(year, month, 1, tzinfo=timezone.utc).timestamp()), "month"), "month"
    return period_end_ts(int(datetime(year, 1, 1, tzinfo=timezone.utc).timestamp()), "year"), "year"


def release_label(release_ts: int | None, precision: str | None) -> str:
    """Release date as shown on the watch list: the year alone when the exact day isn't known."""
    if not release_ts:
        return "TBA"
    dt = datetime.fromtimestamp(release_ts, tz=timezone.utc)
    if not is_exact(precision):
        return str(dt.year)
    # plain UTC calendar date: matches the store listing instead of shifting
    # a day for viewers behind UTC
    return dt.strftime("%b %d, %Y")


def watch_sort_key(g: dict):
    """Soonest first; a placeholder date sorts after an exact date on the same day; TBA last."""
    ts = g.get("release_ts")
    return (ts if ts else float("inf"), 0 if is_exact(g.get("date_precision")) else 1)

# Untracked games that hit Overwhelmingly Positive within this many days of
# release get a "sleeper hit" shout-out
SLEEPER_HIT_WINDOW_DAYS = int(os.getenv("SLEEPER_HIT_WINDOW_DAYS", "30"))

# Steam grants "Overwhelmingly Positive" at 500 reviews; require a bit more
# before shouting about it (applies to both tracked-game milestones and
# sleeper hits). Games below the bar are simply re-checked next cycle.
REVIEW_MILESTONE_MIN_REVIEWS = int(os.getenv("REVIEW_MILESTONE_MIN_REVIEWS", "900"))

# Push the watchlist to the club website after syncs/announcements (optional)
WEBSITE_PUSH_URL = os.getenv("WEBSITE_PUSH_URL", "")
WEBSITE_PUSH_KEY = os.getenv("WEBSITE_PUSH_KEY", "")

# "New to try" on the club site: recently released PC games with multiplayer,
# co-op or MMO modes. A game qualifies with enough pre-release hype OR enough
# ratings, which keeps out the long tail of tiny releases.
RECENT_MP_DAYS = int(os.getenv("RECENT_MP_DAYS", "180"))
RECENT_MP_MIN_HYPES = int(os.getenv("RECENT_MP_MIN_HYPES", "10"))
RECENT_MP_MIN_RATINGS = int(os.getenv("RECENT_MP_MIN_RATINGS", "5"))
RECENT_MP_MAX = int(os.getenv("RECENT_MP_MAX", "60"))
# IGDB game_modes ids -> label shown on the site
GAME_MODE_LABELS = {3: "Co-op", 2: "Multiplayer", 5: "MMO", 6: "Battle royale", 4: "Split screen"}

# LAN activity: during a club event (dates from the website), sample what the
# RSVP'd attendees are playing every LAN_SAMPLE_MINUTES and send per-game
# totals to the site. Needs the Presence and Server Members intents.
LAN_TRACKING = os.getenv("LAN_TRACKING", "1") not in ("0", "false", "False", "")
LAN_SAMPLE_MINUTES = 5
LAN_PUSH_EVERY_SAMPLES = 3       # push running totals every 15 minutes
# Raw samples (who played what, when) are deleted once final totals reach the
# site, and in any case this many days after the event ends.
LAN_RAW_KEEP_DAYS = int(os.getenv("LAN_RAW_KEEP_DAYS", "3"))


# ---------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------

def init_db():
    con = sqlite3.connect(DB_PATH)
    con.execute("""
        CREATE TABLE IF NOT EXISTS watched_games (
            igdb_id     INTEGER PRIMARY KEY,
            name        TEXT NOT NULL,
            release_ts  INTEGER,
            announced   INTEGER DEFAULT 0,
            manual      INTEGER DEFAULT 0,
            image_url   TEXT,
            source      TEXT DEFAULT 'igdb'
        )
    """)
    con.execute("""
        CREATE TABLE IF NOT EXISTS steam_games (
            steam_id    TEXT PRIMARY KEY,
            name        TEXT NOT NULL,
            release_ts  INTEGER,
            announced   INTEGER DEFAULT 0,
            image_url   TEXT
        )
    """)
    cols = [r[1] for r in con.execute("PRAGMA table_info(watched_games)").fetchall()]
    if "image_url" not in cols:
        con.execute("ALTER TABLE watched_games ADD COLUMN image_url TEXT")
    if "source" not in cols:
        con.execute("ALTER TABLE watched_games ADD COLUMN source TEXT DEFAULT 'igdb'")
    if "steam_app_id" not in cols:
        con.execute("ALTER TABLE watched_games ADD COLUMN steam_app_id TEXT")
    if "platforms" not in cols:
        con.execute("ALTER TABLE watched_games ADD COLUMN platforms TEXT")
    if "announced_at" not in cols:
        con.execute("ALTER TABLE watched_games ADD COLUMN announced_at INTEGER")
    if "ps_url" not in cols:
        con.execute("ALTER TABLE watched_games ADD COLUMN ps_url TEXT")
    if "xbox_url" not in cols:
        con.execute("ALTER TABLE watched_games ADD COLUMN xbox_url TEXT")
    if "nsw_url" not in cols:
        con.execute("ALTER TABLE watched_games ADD COLUMN nsw_url TEXT")
    if "web_url" not in cols:
        con.execute("ALTER TABLE watched_games ADD COLUMN web_url TEXT")
    if "review_notified" not in cols:
        con.execute("ALTER TABLE watched_games ADD COLUMN review_notified INTEGER DEFAULT 0")
    if "date_precision" not in cols:
        con.execute("ALTER TABLE watched_games ADD COLUMN date_precision TEXT")
    steam_cols = [r[1] for r in con.execute("PRAGMA table_info(steam_games)").fetchall()]
    if "announced_at" not in steam_cols:
        con.execute("ALTER TABLE steam_games ADD COLUMN announced_at INTEGER")
    if "review_notified" not in steam_cols:
        con.execute("ALTER TABLE steam_games ADD COLUMN review_notified INTEGER DEFAULT 0")
    if "date_precision" not in steam_cols:
        con.execute("ALTER TABLE steam_games ADD COLUMN date_precision TEXT")
    con.execute("""
        CREATE TABLE IF NOT EXISTS config (
            guild_id    TEXT PRIMARY KEY,
            channel_id  TEXT NOT NULL
        )
    """)
    # One-time normalization: midnight-UTC rows (never shifted) and 17:00-UTC
    # rows from the previous scheme both move to 8am Eastern. Rows within 48h
    # are left alone since those may hold precise scraped unlock times.
    horizon = int(datetime.now(timezone.utc).timestamp()) + 48 * 3600
    for tbl in ("watched_games", "steam_games"):
        rows = con.execute(f"SELECT rowid, release_ts FROM {tbl} WHERE announced=0 AND release_ts IS NOT NULL "
                           "AND (release_ts % 86400 = 0 OR (release_ts % 86400 = 61200 AND release_ts > ?))",
                           (horizon,)).fetchall()
        for rowid, ts in rows:
            con.execute(f"UPDATE {tbl} SET release_ts=? WHERE rowid=?", (date_only_ts(ts), rowid))
    # Bundle listings used to be keyed by Steam's comma-separated app-id list;
    # the wishlist sync now keys them by the first id. Fold any leftover comma
    # rows into the single-id row (or rename them) so a game isn't listed twice.
    now_ts = int(datetime.now(timezone.utc).timestamp())
    for steam_id, announced in con.execute(
            "SELECT steam_id, announced FROM steam_games WHERE steam_id LIKE '%,%'").fetchall():
        first = steam_id.split(",")[0].strip()
        if con.execute("SELECT 1 FROM steam_games WHERE steam_id=?", (first,)).fetchone():
            if announced:
                con.execute("UPDATE steam_games SET announced=1, announced_at=COALESCE(announced_at, ?) "
                            "WHERE steam_id=?", (now_ts, first))
            con.execute("DELETE FROM steam_games WHERE steam_id=?", (steam_id,))
        else:
            con.execute("UPDATE steam_games SET steam_id=? WHERE steam_id=?", (first, steam_id))
    con.execute("""
        CREATE TABLE IF NOT EXISTS subscriptions (
            user_id     TEXT NOT NULL,
            game_key    TEXT NOT NULL,   -- '*' for all launches, else 'igdb:<id>' / 'steam:<id>'
            game_name   TEXT,
            PRIMARY KEY (user_id, game_key)
        )
    """)
    # Recent multiplayer/co-op releases for the club site (replaced on each successful fetch)
    con.execute("""
        CREATE TABLE IF NOT EXISTS recent_multiplayer (
            igdb_id      INTEGER PRIMARY KEY,
            name         TEXT NOT NULL,
            release_ts   INTEGER NOT NULL,
            modes        TEXT,            -- comma-separated labels
            image_url    TEXT,
            url          TEXT,
            steam_app_id TEXT,
            popularity   INTEGER DEFAULT 0
        )
    """)
    # LAN activity samples: one row per attendee per game per sample during an
    # event. Raw rows are deleted once the event's final totals are sent.
    con.execute("""
        CREATE TABLE IF NOT EXISTS lan_samples (
            event_id    INTEGER NOT NULL,
            sample_ts   INTEGER NOT NULL,
            user_id     TEXT NOT NULL,
            game        TEXT NOT NULL,
            PRIMARY KEY (event_id, sample_ts, user_id, game)
        )
    """)
    con.execute("""
        CREATE TABLE IF NOT EXISTS lan_events (
            event_id     INTEGER PRIMARY KEY,
            samples      INTEGER DEFAULT 0,   -- sample rounds taken
            title        TEXT,
            start_ts     INTEGER,
            end_ts       INTEGER,
            totals       TEXT,                -- JSON totals, kept after raw rows are deleted
            finalized_at INTEGER
        )
    """)
    # Untracked new releases already shouted out for hitting Overwhelmingly Positive
    con.execute("""
        CREATE TABLE IF NOT EXISTS sleeper_hits (
            steam_id    TEXT PRIMARY KEY,
            name        TEXT NOT NULL,
            notified_at INTEGER
        )
    """)
    con.commit()
    con.close()


def add_subscription(user_id: int, game_key: str = "*", game_name: str | None = None):
    con = sqlite3.connect(DB_PATH)
    con.execute("INSERT OR REPLACE INTO subscriptions VALUES (?,?,?)", (str(user_id), game_key, game_name))
    con.commit()
    con.close()


def remove_subscriptions(user_id: int, game_key: str | None = None) -> int:
    con = sqlite3.connect(DB_PATH)
    if game_key is None:
        cur = con.execute("DELETE FROM subscriptions WHERE user_id=?", (str(user_id),))
    else:
        cur = con.execute("DELETE FROM subscriptions WHERE user_id=? AND game_key=?", (str(user_id), game_key))
    con.commit()
    con.close()
    return cur.rowcount


def get_user_subscriptions(user_id: int) -> list[tuple[str, str | None]]:
    con = sqlite3.connect(DB_PATH)
    rows = con.execute("SELECT game_key, game_name FROM subscriptions WHERE user_id=?", (str(user_id),)).fetchall()
    con.close()
    return rows


def get_subscribers_for(game_key: str) -> list[int]:
    """User ids subscribed to everything or to this specific game."""
    con = sqlite3.connect(DB_PATH)
    rows = con.execute("SELECT DISTINCT user_id FROM subscriptions WHERE game_key IN ('*', ?)", (game_key,)).fetchall()
    con.close()
    return [int(r[0]) for r in rows]


def clear_game_subscriptions(game_key: str):
    con = sqlite3.connect(DB_PATH)
    con.execute("DELETE FROM subscriptions WHERE game_key=?", (game_key,))
    con.commit()
    con.close()


def get_channel(guild_id: int) -> int | None:
    con = sqlite3.connect(DB_PATH)
    row = con.execute("SELECT channel_id FROM config WHERE guild_id=?", (str(guild_id),)).fetchone()
    con.close()
    return int(row[0]) if row else None


def set_channel(guild_id: int, channel_id: int):
    con = sqlite3.connect(DB_PATH)
    con.execute("INSERT OR REPLACE INTO config VALUES (?,?)", (str(guild_id), str(channel_id)))
    con.commit()
    con.close()


def upsert_game(igdb_id: int, name: str, release_ts: int | None, manual: bool = False, image_url: str | None = None, source: str = "igdb", steam_app_id: str | None = None, platforms: str | None = None, ps_url: str | None = None, xbox_url: str | None = None, nsw_url: str | None = None, web_url: str | None = None, date_precision: str | None = None):
    con = sqlite3.connect(DB_PATH)
    con.execute("""
        INSERT INTO watched_games (igdb_id, name, release_ts, manual, image_url, source, steam_app_id, platforms, ps_url, xbox_url, nsw_url, web_url, date_precision)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(igdb_id) DO UPDATE SET
            name=excluded.name,
            release_ts=excluded.release_ts,
            date_precision=excluded.date_precision,
            manual=MAX(manual, excluded.manual),
            image_url=COALESCE(excluded.image_url, image_url),
            source=CASE WHEN excluded.source != 'igdb' AND source = 'igdb' THEN 'both'
                        WHEN excluded.source = 'igdb' AND source != 'igdb' THEN 'both'
                        ELSE source END,
            steam_app_id=COALESCE(excluded.steam_app_id, steam_app_id),
            platforms=COALESCE(excluded.platforms, platforms),
            ps_url=COALESCE(excluded.ps_url, ps_url),
            xbox_url=COALESCE(excluded.xbox_url, xbox_url),
            nsw_url=COALESCE(excluded.nsw_url, nsw_url),
            web_url=COALESCE(excluded.web_url, web_url)
    """, (igdb_id, name, release_ts, int(manual), image_url, source, steam_app_id, platforms, ps_url, xbox_url, nsw_url, web_url, date_precision))
    con.commit()
    con.close()


def remove_game(igdb_id: int):
    con = sqlite3.connect(DB_PATH)
    con.execute("DELETE FROM watched_games WHERE igdb_id=?", (igdb_id,))
    con.commit()
    con.close()


# Still on the watch list: no date yet, a date still ahead, or only a
# placeholder date (a game filed as "2026" hasn't launched just because the
# year ran out; the daily IGDB refresh moves it once a real date exists).
UPCOMING_SQL = "(release_ts IS NULL OR release_ts > ? OR COALESCE(date_precision, 'day') != 'day')"
# Only rows with a real launch day may be announced
EXACT_SQL = "COALESCE(date_precision, 'day') = 'day'"


def get_watchlist() -> list[dict]:
    now = int(datetime.now(timezone.utc).timestamp())
    con = sqlite3.connect(DB_PATH)
    rows = con.execute(
        "SELECT igdb_id, name, release_ts, manual, steam_app_id, platforms, ps_url, xbox_url, nsw_url, web_url, date_precision "
        f"FROM watched_games WHERE announced=0 AND {UPCOMING_SQL} ORDER BY release_ts",
        (now,)
    ).fetchall()
    con.close()
    return [{"igdb_id": r[0], "name": r[1], "release_ts": r[2], "manual": bool(r[3]),
             "steam_app_id": r[4], "platforms": r[5], "ps_url": r[6], "xbox_url": r[7],
             "nsw_url": r[8], "web_url": r[9], "date_precision": r[10]} for r in rows]


def get_unannounced_launching_today() -> list[dict]:
    now = datetime.now(timezone.utc)
    start = int(datetime(now.year, now.month, now.day, tzinfo=timezone.utc).timestamp())
    end = start + 86400
    con = sqlite3.connect(DB_PATH)
    rows = con.execute(
        "SELECT igdb_id, name, release_ts, image_url, steam_app_id, ps_url, xbox_url, nsw_url, web_url "
        f"FROM watched_games WHERE announced=0 AND {EXACT_SQL} AND release_ts>=? AND release_ts<? AND release_ts<=?",
        (start, end, int(now.timestamp()))
    ).fetchall()
    con.close()
    return [{"igdb_id": r[0], "name": r[1], "release_ts": r[2], "image_url": r[3],
             "steam_app_id": r[4], "ps_url": r[5], "xbox_url": r[6], "nsw_url": r[7],
             "web_url": r[8]} for r in rows]


def get_overdue_unannounced() -> list[dict]:
    """Games that released within the last week but were never announced.

    The window keeps old titles (e.g. back-catalog games that slip in via
    syncs) from being announced as if they just launched.
    """
    now = int(datetime.now(timezone.utc).timestamp())
    cutoff = now - 7 * 86400
    con = sqlite3.connect(DB_PATH)
    igdb_rows = con.execute(
        "SELECT igdb_id, name, release_ts, image_url, steam_app_id, ps_url, xbox_url, nsw_url, web_url "
        f"FROM watched_games WHERE announced=0 AND {EXACT_SQL} AND release_ts<? AND release_ts>=?",
        (now, cutoff)
    ).fetchall()
    steam_rows = con.execute(
        f"SELECT steam_id, name, release_ts, image_url FROM steam_games WHERE announced=0 AND {EXACT_SQL} "
        "AND release_ts<? AND release_ts>=?",
        (now, cutoff)
    ).fetchall()
    con.close()
    result = [{"igdb_id": r[0], "name": r[1], "release_ts": r[2], "image_url": r[3],
               "steam_app_id": r[4], "ps_url": r[5], "xbox_url": r[6], "nsw_url": r[7],
               "web_url": r[8]} for r in igdb_rows]
    result += [{"steam_id": r[0], "name": r[1], "release_ts": r[2], "image_url": r[3]} for r in steam_rows]
    return result


def mark_announced(igdb_id: int):
    con = sqlite3.connect(DB_PATH)
    con.execute("UPDATE watched_games SET announced=1, announced_at=? WHERE igdb_id=?",
                (int(datetime.now(timezone.utc).timestamp()), igdb_id))
    con.commit()
    con.close()


def upsert_steam_game(steam_id: str, name: str, release_ts: int | None, image_url: str | None = None,
                      date_precision: str | None = None):
    con = sqlite3.connect(DB_PATH)
    con.execute("""
        INSERT INTO steam_games (steam_id, name, release_ts, image_url, date_precision)
        VALUES (?,?,?,?,?)
        ON CONFLICT(steam_id) DO UPDATE SET
            name=excluded.name,
            release_ts=excluded.release_ts,
            date_precision=excluded.date_precision,
            image_url=COALESCE(excluded.image_url, image_url)
    """, (steam_id, name, release_ts, image_url, date_precision))
    con.commit()
    con.close()


def get_steam_watchlist() -> list[dict]:
    now = int(datetime.now(timezone.utc).timestamp())
    con = sqlite3.connect(DB_PATH)
    rows = con.execute(
        "SELECT steam_id, name, release_ts, date_precision FROM steam_games "
        f"WHERE announced=0 AND {UPCOMING_SQL} ORDER BY release_ts",
        (now,)
    ).fetchall()
    con.close()
    return [{"steam_id": r[0], "name": r[1], "release_ts": r[2], "date_precision": r[3]} for r in rows]


def get_steam_launching_today() -> list[dict]:
    now = datetime.now(timezone.utc)
    start = int(datetime(now.year, now.month, now.day, tzinfo=timezone.utc).timestamp())
    end = start + 86400
    con = sqlite3.connect(DB_PATH)
    rows = con.execute(
        f"SELECT steam_id, name, release_ts, image_url FROM steam_games WHERE announced=0 AND {EXACT_SQL} "
        "AND release_ts>=? AND release_ts<? AND release_ts<=?",
        (start, end, int(now.timestamp()))
    ).fetchall()
    con.close()
    return [{"steam_id": r[0], "name": r[1], "release_ts": r[2], "image_url": r[3]} for r in rows]


def mark_steam_announced(steam_id: str):
    con = sqlite3.connect(DB_PATH)
    con.execute("UPDATE steam_games SET announced=1, announced_at=? WHERE steam_id=?",
                (int(datetime.now(timezone.utc).timestamp()), steam_id))
    con.commit()
    con.close()


def _twin_keys(game: dict) -> tuple[str, str]:
    """(normalized name, steam app id or '') used to match the same game across rows.

    The name is lower-cased with punctuation and spaces stripped, so
    "Dragon's Dogma 2: Dark Arisen" and "Dragons Dogma 2 - Dark Arisen" match.
    """
    return _norm_title(game["name"]), str(game.get("steam_app_id") or game.get("steam_id") or "")


def _same_game(a: dict, b: dict) -> bool:
    na, ia = _twin_keys(a)
    nb, ib = _twin_keys(b)
    return bool((ia and ia == ib) or (na and na == nb))


def _load_all_rows() -> tuple[list[dict], list[dict]]:
    """Every row from both tables, in insertion order, as dicts."""
    con = sqlite3.connect(DB_PATH)
    watched = [
        {"igdb_id": r[0], "name": r[1], "steam_app_id": r[2], "announced": r[3] or 0,
         "announced_at": r[4], "manual": r[5] or 0, "image_url": r[6]}
        for r in con.execute("SELECT igdb_id, name, steam_app_id, announced, announced_at, manual, image_url "
                             "FROM watched_games ORDER BY rowid")
    ]
    steam = [
        {"steam_id": r[0], "name": r[1], "announced": r[2] or 0, "announced_at": r[3], "image_url": r[4]}
        for r in con.execute("SELECT steam_id, name, announced, announced_at, image_url "
                             "FROM steam_games ORDER BY rowid")
    ]
    con.close()
    return watched, steam


def _twin_rows(game: dict) -> list[dict]:
    """Other rows (either table) that describe the same game as `game`."""
    watched, steam = _load_all_rows()
    twins = []
    for r in watched:
        if "igdb_id" in game and r["igdb_id"] == game["igdb_id"]:
            continue
        if _same_game(game, r):
            twins.append(r)
    for r in steam:
        if "steam_id" in game and str(r["steam_id"]) == str(game["steam_id"]):
            continue
        if _same_game(game, r):
            twins.append(r)
    return twins


def is_announced_elsewhere(game: dict) -> bool:
    """True if another row for this game (either table) is already announced.

    The same title can arrive from IGDB (watched_games) and the Steam
    wishlist (steam_games) as separate rows, and the announced flag is per
    row. Matching by Steam app id or name stops the second row from firing.
    """
    return any(r["announced"] for r in _twin_rows(game))


def _mark_game_announced(game: dict):
    """Retire this row itself (whichever table it came from)."""
    if "igdb_id" in game:
        mark_announced(game["igdb_id"])
    else:
        mark_steam_announced(game["steam_id"])


def mark_twins_announced(game: dict):
    """Mark any other unannounced row for the same game (either table) as announced."""
    now = int(datetime.now(timezone.utc).timestamp())
    con = sqlite3.connect(DB_PATH)
    for r in _twin_rows(game):
        if r["announced"]:
            continue
        if "igdb_id" in r:
            con.execute("UPDATE watched_games SET announced=1, announced_at=? WHERE igdb_id=?", (now, r["igdb_id"]))
        else:
            con.execute("UPDATE steam_games SET announced=1, announced_at=? WHERE steam_id=?", (now, r["steam_id"]))
    con.commit()
    con.close()


def reconcile_duplicates() -> list[str]:
    """Merge rows that describe the same game, so it is tracked exactly once.

    Runs after every sync and every manual /watch. Three passes:
      1. a Steam-wishlist row that matches an IGDB row folds into the IGDB
         row (richer: platforms, store links);
      2. Steam rows that match each other (e.g. a bundle whose id changed)
         keep the earliest / already-announced one;
      3. IGDB rows that match each other keep the manual one, else the
         earliest.
    Announced state, image and launch subscriptions carry over to the
    surviving row. Returns one note per merge for logging.
    """
    notes: list[str] = []
    con = sqlite3.connect(DB_PATH)

    def absorb(table: str, key_col: str, key, dropped: dict):
        con.execute(
            f"UPDATE {table} SET announced=MAX(announced, ?), "
            f"announced_at=COALESCE(announced_at, ?), image_url=COALESCE(image_url, ?) WHERE {key_col}=?",
            (dropped["announced"], dropped["announced_at"] if dropped["announced"] else None,
             dropped["image_url"], key))

    def move_subs(old_key: str, new_key: str):
        con.execute("UPDATE OR REPLACE subscriptions SET game_key=? WHERE game_key=?", (new_key, old_key))

    # 1. Steam rows that duplicate an IGDB row.
    watched, steam = _load_all_rows()
    for sr in steam:
        twin = next((wr for wr in watched if _same_game(sr, wr)), None)
        if twin is None:
            continue
        absorb("watched_games", "igdb_id", twin["igdb_id"], sr)
        move_subs(f"steam:{sr['steam_id']}", f"igdb:{twin['igdb_id']}")
        con.execute("DELETE FROM steam_games WHERE steam_id=?", (sr["steam_id"],))
        notes.append(f"Merged Steam entry '{sr['name']}' into IGDB entry '{twin['name']}'")
    con.commit()

    # 2. Steam rows that duplicate each other.
    _, steam = _load_all_rows()
    steam.sort(key=lambda r: -r["announced"])  # stable: announced first, then insertion order
    kept: list[dict] = []
    for sr in steam:
        twin = next((k for k in kept if _same_game(sr, k)), None)
        if twin is None:
            kept.append(sr)
            continue
        absorb("steam_games", "steam_id", twin["steam_id"], sr)
        move_subs(f"steam:{sr['steam_id']}", f"steam:{twin['steam_id']}")
        con.execute("DELETE FROM steam_games WHERE steam_id=?", (sr["steam_id"],))
        notes.append(f"Merged duplicate Steam entry '{sr['name']}' ({sr['steam_id']}) into {twin['steam_id']}")
    con.commit()

    # 3. IGDB rows that duplicate each other.
    watched, _ = _load_all_rows()
    watched.sort(key=lambda r: -r["manual"])  # stable: manual picks first, then insertion order
    kept = []
    for wr in watched:
        twin = next((k for k in kept if _same_game(wr, k)), None)
        if twin is None:
            kept.append(wr)
            continue
        absorb("watched_games", "igdb_id", twin["igdb_id"], wr)
        move_subs(f"igdb:{wr['igdb_id']}", f"igdb:{twin['igdb_id']}")
        con.execute("DELETE FROM watched_games WHERE igdb_id=?", (wr["igdb_id"],))
        notes.append(f"Merged duplicate IGDB entry '{wr['name']}' ({wr['igdb_id']}) into '{twin['name']}' ({twin['igdb_id']})")
    con.commit()
    con.close()
    return notes


# ---------------------------------------------------------------------------
# IGDB helpers
# ---------------------------------------------------------------------------

_igdb_token: str | None = None
_igdb_token_expiry: float = 0.0

IGDB_TIMEOUT = aiohttp.ClientTimeout(total=30)
IGDB_MIN_INTERVAL = 0.3          # seconds between requests; IGDB allows 4 per second
IGDB_RETRY_BASE_SECONDS = 1.0    # 429/5xx retries wait 1s, 2s, 4s
IGDB_RETRIES = 3
_igdb_lock = asyncio.Lock()
_igdb_last_request = 0.0


async def igdb_token(session: aiohttp.ClientSession) -> str:
    global _igdb_token, _igdb_token_expiry
    if _igdb_token and datetime.now().timestamp() < _igdb_token_expiry - 60:
        return _igdb_token
    # Credentials go in the form body: a URL (with its query string) can end
    # up in error messages and logs.
    async with session.post(
        "https://id.twitch.tv/oauth2/token",
        data={
            "client_id": IGDB_CLIENT_ID,
            "client_secret": IGDB_CLIENT_SECRET,
            "grant_type": "client_credentials",
        },
        timeout=IGDB_TIMEOUT,
    ) as resp:
        try:
            data = await resp.json(content_type=None)
        except ValueError:
            data = None
        status = resp.status
    if status != 200 or not isinstance(data, dict) or "access_token" not in data:
        raise RuntimeError(f"Twitch token request failed: HTTP {status}")
    _igdb_token = data["access_token"]
    _igdb_token_expiry = datetime.now().timestamp() + int(data.get("expires_in") or 3600)
    return _igdb_token


async def _igdb_wait_turn():
    """Space requests IGDB_MIN_INTERVAL apart across the whole bot."""
    global _igdb_last_request
    async with _igdb_lock:
        wait = _igdb_last_request + IGDB_MIN_INTERVAL - asyncio.get_running_loop().time()
        if wait > 0:
            await asyncio.sleep(wait)
        _igdb_last_request = asyncio.get_running_loop().time()


async def igdb_query(session: aiohttp.ClientSession, endpoint: str, body: str) -> list[dict]:
    """Run one IGDB query. Returns a list for any HTTP reply; timeouts and
    connection errors still raise.

    A failed request comes back as a list of error objects
    ([{"status": 400, "title": ...}]), which _igdb_ok() reports as not OK and
    which code reading rows simply skips. 429 and 5xx replies are retried.
    """
    token = await igdb_token(session)
    headers = {
        "Client-ID": IGDB_CLIENT_ID,
        "Authorization": f"Bearer {token}",
    }
    for attempt in range(IGDB_RETRIES + 1):
        await _igdb_wait_turn()
        async with session.post(f"https://api.igdb.com/v4/{endpoint}", headers=headers, data=body,
                                timeout=IGDB_TIMEOUT) as resp:
            status = resp.status
            try:
                data = await resp.json(content_type=None)
            except ValueError:
                data = None
        if (status == 429 or status >= 500) and attempt < IGDB_RETRIES:
            await asyncio.sleep(IGDB_RETRY_BASE_SECONDS * 2 ** attempt)
            continue
        break
    if status == 200 and isinstance(data, list):
        return data
    if isinstance(data, list) and all(isinstance(r, dict) and "status" in r for r in data) and data:
        return data
    log.warning("IGDB %s query failed: HTTP %s", endpoint, status)
    return [{"status": status, "title": f"IGDB {endpoint} request failed"}]


async def fetch_cover_url(session: aiohttp.ClientSession, game_id: int) -> str | None:
    """Fetch the artwork/screenshot URL for a game (wide banner preferred, cover fallback)."""
    # Try artworks first (wide banners)
    artworks = await igdb_query(session, "artworks", f"fields image_id; where game={game_id}; limit 1;")
    if artworks and "image_id" in artworks[0]:
        return f"https://images.igdb.com/igdb/image/upload/t_screenshot_big/{artworks[0]['image_id']}.jpg"
    # Fall back to cover art
    covers = await igdb_query(session, "covers", f"fields image_id; where game={game_id}; limit 1;")
    if covers and "image_id" in covers[0]:
        return f"https://images.igdb.com/igdb/image/upload/t_cover_big/{covers[0]['image_id']}.jpg"
    return None


PLATFORM_LABELS = {
    6: None,      # PC — no badge needed, Steam link covers it
    14: None,     # Mac
    48: "PS4",
    167: "PS5",
    49: "XB1",
    169: "XSX",
    130: "NSW",
    508: "NSW2",  # Nintendo Switch 2
}


# external_game_source ids: 1=Steam, 11=Microsoft, 31=Xbox Marketplace, 36=PlayStation Store
PS_SOURCES = {36}
XBOX_SOURCES = {11, 31}


def _ps_search_url(name: str) -> str:
    return "https://store.playstation.com/en-us/search/" + urllib.parse.quote(name)


def _xbox_search_url(name: str) -> str:
    return "https://www.xbox.com/en-us/search/results/games?q=" + urllib.parse.quote(name)


def _nintendo_search_url(name: str) -> str:
    return "https://www.nintendo.com/us/search/#q=" + urllib.parse.quote(name) + "&f=games"


# ---- direct store-page resolvers (unofficial storefront search APIs) ----

_BROWSER_UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}


def _norm_title(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower())


def _titles_match(a: str, b: str) -> bool:
    na, nb = _norm_title(a), _norm_title(b)
    return bool(na and nb) and (na == nb or na in nb or nb in na)


def _slugify(name: str) -> str:
    return re.sub(r"-+", "-", re.sub(r"[^a-z0-9]+", "-", name.lower())).strip("-") or "game"


async def _resolve_xbox(session: aiohttp.ClientSession, name: str) -> str | None:
    """Direct xbox.com store page via the Microsoft display catalog."""
    try:
        url = ("https://displaycatalog.mp.microsoft.com/v7.0/productFamilies/autosuggest"
               f"?market=US&languages=en-us&query={urllib.parse.quote(name)}&productFamilyNames=Games")
        async with session.get(url, headers=_BROWSER_UA, timeout=aiohttp.ClientTimeout(total=12)) as resp:
            if resp.status != 200:
                return None
            data = await resp.json()
        for result in data.get("Results", []):
            for product in result.get("Products", []):
                title, pid = product.get("Title", ""), product.get("ProductId")
                if pid and _titles_match(name, title):
                    return f"https://www.xbox.com/en-US/games/store/{_slugify(title)}/{pid}"
    except Exception:
        pass
    return None


async def _resolve_ps(session: aiohttp.ClientSession, name: str) -> str | None:
    """Direct PlayStation store concept page, scraped from store search results."""
    try:
        url = "https://store.playstation.com/en-us/search/" + urllib.parse.quote(name)
        async with session.get(url, headers=_BROWSER_UA, timeout=aiohttp.ClientTimeout(total=12)) as resp:
            if resp.status != 200:
                return None
            html = await resp.text()
        for m in re.finditer(r'href="(/en-us/(?:concept|product)/[\w\-]+)"(.{0,500}?)</a>', html, re.S):
            text = re.sub(r"<[^>]+>", " ", m.group(2))
            if _titles_match(name, text):
                return "https://store.playstation.com" + m.group(1)
    except Exception:
        pass
    return None


async def _resolve_nintendo(session: aiohttp.ClientSession, name: str) -> str | None:
    """Direct nintendo.com product page via Nintendo's public search index."""
    try:
        async with session.post(
            "https://u3b6gr4ua3-dsn.algolia.net/1/indexes/store_all_products_en_us/query",
            headers={"x-algolia-application-id": "U3B6GR4UA3",
                     "x-algolia-api-key": "a29c6927638bfd8cee23993e51e721c9",
                     **_BROWSER_UA},
            json={"query": name, "hitsPerPage": 5},
            timeout=aiohttp.ClientTimeout(total=12),
        ) as resp:
            if resp.status != 200:
                return None
            data = await resp.json()
        for hit in data.get("hits", []):
            if hit.get("url") and _titles_match(name, hit.get("title", "")):
                return "https://www.nintendo.com" + hit["url"]
    except Exception:
        pass
    return None


async def fetch_store_info_batch(session: aiohttp.ClientSession, igdb_ids: list[int]) -> dict[int, tuple]:
    """Batch fetch (steam_app_id, platforms_str, ps_url, xbox_url, nsw_url, web_url) in 3 API calls.

    Store links use the direct page when IGDB has one, otherwise fall back to a
    storefront search for the game name (only when the game actually has a badge
    for that platform). web_url is the official site, else the IGDB page — a
    guaranteed last-resort link so no game is ever linkless.
    """
    if not igdb_ids:
        return {}
    id_list = ",".join(str(i) for i in igdb_ids)

    # Store entries (IGDB renamed 'category' to 'external_game_source')
    ext_rows = await igdb_query(
        session, "external_games",
        f"fields game,uid,url,external_game_source; where game=({id_list}) & external_game_source=(1,11,31,36); limit 500;",
    )
    steam_map, ps_map, xbox_map = {}, {}, {}
    for r in ext_rows:
        gid, src = r.get("game"), r.get("external_game_source")
        if gid is None:
            continue
        if src == 1 and r.get("uid"):
            steam_map[gid] = str(r["uid"])
        elif src in PS_SOURCES and r.get("url"):
            ps_map[gid] = r["url"]
        elif src in XBOX_SOURCES and r.get("url"):
            xbox_map[gid] = r["url"]

    # Websites: nintendo.com store pages + official sites (type 1)
    web_rows = await igdb_query(session, "websites",
                                f"fields game,url,type; where game=({id_list}); limit 500;")
    nsw_map, official_map = {}, {}
    for r in web_rows:
        gid, url = r.get("game"), r.get("url") or ""
        if gid is None or not url:
            continue
        if "nintendo.com" in url and "/store/" in url:
            nsw_map[gid] = url
        elif r.get("type") == 1:
            official_map[gid] = url

    plat_rows = await igdb_query(session, "games", f"fields id,name,platforms,url; where id=({id_list}); limit 500;")
    plat_map = {r["id"]: r for r in plat_rows if "id" in r}

    sem = asyncio.Semaphore(4)

    async def build(igdb_id):
        row = plat_map.get(igdb_id, {})
        platform_ids = row.get("platforms", [])
        name = row.get("name", "")
        badges = [PLATFORM_LABELS[p] for p in platform_ids if p in PLATFORM_LABELS and PLATFORM_LABELS[p]]
        platforms_str = ",".join(sorted(set(badges))) if badges else None
        has_ps = any(b in ("PS4", "PS5") for b in badges)
        has_xbox = any(b in ("XB1", "XSX") for b in badges)
        has_nsw = any(b in ("NSW", "NSW2") for b in badges)

        # direct page from IGDB, else resolve against the storefront itself,
        # else fall back to a storefront search
        ps_url = ps_map.get(igdb_id)
        if not ps_url and has_ps and name:
            async with sem:
                ps_url = await _resolve_ps(session, name)
            ps_url = ps_url or _ps_search_url(name)
        xbox_url = xbox_map.get(igdb_id)
        if not xbox_url and has_xbox and name:
            async with sem:
                xbox_url = await _resolve_xbox(session, name)
            xbox_url = xbox_url or _xbox_search_url(name)
        nsw_url = nsw_map.get(igdb_id)
        if not nsw_url and has_nsw and name:
            async with sem:
                nsw_url = await _resolve_nintendo(session, name)
            nsw_url = nsw_url or _nintendo_search_url(name)

        web_url = official_map.get(igdb_id) or row.get("url")
        return igdb_id, (steam_map.get(igdb_id), platforms_str, ps_url, xbox_url, nsw_url, web_url)

    pairs = await asyncio.gather(*(build(i) for i in igdb_ids))
    return dict(pairs)


async def fetch_game_store_info(session: aiohttp.ClientSession, igdb_id: int) -> tuple:
    """Return (steam_app_id, platforms_str, ps_url, xbox_url, nsw_url, web_url)."""
    results = await fetch_store_info_batch(session, [igdb_id])
    return results.get(igdb_id, (None, None, None, None, None, None))


async def _fetch_steam_appdetails_release(session: aiohttp.ClientSession, steam_app_id: str) -> dict | None:
    """Return the release_date block from Steam's appdetails API, or None if unavailable."""
    url = f"https://store.steampowered.com/api/appdetails?appids={steam_app_id}&filters=release_date"
    try:
        async with session.get(url, headers=_BROWSER_UA,
                               timeout=aiohttp.ClientTimeout(total=10)) as resp:
            if resp.status != 200:
                return None
            data = await resp.json(content_type=None)
    except Exception as e:
        log.debug("Steam appdetails failed for %s: %s", steam_app_id, e)
        return None

    try:
        rel = data[steam_app_id]["data"]["release_date"]
    except (KeyError, TypeError):
        return None
    return rel if isinstance(rel, dict) else None


async def fetch_steam_header_image(session: aiohttp.ClientSession, steam_app_id: str) -> str | None:
    """Return the canonical header image URL from Steam's appdetails API, or None."""
    url = f"https://store.steampowered.com/api/appdetails?appids={steam_app_id}&filters=basic"
    try:
        async with session.get(url, headers=_BROWSER_UA,
                               timeout=aiohttp.ClientTimeout(total=10)) as resp:
            if resp.status != 200:
                return None
            data = await resp.json(content_type=None)
        header = data[steam_app_id]["data"]["header_image"]
    except Exception as e:
        log.debug("Steam header lookup failed for %s: %s", steam_app_id, e)
        return None
    return header if isinstance(header, str) and header.startswith("http") else None


async def fetch_steam_coming_soon(session: aiohttp.ClientSession, steam_app_id: str) -> bool | None:
    """Return True if Steam still lists the app as coming soon, False if it has
    unlocked, or None if Steam couldn't tell us."""
    rel = await _fetch_steam_appdetails_release(session, steam_app_id)
    if rel is None or "coming_soon" not in rel:
        return None
    return bool(rel["coming_soon"])


async def fetch_steam_release_date(session: aiohttp.ClientSession, steam_app_id: str) -> tuple[int | None, str | None]:
    """(release_ts, precision) from Steam's appdetails API; (None, None) if unavailable."""
    rel = await _fetch_steam_appdetails_release(session, steam_app_id)
    if rel is None:
        return None, None
    return parse_store_date(rel.get("date"))


async def fetch_steam_review_score(session: aiohttp.ClientSession, steam_app_id: str) -> dict | None:
    """Return Steam's review summary dict, or None if unavailable.

    Keys: review_score (int 0-9), review_score_desc (str), total_positive,
    total_negative, total_reviews.
    """
    url = (f"https://store.steampowered.com/appreviews/{steam_app_id}"
           "?json=1&language=all&review_type=all&purchase_type=all&num_per_page=0")
    try:
        async with session.get(url, headers=_BROWSER_UA,
                               timeout=aiohttp.ClientTimeout(total=10)) as resp:
            if resp.status != 200:
                return None
            data = await resp.json(content_type=None)
    except Exception as e:
        log.debug("Steam reviews fetch failed for %s: %s", steam_app_id, e)
        return None
    summary = data.get("query_summary")
    if not summary or summary.get("total_reviews", 0) == 0:
        return None
    return summary


async def fetch_steam_unlock_time(session: aiohttp.ClientSession, steam_app_id: str) -> int | None:
    """Scrape the Steam store page for an exact unlock timestamp.

    Only returns a value when Steam has published an exact time (typically
    within a couple of days of launch). Returns None when it isn't known yet.
    """
    url = f"https://store.steampowered.com/app/{steam_app_id}/"
    cookies = {"birthtime": "0", "lastagecheckage": "1-0-1990", "wants_mature_content": "1"}
    try:
        async with session.get(url, headers=_BROWSER_UA, cookies=cookies,
                               timeout=aiohttp.ClientTimeout(total=15)) as resp:
            if resp.status != 200:
                return None
            html = await resp.text()
    except Exception as e:
        log.debug("Steam unlock scrape failed for app %s: %s", steam_app_id, e)
        return None

    # Steam embeds the exact unlock epoch as app_release_date in the reviews
    # widget's data-props (HTML-escaped, so the quotes arrive as &quot;). Older
    # markup used a data-timestamp attribute on countdown elements; keep that
    # as a fallback.
    m = (re.search(r'app_release_date(?:&quot;|")\s*:\s*(?:&quot;|")(\d{9,11})', html)
         or re.search(r'data-timestamp=["\'](\d{9,11})["\']', html))
    if not m:
        return None
    ts = int(m.group(1))
    now = datetime.now(timezone.utc).timestamp()
    # Sanity-check: must be within 48 hours of now. A time that just passed is
    # still useful because it lets the launch monitor announce promptly.
    if now - 48 * 3600 < ts < now + 48 * 3600:
        return ts
    return None


async def search_game(session: aiohttp.ClientSession, name: str) -> list[dict]:
    """Return top matches for a game name."""
    body = f'search "{name}"; fields id,name,hypes,first_release_date,{IGDB_RELEASE_FIELDS}; limit 5;'
    res = await igdb_query(session, "games", body)
    if not _igdb_ok(res):
        body = f'search "{name}"; fields id,name,hypes,first_release_date,{IGDB_RELEASE_FIELDS_OLD}; limit 5;'
        res = await igdb_query(session, "games", body)
    return res if _igdb_ok(res) else []


# Release-date precision fields. date_format replaced release_dates.category;
# fall back to category if IGDB ever rejects the expansion.
IGDB_RELEASE_FIELDS = "release_dates.date,release_dates.human,release_dates.date_format.format"
IGDB_RELEASE_FIELDS_OLD = "release_dates.date,release_dates.human,release_dates.category"


def _igdb_ok(res) -> bool:
    """True for a normal IGDB result list (errors come back as [{"status": 400, ...}] or a dict)."""
    return isinstance(res, list) and not any(isinstance(r, dict) and "status" in r and "id" not in r for r in res)


async def fetch_igdb_releases(session: aiohttp.ClientSession, igdb_ids: list[int]) -> dict[int, dict] | None:
    """Current IGDB release info for these games, keyed by id. None if IGDB failed."""
    out: dict[int, dict] = {}
    for i in range(0, len(igdb_ids), 200):
        chunk = ",".join(str(x) for x in igdb_ids[i:i + 200])
        res = None
        for fields in (IGDB_RELEASE_FIELDS, IGDB_RELEASE_FIELDS_OLD):
            try:
                res = await igdb_query(session, "games",
                                       f"fields id,name,first_release_date,{fields}; where id = ({chunk}); limit 500;")
            except Exception as exc:
                log.warning("IGDB release refresh failed: %s", exc)
                res = None
                continue
            if _igdb_ok(res):
                break
            log.warning("IGDB rejected release refresh query: %s", res)
            res = None
        if res is None:
            return None
        for g in res:
            if isinstance(g, dict) and g.get("id"):
                out[g["id"]] = g
    return out


async def fetch_high_profile_upcoming(session: aiohttp.ClientSession) -> list[dict]:
    """Games releasing within the next 90 days with hype >= HYPE_THRESHOLD."""
    now = int(datetime.now(timezone.utc).timestamp())
    future = now + 90 * 86400
    body = (
        f"fields id,name,hypes,first_release_date,{{fields}}; "
        f"where hypes >= {HYPE_THRESHOLD} & first_release_date >= {now} & first_release_date <= {future}; "
        f"sort hypes desc; limit 50;"
    )
    res = await igdb_query(session, "games", body.format(fields=IGDB_RELEASE_FIELDS))
    if not _igdb_ok(res):
        res = await igdb_query(session, "games", body.format(fields=IGDB_RELEASE_FIELDS_OLD))
    return res if _igdb_ok(res) else []


async def fetch_recent_multiplayer(session: aiohttp.ClientSession) -> list[dict] | None:
    """Popular PC multiplayer/co-op/MMO games released in the last RECENT_MP_DAYS.

    Returns None when IGDB fails, so the caller keeps the previous list.
    """
    now = int(datetime.now(timezone.utc).timestamp())
    start = now - RECENT_MP_DAYS * 86400
    base_where = (f"first_release_date >= {start} & first_release_date <= {now} "
                  f"& platforms = (6) & game_modes = (2,3,5) "
                  f"& (hypes >= {RECENT_MP_MIN_HYPES} | total_rating_count >= {RECENT_MP_MIN_RATINGS})")
    fields = "fields id,name,first_release_date,game_modes,cover.image_id,url,hypes,total_rating_count;"
    rows = None
    # Main games, remakes, remasters and standalone expansions only (no DLC,
    # bundles or editions). Fall back to the plain filter if IGDB rejects it.
    for where in (base_where + " & game_type = (0,4,8,9,10) & version_parent = null", base_where):
        try:
            res = await igdb_query(session, "games", f"{fields} where {where}; sort first_release_date desc; limit 300;")
        except Exception as exc:
            log.warning("IGDB recent multiplayer query failed: %s", exc)
            continue
        if _igdb_ok(res):
            rows = res
            break
        log.warning("IGDB rejected recent multiplayer query: %s", res)
    if rows is None:
        return None

    games = []
    for r in rows:
        if not (r.get("id") and r.get("name") and r.get("first_release_date")):
            continue
        modes = [label for mid, label in GAME_MODE_LABELS.items() if mid in (r.get("game_modes") or [])]
        cover = (r.get("cover") or {}).get("image_id")
        games.append({
            "igdb_id": r["id"], "name": r["name"], "release_ts": int(r["first_release_date"]),
            "modes": modes,
            "image_url": f"https://images.igdb.com/igdb/image/upload/t_cover_small/{cover}.jpg" if cover else None,
            "url": r.get("url"),
            "popularity": int(r.get("hypes") or 0) + int(r.get("total_rating_count") or 0),
        })
    games.sort(key=lambda g: g["popularity"], reverse=True)
    games = games[:RECENT_MP_MAX]

    if games:
        ids = ",".join(str(g["igdb_id"]) for g in games)
        try:
            ext = await igdb_query(session, "external_games",
                                   f"fields game,uid; where game=({ids}) & external_game_source=1; limit 500;")
        except Exception:
            ext = []
        if not isinstance(ext, list):
            ext = []
        steam = {r["game"]: str(r["uid"]) for r in ext if r.get("game") and r.get("uid")}
        for g in games:
            g["steam_app_id"] = steam.get(g["igdb_id"])
    return games


def save_recent_multiplayer(games: list[dict]):
    con = sqlite3.connect(DB_PATH)
    con.execute("DELETE FROM recent_multiplayer")
    con.executemany(
        "INSERT OR REPLACE INTO recent_multiplayer (igdb_id, name, release_ts, modes, image_url, url, steam_app_id, popularity) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        [(g["igdb_id"], g["name"], g["release_ts"], ",".join(g["modes"]), g["image_url"], g["url"],
          g.get("steam_app_id"), g["popularity"]) for g in games],
    )
    con.commit()
    con.close()


def get_recent_multiplayer() -> list[dict]:
    con = sqlite3.connect(DB_PATH)
    rows = con.execute(
        "SELECT name, release_ts, modes, image_url, url, steam_app_id, popularity FROM recent_multiplayer "
        "ORDER BY release_ts DESC"
    ).fetchall()
    con.close()
    return [{"name": r[0], "release_ts": r[1], "modes": [m for m in (r[2] or "").split(",") if m],
             "image_url": r[3], "url": r[4], "steam_app_id": r[5], "popularity": r[6]} for r in rows]


async def fetch_steam_wishlist_games(session: aiohttp.ClientSession) -> list[dict]:
    """Fetch Steam's most wishlisted upcoming games via the search API."""
    from bs4 import BeautifulSoup

    url = (
        "https://store.steampowered.com/search/results/"
        "?filter=popularwishlist&cc=us&l=en&count=20"
        "&category1=998&upcoming=1&infinite=1&json=1"
    )
    headers = {"Accept-Language": "en-US,en;q=0.9"}
    try:
        async with session.get(url, headers=headers) as resp:
            data = await resp.json(content_type=None)
        html = data.get("results_html", "")
    except Exception as e:
        log.error("Failed to fetch Steam wishlist: %s", e)
        return []

    soup = BeautifulSoup(html, "html.parser")
    items = soup.select("a.search_result_row")
    games = []

    for item in items[:20]:
        app_id = item.get("data-ds-appid")
        # Bundles list several app ids comma-separated; use the first so store
        # links, header lookups and the coming-soon check target a real app.
        if app_id and "," in app_id:
            app_id = app_id.split(",")[0].strip()
        name_tag = item.select_one(".title")
        if not app_id or not name_tag:
            continue
        name = name_tag.get_text(strip=True)

        # Legacy CDN path; newer apps only exist under a hashed asset path that
        # can't be derived here, so this gets replaced via appdetails below.
        image_url = f"https://cdn.akamai.steamstatic.com/steam/apps/{app_id}/header.jpg"

        # Release date: "2026" or "Q1 2026" is kept as a year/quarter
        # placeholder (shown as the year, never announced)
        date_tag = item.select_one(".search_released")
        release_ts, precision = parse_store_date(date_tag.get_text(strip=True) if date_tag else "")

        games.append({"steam_id": app_id, "name": name, "release_ts": release_ts,
                      "date_precision": precision, "image_url": image_url})

    # Steam's appdetails carries the canonical header URL (hashed path for
    # newer apps). Fall back to the legacy guess when it isn't available.
    for g in games:
        header = await fetch_steam_header_image(session, g["steam_id"])
        if header:
            g["image_url"] = header

    log.info("Fetched %d games from Steam wishlist", len(games))
    return games


async def fetch_steam_popular_new_releases(session: aiohttp.ClientSession, max_pages: int = 4) -> list[dict]:
    """Fetch Steam's Popular New Releases list with each game's review summary.

    The search results carry the review tooltip ("Overwhelmingly Positive<br>
    96% of the 1,234 user reviews...") and release date inline, so a whole
    page is checked with one request. Games without a review summary are
    skipped.
    """
    from bs4 import BeautifulSoup
    from dateutil import parser as dateparser

    headers = {**_BROWSER_UA, "Accept-Language": "en-US,en;q=0.9"}
    games = []
    for page in range(max_pages):
        url = (
            "https://store.steampowered.com/search/results/"
            f"?filter=popularnew&cc=us&l=en&count=100&start={page * 100}"
            "&category1=998&infinite=1&json=1"
        )
        try:
            async with session.get(url, headers=headers, timeout=aiohttp.ClientTimeout(total=15)) as resp:
                if resp.status != 200:
                    break
                data = await resp.json(content_type=None)
            html = data.get("results_html", "")
        except Exception as e:
            log.error("Failed to fetch Steam popular new releases (page %d): %s", page, e)
            break

        items = BeautifulSoup(html, "html.parser").select("a.search_result_row")
        if not items:
            break
        for item in items:
            app_id = item.get("data-ds-appid")
            if app_id and "," in app_id:
                app_id = app_id.split(",")[0].strip()
            name_tag = item.select_one(".title")
            summary_tag = item.select_one(".search_review_summary")
            if not app_id or not name_tag or not summary_tag:
                continue
            tooltip = summary_tag.get("data-tooltip-html", "")
            m = re.match(r"([^<]+)<br>\s*(\d+)% of the ([\d,]+) user reviews", tooltip)
            if not m:
                continue

            release_ts = None
            date_tag = item.select_one(".search_released")
            date_text = date_tag.get_text(strip=True) if date_tag else ""
            if date_text and not re.fullmatch(r'Q?\d{1,2}\s*\d{4}|\d{4}', date_text):
                try:
                    dt = dateparser.parse(date_text)
                    if dt:
                        release_ts = int(dt.replace(tzinfo=timezone.utc).timestamp())
                except Exception:
                    pass

            games.append({
                "steam_id": app_id,
                "name": name_tag.get_text(strip=True),
                "release_ts": release_ts,
                "review_desc": m.group(1).strip(),
                "review_pct": int(m.group(2)),
                "review_total": int(m.group(3).replace(",", "")),
            })

        total = data.get("total_count") or 0
        if (page + 1) * 100 >= total:
            break

    log.info("Fetched %d games from Steam popular new releases", len(games))
    return games


# ---------------------------------------------------------------------------
# Bot
# ---------------------------------------------------------------------------

intents = discord.Intents.default()
# Presence + members (privileged, enabled in the Developer Portal) let the bot
# see what RSVP'd attendees are playing during a club LAN.
intents.presences = True
intents.members = True
bot = commands.Bot(command_prefix="/", intents=intents)
_announce_lock = asyncio.Lock()
_startup_check_started = False
tree = bot.tree


@bot.event
async def on_ready():
    global _startup_check_started
    log.info("Logged in as %s", bot.user)
    start_background_loops()   # first, so a failed command sync can't stop them
    if not _startup_check_started:   # on_ready fires again after each reconnect
        _startup_check_started = True
        task = asyncio.create_task(logs_errors(_startup_check)())
        _background_tasks.add(task)
        task.add_done_callback(_background_tasks.discard)
    await tree.sync()
    log.info("Slash commands synced")


# ---------------------------------------------------------------------------
# Slash commands
# ---------------------------------------------------------------------------

@tree.command(name="help", description="List all GameAnnouncer commands")
async def slash_help(interaction: discord.Interaction):
    embed = discord.Embed(title="GameAnnouncer Commands", color=discord.Color.blurple())
    embed.add_field(name="/watch", value="Add an upcoming game to the watch list by name (already-released games can't be added).", inline=False)
    embed.add_field(name="/unwatch", value="Remove a game from the watch list.", inline=False)
    embed.add_field(name="/watchlist", value="Show all watched games privately (only you see it).", inline=False)
    embed.add_field(name="/postwatchlist", value="Post the watch list publicly in the channel.", inline=False)
    embed.add_field(name="/subscribe [game]", value="Get a DM when any game launches, or just one you name.", inline=False)
    embed.add_field(name="/unsubscribe [game]", value="Stop launch DMs for everything or one game.", inline=False)
    embed.add_field(name="/subscriptions", value="See what you're subscribed to.", inline=False)
    embed.add_field(name="/setchannel", value="Set the channel where announcements are posted. *(Requires Manage Channels)*", inline=False)
    embed.add_field(name="/syncgames", value="Manually pull the latest high-profile games from IGDB + Steam. *(Requires Manage Server)*", inline=False)
    embed.add_field(name="/testannounce", value="Preview what a launch announcement looks like. *(Requires Manage Server)*", inline=False)
    embed.add_field(name="/lanstatus", value="Check game tracking for the current or next club LAN. *(Requires Manage Server)*", inline=False)
    embed.set_footer(text="🔥 = IGDB high-profile  |  📌 = manually added  |  🎮 = Steam wishlisted")
    await interaction.response.send_message(embed=embed, ephemeral=True)


@tree.command(name="setchannel", description="Set the channel where game announcements are posted")
@app_commands.describe(channel="Channel to post in (defaults to current channel)")
@app_commands.checks.has_permissions(manage_channels=True)
async def slash_setchannel(interaction: discord.Interaction, channel: discord.TextChannel | None = None):
    target = channel or interaction.channel
    set_channel(interaction.guild.id, target.id)
    await interaction.response.send_message(f"Announcements will be posted in {target.mention}.", ephemeral=True)


async def _add_watch(game: str) -> tuple[dict | None, str]:
    """Search IGDB and add the top match to the watch list.

    Returns (game_row_or_None, user_facing_message).
    """
    async with aiohttp.ClientSession() as session:
        results = await search_game(session, game)
        if not results:
            return None, f"No games found matching **{game}**."
        result = results[0]

        release_ts, precision = igdb_release(result)
        now_ts = datetime.now(timezone.utc).timestamp()
        if release_ts and release_ts <= now_ts and is_exact(precision):
            release_dt = datetime.fromtimestamp(release_ts, tz=timezone.utc)
            return None, (f"**{result['name']}** already launched ({release_dt.strftime('%b %d, %Y')}) — "
                          "only upcoming games can be added to the watch list.")

        image_url = await fetch_cover_url(session, result["id"])
        steam_app_id, platforms, ps_url, xbox_url, nsw_url, web_url = await fetch_game_store_info(session, result["id"])

    # Already on the list under another source or spelling? Remember it so we
    # can tell the user after the merge.
    twins = _twin_rows({"igdb_id": result["id"], "name": result["name"], "steam_app_id": steam_app_id})

    upsert_game(result["id"], result["name"], release_ts, manual=True, image_url=image_url, steam_app_id=steam_app_id, platforms=platforms, ps_url=ps_url, xbox_url=xbox_url, nsw_url=nsw_url, web_url=web_url, date_precision=precision)
    for note in reconcile_duplicates():
        log.info(note)
    await push_watchlist_to_website()

    if release_ts and not is_exact(precision):
        msg = (f"Now watching **{result['name']}** — releases {release_label(release_ts, precision)} "
               "(no exact date yet; it updates automatically once one is announced).")
    elif release_ts:
        release_dt = datetime.fromtimestamp(release_ts, tz=timezone.utc)
        msg = f"Now watching **{result['name']}** — releases {discord.utils.format_dt(release_dt, 'D')}."
    else:
        msg = f"Now watching **{result['name']}** (no release date yet)."
    if twins:
        prior = ", ".join(sorted({f"**{t['name']}**" for t in twins}))
        msg += f"\nIt was already on the list as {prior} — merged into this entry."
    return {"igdb_id": result["id"], "name": result["name"]}, msg


@tree.command(name="watch", description="Add an upcoming game to the watch list")
@app_commands.describe(game="Name of the game to watch")
async def slash_watch(interaction: discord.Interaction, game: str):
    await interaction.response.defer(ephemeral=True)
    _, msg = await _add_watch(game)
    await interaction.followup.send(msg)


def _find_tracked_game(query: str) -> dict | None:
    """Best watchlist match for a name: returns {'key','name'} or None."""
    q = query.lower()
    for g in get_watchlist():
        if q in g["name"].lower():
            return {"key": f"igdb:{g['igdb_id']}", "name": g["name"]}
    for g in get_steam_watchlist():
        if q in g["name"].lower():
            return {"key": f"steam:{g['steam_id']}", "name": g["name"]}
    return None


@tree.command(name="subscribe", description="Get a DM when games launch — all of them, or one you're waiting for")
@app_commands.describe(game="Leave blank for every launch, or name a specific game")
async def slash_subscribe(interaction: discord.Interaction, game: str | None = None):
    await interaction.response.defer(ephemeral=True)
    if not game:
        add_subscription(interaction.user.id, "*")
        await interaction.followup.send("You'll get a DM whenever any tracked game launches. "
                                        "Make sure DMs from server members are enabled.")
        return

    match = _find_tracked_game(game)
    extra = ""
    if not match:
        added, msg = await _add_watch(game)
        if not added:
            await interaction.followup.send(msg)
            return
        match = {"key": f"igdb:{added['igdb_id']}", "name": added["name"]}
        extra = f"\n({msg})"

    add_subscription(interaction.user.id, match["key"], match["name"])
    await interaction.followup.send(f"You'll get a DM when **{match['name']}** launches.{extra}")


@tree.command(name="unsubscribe", description="Stop launch DMs — for everything, or one game")
@app_commands.describe(game="Leave blank to remove all your subscriptions, or name a game")
async def slash_unsubscribe(interaction: discord.Interaction, game: str | None = None):
    if not game:
        n = remove_subscriptions(interaction.user.id)
        await interaction.response.send_message(
            f"Removed {n} subscription(s)." if n else "You had no subscriptions.", ephemeral=True)
        return
    q = game.lower()
    subs = get_user_subscriptions(interaction.user.id)
    hits = [(k, n) for k, n in subs if n and q in n.lower()]
    if not hits:
        await interaction.response.send_message(f"You aren't subscribed to anything matching **{game}**.", ephemeral=True)
        return
    for k, _ in hits:
        remove_subscriptions(interaction.user.id, k)
    names = ", ".join(f"**{n}**" for _, n in hits)
    await interaction.response.send_message(f"Unsubscribed from {names}.", ephemeral=True)


@tree.command(name="subscriptions", description="Show what launch DMs you're subscribed to")
async def slash_subscriptions(interaction: discord.Interaction):
    subs = get_user_subscriptions(interaction.user.id)
    if not subs:
        await interaction.response.send_message("You have no subscriptions. Use `/subscribe` to add one.", ephemeral=True)
        return
    lines = ["🔔 **All game launches**" if k == "*" else f"🎯 {n or k}" for k, n in subs]
    await interaction.response.send_message("\n".join(lines), ephemeral=True)


def match_watched_game(watchlist: list[dict], query: str) -> tuple[dict | None, list[dict]]:
    """(the game whose name equals query ignoring case, or whose IGDB id it is, else None;
    up to 10 partial name matches). Autocomplete sends the id."""
    q = query.strip().casefold()
    exact = next((g for g in watchlist if g["name"].strip().casefold() == q), None)
    if exact is None and q.isdigit():
        exact = next((g for g in watchlist if str(g["igdb_id"]) == q), None)
    partial = [g for g in watchlist if q and q in g["name"].casefold()][:10]
    return exact, partial


@tree.command(name="unwatch", description="Remove a game from the watch list")
@app_commands.describe(game="The game to remove (pick it from the list)")
async def slash_unwatch(interaction: discord.Interaction, game: str):
    exact, partial = match_watched_game(get_watchlist(), game)
    if exact is None:
        if partial:
            names = ", ".join(f"**{g['name']}**" for g in partial)
            msg = f"Nothing removed. Pick one exact name from the list, for example: {names}"
        else:
            msg = f"No watched game matches **{game}**."
        await interaction.response.send_message(msg, ephemeral=True)
        return

    remove_game(exact["igdb_id"])
    log.info("%s (%s) removed %s from the watch list", interaction.user, interaction.user.id, exact["name"])
    await interaction.response.send_message(f"Removed **{exact['name']}** from the watch list.", ephemeral=True)
    await push_watchlist_to_website()


@slash_unwatch.autocomplete("game")
async def unwatch_autocomplete(interaction: discord.Interaction, current: str):
    watchlist = get_watchlist()
    games = match_watched_game(watchlist, current)[1] if current.strip() else watchlist[:10]
    return [app_commands.Choice(name=g["name"][:100], value=str(g["igdb_id"])) for g in games[:25]]


@tree.command(name="watchlist", description="Show all currently watched games (private — only you can see it)")
async def slash_watchlist(interaction: discord.Interaction):
    embeds = _build_watchlist_embeds()
    if not embeds:
        await interaction.response.send_message("No games on the watch list yet.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    for embed in embeds:
        await interaction.followup.send(embed=embed, ephemeral=True)


@tree.command(name="postwatchlist", description="Post the game watch list publicly in this channel")
async def slash_postwatchlist(interaction: discord.Interaction):
    embeds = _build_watchlist_embeds()
    if not embeds:
        await interaction.response.send_message("No games on the watch list yet.", ephemeral=True)
        return
    await interaction.response.defer()
    first, *rest = embeds
    await interaction.followup.send(embed=first)
    for embed in rest:
        await interaction.channel.send(embed=embed)


@tree.command(name="testannounce", description="Preview what a launch announcement looks like")
@app_commands.checks.has_permissions(manage_guild=True)
async def slash_testannounce(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    async with aiohttp.ClientSession() as session:
        image_url = await fetch_cover_url(session, 282831)
    embed = discord.Embed(
        title="🎮 Game Launch Today!",
        description="**The Blood of Dawnwalker** is out today!",
        color=discord.Color.green(),
    )
    embed.add_field(name="Release Date", value=discord.utils.format_dt(datetime.now(timezone.utc), "D"))
    if image_url:
        embed.set_image(url=image_url)
    await interaction.followup.send(embed=embed)


@tree.command(name="syncgames", description="Manually sync high-profile upcoming games from IGDB and Steam")
@app_commands.checks.has_permissions(manage_guild=True)
async def slash_syncgames(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    count = await _sync_high_profile()
    await push_watchlist_to_website()
    await interaction.followup.send(f"Done. {count} game(s) now tracked.")


@tree.command(name="lanstatus", description="Check LAN game tracking for the current or next club event")
@app_commands.checks.has_permissions(manage_guild=True)
async def slash_lanstatus(interaction: discord.Interaction):
    if not (LAN_TRACKING and _site_base_url() and WEBSITE_PUSH_KEY):
        await interaction.response.send_message("LAN tracking is off (needs WEBSITE_PUSH_URL and WEBSITE_PUSH_KEY).", ephemeral=True)
        return
    now_ts = int(datetime.now(timezone.utc).timestamp())
    running = [e for e in _lan_events_cache if e["start"] <= now_ts < e["end"]]
    upcoming = sorted((e for e in _lan_events_cache if e["start"] > now_ts), key=lambda e: e["start"])
    if running:
        e = running[0]
        visible, plays = current_attendee_games(e["attendee_ids"])
        games = lan_totals(e["id"])[:5]
        lines = [f"**{e['title']}** is running, ends <t:{e['end']}:R>.",
                 f"Attendees visible to the bot: {visible} of {len(e['attendee_ids'])}. Playing right now: {len({u for u, _ in plays})}."]
        if games:
            lines.append("Top games so far: " + ", ".join(f"{g['name']} ({g['players']})" for g in games))
        else:
            lines.append("No games recorded yet.")
    elif upcoming:
        e = upcoming[0]
        lines = [f"Next: **{e['title']}** <t:{e['start']}:R>. Tracking starts automatically for its {len(e['attendee_ids'])} confirmed attendee(s)."]
    else:
        lines = ["No club event in the next 7 days."]
    if not (bot.intents.presences and bot.intents.members):
        lines.append("Warning: Presence and Server Members intents are off, so the bot can't see games.")
    await interaction.response.send_message("\n".join(lines), ephemeral=True)


@tree.error
async def on_app_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    if isinstance(error, app_commands.MissingPermissions):
        await interaction.response.send_message("You don't have permission to use that command.", ephemeral=True)
    else:
        log.error("Slash command error: %s", error)
        if not interaction.response.is_done():
            await interaction.response.send_message("An error occurred. Check the bot logs.", ephemeral=True)


# ---------------------------------------------------------------------------
# Scheduled tasks
# ---------------------------------------------------------------------------
# discord.py only retries a loop after network errors; any other exception
# would end the loop for good. logs_errors keeps each loop alive: a failed
# round is logged with its traceback and the next round runs on schedule.

_background_tasks: set = set()


def logs_errors(func):
    @functools.wraps(func)
    async def wrapper(*args, **kwargs):
        try:
            return await func(*args, **kwargs)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("%s round failed", func.__name__)
    return wrapper


async def _sync_safely():
    """Sync from IGDB and Steam. A failure (IGDB down, a timeout) is logged and
    the caller carries on with the games already stored, so one bad sync
    doesn't also cancel that round's announcements or watch list post."""
    try:
        await _sync_high_profile()
    except Exception:
        log.exception("Game sync failed; using the games already stored")


@tasks.loop(hours=24)
@logs_errors
async def daily_check():
    log.info("Running daily game check")
    await _sync_safely()
    await _announce_launches()
    await push_watchlist_to_website()


@daily_check.before_loop
async def before_daily_check():
    await bot.wait_until_ready()
    now = datetime.now(timezone.utc)
    # Run at noon UTC (8am Eastern) so US release-date games have actually launched
    target = now.replace(hour=12, minute=0, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    wait_seconds = (target - now).total_seconds()
    log.info("Next daily check in %.0f seconds", wait_seconds)
    await asyncio.sleep(wait_seconds)


async def _startup_check():
    """Run sync and overdue announcements in the background on startup."""
    log.info("Running startup game check")
    await _sync_safely()
    await _announce_launches(include_overdue=True)
    await push_watchlist_to_website()
    log.info("Startup check complete")


@tasks.loop(hours=1)
@logs_errors
async def refresh_unlock_times():
    """Scrape Steam for precise unlock timestamps for games launching within 48 hours."""
    now_ts = int(datetime.now(timezone.utc).timestamp())
    window_end = now_ts + 48 * 3600

    con = sqlite3.connect(DB_PATH)
    igdb_candidates = con.execute(
        "SELECT igdb_id, name, steam_app_id, release_ts FROM watched_games "
        "WHERE announced=0 AND steam_app_id IS NOT NULL AND (release_ts IS NULL OR release_ts <= ?)",
        (window_end,)
    ).fetchall()
    steam_candidates = con.execute(
        "SELECT steam_id, name, release_ts FROM steam_games "
        "WHERE announced=0 AND (release_ts IS NULL OR release_ts <= ?)",
        (window_end,)
    ).fetchall()
    con.close()

    if not igdb_candidates and not steam_candidates:
        return

    async with aiohttp.ClientSession() as session:
        for igdb_id, name, steam_app_id, current_ts in igdb_candidates:
            unlock_ts = await fetch_steam_unlock_time(session, steam_app_id)
            if unlock_ts and unlock_ts != current_ts:
                con = sqlite3.connect(DB_PATH)
                con.execute("UPDATE watched_games SET release_ts=?, date_precision='day' WHERE igdb_id=?", (unlock_ts, igdb_id))
                con.commit()
                con.close()
                log.info("Refined unlock time for %s → %s UTC", name,
                         datetime.fromtimestamp(unlock_ts, tz=timezone.utc).strftime('%Y-%m-%d %H:%M'))

        for steam_id, name, current_ts in steam_candidates:
            unlock_ts = await fetch_steam_unlock_time(session, steam_id)
            if unlock_ts and unlock_ts != current_ts:
                con = sqlite3.connect(DB_PATH)
                con.execute("UPDATE steam_games SET release_ts=?, date_precision='day' WHERE steam_id=?", (unlock_ts, steam_id))
                con.commit()
                con.close()
                log.info("Refined unlock time for %s → %s UTC", name,
                         datetime.fromtimestamp(unlock_ts, tz=timezone.utc).strftime('%Y-%m-%d %H:%M'))


@refresh_unlock_times.before_loop
async def before_refresh_unlock_times():
    await bot.wait_until_ready()


@tasks.loop(minutes=30)
@logs_errors
async def launch_monitor():
    """Announce any game whose precise unlock time just passed."""
    await _announce_launches(include_overdue=True)
    await push_watchlist_to_website()


@launch_monitor.before_loop
async def before_launch_monitor():
    await bot.wait_until_ready()


@tasks.loop(hours=6)
@logs_errors
async def review_monitor():
    """Post a shout-out when a recently released game hits Overwhelmingly Positive on Steam."""
    await _announce_review_milestones()
    await _announce_sleeper_hits()


@review_monitor.before_loop
async def before_review_monitor():
    await bot.wait_until_ready()


async def _announce_review_milestones():
    now_ts = int(datetime.now(timezone.utc).timestamp())
    week_ago = now_ts - 7 * 86400

    con = sqlite3.connect(DB_PATH)
    igdb_rows = con.execute(
        "SELECT igdb_id, name, steam_app_id, image_url FROM watched_games "
        "WHERE announced=1 AND review_notified=0 AND steam_app_id IS NOT NULL "
        "AND COALESCE(announced_at, release_ts) >= ?",
        (week_ago,)
    ).fetchall()
    steam_rows = con.execute(
        "SELECT steam_id, name, image_url FROM steam_games "
        "WHERE announced=1 AND review_notified=0 "
        "AND COALESCE(announced_at, release_ts) >= ?",
        (week_ago,)
    ).fetchall()
    channels = con.execute("SELECT channel_id FROM config").fetchall()
    con.close()

    candidates = [{"igdb_id": r[0], "name": r[1], "steam_app_id": r[2], "image_url": r[3]} for r in igdb_rows]
    candidates += [{"steam_id": r[0], "name": r[1], "steam_app_id": r[0], "image_url": r[2]}
                   for r in steam_rows]
    candidates = _dedup_same_game(candidates)
    if not candidates:
        return

    async with aiohttp.ClientSession() as session:
        for game in candidates:
            summary = await fetch_steam_review_score(session, game["steam_app_id"])
            if not summary or summary.get("review_score_desc") != "Overwhelmingly Positive":
                continue
            if summary.get("total_reviews", 0) < REVIEW_MILESTONE_MIN_REVIEWS:
                continue  # stays review_notified=0, so it's re-checked while in the window

            total = summary["total_reviews"]
            pct = round(100 * summary["total_positive"] / total)
            embed = discord.Embed(
                title="⭐ Overwhelmingly Positive on Steam!",
                description=f"**{game['name']}** has reached Overwhelmingly Positive reviews on Steam!",
                color=discord.Color.gold(),
            )
            embed.add_field(name="Reviews", value=f"{pct}% positive ({total:,} reviews)")
            embed.add_field(name="Get it", value=f"[Steam](https://store.steampowered.com/app/{game['steam_app_id']}/)", inline=False)
            if game.get("image_url"):
                embed.set_image(url=game["image_url"])

            for (channel_id,) in channels:
                channel = bot.get_channel(int(channel_id))
                if channel:
                    await channel.send(embed=embed)

            con = sqlite3.connect(DB_PATH)
            if "igdb_id" in game:
                con.execute("UPDATE watched_games SET review_notified=1 WHERE igdb_id=?", (game["igdb_id"],))
            else:
                con.execute("UPDATE steam_games SET review_notified=1 WHERE steam_id=?", (game["steam_id"],))
            con.commit()
            con.close()
            log.info("Announced Overwhelmingly Positive milestone for %s", game["name"])


def _is_tracked_game(name: str, steam_id: str) -> bool:
    """True if the game has a row in either watch table, announced or not."""
    key = name.strip().lower()
    con = sqlite3.connect(DB_PATH)
    hit = con.execute(
        "SELECT 1 FROM watched_games "
        "WHERE LOWER(TRIM(name))=? OR (steam_app_id IS NOT NULL AND CAST(steam_app_id AS TEXT)=?) "
        "UNION ALL "
        "SELECT 1 FROM steam_games WHERE LOWER(TRIM(name))=? OR CAST(steam_id AS TEXT)=? "
        "LIMIT 1",
        (key, steam_id, key, steam_id)
    ).fetchone()
    con.close()
    return hit is not None


async def _announce_sleeper_hits():
    """Shout out untracked games that hit Overwhelmingly Positive within a month of release.

    Tracked games get their milestone from _announce_review_milestones; this
    catches the surprise hits nobody had on the watch list.
    """
    now_ts = int(datetime.now(timezone.utc).timestamp())
    window_start = now_ts - SLEEPER_HIT_WINDOW_DAYS * 86400

    async with aiohttp.ClientSession() as session:
        releases = await fetch_steam_popular_new_releases(session)
        if not releases:
            return

        con = sqlite3.connect(DB_PATH)
        already = {r[0] for r in con.execute("SELECT steam_id FROM sleeper_hits").fetchall()}
        channels = con.execute("SELECT channel_id FROM config").fetchall()
        con.close()

        for game in releases:
            if game["review_desc"] != "Overwhelmingly Positive":
                continue
            if game["review_total"] < REVIEW_MILESTONE_MIN_REVIEWS:
                continue  # not recorded in sleeper_hits, so it's re-checked next cycle
            if game["release_ts"] is None or not (window_start <= game["release_ts"] <= now_ts + 86400):
                continue
            if game["steam_id"] in already or _is_tracked_game(game["name"], game["steam_id"]):
                continue

            released = datetime.fromtimestamp(game["release_ts"], tz=timezone.utc)
            embed = discord.Embed(
                title="💎 Sleeper Hit!",
                description=(f"**{game['name']}** wasn't on our radar, but it's hit "
                             f"Overwhelmingly Positive reviews on Steam within a month of release."),
                color=discord.Color.purple(),
            )
            embed.add_field(name="Released", value=discord.utils.format_dt(released, "D"))
            embed.add_field(name="Reviews", value=f"{game['review_pct']}% positive ({game['review_total']:,} reviews)")
            embed.add_field(name="Get it", value=f"[Steam](https://store.steampowered.com/app/{game['steam_id']}/)", inline=False)
            image_url = await fetch_steam_header_image(session, game["steam_id"])
            if image_url:
                embed.set_image(url=image_url)

            for (channel_id,) in channels:
                channel = bot.get_channel(int(channel_id))
                if channel:
                    await channel.send(embed=embed)

            con = sqlite3.connect(DB_PATH)
            con.execute("INSERT OR REPLACE INTO sleeper_hits (steam_id, name, notified_at) VALUES (?,?,?)",
                        (game["steam_id"], game["name"], now_ts))
            con.commit()
            con.close()
            already.add(game["steam_id"])
            log.info("Announced sleeper hit %s (%d%%, %d reviews)", game["name"], game["review_pct"], game["review_total"])


@tasks.loop(hours=168)  # weekly
@logs_errors
async def weekly_watchlist():
    log.info("Syncing games before weekly watchlist post")
    await _sync_safely()
    log.info("Posting weekly watchlist")
    con = sqlite3.connect(DB_PATH)
    channels = con.execute("SELECT channel_id FROM config").fetchall()
    con.close()
    for (channel_id,) in channels:
        channel = bot.get_channel(int(channel_id))
        if channel:
            await _post_watchlist(channel)
    await push_watchlist_to_website()


@weekly_watchlist.before_loop
async def before_weekly_watchlist():
    await bot.wait_until_ready()
    # Wait until next Friday at 6pm EST (UTC-5, so 23:00 UTC)
    now = datetime.now(timezone.utc)
    days_until_friday = (4 - now.weekday()) % 7  # Friday = weekday 4
    this_friday = (now + timedelta(days=days_until_friday)).replace(hour=23, minute=0, second=0, microsecond=0)

    if this_friday <= now:
        # Missed this week's window — post immediately then resume weekly cadence
        log.info("Missed weekly watchlist window, posting now")
        await weekly_watchlist()
        next_friday = this_friday + timedelta(weeks=1)
    else:
        next_friday = this_friday

    wait_seconds = (next_friday - now).total_seconds()
    log.info("Weekly watchlist posts in %.0f seconds", wait_seconds)
    await asyncio.sleep(wait_seconds)


def _build_watchlist_embeds() -> list[discord.Embed]:
    """Watchlist as one or more embeds (links can push past the 4096-char limit)."""
    igdb_games = get_watchlist()
    steam_games = get_steam_watchlist()

    now_ts = datetime.now(timezone.utc).timestamp()

    def date_str(release_ts, precision=None):
        if not release_ts:
            return "TBA"
        if not is_exact(precision):
            # only the year is known for sure
            return f"releases {release_label(release_ts, precision)}"
        if 0 < release_ts - now_ts < 86400:
            # exact unlock hour isn't in the databases, so don't pretend
            return "**Less than 24hrs!**"
        prefix = "released" if release_ts < now_ts else "releases"
        return f"{prefix} {release_label(release_ts, precision)}"

    def store_url(g: dict) -> str | None:
        """Best link for the game name: Steam, else PS, Xbox, Nintendo, official site."""
        if g.get("steam_app_id"):
            return f"https://store.steampowered.com/app/{g['steam_app_id']}/"
        if g.get("steam_id"):
            return f"https://store.steampowered.com/app/{g['steam_id']}/"
        return g.get("ps_url") or g.get("xbox_url") or g.get("nsw_url") or g.get("web_url")

    def platform_badges(g: dict) -> str:
        raw = g.get("platforms") or ""
        parts = []
        for b in raw.split(","):
            if not b:
                continue
            if b in ("PS4", "PS5") and g.get("ps_url"):
                parts.append(f"[{b}]({g['ps_url']})")
            elif b in ("XB1", "XSX") and g.get("xbox_url"):
                parts.append(f"[{b}]({g['xbox_url']})")
            elif b in ("NSW", "NSW2") and g.get("nsw_url"):
                parts.append(f"[{b}]({g['nsw_url']})")
            else:
                parts.append(b)
        return (" · " + " · ".join(parts)) if parts else ""

    def format_entry(g: dict, tag: str) -> str:
        url = store_url(g)
        name = f"[{g['name']}]({url})" if url else f"**{g['name']}**"
        return f"{tag} {name}{platform_badges(g)} — {date_str(g['release_ts'], g.get('date_precision'))}"

    # IGDB rows first so their richer entry wins; then drop anything that is
    # the same game by Steam app id or name (IGDB vs Steam copies, or two
    # Steam rows left over from a bundle id change).
    all_games = [{**g, "tag": "📌" if g["manual"] else "🔥"} for g in igdb_games]
    all_games += [{**g, "tag": "🎮"} for g in steam_games]
    all_games = _dedup_same_game(all_games)

    all_games.sort(key=watch_sort_key)

    if not all_games:
        return []

    lines = [format_entry(g, g["tag"]) for g in all_games]
    chunks: list[list[str]] = [[]]
    length = 0
    for line in lines:
        if length + len(line) + 1 > 3800 and chunks[-1]:
            chunks.append([])
            length = 0
        chunks[-1].append(line)
        length += len(line) + 1

    embeds = []
    for i, chunk in enumerate(chunks):
        title = "Game Watch List" if len(chunks) == 1 else f"Game Watch List ({i + 1}/{len(chunks)})"
        embeds.append(discord.Embed(
            title=title,
            description="\n".join(chunk),
            color=discord.Color.blurple(),
        ))
    embeds[-1].set_footer(text="🔥 = IGDB high-profile  |  📌 = manually added  |  🎮 = Steam wishlisted")
    return embeds


async def _post_watchlist(channel: discord.TextChannel):
    for embed in _build_watchlist_embeds():
        await channel.send(embed=embed)


def _build_site_payload() -> dict:
    """Watchlist + most recently announced game, for the club website."""
    now_ts = int(datetime.now(timezone.utc).timestamp())
    con = sqlite3.connect(DB_PATH)

    igdb_rows = con.execute(
        "SELECT name, release_ts, manual, image_url, steam_app_id, platforms, ps_url, xbox_url, nsw_url, web_url, "
        f"date_precision FROM watched_games WHERE announced=0 AND {UPCOMING_SQL} ORDER BY release_ts",
        (now_ts,),
    ).fetchall()
    steam_rows = con.execute(
        "SELECT name, release_ts, image_url, steam_id, date_precision FROM steam_games "
        f"WHERE announced=0 AND {UPCOMING_SQL} ORDER BY release_ts",
        (now_ts,),
    ).fetchall()

    # date_precision: "day" for a real launch date, else "month"/"quarter"/
    # "year" (a placeholder at the end of that period; the site shows only
    # the year)
    upcoming = [
        {"name": r[0], "release_ts": r[1], "tag": "manual" if r[2] else "igdb",
         "image_url": r[3], "steam_app_id": r[4], "platforms": r[5],
         "ps_url": r[6], "xbox_url": r[7], "nsw_url": r[8], "web_url": r[9],
         "date_precision": r[10] or "day"}
        for r in igdb_rows
    ]
    upcoming += [
        {"name": r[0], "release_ts": r[1], "tag": "steam",
         "image_url": r[2], "steam_app_id": r[3], "platforms": None,
         "ps_url": None, "xbox_url": None, "nsw_url": None, "web_url": None,
         "date_precision": r[4] or "day"}
        for r in steam_rows
    ]
    upcoming = _dedup_same_game(upcoming)
    upcoming.sort(key=watch_sort_key)

    featured = None
    # only feature genuinely recent launches (not back-catalog games that
    # slipped through a sync with an old release date)
    fresh = now_ts - 30 * 86400
    candidates = con.execute(
        "SELECT name, release_ts, image_url, COALESCE(announced_at, release_ts) AS at, "
        "       steam_app_id, ps_url, xbox_url, nsw_url, web_url "
        "FROM watched_games WHERE announced=1 AND release_ts>=? "
        "UNION ALL "
        "SELECT name, release_ts, image_url, COALESCE(announced_at, release_ts) AS at, "
        "       steam_id, NULL, NULL, NULL, NULL "
        "FROM steam_games WHERE announced=1 AND release_ts>=? "
        "ORDER BY at DESC LIMIT 1",
        (fresh, fresh)
    ).fetchone()
    con.close()
    if candidates:
        featured = {"name": candidates[0], "release_ts": candidates[1],
                    "image_url": candidates[2], "announced_at": candidates[3],
                    "steam_app_id": candidates[4], "ps_url": candidates[5],
                    "xbox_url": candidates[6], "nsw_url": candidates[7],
                    "web_url": candidates[8]}

    return {"featured": featured, "upcoming": upcoming, "recent_multiplayer": get_recent_multiplayer()}


async def push_watchlist_to_website():
    """Send the current watchlist to the club website. No-op if unconfigured."""
    if not (WEBSITE_PUSH_URL and WEBSITE_PUSH_KEY):
        return
    payload = _build_site_payload()
    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(
                WEBSITE_PUSH_URL,
                json=payload,
                headers={"X-Api-Key": WEBSITE_PUSH_KEY},
                timeout=aiohttp.ClientTimeout(total=15),
            ) as resp:
                if resp.status == 200:
                    log.info("Pushed watchlist to website (%d upcoming)", len(payload["upcoming"]))
                else:
                    log.warning("Website push failed: HTTP %s", resp.status)
    except Exception as exc:
        log.warning("Website push failed: %s", exc)


# ---------------------------------------------------------------------------
# LAN activity: what RSVP'd attendees play during a club event
# ---------------------------------------------------------------------------
# The site lists events in the tracking window with the Discord IDs of
# confirmed attendees. While an event runs, the bot samples those members'
# "Playing" status every LAN_SAMPLE_MINUTES. Only game names are recorded, and
# only per-game totals (players, minutes) are sent to the site. Raw samples are
# deleted once the event's final totals are delivered.

_lan_events_cache: list[dict] = []
_lan_events_fetched: int = 0


def _site_base_url() -> str:
    """scheme://host of the club site, derived from WEBSITE_PUSH_URL."""
    u = urllib.parse.urlsplit(WEBSITE_PUSH_URL)
    return f"{u.scheme}://{u.netloc}" if u.scheme and u.netloc else ""


async def fetch_lan_events(session: aiohttp.ClientSession) -> list[dict] | None:
    base = _site_base_url()
    if not (base and WEBSITE_PUSH_KEY):
        return None
    try:
        async with session.get(f"{base}/api/bot/events", headers={"X-Api-Key": WEBSITE_PUSH_KEY},
                               timeout=aiohttp.ClientTimeout(total=15)) as resp:
            if resp.status != 200:
                log.warning("LAN events fetch failed: HTTP %s", resp.status)
                return None
            data = await resp.json()
    except Exception as exc:
        log.warning("LAN events fetch failed: %s", exc)
        return None
    events = []
    for e in data.get("events", []) if isinstance(data, dict) else []:
        try:
            events.append({"id": int(e["id"]), "title": str(e.get("title") or ""),
                           "start": int(e["start"]), "end": int(e["end"]),
                           "attendee_ids": {str(i) for i in e.get("attendee_ids") or []}})
        except (KeyError, TypeError, ValueError):
            continue
    return events


def remember_lan_events(events: list[dict]):
    """Keep each event's window locally so it can be finalized even if the site drops it."""
    con = sqlite3.connect(DB_PATH)
    for e in events:
        con.execute(
            "INSERT INTO lan_events (event_id, title, start_ts, end_ts) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(event_id) DO UPDATE SET title=excluded.title, start_ts=excluded.start_ts, "
            "end_ts=excluded.end_ts WHERE finalized_at IS NULL",
            (e["id"], e["title"], e["start"], e["end"]),
        )
    con.commit()
    con.close()


def current_attendee_games(attendee_ids: set[str]) -> tuple[int, list[tuple[str, str]]]:
    """(attendees visible to the bot, [(user_id, game)]) for attendees playing right now."""
    found: dict[str, set[str]] = {}
    for guild in bot.guilds:
        for uid in attendee_ids:
            if uid in found or not uid.isdigit():
                continue
            member = guild.get_member(int(uid))
            if member is None or member.bot:
                continue
            found[uid] = {a.name.strip()[:120] for a in member.activities
                          if a.type == discord.ActivityType.playing and (getattr(a, "name", None) or "").strip()}
    return len(found), [(uid, game) for uid, games in found.items() for game in games]


def record_lan_sample(event_id: int, sample_ts: int, plays: list[tuple[str, str]]) -> int:
    """Store one sample round; returns how many rounds this event now has."""
    con = sqlite3.connect(DB_PATH)
    con.executemany("INSERT OR IGNORE INTO lan_samples (event_id, sample_ts, user_id, game) VALUES (?, ?, ?, ?)",
                    [(event_id, sample_ts, uid, game) for uid, game in plays])
    con.execute("INSERT INTO lan_events (event_id, samples) VALUES (?, 1) "
                "ON CONFLICT(event_id) DO UPDATE SET samples = samples + 1", (event_id,))
    n = con.execute("SELECT samples FROM lan_events WHERE event_id=?", (event_id,)).fetchone()[0]
    con.commit()
    con.close()
    return n


def lan_totals(event_id: int) -> list[dict]:
    """Per game: distinct attendees seen playing, and minutes with at least one of them playing."""
    con = sqlite3.connect(DB_PATH)
    rows = con.execute(
        "SELECT game, COUNT(DISTINCT user_id), COUNT(DISTINCT sample_ts) FROM lan_samples "
        "WHERE event_id=? GROUP BY game", (event_id,)
    ).fetchall()
    con.close()
    games = [{"name": g, "players": p, "minutes": n * LAN_SAMPLE_MINUTES} for g, p, n in rows]
    games.sort(key=lambda g: (-g["players"], -g["minutes"], g["name"].lower()))
    return games


async def push_lan_activity(session: aiohttp.ClientSession, event_id: int, games: list[dict]) -> bool:
    base = _site_base_url()
    if not (base and WEBSITE_PUSH_KEY):
        return False
    try:
        async with session.post(f"{base}/api/lan-activity", json={"event_id": event_id, "games": games},
                                headers={"X-Api-Key": WEBSITE_PUSH_KEY},
                                timeout=aiohttp.ClientTimeout(total=15)) as resp:
            if resp.status == 200:
                log.info("Pushed LAN activity for event %s (%d games)", event_id, len(games))
                return True
            log.warning("LAN activity push failed: HTTP %s", resp.status)
    except Exception as exc:
        log.warning("LAN activity push failed: %s", exc)
    return False


async def finalize_ended_lan_events(session: aiohttp.ClientSession, now_ts: int):
    """Send final totals for events that have ended, then drop their raw samples."""
    con = sqlite3.connect(DB_PATH)
    ended = [r[0] for r in con.execute(
        "SELECT event_id FROM lan_events WHERE finalized_at IS NULL AND end_ts IS NOT NULL AND end_ts <= ?",
        (now_ts,)).fetchall()]
    con.close()
    for event_id in ended:
        games = lan_totals(event_id)
        if games and not await push_lan_activity(session, event_id, games):
            continue   # try again next round
        con = sqlite3.connect(DB_PATH)
        con.execute("UPDATE lan_events SET totals=?, finalized_at=? WHERE event_id=?",
                    (json.dumps(games), now_ts, event_id))
        con.execute("DELETE FROM lan_samples WHERE event_id=?", (event_id,))
        con.commit()
        con.close()
        log.info("Finalized LAN activity for event %s (%d games)", event_id, len(games))


def finalized_lan_event_ids() -> set[int]:
    con = sqlite3.connect(DB_PATH)
    ids = {r[0] for r in con.execute("SELECT event_id FROM lan_events WHERE finalized_at IS NOT NULL")}
    con.close()
    return ids


def purge_old_lan_samples(now_ts: int) -> int:
    """Delete raw samples that should no longer exist; returns how many.

    Covers samples of finalized events, and of events that ended more than
    LAN_RAW_KEEP_DAYS ago even if their final push never succeeded. Samples
    with no known event end are dropped a week after that.
    """
    cutoff = now_ts - LAN_RAW_KEEP_DAYS * 86400
    con = sqlite3.connect(DB_PATH)
    cur = con.execute(
        "DELETE FROM lan_samples WHERE event_id IN ("
        "  SELECT event_id FROM lan_events WHERE finalized_at IS NOT NULL"
        "  OR (end_ts IS NOT NULL AND end_ts <= ?)"
        ") OR sample_ts <= ?",
        (cutoff, cutoff - 7 * 86400),
    )
    con.commit()
    con.close()
    if cur.rowcount:
        log.info("Deleted %d old LAN activity samples", cur.rowcount)
    return cur.rowcount


@tasks.loop(minutes=LAN_SAMPLE_MINUTES)
async def lan_tracker():
    now_ts = int(datetime.now(timezone.utc).timestamp())
    if LAN_TRACKING and _site_base_url() and WEBSITE_PUSH_KEY:
        await _lan_tracking_round(now_ts)
    try:
        # after the round, so ended events get their final push first; runs
        # even with tracking turned off
        purge_old_lan_samples(now_ts)
    except Exception:
        log.exception("LAN sample cleanup failed")


async def _lan_tracking_round(now_ts: int):
    global _lan_events_cache, _lan_events_fetched
    try:
        async with aiohttp.ClientSession() as session:
            running = any(e["start"] <= now_ts < e["end"] for e in _lan_events_cache)
            # refresh more often during an event so late RSVPs are counted
            if now_ts - _lan_events_fetched >= (15 if running else 30) * 60:
                events = await fetch_lan_events(session)
                if events is not None:
                    _lan_events_cache, _lan_events_fetched = events, now_ts
                    remember_lan_events(events)
            finalized = finalized_lan_event_ids()
            for e in _lan_events_cache:
                # a finalized event stays closed, even if the site later extends it
                if e["id"] in finalized or not (e["start"] <= now_ts < e["end"]):
                    continue
                visible, plays = current_attendee_games(e["attendee_ids"])
                rounds = record_lan_sample(e["id"], now_ts, plays)
                if rounds == 1:
                    log.info("LAN tracking started for %s: %d of %d attendees visible",
                             e["title"], visible, len(e["attendee_ids"]))
                if rounds % LAN_PUSH_EVERY_SAMPLES == 0:
                    games = lan_totals(e["id"])
                    if games:
                        await push_lan_activity(session, e["id"], games)
            await finalize_ended_lan_events(session, now_ts)
    except Exception:
        log.exception("LAN tracker round failed")


@lan_tracker.before_loop
async def before_lan_tracker():
    await bot.wait_until_ready()


BACKGROUND_LOOPS = (daily_check, weekly_watchlist, refresh_unlock_times, launch_monitor,
                    review_monitor, lan_tracker)


def start_background_loops():
    """Start any loop that isn't running. on_ready fires again after a reconnect,
    and start() on a running loop raises, so each one is checked."""
    for loop in BACKGROUND_LOOPS:
        if not loop.is_running():
            loop.start()


async def refresh_tracked_release_dates(session: aiohttp.ClientSession) -> int:
    """Update every unannounced watched game's date from IGDB. Returns rows changed.

    A change within a day at the same precision is ignored, so a precise
    Steam unlock time already stored for launch day isn't reset to 8am.
    """
    con = sqlite3.connect(DB_PATH)
    rows = con.execute("SELECT igdb_id, name, release_ts, date_precision FROM watched_games "
                       "WHERE announced=0").fetchall()
    con.close()
    if not rows:
        return 0
    info = await fetch_igdb_releases(session, [r[0] for r in rows])
    if info is None:
        return 0
    changed = 0
    for igdb_id, name, old_ts, old_prec in rows:
        g = info.get(igdb_id)
        if g is None:
            continue  # not returned (merged or removed on IGDB): leave it alone
        new_ts, new_prec = igdb_release(g)
        if new_ts is None and old_ts is not None and is_exact(old_prec):
            continue  # IGDB lost the date; keep the exact one we have
        same_prec = (old_prec or "day") == (new_prec or "day")
        if same_prec and (new_ts == old_ts or (new_ts and old_ts and abs(new_ts - old_ts) <= 86400)):
            if old_prec is None and new_prec is not None:
                con = sqlite3.connect(DB_PATH)
                con.execute("UPDATE watched_games SET date_precision=? WHERE igdb_id=?", (new_prec, igdb_id))
                con.commit()
                con.close()
            continue
        con = sqlite3.connect(DB_PATH)
        con.execute("UPDATE watched_games SET release_ts=?, date_precision=? WHERE igdb_id=?",
                    (new_ts, new_prec, igdb_id))
        con.commit()
        con.close()
        changed += 1
        log.info("Release date for %s changed on IGDB: %s → %s", name,
                 release_label(old_ts, old_prec), release_label(new_ts, new_prec))
    return changed


async def _sync_high_profile() -> int:
    total = 0
    async with aiohttp.ClientSession() as session:
        # IGDB
        games = await fetch_high_profile_upcoming(session)
        if isinstance(games, list):
            valid = [g for g in games if "id" in g and "name" in g]
            store_info = await fetch_store_info_batch(session, [g["id"] for g in valid])
            for g in valid:
                image_url = await fetch_cover_url(session, g["id"])
                steam_app_id, platforms, ps_url, xbox_url, nsw_url, web_url = store_info.get(g["id"], (None,) * 6)
                release_ts, precision = igdb_release(g)
                upsert_game(g["id"], g["name"], release_ts, manual=False, image_url=image_url, source="igdb", steam_app_id=steam_app_id, platforms=platforms, ps_url=ps_url, xbox_url=xbox_url, nsw_url=nsw_url, web_url=web_url, date_precision=precision)
            log.info("Synced %d IGDB games", len(valid))
            total += len(valid)
        else:
            log.error("Unexpected IGDB response: %s", games)

        # Steam
        steam_games = await fetch_steam_wishlist_games(session)
        for g in steam_games:
            upsert_steam_game(g["steam_id"], g["name"], g.get("release_ts"), g.get("image_url"), g.get("date_precision"))
        total += len(steam_games)

        # Backfill store info for tracked games that are missing it (e.g. manual adds,
        # or games synced while the external_games query was broken)
        con = sqlite3.connect(DB_PATH)
        missing = [r[0] for r in con.execute(
            "SELECT igdb_id FROM watched_games WHERE announced=0 AND "
            "(steam_app_id IS NULL OR ps_url IS NULL OR xbox_url IS NULL OR web_url IS NULL "
            " OR ps_url LIKE '%store.playstation.com/en-us/search/%' "
            " OR xbox_url LIKE '%xbox.com/en-us/search%' "
            " OR nsw_url LIKE '%nintendo.com/us/search%')"
        ).fetchall()]
        con.close()
        if missing:
            info = await fetch_store_info_batch(session, missing)
            con = sqlite3.connect(DB_PATH)
            for gid, (app_id, platforms, ps_url, xbox_url, nsw_url, web_url) in info.items():
                con.execute(
                    "UPDATE watched_games SET steam_app_id=COALESCE(?, steam_app_id), "
                    "platforms=COALESCE(?, platforms), ps_url=COALESCE(?, ps_url), "
                    "xbox_url=COALESCE(?, xbox_url), nsw_url=COALESCE(?, nsw_url), "
                    "web_url=COALESCE(?, web_url) WHERE igdb_id=?",
                    (app_id, platforms, ps_url, xbox_url, nsw_url, web_url, gid),
                )
            con.commit()
            con.close()
            log.info("Backfilled store info for %d games", len(missing))

        # Re-read every tracked game's date from IGDB. The high-profile query
        # above only covers the next 90 days, so without this a manually
        # added game kept whatever date it had when it was added.
        await refresh_tracked_release_dates(session)

        # Correct release dates using Steam's appdetails for any game where
        # IGDB and Steam disagree (Steam dates are more reliable post-announcement)
        con = sqlite3.connect(DB_PATH)
        date_candidates = con.execute(
            "SELECT igdb_id, name, steam_app_id, release_ts, date_precision FROM watched_games "
            "WHERE announced=0 AND steam_app_id IS NOT NULL"
        ).fetchall()
        con.close()
        for igdb_id, name, steam_app_id, igdb_ts, igdb_prec in date_candidates:
            steam_ts, steam_prec = await fetch_steam_release_date(session, steam_app_id)
            if steam_ts is None:
                continue
            steam_rank = PRECISION_RANK[steam_prec]
            igdb_rank = PRECISION_RANK.get(igdb_prec or "day")
            # Take Steam's date when it is more exact than IGDB's, or equally
            # exact but more than a day apart (ignore minor timezone rounding)
            if (igdb_ts is None or steam_rank > igdb_rank
                    or (steam_rank == igdb_rank and abs(steam_ts - igdb_ts) > 86400)):
                con = sqlite3.connect(DB_PATH)
                con.execute("UPDATE watched_games SET release_ts=?, date_precision=? WHERE igdb_id=?",
                            (steam_ts, steam_prec, igdb_id))
                con.commit()
                con.close()
                log.info("Corrected release date for %s: %s → %s (Steam)", name,
                         release_label(igdb_ts, igdb_prec), release_label(steam_ts, steam_prec))

        # Recent multiplayer/co-op releases for the club site's "New to try"
        if WEBSITE_PUSH_URL:
            recent = await fetch_recent_multiplayer(session)
            if recent:
                save_recent_multiplayer(recent)
                log.info("Saved %d recent multiplayer/co-op releases", len(recent))

    for note in reconcile_duplicates():
        log.info(note)
    return total


def _store_links_line(game: dict) -> str | None:
    """'Get it' links for an announcement: every store the game is on."""
    links = []
    appid = game.get("steam_app_id") or game.get("steam_id")
    if appid:
        links.append(f"[Steam](https://store.steampowered.com/app/{appid}/)")
    if game.get("ps_url"):
        links.append(f"[PlayStation]({game['ps_url']})")
    if game.get("xbox_url"):
        links.append(f"[Xbox]({game['xbox_url']})")
    if game.get("nsw_url"):
        links.append(f"[Nintendo]({game['nsw_url']})")
    if not links and game.get("web_url"):
        links.append(f"[Website]({game['web_url']})")
    return " · ".join(links) if links else None


async def _announce_launches(include_overdue: bool = False):
    if _announce_lock.locked():
        return
    async with _announce_lock:
        await _do_announce_launches(include_overdue)


def _dedup_same_game(games: list[dict]) -> list[dict]:
    """Keep the first row per game, matching by Steam app id or trimmed name."""
    seen_names, seen_ids, out = set(), set(), []
    for g in games:
        name, steam_id = _twin_keys(g)
        if name in seen_names or (steam_id and steam_id in seen_ids):
            continue
        seen_names.add(name)
        if steam_id:
            seen_ids.add(steam_id)
        out.append(g)
    return out


async def _do_announce_launches(include_overdue: bool = False):
    # IGDB rows first so the richer embed (platforms, store links) wins.
    launching = get_unannounced_launching_today() + get_steam_launching_today()
    if include_overdue:
        launching += get_overdue_unannounced()
    launching = _dedup_same_game(launching)
    if not launching:
        return

    # A game can exist as both an IGDB row and a Steam-wishlist row. If either
    # copy has already been announced, silently retire the other.
    fresh = []
    for game in launching:
        if is_announced_elsewhere(game):
            _mark_game_announced(game)
            mark_twins_announced(game)
            log.info("Skipping %s: already announced from another source", game["name"])
        else:
            fresh.append(game)
    launching = fresh
    if not launching:
        return

    # Date-only rows carry an 8am Eastern placeholder, but real Steam unlocks
    # vary by many hours. Hold anything Steam still lists as coming soon.
    launching = await _filter_unreleased_on_steam(launching)
    if not launching:
        return

    con = sqlite3.connect(DB_PATH)
    channels = con.execute("SELECT channel_id FROM config").fetchall()
    con.close()

    for game in launching:
        if is_announced_elsewhere(game):
            _mark_game_announced(game)
            mark_twins_announced(game)
            log.info("Skipping %s: already announced from another source", game["name"])
            continue
        embed = discord.Embed(
            title="🎮 Game Launch Today!",
            description=f"**{game['name']}** is out today!",
            color=discord.Color.green(),
        )
        if game["release_ts"]:
            dt = datetime.fromtimestamp(game["release_ts"], tz=timezone.utc)
            embed.add_field(name="Release Date", value=discord.utils.format_dt(dt, "D"))
        links = _store_links_line(game)
        if links:
            embed.add_field(name="Get it", value=links, inline=False)
        if game.get("image_url"):
            embed.set_image(url=game["image_url"])

        for (channel_id,) in channels:
            channel = bot.get_channel(int(channel_id))
            if channel:
                await channel.send(embed=embed)

        if "igdb_id" in game:
            mark_announced(game["igdb_id"])
            game_key = f"igdb:{game['igdb_id']}"
        else:
            mark_steam_announced(game["steam_id"])
            game_key = f"steam:{game['steam_id']}"
        mark_twins_announced(game)
        log.info("Announced launch of %s", game["name"])

        await _dm_subscribers(game_key, embed)
        clear_game_subscriptions(game_key)


async def _filter_unreleased_on_steam(games: list[dict]) -> list[dict]:
    """Drop games that Steam still lists as coming soon.

    Games without a Steam app id, or where Steam can't be reached, pass
    through unchanged so an outage never swallows an announcement. Held games
    get their release_ts refined from the store page when Steam publishes an
    exact unlock time, so the launch monitor picks them up on time.
    """
    ready = []
    async with aiohttp.ClientSession() as session:
        for game in games:
            app_id = game.get("steam_app_id") or game.get("steam_id")
            if not app_id:
                ready.append(game)
                continue
            app_id = str(app_id)
            coming_soon = await fetch_steam_coming_soon(session, app_id)
            if coming_soon is not True:
                ready.append(game)
                continue

            unlock_ts = await fetch_steam_unlock_time(session, app_id)
            if unlock_ts and unlock_ts != game.get("release_ts"):
                con = sqlite3.connect(DB_PATH)
                if "igdb_id" in game:
                    con.execute("UPDATE watched_games SET release_ts=?, date_precision='day' WHERE igdb_id=?",
                                (unlock_ts, game["igdb_id"]))
                else:
                    con.execute("UPDATE steam_games SET release_ts=?, date_precision='day' WHERE steam_id=?",
                                (unlock_ts, game["steam_id"]))
                con.commit()
                con.close()
                log.info("Holding %s: Steam still lists it as coming soon (unlocks %s UTC)", game["name"],
                         datetime.fromtimestamp(unlock_ts, tz=timezone.utc).strftime('%Y-%m-%d %H:%M'))
            else:
                log.info("Holding %s: Steam still lists it as coming soon", game["name"])
    return ready


async def _dm_subscribers(game_key: str, embed: discord.Embed):
    """DM everyone subscribed to all launches or to this specific game."""
    for user_id in get_subscribers_for(game_key):
        try:
            user = bot.get_user(user_id) or await bot.fetch_user(user_id)
            await user.send(embed=embed)
        except discord.Forbidden:
            log.info("Can't DM user %s (DMs closed)", user_id)
        except Exception as e:
            log.warning("DM to %s failed: %s", user_id, e)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    init_db()
    bot.run(DISCORD_TOKEN)
