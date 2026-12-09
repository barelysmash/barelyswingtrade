"""Week-ahead scan CLI (Sunday evening).

Gated by the calendar so a Sunday-evening timer only sends when there's a real
trading week ahead. On a non-qualifying run (timer fires but it's not a Sunday
before a trading week, e.g. fired manually on a weekday, or a freak all-holiday
window) it logs and exits 0 without sending — a no-op, not an error.

Mirrors postclose_scan.py: load settings, resolve db_path, run the scan,
route the briefing to the Discord 'briefing' channel, route failures to 'error'.
"""
from __future__ import annotations

import logging
import sys
from datetime import date, datetime
from zoneinfo import ZoneInfo
from pathlib import Path

from app.config import get_settings
from app.data.calendar import is_sunday_before_trading_week
from app.notify import Notification, notifier_for_channel
from app.scan.weekahead import run_weekahead


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    log = logging.getLogger("barelyswingtrade.scripts.weekahead")

    # Gate: only run on a Sunday that precedes a real trading week.
    # We evaluate against the LOCAL date the timer fires (America/Chicago,
    # set in the systemd unit), so "Sunday evening CT" maps to a Sunday date.
    today = datetime.now(ZoneInfo("America/Chicago")).date()
    if not is_sunday_before_trading_week(today):
        log.info("week-ahead gate: %s (%s) is not a Sunday before a trading "
                 "week; nothing to send.", today, today.strftime("%A"))
        return 0

    settings = get_settings()
    db_path = Path(settings.database_url.split("///", 1)[1]).resolve()

    try:
        ctx, briefing = run_weekahead(db_path)
    except Exception as exc:  # noqa: BLE001
        err_notif = notifier_for_channel("error")
        err_notif.send(Notification(
            subject="BarelySwingTrade weekahead_scan failed",
            body_text=str(exc),
            severity="critical",
            tags=["rotating_light"],
        ))
        logging.exception("week-ahead scan failed")
        return 1

    notif = notifier_for_channel("briefing")
    notif.send(Notification(
        subject=f"BarelySwingTrade Week-Ahead ({ctx.as_of.isoformat()})",
        body_text=briefing,
        severity="info",
    ))
    return 0


if __name__ == "__main__":
    sys.exit(main())
