"""
FC-02: the outbox worker. Sends the events the service wrote to its outbox, and keeps
trying while the message bus is down.

    python manage.py publish_outbox            # a loop, until stopped
    python manage.py publish_outbox --once     # one round, then exit

The loop also deletes, once a day, what is past its retention (G-131, see purge_old).
"""

import time

import structlog
from django.core.management.base import BaseCommand

from genmo_fb_common.outbox.service import publish_pending, purge_old

logger = structlog.get_logger(__name__)

PURGE_EVERY_SECONDS = 24 * 60 * 60
PURGE_BATCHES = 5  # in one round: a big backlog must not hold up the events


class Command(BaseCommand):
    help = "Send the events waiting in the outbox to the message bus (FC-02)."

    def add_arguments(self, parser):
        parser.add_argument("--interval", type=float, default=2.0)
        parser.add_argument("--batch", type=int, default=100)
        parser.add_argument("--once", action="store_true")

    def handle(self, *args, interval, batch, once, **options):
        purge_at = time.monotonic()  # at the start, then once a day
        while True:
            result = publish_pending(limit=batch)
            if result["sent"] or result["failed"]:
                self.stdout.write(str(result))
            if once:
                return
            if time.monotonic() >= purge_at:
                purge_at = time.monotonic() + PURGE_EVERY_SECONDS
                try:
                    if any(purge_old(PURGE_BATCHES).values()):
                        purge_at = time.monotonic()  # there may be more: next round
                except Exception as error:  # noqa: BLE001 - sending events comes first
                    logger.error("old_events_not_purged", error=type(error).__name__)
            time.sleep(interval)
