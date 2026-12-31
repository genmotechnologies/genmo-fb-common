"""
Idempotent consumers (FC-03): a consumer records the event_ids it has handled and
ignores repeats, so an event sent twice (a retry, a broker redelivery) acts once.

    from genmo_fb_common.consumers import handle_once, parse_event

    def on_message(body):
        event = parse_event(body)
        handle_once("gamification.chore-rewards", event, pay_the_reward)

The handler and the record share one database transaction: if the handler fails, nothing
is recorded and the event is handled when it is delivered again. Needs
"genmo_fb_common.outbox" in INSTALLED_APPS.

No event is lost (G-125): one that cannot be handled goes back to its queue once, and when it
fails again it is kept in the queue `<queue>.dead`, not dropped. Somebody looks at it there
and moves it back when the cause is fixed.

    from genmo_fb_common.consumers import declare_dead_queue, refuse, refuse_kombu

    declare_dead_queue(channel, QUEUE)                       # at start, so it is there to watch
    declare_dead_queue_kombu(connection, QUEUE)              # the same, in a kombu consumer
    refuse(channel, method, body, QUEUE, reason="...")       # a pika consumer
    refuse_kombu(message, QUEUE, reason="...")               # a kombu consumer
    keep_dead(QUEUE, event, routing_key, reason="...")       # a task that has given up

`retry=False` skips the second try, for a message no retry can fix (not JSON). An outage (the
database is away) is not a failure of the event: put it back without counting, as before.

A whole consumer, for a service that has none yet:

    consume("chores-service.family-events", {"family.deleted": clean_up})
"""

import json
import time
from typing import Callable, Dict, Optional, Union

import pika
import structlog
from django.db import (
    IntegrityError,
    InterfaceError,
    OperationalError,
    close_old_connections,
    transaction,
)

from . import events, schemas

logger = structlog.get_logger(__name__)


def parse_event(body: Union[bytes, str, dict]) -> "events.EventPayload":
    """
    Read an event from a message body, in the current or the old envelope, and check it
    against its schema (as GENMO_EVENT_SCHEMA_ENFORCEMENT says). Raises EventSchemaError
    for a body that is not an event at all.
    """
    try:
        raw = body if isinstance(body, dict) else json.loads(body)
        payload = events.EventPayload.from_dict(raw)
    except (ValueError, KeyError, TypeError, AttributeError) as error:
        raise schemas.EventSchemaError(f"not an event: {error}") from error
    events.validate_event(payload)
    return payload


def handle_once(consumer: str, event: "events.EventPayload", handler: Callable) -> bool:
    """
    Run `handler(event)` unless this `consumer` already handled this event. Returns True
    when it ran and False for a repeat. `consumer` names the handler, so two consumers in
    one service each handle the same event once.
    """
    from .outbox.models import ProcessedEvent

    with transaction.atomic():
        try:
            # A savepoint, so a repeat does not poison the surrounding transaction.
            with transaction.atomic():
                ProcessedEvent.objects.create(
                    consumer=consumer, event_id=event.event_id
                )
        except IntegrityError:
            logger.info(
                "event_already_handled", consumer=consumer, event_id=event.event_id
            )
            return False
        handler(event)
    return True


DEAD_SUFFIX = ".dead"
# before a message that could not be kept goes back: the broker just failed, so not at once
PUT_BACK_DELAY_SECONDS = 1.0


def dead_queue(queue: str) -> str:
    """The queue that keeps what a consumer of `queue` could not handle."""
    return f"{queue}{DEAD_SUFFIX}"


def declare_dead_queue(channel, queue: str) -> None:
    """Make the dead-letter queue of `queue` (a pika channel). Safe to repeat."""
    channel.queue_declare(queue=dead_queue(queue), durable=True)


def declare_dead_queue_kombu(connection, queue: str) -> None:
    """`declare_dead_queue` for a kombu consumer (a kombu Connection)."""
    from kombu import Queue

    Queue(dead_queue(queue), durable=True).bind(connection.default_channel).declare()


def keep_dead(
    queue: str,
    body: Union[bytes, str, dict],
    routing_key: Optional[str],
    reason: str,
) -> None:
    """
    Put a message in the dead-letter queue of `queue`, as it came, with the headers
    `original_routing_key`, `reason` and `failed_at`. Raises if the broker did not take it,
    so the caller must not acknowledge the message before this returned.

    `reason` is a short text for the operator (an exception's class name): it is written in
    the log too, so never put the event's data in it.
    """
    if isinstance(body, dict):
        body = json.dumps(body)
    # a connection of its own: this is rare, and the consumer's channel keeps its settings
    connection = events.get_rabbitmq_connection()
    try:
        channel = connection.channel()
        channel.confirm_delivery()
        declare_dead_queue(channel, queue)
        channel.basic_publish(
            exchange="",
            routing_key=dead_queue(queue),
            body=body,
            properties=pika.BasicProperties(
                delivery_mode=2,
                content_type="application/json",
                headers={
                    "original_routing_key": routing_key or "",
                    "reason": reason,
                    "failed_at": events.utc_now(),
                },
            ),
            mandatory=True,
        )
    finally:
        connection.close()
    logger.error(
        "event_dead_lettered",
        queue=dead_queue(queue),
        routing_key=routing_key,
        reason=reason,
    )


def _refuse(put_back, done, redelivered, retry, queue, body, routing_key, reason):
    if retry and not redelivered:
        logger.warning(
            "event_retried", queue=queue, routing_key=routing_key, reason=reason
        )
        put_back()
        return "retried"
    try:
        keep_dead(queue, body, routing_key, reason)
    except (
        Exception
    ) as error:  # noqa: BLE001 - whatever it is, the event is not dropped
        logger.error(
            "event_dead_letter_failed",
            queue=queue,
            routing_key=routing_key,
            error=type(error).__name__,
        )
        time.sleep(PUT_BACK_DELAY_SECONDS)
        put_back()
        return "put_back"
    done()
    return "dead"


def refuse(channel, method, body, queue: str, reason: str, retry: bool = True) -> str:
    """
    A pika consumer could not handle this message: back to the queue the first time, to the
    dead-letter queue the second. Settles the message either way, and returns "retried",
    "dead", or "put_back" when it could not be kept.
    """
    return _refuse(
        lambda: channel.basic_nack(delivery_tag=method.delivery_tag, requeue=True),
        lambda: channel.basic_ack(delivery_tag=method.delivery_tag),
        method.redelivered,
        retry,
        queue,
        body,
        method.routing_key,
        reason,
    )


def refuse_kombu(message, queue: str, reason: str, retry: bool = True) -> str:
    """`refuse` for a kombu consumer."""
    return _refuse(
        message.requeue,
        message.ack,
        message.delivery_info.get("redelivered"),
        retry,
        queue,
        message.body,
        message.delivery_info.get("routing_key"),
        reason,
    )


def consume(
    queue: str,
    handlers: Dict[str, Callable],
    max_messages: Optional[int] = None,
    connection=None,
) -> int:
    """
    Hear the event types in `handlers` ({event_type: handler(event)}) on `queue` until stopped
    (or after `max_messages`, for tests). Returns how many messages were handled.

    A message that is not a valid event is kept in `<queue>.dead`; one whose handler fails is
    tried once more and then kept there (G-125). When the database or the broker is away the
    process ends with the message unacknowledged, so it is delivered again after the restart.
    """
    connection = connection or events.get_rabbitmq_connection()
    handled = 0
    try:
        channel = connection.channel()
        channel.exchange_declare(
            exchange=events.EXCHANGE, exchange_type="topic", durable=True
        )
        channel.queue_declare(queue=queue, durable=True)
        declare_dead_queue(channel, queue)
        for event_type in handlers:
            channel.queue_bind(
                queue=queue, exchange=events.EXCHANGE, routing_key=event_type
            )
        channel.basic_qos(prefetch_count=1)
        for method, _properties, body in channel.consume(queue):
            close_old_connections()  # one the database dropped while it was quiet
            try:
                event = parse_event(body)
                handler = handlers.get(event.event_type)
                if handler is not None:
                    handler(event)
            except schemas.EventSchemaError as error:
                logger.error("event_refused", queue=queue, error=str(error))
                refuse(channel, method, body, queue, "not a valid event", retry=False)
            except (OperationalError, InterfaceError):
                raise
            except Exception as error:  # noqa: BLE001 - kept, never dropped
                # PL9: the kind of error, not its text (it may name a customer)
                logger.error("event_failed", queue=queue, error=type(error).__name__)
                refuse(channel, method, body, queue, type(error).__name__)
            else:
                channel.basic_ack(method.delivery_tag)
            handled += 1
            if max_messages is not None and handled >= max_messages:
                break
    finally:
        connection.close()
    return handled
