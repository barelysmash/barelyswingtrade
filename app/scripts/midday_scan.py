"""Midday scan CLI - silent if no positions need attention."""
from __future__ import annotations

import logging
import sys
from pathlib import Path

from app.config import get_settings
from app.notify import Notification, notifier_for_channel
from app.scan import run_midday


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    settings = get_settings()
    db_path = Path(settings.database_url.split("///", 1)[1]).resolve()
    log = logging.getLogger("barelyswingtrade.scan.midday_cli")

    try:
        ctx, briefing = run_midday(db_path)
    except Exception as exc:  # noqa: BLE001
        err_notif = notifier_for_channel("error")
        err_notif.send(Notification(
            subject="BarelySwingTrade midday_scan failed",
            body_text=str(exc),
            severity="critical",
            tags=["rotating_light"],
        ))
        logging.exception("midday scan failed")
        return 1

    if briefing is None:
        log.info("midday scan: no attention items, no message sent")
        return 0

    notif = notifier_for_channel("quick")
    notif.send(Notification(
        subject=f"BarelySwingTrade Midday ({ctx.as_of.isoformat()})",
        body_text=briefing,
        severity="info",
    ))
    return 0


if __name__ == "__main__":
    sys.exit(main())
