"""
COM-045: a session that ended at identity-service is refused at once. The consumer keeps the
ended session in the cache; the token middleware reads it after the token checks out.
"""

import json
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest
from django.core.cache import cache
from django.core.management import call_command
from django.test import override_settings

from genmo_fb_common import events, session_revocation
from genmo_fb_common.jwt_auth import clear_key_cache
from genmo_fb_common.session_revocation import consumer
from tests.test_jwt_auth import Key, call, jwks_answer

SESSION = "6f1b6c64-6d38-4f9e-8e60-0f1f1b0e8f11"


def ended_event(session_id=SESSION, ended_at=None, event_type="user.session.ended"):
    return events.EventPayload(
        event_type=event_type,
        source_service="identity-service",
        data={
            "session_id": session_id,
            "bank_customer_id": "CUST-1",
            "ended_at": (ended_at or datetime.now(timezone.utc)).isoformat(),
        },
    )


@pytest.fixture(scope="module")
def key():
    return Key("key-1")


@pytest.fixture
def identity(key):
    """identity-service's JWKS endpoint, faked at httpx.get; no keys held before each test."""
    clear_key_cache()
    with patch(
        "genmo_fb_common.jwt_auth.httpx.get", return_value=jwks_answer(key)
    ) as fake:
        yield fake
    clear_key_cache()


@pytest.fixture(autouse=True)
def fresh_cache():
    cache.clear()
    yield
    cache.clear()


class TestMarkAndAsk:
    def test_a_session_that_just_ended_is_known_as_ended(self):
        assert session_revocation.mark_ended(SESSION) is True

        assert session_revocation.is_ended(SESSION) is True

    def test_another_session_is_not(self):
        session_revocation.mark_ended(SESSION)

        assert session_revocation.is_ended("another-session") is False

    def test_is_kept_as_long_as_a_token_of_it_can_live(self):
        with patch.object(session_revocation, "_cache") as fake:
            session_revocation.mark_ended(SESSION)

        # 15 minutes of token life plus the 30 seconds of clock leeway
        assert fake.return_value.set.call_args.kwargs["timeout"] in (929, 930)

    def test_a_session_that_ended_long_ago_is_not_stored(self):
        long_ago = datetime.now(timezone.utc) - timedelta(hours=2)

        assert session_revocation.mark_ended(SESSION, long_ago.isoformat()) is False
        assert session_revocation.is_ended(SESSION) is False

    def test_the_time_left_counts_from_when_the_session_ended(self):
        ended = datetime.now(timezone.utc) - timedelta(minutes=10)
        with patch.object(session_revocation, "_cache") as fake:
            session_revocation.mark_ended(SESSION, ended.isoformat())

        assert 320 <= fake.return_value.set.call_args.kwargs["timeout"] <= 330

    def test_reads_a_time_with_z_or_without_a_zone(self):
        now = datetime.now(timezone.utc).replace(tzinfo=None)

        assert session_revocation.mark_ended(SESSION, now.isoformat() + "Z") is True
        assert session_revocation.mark_ended(SESSION, now.isoformat()) is True

    def test_an_unreadable_cache_answers_not_ended(self):
        with patch.object(session_revocation, "_cache", side_effect=OSError("down")):
            assert session_revocation.is_ended(SESSION) is False

    @override_settings(GENMO_SESSION_REVOCATION=False)
    def test_can_be_switched_off(self):
        session_revocation.mark_ended(SESSION)

        assert session_revocation.is_ended(SESSION) is False

    @override_settings(GENMO_ACCESS_TOKEN_SECONDS=300, JWT_LEEWAY_SECONDS=0)
    def test_follows_the_configured_token_life(self):
        with patch.object(session_revocation, "_cache") as fake:
            session_revocation.mark_ended(SESSION)

        assert fake.return_value.set.call_args.kwargs["timeout"] in (299, 300)


class TestTheMiddleware:
    def test_refuses_a_genuine_token_of_an_ended_session(self, identity, key):
        session_revocation.mark_ended("session-1")

        _, response, reached = call(key.token())

        assert response.status_code == 401
        assert json.loads(response.content)["error"]["code"] == "SESSION_ENDED"
        assert response["WWW-Authenticate"] == "Bearer"
        assert not reached

    def test_lets_a_token_of_a_live_session_in(self, identity, key):
        session_revocation.mark_ended("another-session")

        request, response, reached = call(key.token())

        assert reached and response.status_code == 200
        assert request.session_id == "session-1"

    def test_makes_no_call_to_identity_service_for_it(self, identity, key):
        session_revocation.mark_ended("session-1")
        call(key.token())
        call(key.token())

        assert identity.call_count == 1  # the key set, once; never a session check

    def test_a_cache_that_cannot_be_read_does_not_stop_a_live_token(
        self, identity, key
    ):
        with patch.object(session_revocation, "_cache", side_effect=OSError("down")):
            _, response, reached = call(key.token())

        assert reached and response.status_code == 200

    def test_the_answer_is_in_the_request_language(self, identity, key):
        session_revocation.mark_ended("session-1")
        from genmo_fb_common.messages import MESSAGES

        _, response, _ = call(key.token())

        assert json.loads(response.content)["error"]["message"] == MESSAGES.text(
            "token.session_ended"
        )


class TestTheConsumer:
    def test_an_ended_session_event_is_stored(self):
        assert consumer.process_body(ended_event().to_json()) is True

        assert session_revocation.is_ended(SESSION) is True

    def test_another_event_type_is_ignored(self):
        body = ended_event(event_type="user.session.created").to_json()

        with override_settings(GENMO_EVENT_SCHEMA_ENFORCEMENT="off"):
            assert consumer.process_body(body) is False
        assert session_revocation.is_ended(SESSION) is False

    def test_the_same_event_twice_does_no_harm(self):
        body = ended_event().to_json()

        consumer.process_body(body)
        consumer.process_body(body)

        assert session_revocation.is_ended(SESSION) is True

    def _channel(self, bodies):
        channel = MagicMock()
        deliveries = [
            (MagicMock(delivery_tag=n), None, body) for n, body in enumerate(bodies, 1)
        ]
        channel.consume.return_value = iter(deliveries)
        connection = MagicMock()
        connection.channel.return_value = channel
        return connection, channel

    def test_listens_on_its_queue_for_ended_sessions_and_family_changes(self):
        connection, channel = self._channel([ended_event().to_json()])

        consumer.run(
            "account-service.session-revocations", max_messages=1, connection=connection
        )

        channel.queue_declare.assert_called_once_with(
            queue="account-service.session-revocations", durable=True
        )
        assert [c.kwargs for c in channel.queue_bind.call_args_list] == [
            {
                "queue": "account-service.session-revocations",
                "exchange": "genmo.events",
                "routing_key": key,
            }
            for key in (
                "user.session.ended",
                "family.created",
                "family.deleted",
                "family.member.#",
            )
        ]
        connection.close.assert_called_once()

    def test_acknowledges_a_message_it_applied(self):
        connection, channel = self._channel([ended_event().to_json()])

        consumer.run("q", max_messages=1, connection=connection)

        channel.basic_ack.assert_called_once_with(1)
        assert session_revocation.is_ended(SESSION) is True

    def test_refuses_a_message_that_is_not_an_event_without_a_retry(self):
        connection, channel = self._channel([b"not json"])

        consumer.run("q", max_messages=1, connection=connection)

        channel.basic_nack.assert_called_once_with(1, requeue=False)
        channel.basic_ack.assert_not_called()

    def test_refuses_an_ended_event_with_no_session_id_without_a_retry(self):
        bad = events.EventPayload(
            event_type="user.session.ended",
            source_service="identity-service",
            data={"bank_customer_id": "CUST-1"},
        ).to_json()
        connection, channel = self._channel([bad])

        with override_settings(GENMO_EVENT_SCHEMA_ENFORCEMENT="off"):
            consumer.run("q", max_messages=1, connection=connection)

        channel.basic_nack.assert_called_once_with(1, requeue=False)

    def test_a_cache_that_cannot_be_written_stops_it_and_leaves_the_message_unacknowledged(
        self,
    ):
        connection, channel = self._channel([ended_event().to_json()])

        with patch.object(session_revocation, "_cache", side_effect=OSError("down")):
            with pytest.raises(OSError):
                consumer.run("q", max_messages=1, connection=connection)

        channel.basic_ack.assert_not_called()
        channel.basic_nack.assert_not_called()
        connection.close.assert_called_once()

    def test_the_command_needs_a_queue_and_runs_the_consumer(self):
        with patch.object(consumer, "run") as run:
            call_command(
                "consume_session_revocations", "--queue", "x.session-revocations"
            )

        run.assert_called_once_with("x.session-revocations")
