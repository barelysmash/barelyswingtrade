"""Premarket scan CLI - both early and late modes."""
from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

from app.config import get_settings
from app.notify import Notification, notifier_for_channel
from app.scan import run_premarket


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Premarket scan")
    p.add_argument("--mode", choices=["early", "late"], required=True)
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    settings = get_settings()
    db_path = Path(settings.database_url.split("///", 1)[1]).resolve()

    try:
        ctx, briefing = run_premarket(db_path, args.mode)
    except Exception as exc:  # noqa: BLE001
        err_notif = notifier_for_channel("error")
        err_notif.send(Notification(
            subject=f"BarelySwingTrade premarket_scan ({args.mode}) failed",
            body_text=str(exc),
            severity="critical",
            tags=["rotating_light"],
        ))
        logging.exception("premarket scan failed")
        return 1

    # Channel: early -> ntfy (lightweight quick); late -> discord briefing
    channel = "briefing" if args.mode == "late" else "quick"
    notif = notifier_for_channel(channel)
    notif.send(Notification(
        subject=f"BarelySwingTrade Premarket {args.mode.title()} ({ctx.as_of.isoformat()})",
        body_text=briefing,
        severity="info",
    ))
    return 0


if __name__ == "__main__":
    sys.exit(main())
