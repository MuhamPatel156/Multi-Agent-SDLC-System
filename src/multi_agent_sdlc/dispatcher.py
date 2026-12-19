"""Separate transactional outbox publisher process."""

import argparse
import logging
import signal
import time
from typing import Any

from multi_agent_sdlc.communication.outbox import database_consumer, dispatch_pending
from multi_agent_sdlc.core.logging import configure_logging
from multi_agent_sdlc.core.settings import get_settings, validate_production_settings
from multi_agent_sdlc.database.base import Base
from multi_agent_sdlc.database.session import SessionLocal, engine
from multi_agent_sdlc.domain.services import ensure_running

dispatcher_logger = logging.getLogger("multi_agent_sdlc.dispatcher")


def run_once():
    if get_settings().app_env == "development":
        Base.metadata.create_all(engine)
    with SessionLocal() as db:
        ensure_running(db)
        count = dispatch_pending(
            db,
            lambda kind, aggregate, payload, key: database_consumer(
                db, kind, aggregate, payload, key
            ),
        )
        db.commit()
        return count


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--poll-seconds", type=float, default=2.0)
    args = parser.parse_args()
    settings = get_settings()
    configure_logging(settings.log_level)
    validate_production_settings(settings, require_http_auth=False)
    stop = {"flag": False}

    def _handle_stop(_signum: int, _frame: Any) -> None:
        stop["flag"] = True

    signal.signal(signal.SIGTERM, _handle_stop)
    signal.signal(signal.SIGINT, _handle_stop)
    dispatcher_logger.info("SDLC dispatcher started (once=%s)", args.once)
    try:
        while not stop["flag"]:
            try:
                count = run_once()
            except PermissionError as exc:
                if args.once:
                    raise SystemExit(f"Dispatcher paused: {exc}") from exc
                dispatcher_logger.info("Dispatcher paused: %s", exc)
                time.sleep(args.poll_seconds)
                continue
            if args.once:
                print(f"Published {count} outbox event(s)")
                return
            if not count:
                time.sleep(args.poll_seconds)
    finally:
        engine.dispose()
        dispatcher_logger.info("SDLC dispatcher stopped cleanly.")


if __name__ == "__main__":
    main()
