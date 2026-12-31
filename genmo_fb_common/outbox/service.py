"""The outbox (FC-02): write an event with the change, send it afterwards, keep trying."""

import os
from datetime import timedelta

import structlog
from django.conf import settings
from django.db import connection, transaction
from django.utils import timezone

from .. import events
from .models import OutboxEvent, ProcessedEvent

logger = structlog.get_logger(__name__)

BACKOFF_SECONDS = 5
MAX_BACKOFF_SECONDS = 300
PURGE_BATCH = 1000


def enqueue(payload: "events.EventPayload") -> str:
    """Store the event. Call it inside the transaction of the change it reports."""
    events.validate_event(payload)
    OutboxEvent.objects.create(
        event_id=payload.event_id,
        event_type=payload.event_type,
        payload=payload.to_dict(),
        created_at=timezone.now(),
        next_attempt_at=timezone.now(),
    )
    return payload.event_id


def publish_pending(limit: int = 100, send=None) -> dict:
    """
    Send the events that are due, oldest first. Returns {"sent": n, "failed": n,
    "waiting": n}. The first failure ends the round, so a bus that is down is asked once,
    not once per event, and events keep their order. Rows are locked while they are sent,
    so two workers never send the same one. An event can still be sent twice if a worker
    dies between the broker's confirmation and the commit, which is why consumers record
    the event_ids they have handled (FC-03).

    shortcut: one broker connection per event; move to one per round when volume needs it.
    """
    send = send or events.send_event
    sent = failed = 0
    with transaction.atomic():
        rows = OutboxEvent.objects.select_for_update(
            # SQLite (used by some tests) has neither row locks nor SKIP LOCKED.
            skip_locked=connection.features.has_select_for_update_skip_locked
        )
        due = rows.filter(
            published_at__isnull=True, next_attempt_at__lte=timezone.now()
        ).order_by("id")[:limit]
        for row in due:
            try:
                send(events.EventPayload.from_dict(row.payload))
            except Exception as error:
                row.attempts += 1
                delay = min(BACKOFF_SECONDS * 2**row.attempts, MAX_BACKOFF_SECONDS)
                row.next_attempt_at = timezone.now() + timedelta(seconds=delay)
                row.last_error = str(error)[:300]
                row.save(update_fields=["attempts", "next_attempt_at", "last_error"])
                logger.warning(
                    "outbox_publish_failed",
                    event_id=str(row.event_id),
                    event_type=row.event_type,
                    attempts=row.attempts,
                    error=row.last_error,
                )
                failed += 1
                break
            row.published_at = timezone.now()
            row.save(update_fields=["published_at"])
            sent += 1
    waiting = OutboxEvent.objects.filter(published_at__isnull=True).count()
    return {"sent": sent, "failed": failed, "waiting": waiting}


def _keep_days(name: str, default: int) -> int:
    """The Django setting `name`, else the environment variable, else the default."""
    value = getattr(settings, name, None)
    if value in (None, ""):
        value = os.getenv(name)
    return default if value in (None, "") else int(value)


def _delete_in_batches(queryset, most: int | None) -> int:
    """PURGE_BATCH rows at a time, so no statement is huge; at most `most` batches."""
    total = batches = 0
    while most is None or batches < most:
        batches += 1
        ids = list(queryset.values_list("pk", flat=True)[:PURGE_BATCH])
        if not ids:
            return total
        queryset.model.objects.filter(pk__in=ids).delete()
        total += len(ids)
    return total


def purge_old(most: int | None = None) -> dict:
    """
    G-131: delete what these tables no longer need, or they only grow. `publish_outbox` does it
    once a day; `manage.py purge_events` does it by hand.

    - A sent event GENMO_OUTBOX_KEEP_DAYS (30) after it was sent. One still waiting is never
      deleted, however old.
    - The id of a handled event GENMO_PROCESSED_EVENT_KEEP_DAYS (90) after it was handled: a
      repeat that old does not come. Keep it longer than a dead letter may wait.

    0 keeps them for ever. With `most` it stops after so many batches of each table; what is
    left is for the next call.
    """
    now = timezone.now()
    done = {"outbox": 0, "processed_events": 0}
    outbox_days = _keep_days("GENMO_OUTBOX_KEEP_DAYS", 30)
    if outbox_days > 0:
        done["outbox"] = _delete_in_batches(
            OutboxEvent.objects.filter(
                published_at__lt=now - timedelta(days=outbox_days)
            ),
            most,
        )
    processed_days = _keep_days("GENMO_PROCESSED_EVENT_KEEP_DAYS", 90)
    if processed_days > 0:
        done["processed_events"] = _delete_in_batches(
            ProcessedEvent.objects.filter(
                processed_at__lt=now - timedelta(days=processed_days)
            ),
            most,
        )
    if any(done.values()):
        logger.info("old_events_purged", **done)
    return done
