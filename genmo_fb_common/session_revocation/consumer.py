"""
The consumer of what a service must stop trusting at once: a session that ended
(`user.session.ended`, COM-045) and a family that changed (G-028, see family_cache). One queue
per service, bound to those events only.

A message that is not a valid event is refused without a retry (it would never get better).
Anything else that goes wrong (the cache cannot be written) stops the consumer with the
message still unacknowledged, so the broker hands it out again when the process is restarted.
"""

import structlog

from .. import events, family_cache, schemas
from ..consumers import parse_event
from . import EVENT_TYPE, handle_session_ended

logger = structlog.get_logger(__name__)

PREFETCH = 50
ROUTING_KEYS = (EVENT_TYPE, *family_cache.EVENT_KEYS)


def process_body(body) -> bool:
    """Apply one message; True when it was an ended session or a changed family."""
    event = parse_event(body)
    if family_cache.is_family_change(event.event_type):
        family_cache.handle_family_changed(event)
        return True
    if event.event_type != EVENT_TYPE:
        return False
    return handle_session_ended(event)


def run(queue: str, max_messages: int = None, connection=None) -> int:
    """
    Listen on `queue` until stopped (or after `max_messages`, for tests). Returns how many
    messages were handled.
    """
    connection = connection or events.get_rabbitmq_connection()
    handled = 0
    try:
        channel = connection.channel()
        channel.exchange_declare(
            exchange=events.EXCHANGE, exchange_type="topic", durable=True
        )
        channel.queue_declare(queue=queue, durable=True)
        for key in ROUTING_KEYS:
            channel.queue_bind(queue=queue, exchange=events.EXCHANGE, routing_key=key)
        channel.basic_qos(prefetch_count=PREFETCH)
        for method, _properties, body in channel.consume(queue):
            try:
                process_body(body)
            except (schemas.EventSchemaError, KeyError, TypeError, ValueError) as exc:
                logger.error("session_revocation_message_refused", error=str(exc))
                channel.basic_nack(method.delivery_tag, requeue=False)
            else:
                channel.basic_ack(method.delivery_tag)
            handled += 1
            if max_messages is not None and handled >= max_messages:
                break
    finally:
        connection.close()
    return handled
