"""Post-close scan CLI."""
from __future__ import annotations

import logging
import sys
from pathlib import Path

from app.config import get_settings
from app.notify import Notification, notifier_for_channel
from app.scan import run_postclose


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    settings = get_settings()
    db_path = Path(settings.database_url.split("///", 1)[1]).resolve()

    try:
        ctx, briefing = run_postclose(db_path)
    except Exception as exc:  # noqa: BLE001
        err_notif = notifier_for_channel("error")
        err_notif.send(Notification(
            subject="BarelySwingTrade postclose_scan failed",
            body_text=str(exc),
            severity="critical",
            tags=["rotating_light"],
        ))
        logging.exception("postclose scan failed")
        return 1

    notif = notifier_for_channel("briefing")
    notif.send(Notification(
        subject=f"BarelySwingTrade Post-Close ({ctx.as_of.isoformat()})",
        body_text=briefing,
        severity="info",
    ))
    return 0


if __name__ == "__main__":
    sys.exit(main())
