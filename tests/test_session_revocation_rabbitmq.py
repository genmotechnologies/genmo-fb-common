"""
COM-045 against a real RabbitMQ: identity-service's `user.session.ended` event goes through
the platform's exchange to the service's queue, and the consumer stores the session as ended.
Runs only when GFC_TEST_RABBITMQ_URL is set, for example
amqp://genmo:genmo_dev_password@127.0.0.1:5672/ (the local stack's broker).
"""

import os
import uuid
from datetime import datetime, timezone

import pika
import pytest
from django.core.cache import cache

from genmo_fb_common import events, session_revocation
from genmo_fb_common.session_revocation import consumer

URL = os.environ.get("GFC_TEST_RABBITMQ_URL")
pytestmark = pytest.mark.skipif(not URL, reason="GFC_TEST_RABBITMQ_URL is not set")


@pytest.fixture
def queue(settings):
    """The queue the consumer would use, declared and bound before anything is sent."""
    settings.CELERY_BROKER_URL = URL
    name = f"gfc-test-{uuid.uuid4().hex[:8]}.session-revocations"
    connection = pika.BlockingConnection(pika.URLParameters(URL))
    channel = connection.channel()
    channel.exchange_declare(
        exchange=events.EXCHANGE, exchange_type="topic", durable=True
    )
    channel.queue_declare(queue=name, durable=True)
    channel.queue_bind(
        queue=name, exchange=events.EXCHANGE, routing_key="user.session.ended"
    )
    yield name
    channel.queue_delete(queue=name)
    connection.close()


def test_an_ended_session_event_makes_the_session_ended(queue):
    cache.clear()
    session_id = str(uuid.uuid4())
    events.send_event(
        events.EventPayload(
            event_type="user.session.ended",
            source_service="identity-service",
            data={
                "session_id": session_id,
                "bank_customer_id": "CUST-1",
                "ended_at": datetime.now(timezone.utc).isoformat(),
            },
        )
    )

    handled = consumer.run(queue, max_messages=1)

    assert handled == 1
    assert session_revocation.is_ended(session_id) is True
    assert session_revocation.is_ended(str(uuid.uuid4())) is False
