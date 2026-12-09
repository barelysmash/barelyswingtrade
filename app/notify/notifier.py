"""
Notification channels for daily reports.

Design principle: a failed notification must NEVER block signal generation.
Signals are always persisted to SQLite first; notifications are a best-effort
layer on top.

Channels:
  - LoggingNotifier   : always-on, writes to logs/. The safe default.
  - DiscordNotifier   : posts to a Discord webhook. Rich formatting via embeds.
  - NtfyNotifier      : posts to an ntfy topic. Short push notifications.
  - NotifierGroup     : composes multiple; isolated failures.

Routing convention (see notifier_for_channel):
  - "briefing"     -> Discord briefings channel (postclose, premarket-late)
  - "quick"        -> ntfy (premarket-early, midday)
  - "error"        -> ntfy + Discord errors channel (scan failures)

All HTTP work uses a short timeout and swallows exceptions so a flaky
network never blocks a scan. We log the failure but return False.
"""
from __future__ import annotations

import json
import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Literal
from urllib import error as urlerror
from urllib import request as urlrequest

Severity = Literal["info", "warning", "critical"]
Channel = Literal["briefing", "quick", "error"]

# Per-channel HTTP timeout. Notifications should never delay a scan more
# than a few seconds even if the upstream is dead.
HTTP_TIMEOUT_SECONDS = 5.0


@dataclass
class Notification:
    """Generic notification payload. Channel-agnostic."""
    subject: str
    body_text: str
    severity: Severity = "info"
    # Optional structured data for channels that support it (Discord embeds).
    fields: dict[str, str] = field(default_factory=dict)
    # Tags for ntfy (and ignored by other channels). Examples: "rotating_light"
    # for errors, "chart_with_upwards_trend" for new BUY signals.
    tags: list[str] = field(default_factory=list)


class Notifier(ABC):
    """Base class for notification channels."""

    @abstractmethod
    def send(self, notification: Notification) -> bool:
        """Returns True on success, False on failure. Must never raise."""
        ...


# ----------------------------------------------------------------------
# Logging - always-on, can never fail
# ----------------------------------------------------------------------
class LoggingNotifier(Notifier):
    """Writes notifications to a logger. Always succeeds.

    The safe default for any scan script - guarantees that even if every
    external notification channel is down, the briefing is at least in
    the log file for later review.
    """

    def __init__(self, logger_name: str = "barelyswingtrade.notify"):
        self._log = logging.getLogger(logger_name)

    def send(self, notification: Notification) -> bool:
        level = {
            "info": logging.INFO,
            "warning": logging.WARNING,
            "critical": logging.CRITICAL,
        }.get(notification.severity, logging.INFO)
        self._log.log(
            level,
            "[%s] %s\n%s",
            notification.severity.upper(),
            notification.subject,
            notification.body_text,
        )
        return True


# ----------------------------------------------------------------------
# Discord - webhook with embed support
# ----------------------------------------------------------------------
_DISCORD_EMBED_COLORS = {
    "info": 0x3498DB,      # blue
    "warning": 0xF1C40F,   # yellow
    "critical": 0xE74C3C,  # red
}


class DiscordNotifier(Notifier):
    """Posts to a Discord webhook URL.

    Webhook format: https://discord.com/api/webhooks/<id>/<token>
    Get one via Server Settings -> Integrations -> Webhooks -> New Webhook,
    pointed at the channel you want to receive briefings (or errors).
    """

    def __init__(self, webhook_url: str):
        self._url = webhook_url
        self._log = logging.getLogger("barelyswingtrade.notify.discord")

    def send(self, notification: Notification) -> bool:
        if not self._url:
            self._log.debug("no webhook URL configured; skipping")
            return False
        payload = self._build_payload(notification)
        try:
            req = urlrequest.Request(
                self._url,
                data=json.dumps(payload).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    # Discord blocks the default Python-urllib User-Agent with 403.
                    # Their docs require webhook clients to identify themselves.
                    "User-Agent": "BarelySwingTrade-Notifier/1.0 (+https://barrygamache.com)",
                },
                method="POST",
            )
            with urlrequest.urlopen(req, timeout=HTTP_TIMEOUT_SECONDS) as resp:
                # Discord returns 204 on success
                if 200 <= resp.status < 300:
                    return True
                self._log.warning("Discord returned status %s", resp.status)
                return False
        except urlerror.URLError as exc:
            self._log.warning("Discord send failed: %s", exc)
            return False
        except Exception as exc:  # noqa: BLE001 - notifiers must never raise
            self._log.warning("Discord send unexpected error: %s", exc)
            return False

    def _build_payload(self, n: Notification) -> dict:
        # Discord embeds support up to 25 fields; we cap defensively.
        embed_fields = [
            {"name": k[:256], "value": v[:1024], "inline": True}
            for k, v in list(n.fields.items())[:25]
        ]
        embed: dict = {
            "title": n.subject[:256],
            "description": n.body_text[:4000],
            "color": _DISCORD_EMBED_COLORS.get(n.severity, _DISCORD_EMBED_COLORS["info"]),
            "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        }
        if embed_fields:
            embed["fields"] = embed_fields
        return {"embeds": [embed]}


# ----------------------------------------------------------------------
# ntfy - short push notifications
# ----------------------------------------------------------------------
_NTFY_PRIORITIES = {
    "info": 3,      # default
    "warning": 4,   # high
    "critical": 5,  # max - bypasses do-not-disturb on most clients
}


class NtfyNotifier(Notifier):
    """Posts to an ntfy topic URL.

    Topic URL format: https://ntfy.sh/<topic-name> for the public instance,
    or https://your-ntfy-host/<topic-name> for self-hosted.

    SECURITY NOTE: ntfy.sh topics are public by default - anyone who knows
    the topic name can read it. Use an unguessable topic name and treat the
    URL as a low-grade secret in .env.
    """

    def __init__(self, topic_url: str):
        self._url = topic_url
        self._log = logging.getLogger("barelyswingtrade.notify.ntfy")

    def send(self, notification: Notification) -> bool:
        if not self._url:
            self._log.debug("no topic URL configured; skipping")
            return False
        # ntfy uses HTTP headers for metadata; the request body is the message.
        headers = {
            "Title": notification.subject[:256],
            "Priority": str(_NTFY_PRIORITIES.get(notification.severity, 3)),
            "User-Agent": "BarelySwingTrade-Notifier/1.0",
        }
        if notification.tags:
            headers["Tags"] = ",".join(notification.tags)
        try:
            req = urlrequest.Request(
                self._url,
                data=notification.body_text.encode("utf-8"),
                headers=headers,
                method="POST",
            )
            with urlrequest.urlopen(req, timeout=HTTP_TIMEOUT_SECONDS) as resp:
                if 200 <= resp.status < 300:
                    return True
                self._log.warning("ntfy returned status %s", resp.status)
                return False
        except urlerror.URLError as exc:
            self._log.warning("ntfy send failed: %s", exc)
            return False
        except Exception as exc:  # noqa: BLE001 - notifiers must never raise
            self._log.warning("ntfy send unexpected error: %s", exc)
            return False


# ----------------------------------------------------------------------
# Composition - run multiple channels, isolate failures
# ----------------------------------------------------------------------
class NotifierGroup(Notifier):
    """Wraps multiple notifiers; tries each. Failures are isolated."""

    def __init__(self, notifiers: list[Notifier]):
        self._notifiers = notifiers
        self._log = logging.getLogger("barelyswingtrade.notify.group")

    def send(self, notification: Notification) -> bool:
        any_success = False
        for n in self._notifiers:
            try:
                if n.send(notification):
                    any_success = True
            except Exception as exc:  # noqa: BLE001
                self._log.warning(
                    "notifier %s failed: %s", type(n).__name__, exc
                )
        return any_success


# ----------------------------------------------------------------------
# Factory: returns the right notifier for a given scan's channel.
# Scan scripts call this; they don't construct notifiers directly.
# ----------------------------------------------------------------------
def notifier_for_channel(channel: Channel) -> Notifier:
    """Build the right notifier for a given purpose.

    Routing (per project decision, v0.3.2):
      briefing -> LoggingNotifier + DiscordNotifier (briefings webhook)
      quick    -> LoggingNotifier + NtfyNotifier
      error    -> LoggingNotifier + NtfyNotifier + DiscordNotifier (errors webhook)

    LoggingNotifier is always present so we always have a written record
    regardless of external service health.
    """
    # Local import to avoid circular dependency at module load
    from app.config import get_settings

    settings = get_settings()
    parts: list[Notifier] = [LoggingNotifier()]

    if channel == "briefing":
        if settings.discord_webhook_briefings:
            parts.append(DiscordNotifier(settings.discord_webhook_briefings))
    elif channel == "quick":
        if settings.ntfy_topic_url:
            parts.append(NtfyNotifier(settings.ntfy_topic_url))
    elif channel == "error":
        if settings.ntfy_topic_url:
            parts.append(NtfyNotifier(settings.ntfy_topic_url))
        if settings.discord_webhook_errors:
            parts.append(DiscordNotifier(settings.discord_webhook_errors))

    return NotifierGroup(parts)


def default_notifier() -> Notifier:
    """Convenience: the 'briefing'-class notifier. Most scans use this."""
    return notifier_for_channel("briefing")


# ----------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------
def format_report_header(title: str, generated_at: datetime | None = None) -> str:
    ts = (generated_at or datetime.now()).strftime("%Y-%m-%d %H:%M:%S %Z").strip()
    return f"{title}\nGenerated: {ts}\n" + "=" * 70 + "\n"
