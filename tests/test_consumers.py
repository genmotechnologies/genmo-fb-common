"""
Idempotent consumers (FC-03): the same event delivered twice acts once.
"""

import json
import os
import uuid
from unittest.mock import MagicMock, patch

import pika
import pytest
from django.db import OperationalError

from genmo_fb_common import consumers, schemas
from genmo_fb_common.consumers import (
    declare_dead_queue_kombu,
    handle_once,
    keep_dead,
    parse_event,
    refuse,
    refuse_kombu,
)
from genmo_fb_common.outbox.models import ProcessedEvent
from tests.helpers import widget

pytestmark = pytest.mark.django_db


def test_a_repeat_of_the_same_event_runs_the_handler_once(widgets):
    paid = []
    event = widget()
    assert handle_once("rewards", event, paid.append) is True
    assert handle_once("rewards", event, paid.append) is False
    assert [e.event_id for e in paid] == [event.event_id]


def test_two_consumers_each_handle_the_same_event_once(widgets):
    seen = []
    event = widget()
    handle_once("rewards", event, lambda e: seen.append("rewards"))
    handle_once("badges", event, lambda e: seen.append("badges"))
    handle_once("badges", event, lambda e: seen.append("badges"))
    assert seen == ["rewards", "badges"]


def test_a_failing_handler_records_nothing_so_the_redelivery_is_handled(
    widgets,
):
    event = widget()
    calls = []

    def flaky(e):
        calls.append(e)
        if len(calls) == 1:
            raise RuntimeError("database hiccup")

    with pytest.raises(RuntimeError):
        handle_once("rewards", event, flaky)
    assert ProcessedEvent.objects.count() == 0
    assert handle_once("rewards", event, flaky) is True
    assert len(calls) == 2


def test_the_handlers_own_writes_roll_back_with_its_failure(widgets):
    def writes_then_fails(e):
        ProcessedEvent.objects.create(consumer="side-effect", event_id="x")
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        handle_once("rewards", widget(), writes_then_fails)
    assert ProcessedEvent.objects.count() == 0


def test_parse_event_reads_the_current_envelope(widgets):
    event = widget()
    parsed = parse_event(event.to_json().encode())
    assert parsed.event_id == event.event_id and parsed.data == event.data


def test_parse_event_reads_the_old_envelope(widgets):
    old = {
        "event_id": "6f1b6c64-6d38-4f9e-8e60-0f1f1b0e8f11",
        "event_type": "widget.made",
        "source_service": "widget-service",
        "data": {"widget_id": "w-1"},
        "timestamp": "2026-10-22T09:30:00.000000Z",
        "version": "1.0",
    }
    parsed = parse_event(json.dumps(old))
    assert parsed.occurred_at == old["timestamp"] and parsed.version == 1


@pytest.mark.parametrize("body", ["not json", "[]", '{"event_type": "widget.made"}'])
def test_parse_event_refuses_what_is_not_an_event(widgets, body):
    with pytest.raises(schemas.EventSchemaError, match="not an event"):
        parse_event(body)


def test_parse_event_checks_the_schema(widgets):
    bad = widget().to_dict()
    bad["data"] = {"wrong": 1}
    with pytest.raises(schemas.EventSchemaError):
        parse_event(bad)


class TestNoEventIsLost:
    """G-125: once more, then the dead-letter queue; never dropped."""

    @pytest.fixture
    def broker(self):
        with patch.object(consumers.events, "get_rabbitmq_connection") as connect:
            yield connect.return_value

    @pytest.fixture(autouse=True)
    def no_waiting(self):
        with patch.object(consumers.time, "sleep"):
            yield

    def _pika(self, redelivered):
        channel = MagicMock()
        method = MagicMock(
            delivery_tag=7, redelivered=redelivered, routing_key="widget.made"
        )
        return channel, method

    def test_the_first_failure_goes_back_to_the_queue(self, broker):
        channel, method = self._pika(redelivered=False)

        assert refuse(channel, method, b"{}", "q", "KeyError") == "retried"

        channel.basic_nack.assert_called_once_with(delivery_tag=7, requeue=True)
        assert not channel.basic_ack.called and not broker.channel.called

    def test_the_second_is_kept_then_acknowledged(self, broker):
        channel, method = self._pika(redelivered=True)
        kept = broker.channel.return_value
        kept.basic_publish.side_effect = lambda **_: (
            channel.basic_ack.assert_not_called()
        )

        assert refuse(channel, method, b'{"a": 1}', "q", "KeyError") == "dead"

        channel.basic_ack.assert_called_once_with(delivery_tag=7)
        kept.confirm_delivery.assert_called_once()
        kept.queue_declare.assert_called_once_with(queue="q.dead", durable=True)
        sent = kept.basic_publish.call_args.kwargs
        assert (sent["exchange"], sent["routing_key"]) == ("", "q.dead")
        assert sent["body"] == b'{"a": 1}' and sent["mandatory"] is True
        assert sent["properties"].delivery_mode == 2
        assert sent["properties"].headers["original_routing_key"] == "widget.made"
        assert sent["properties"].headers["reason"] == "KeyError"
        broker.close.assert_called_once()

    def test_what_no_retry_can_fix_is_kept_at_once(self, broker):
        channel, method = self._pika(redelivered=False)

        assert refuse(channel, method, b"x", "q", "not JSON", retry=False) == "dead"

        assert not channel.basic_nack.called

    def test_one_that_cannot_be_kept_goes_back(self, broker):
        broker.channel.return_value.basic_publish.side_effect = OSError("gone")
        channel, method = self._pika(redelivered=True)

        assert refuse(channel, method, b"{}", "q", "KeyError") == "put_back"

        channel.basic_nack.assert_called_once_with(delivery_tag=7, requeue=True)
        assert not channel.basic_ack.called

    def _kombu(self, redelivered):
        return MagicMock(
            body='{"a": 1}',
            delivery_info={"redelivered": redelivered, "routing_key": "widget.made"},
        )

    def test_a_kombu_message_too(self, broker):
        first, second = self._kombu(False), self._kombu(True)

        assert refuse_kombu(first, "q", "KeyError") == "retried"
        assert refuse_kombu(second, "q", "KeyError") == "dead"

        first.requeue.assert_called_once()
        assert not first.ack.called and not second.requeue.called
        second.ack.assert_called_once()
        sent = broker.channel.return_value.basic_publish.call_args.kwargs
        assert sent["body"] == '{"a": 1}'

    def test_a_kombu_consumer_makes_the_dead_queue_at_start(self):
        connection = MagicMock()

        with patch("kombu.Queue") as queue:
            declare_dead_queue_kombu(connection, "q")

        queue.assert_called_once_with("q.dead", durable=True)
        queue.return_value.bind.assert_called_once_with(connection.default_channel)
        queue.return_value.bind.return_value.declare.assert_called_once_with()

    def test_a_task_that_gave_up_keeps_the_event_it_has(self, broker):
        keep_dead("q", {"event_id": "e1"}, "widget.made", "KeyError")

        sent = broker.channel.return_value.basic_publish.call_args.kwargs
        assert json.loads(sent["body"]) == {"event_id": "e1"}

    def test_the_event_is_not_in_the_log(self, broker):
        with patch.object(consumers, "logger") as log:
            keep_dead("q", {"name": "Sami"}, "widget.made", "KeyError")

        assert "Sami" not in str(log.mock_calls)


@pytest.mark.skipif(
    not os.environ.get("GFC_TEST_RABBITMQ_URL"),
    reason="GFC_TEST_RABBITMQ_URL is not set",
)
def test_a_poison_message_ends_in_the_real_dead_queue(settings):
    url = settings.CELERY_BROKER_URL = os.environ["GFC_TEST_RABBITMQ_URL"]
    queue = f"gfc-test-{uuid.uuid4().hex[:8]}"
    connection = pika.BlockingConnection(pika.URLParameters(url))
    channel = connection.channel()
    try:
        channel.queue_declare(queue=queue, durable=True)
        channel.basic_publish("", queue, b'{"poison": true}')
        outcomes = []
        for method, _props, body in channel.consume(queue, inactivity_timeout=5):
            if method is None:
                break
            outcomes.append(refuse(channel, method, body, queue, "Poison"))
            if len(outcomes) == 2:
                break
        assert outcomes == ["retried", "dead"]
        _, props, body = channel.basic_get(f"{queue}.dead", auto_ack=True)
        assert body == b'{"poison": true}'
        assert props.headers["original_routing_key"] == queue
        channel.cancel()
        assert (
            channel.queue_declare(queue=queue, passive=True).method.message_count == 0
        )
    finally:
        for name in (queue, f"{queue}.dead"):
            channel.queue_delete(queue=name)
        connection.close()


# --- a whole consumer (G-130) ---------------------------------------------------------


def broker(*bodies, redelivered=False):
    connection = MagicMock()
    connection.channel.return_value.consume.return_value = [
        (
            MagicMock(delivery_tag=n, redelivered=redelivered, routing_key="widget"),
            None,
            body,
        )
        for n, body in enumerate(bodies, 1)
    ]
    return connection, connection.channel.return_value


def test_consume_binds_its_events_and_hands_them_to_their_handler(widgets):
    connection, channel = broker(json.dumps(widget().to_dict()))
    seen = []
    assert consumers.consume("q", {"widget.made": seen.append}, 1, connection) == 1
    assert [e.event_type for e in seen] == ["widget.made"]
    channel.queue_bind.assert_called_once_with(
        queue="q", exchange="genmo.events", routing_key="widget.made"
    )
    channel.basic_ack.assert_called_once_with(1)
    connection.close.assert_called_once()


def test_consume_keeps_aside_what_is_not_an_event_and_goes_on(widgets):
    connection, channel = broker("not json", json.dumps(widget().to_dict()))
    seen = []
    with patch("genmo_fb_common.consumers.keep_dead") as keep:
        consumers.consume("q", {"widget.made": seen.append}, 2, connection)
    assert keep.call_count == 1 and len(seen) == 1


@pytest.mark.parametrize("redelivered, kept", [(False, 0), (True, 1)])
def test_consume_tries_a_failed_event_once_more(widgets, redelivered, kept):
    connection, channel = broker(
        json.dumps(widget().to_dict()), redelivered=redelivered
    )
    handler = MagicMock(side_effect=ValueError("bad"))
    with patch("genmo_fb_common.consumers.keep_dead") as keep:
        consumers.consume("q", {"widget.made": handler}, 1, connection)
    assert keep.call_count == kept
    assert channel.basic_nack.call_count == 1 - kept


def test_consume_stops_with_the_event_unanswered_when_the_database_is_away(widgets):
    connection, channel = broker(json.dumps(widget().to_dict()))
    handler = MagicMock(side_effect=OperationalError("gone"))
    with pytest.raises(OperationalError):
        consumers.consume("q", {"widget.made": handler}, 1, connection)
    channel.basic_ack.assert_not_called()
    channel.basic_nack.assert_not_called()
    connection.close.assert_called_once()
