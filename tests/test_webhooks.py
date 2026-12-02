"""Tests for modules/webhooks.py."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

import modules.builder  # noqa: F401 — pre-import to break circular deps
from tests.conftest import FakeLogger


class TestWebhooks:
    @pytest.fixture
    def wh(self, monkeypatch):
        monkeypatch.setattr("modules.webhooks.logger", FakeLogger())
        from modules.webhooks import Webhooks

        w = Webhooks.__new__(Webhooks)
        w.config = MagicMock()
        w.config.libraries = []
        w.error_webhooks = []
        w.version_webhooks = []
        w.start_time_webhooks = []
        w.end_time_webhooks = []
        w.changes_webhooks = []
        w.delete_webhooks = []
        w.notifiarr = None
        w.gotify = None
        w.ntfy = None
        w.apprise = None
        return w

    def test_error_hooks_without_configured_webhooks_send_nothing(self, wh):
        wh._request = MagicMock()
        wh.error_hooks("test error", critical=False)
        wh._request.assert_not_called()

    def test_error_hooks_send_the_error_event_to_configured_webhooks(self, wh):
        wh.error_webhooks = ["https://example.com/hook"]
        wh._request = MagicMock()
        wh.error_hooks("boom", library="Movies", critical=False)
        wh._request.assert_called_once_with(["https://example.com/hook"], {"event": "error", "error": "boom", "critical": False, "library_name": "Movies"})

    def test_delete_hooks_without_configured_webhooks_send_nothing(self, wh):
        wh._request = MagicMock()
        wh.delete_hooks("test delete")
        wh._request.assert_not_called()

    def test_delete_hooks_send_the_delete_event_to_configured_webhooks(self, wh):
        wh.delete_webhooks = ["https://example.com/hook"]
        wh._request = MagicMock()
        wh.delete_hooks("Collection deleted", library="Movies")
        wh._request.assert_called_once_with(["https://example.com/hook"], {"event": "delete", "message": "Collection deleted", "library_name": "Movies"})

    @pytest.mark.parametrize("url", ["<<https://discord.com/api/webhooks/example/secret", "https://example.com/<token>", "example.com/hook", "ftp://example.com/hook", "https://example.com:bad/hook"])
    def test_invalid_url_is_reported_without_sending(self, wh, monkeypatch, url):
        logger = MagicMock()
        monkeypatch.setattr("modules.webhooks.logger", logger)
        wh.library = None
        wh.requests = MagicMock()

        wh._request([url], {"event": "delete"})

        wh.requests.post.assert_not_called()
        logger.error.assert_called_once()
        assert "Cannot send delete notification: invalid webhook URL" in logger.error.call_args.args[0]
        assert url not in logger.error.call_args.args[0]
        logger.stacktrace.assert_not_called()

    @pytest.mark.parametrize("wrapped", [False, True])
    def test_delivery_timeout_continues_to_next_webhook(self, wh, monkeypatch, wrapped):
        from concurrent.futures import Future

        from requests.exceptions import ReadTimeout
        from tenacity import RetryError

        logger = MagicMock()
        monkeypatch.setattr("modules.webhooks.logger", logger)
        wh.library = None
        wh.requests = MagicMock()
        error = ReadTimeout("private webhook token")
        if wrapped:
            future = Future()
            future.set_exception(error)
            error = RetryError(future)
        response = MagicMock(status_code=204)
        response.json.return_value = {}
        wh.requests.post.side_effect = [error, response]

        wh._request(["https://example.com/one", "https://example.com/two"], {"event": "delete"})

        assert wh.requests.post.call_count == 2
        logger.error.assert_called_once()
        assert "webhook server timed out" in logger.error.call_args.args[0]
        assert "private" not in logger.error.call_args.args[0]
        logger.stacktrace.assert_not_called()


class TestDiscordFieldLimit:
    @pytest.fixture
    def wh(self, monkeypatch):
        monkeypatch.setattr("modules.webhooks.logger", FakeLogger())
        from modules.webhooks import Webhooks

        return Webhooks.__new__(Webhooks)

    @staticmethod
    def _notes(count):
        return "\n".join(f"Merge pull request #{3900 + i} from Kometa-Team/fix-number-{i}" for i in range(count))

    def test_short_values_are_unchanged(self):
        from modules.webhooks import discord_field_value

        assert discord_field_value("abc", "https://example.com") == "abc"
        assert discord_field_value(5) == 5
        assert discord_field_value("x" * 1024) == "x" * 1024

    def test_long_value_is_cut_at_a_line_break(self):
        from modules.webhooks import DISCORD_FIELD_LIMIT, discord_field_value

        notes = self._notes(60)
        value = discord_field_value(notes)
        assert len(value) <= DISCORD_FIELD_LIMIT
        assert value.endswith("\n…")
        body = value[: -len("\n…")]
        assert notes.startswith(f"{body}\n")

    def test_long_value_without_line_breaks_is_cut(self):
        from modules.webhooks import DISCORD_FIELD_LIMIT, discord_field_value

        value = discord_field_value("x" * 5000, "https://example.com/all")
        assert len(value) <= DISCORD_FIELD_LIMIT
        assert value.endswith("\n… [See all](https://example.com/all)")

    @pytest.mark.parametrize(
        ("current", "latest", "url"),
        [
            ("2.5.5-build22", "2.5.5-build30", "https://github.com/Kometa-Team/Kometa/commits/nightly"),
            ("2.5.4", "2.5.5", "https://github.com/Kometa-Team/Kometa/releases/latest"),
            ("2.5.4-build9", "2.5.5-build3", "https://github.com/Kometa-Team/Kometa/releases/latest"),
        ],
    )
    def test_version_notes_fit_and_link_to_the_full_list(self, wh, current, latest, url):
        payload = wh.discord({"event": "version", "current": current, "latest": latest, "notes": self._notes(60)})
        fields = payload["embeds"][0]["fields"]
        notes = next(field["value"] for field in fields if field["name"] == "New Commits")
        assert len(notes) <= 1024
        assert notes.endswith(f"[See all]({url})")
        assert all(len(str(field["value"])) <= 1024 for field in fields)

    def test_long_item_lists_fit(self, wh):
        additions = [{"title": f"Movie {i}", "tmdb_id": 100000 + i} for i in range(100)]
        payload = wh.discord({"event": "changes", "collection": "Big", "created": True, "additions": additions, "removals": []})
        assert all(len(str(field["value"])) <= 1024 for field in payload["embeds"][0]["fields"])
