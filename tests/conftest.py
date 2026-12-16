"""Test setup: a throwaway database per test, no network.

bot.py reads its settings at import, so they are set here first. Nothing
here connects to Discord, IGDB, Steam or the club site.
"""

import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

os.environ.update({
    "DB_PATH": os.path.join(tempfile.mkdtemp(prefix="ga-test-"), "games.db"),
    "IGDB_CLIENT_ID": "test-client-id",
    "IGDB_CLIENT_SECRET": "test-client-secret",
    "WEBSITE_PUSH_URL": "https://site.test/api/gameannouncer",
    "WEBSITE_PUSH_KEY": "test-key",
    "LAN_TRACKING": "1",
})

import pytest  # noqa: E402

import bot  # noqa: E402


@pytest.fixture(autouse=True)
def fresh_db(tmp_path, monkeypatch):
    monkeypatch.setattr(bot, "DB_PATH", str(tmp_path / "games.db"))
    bot.init_db()
    # no real waiting in tests
    monkeypatch.setattr(bot, "IGDB_MIN_INTERVAL", 0, raising=False)
    monkeypatch.setattr(bot, "IGDB_RETRY_BASE_SECONDS", 0, raising=False)
    yield


class FakeResponse:
    def __init__(self, status, body):
        self.status, self._body = status, body

    async def json(self, content_type=None):
        if isinstance(self._body, Exception):
            raise self._body
        return self._body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class FakeSession:
    """Answers post() calls from a queue of (status, body) and records each call."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls = []

    def post(self, url, **kwargs):
        self.calls.append((url, kwargs))
        status, body = self.replies.pop(0)
        return FakeResponse(status, body)
