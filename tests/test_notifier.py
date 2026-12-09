"""Tests for the notification abstraction (Discord + ntfy + logging)."""
import json
import logging
from unittest.mock import MagicMock, patch

import pytest

from app.notify import (
    DiscordNotifier,
    LoggingNotifier,
    Notification,
    NotifierGroup,
    NtfyNotifier,
    notifier_for_channel,
)


# ----------------------------------------------------------------------
# LoggingNotifier
# ----------------------------------------------------------------------
def test_logging_notifier_always_succeeds(caplog):
    with caplog.at_level(logging.INFO, logger="barelyswingtrade.notify"):
        n = LoggingNotifier()
        assert n.send(Notification(subject="hi", body_text="body")) is True
    # The log record should contain at least our subject or body somewhere
    full = " ".join(rec.getMessage() for rec in caplog.records)
    assert "hi" in full or "body" in full


def test_logging_notifier_respects_severity(caplog):
    with caplog.at_level(logging.WARNING, logger="barelyswingtrade.notify"):
        n = LoggingNotifier()
        n.send(Notification(subject="bad", body_text="body", severity="critical"))
    levels = [r.levelno for r in caplog.records]
    assert logging.CRITICAL in levels


# ----------------------------------------------------------------------
# DiscordNotifier
# ----------------------------------------------------------------------
def _mock_http_success():
    """Build a mock urlopen response with status 204."""
    cm = MagicMock()
    cm.__enter__.return_value.status = 204
    cm.__exit__.return_value = False
    return cm


def test_discord_notifier_posts_json_to_webhook():
    captured: dict = {}

    def fake_urlopen(req, timeout=None):
        captured["url"] = req.full_url
        captured["data"] = json.loads(req.data.decode("utf-8"))
        captured["headers"] = {k.lower(): v for k, v in req.header_items()}
        return _mock_http_success()

    with patch("app.notify.notifier.urlrequest.urlopen", side_effect=fake_urlopen):
        n = DiscordNotifier("https://discord.com/api/webhooks/TEST/abc")
        ok = n.send(Notification(
            subject="Test signal",
            body_text="NVDA buy 50 shares",
            severity="info",
            fields={"Ticker": "NVDA", "Quality": "A"},
        ))

    assert ok is True
    assert captured["url"] == "https://discord.com/api/webhooks/TEST/abc"
    assert captured["headers"].get("content-type") == "application/json"
    assert "embeds" in captured["data"]
    embed = captured["data"]["embeds"][0]
    assert embed["title"] == "Test signal"
    assert "NVDA buy 50 shares" in embed["description"]
    field_names = [f["name"] for f in embed["fields"]]
    assert "Ticker" in field_names and "Quality" in field_names


def test_discord_notifier_handles_http_failure():
    """Network errors must not raise - they return False."""
    from urllib.error import URLError

    with patch(
        "app.notify.notifier.urlrequest.urlopen",
        side_effect=URLError("connection refused"),
    ):
        n = DiscordNotifier("https://discord.com/api/webhooks/TEST/abc")
        assert n.send(Notification(subject="x", body_text="y")) is False


def test_discord_notifier_empty_url_returns_false():
    n = DiscordNotifier("")
    assert n.send(Notification(subject="x", body_text="y")) is False


def test_discord_notifier_severity_colors():
    """Different severities should map to different embed colors."""
    captured_payloads: list[dict] = []

    def fake_urlopen(req, timeout=None):
        captured_payloads.append(json.loads(req.data.decode("utf-8")))
        return _mock_http_success()

    n = DiscordNotifier("https://discord.com/api/webhooks/TEST/abc")
    with patch("app.notify.notifier.urlrequest.urlopen", side_effect=fake_urlopen):
        n.send(Notification(subject="a", body_text="b", severity="info"))
        n.send(Notification(subject="a", body_text="b", severity="warning"))
        n.send(Notification(subject="a", body_text="b", severity="critical"))

    colors = [p["embeds"][0]["color"] for p in captured_payloads]
    assert len(set(colors)) == 3, "info/warning/critical should have distinct colors"


# ----------------------------------------------------------------------
# NtfyNotifier
# ----------------------------------------------------------------------
def test_ntfy_notifier_posts_to_topic():
    captured: dict = {}

    def fake_urlopen(req, timeout=None):
        captured["url"] = req.full_url
        captured["data"] = req.data.decode("utf-8")
        captured["headers"] = {k.lower(): v for k, v in req.header_items()}
        return _mock_http_success()

    with patch("app.notify.notifier.urlrequest.urlopen", side_effect=fake_urlopen):
        n = NtfyNotifier("https://ntfy.sh/barelyswing-test-abc123")
        ok = n.send(Notification(
            subject="Stop hit",
            body_text="NVDA stopped at 215.30",
            severity="warning",
            tags=["chart_with_downwards_trend"],
        ))

    assert ok is True
    assert captured["url"] == "https://ntfy.sh/barelyswing-test-abc123"
    assert captured["data"] == "NVDA stopped at 215.30"
    assert captured["headers"].get("title") == "Stop hit"
    assert captured["headers"].get("priority") == "4"  # warning
    assert "chart_with_downwards_trend" in captured["headers"].get("tags", "")


def test_ntfy_notifier_critical_priority_is_5():
    captured: dict = {}

    def fake_urlopen(req, timeout=None):
        captured["headers"] = {k.lower(): v for k, v in req.header_items()}
        return _mock_http_success()

    with patch("app.notify.notifier.urlrequest.urlopen", side_effect=fake_urlopen):
        n = NtfyNotifier("https://ntfy.sh/barelyswing-test")
        n.send(Notification(subject="x", body_text="y", severity="critical"))
    assert captured["headers"].get("priority") == "5"


def test_ntfy_notifier_handles_http_failure():
    from urllib.error import URLError

    with patch(
        "app.notify.notifier.urlrequest.urlopen",
        side_effect=URLError("timeout"),
    ):
        n = NtfyNotifier("https://ntfy.sh/barelyswing-test")
        assert n.send(Notification(subject="x", body_text="y")) is False


def test_ntfy_notifier_empty_url_returns_false():
    n = NtfyNotifier("")
    assert n.send(Notification(subject="x", body_text="y")) is False


# ----------------------------------------------------------------------
# NotifierGroup
# ----------------------------------------------------------------------
def test_notifier_group_returns_true_if_any_succeed():
    class AlwaysFails:
        def send(self, notification):
            return False

    group = NotifierGroup([AlwaysFails(), LoggingNotifier()])
    assert group.send(Notification(subject="x", body_text="y")) is True


def test_notifier_group_isolates_failures():
    """A notifier that raises must not bring down the others."""

    class BrokenNotifier:
        def send(self, notification):
            raise RuntimeError("boom")

    group = NotifierGroup([BrokenNotifier(), LoggingNotifier()])
    assert group.send(Notification(subject="x", body_text="y")) is True


def test_notifier_group_returns_false_if_all_fail():
    class BrokenNotifier:
        def send(self, notification):
            raise RuntimeError("boom")

    group = NotifierGroup([BrokenNotifier(), BrokenNotifier()])
    assert group.send(Notification(subject="x", body_text="y")) is False


# ----------------------------------------------------------------------
# notifier_for_channel (factory)
# ----------------------------------------------------------------------
def test_factory_briefing_with_discord_configured():
    """When DISCORD_WEBHOOK_BRIEFINGS is set, factory includes DiscordNotifier."""
    with patch("app.config.get_settings") as mock_settings:
        s = MagicMock()
        s.discord_webhook_briefings = "https://discord.com/api/webhooks/X/Y"
        s.discord_webhook_errors = ""
        s.ntfy_topic_url = ""
        mock_settings.return_value = s

        notifier = notifier_for_channel("briefing")
        assert isinstance(notifier, NotifierGroup)
        types = [type(n).__name__ for n in notifier._notifiers]
        assert "LoggingNotifier" in types
        assert "DiscordNotifier" in types


def test_factory_quick_uses_ntfy_not_discord():
    with patch("app.config.get_settings") as mock_settings:
        s = MagicMock()
        s.discord_webhook_briefings = "https://discord.com/api/webhooks/X/Y"
        s.discord_webhook_errors = ""
        s.ntfy_topic_url = "https://ntfy.sh/test"
        mock_settings.return_value = s

        notifier = notifier_for_channel("quick")
        types = [type(n).__name__ for n in notifier._notifiers]
        assert "NtfyNotifier" in types
        assert "DiscordNotifier" not in types


def test_factory_error_uses_both_ntfy_and_discord_errors():
    with patch("app.config.get_settings") as mock_settings:
        s = MagicMock()
        s.discord_webhook_briefings = ""
        s.discord_webhook_errors = "https://discord.com/api/webhooks/ERR/Y"
        s.ntfy_topic_url = "https://ntfy.sh/test"
        mock_settings.return_value = s

        notifier = notifier_for_channel("error")
        types = [type(n).__name__ for n in notifier._notifiers]
        assert "NtfyNotifier" in types
        assert "DiscordNotifier" in types


def test_factory_with_nothing_configured_falls_back_to_logging_only():
    with patch("app.config.get_settings") as mock_settings:
        s = MagicMock()
        s.discord_webhook_briefings = ""
        s.discord_webhook_errors = ""
        s.ntfy_topic_url = ""
        mock_settings.return_value = s

        notifier = notifier_for_channel("briefing")
        types = [type(n).__name__ for n in notifier._notifiers]
        # Should still work - just logs
        assert types == ["LoggingNotifier"]
        # And sending still succeeds because logging always succeeds
        assert notifier.send(Notification(subject="x", body_text="y")) is True
