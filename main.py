"""Entrypoint for the Instagram group bot."""

from __future__ import annotations

import logging
import os
import signal
import sys

from dotenv import load_dotenv


def _configure_logging() -> None:
    """Configure logging once, honouring LOG_LEVEL from the environment."""
    level_name = os.getenv("LOG_LEVEL", "INFO").strip().upper()
    level = getattr(logging, level_name, logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)-8s %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        stream=sys.stdout,
    )


def main() -> int:
    # load_dotenv first so LOG_LEVEL is visible before logging is configured.
    load_dotenv()
    _configure_logging()
    log = logging.getLogger("ig-gc-bot")

    # Imported after logging is up so import-time errors get a proper trace.
    from bot import run_bot

    log.info("Starting Instagram group bot")
    try:
        run_bot()
    except KeyboardInterrupt:
        log.info("Shutdown requested.")
    return 0


if __name__ == "__main__":
    # Graceful SIGTERM (e.g. systemd, docker stop) — same as Ctrl+C.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except Exception:
        logging.getLogger("ig-gc-bot").exception("Fatal startup error")
        sys.exit(1)