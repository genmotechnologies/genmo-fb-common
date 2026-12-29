"""
G-028: what a service remembers of a family is forgotten the moment the family changes, not
after its 60 seconds.
"""

import pytest
from django.core.cache import cache

from genmo_fb_common import events, family_cache, schemas
from genmo_fb_common.ownership import get_family_context
from genmo_fb_common.session_revocation import consumer

from .family_fake import request_as

FAMILY = "6f1b6c64-6d38-4f9e-8e60-0f1f1b0e8f11"


@pytest.fixture(autouse=True)
def clean_cache():
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def clock(monkeypatch):
    class Clock:
        at = 1_000_000.0

    monkeypatch.setattr(family_cache, "now", lambda: Clock.at)
    return Clock


def remember(customer="CUST-P2", family_id=FAMILY, value="old"):
    family_cache.put("k", value, customer, family_id, family_cache.now())


def test_an_answer_is_kept_while_nothing_changes(clock):
    remember()
    clock.at += 30
    assert family_cache.get("k", "CUST-P2") == "old"


@pytest.mark.parametrize("who", [FAMILY, "CUST-P2"])
def test_a_change_of_the_family_or_the_customer_makes_it_stale(clock, who):
    remember()
    clock.at += 30
    family_cache.mark_changed(who)
    assert family_cache.get("k", "CUST-P2") is None


def test_another_familys_change_leaves_it(clock):
    remember()
    clock.at += 30
    family_cache.mark_changed("another-family", "CUST-P9", None)
    assert family_cache.get("k", "CUST-P2") == "old"


def test_an_answer_asked_for_after_the_change_is_used(clock):
    family_cache.mark_changed(FAMILY)
    clock.at += family_cache.CLOCK_SKEW + 1
    remember(value="new")
    assert family_cache.get("k", "CUST-P2") == "new"


def test_a_change_while_family_service_answers_is_not_missed(clock):
    asked_at = family_cache.now()
    clock.at += 0.5
    family_cache.mark_changed(FAMILY)
    clock.at += 0.5
    family_cache.put("k", "old", "CUST-P2", FAMILY, asked_at)
    assert family_cache.get("k", "CUST-P2") is None


def test_no_family_is_remembered_until_the_customer_joins_one(clock):
    remember(family_id=None, value={})
    clock.at += 5
    assert family_cache.get("k", "CUST-P2") == {}
    family_cache.mark_changed(FAMILY, "CUST-P2")
    assert family_cache.get("k", "CUST-P2") is None


def test_an_entry_an_older_version_wrote_is_not_used():
    cache.set("k", {"family_id": FAMILY, "role": "parent"}, 60)
    assert family_cache.get("k", "CUST-P2") is None


@pytest.mark.parametrize(
    "event_type",
    [
        "family.created",
        "family.deleted",
        "family.member.added",
        "family.member.updated",
        "family.member.removed",
    ],
)
def test_the_consumer_forgets_on_every_family_change(clock, event_type):
    remember()
    clock.at += 30
    example = schemas.example_event(event_type, family_id=FAMILY)
    assert consumer.process_body(events.EventPayload.from_dict(example).to_json())
    assert family_cache.get("k", "CUST-P2") is None


def test_the_family_context_is_asked_again_after_a_change(
    clock, family_service  # noqa: F811
):
    get_family_context(request_as("RASHID"))
    clock.at += 30
    get_family_context(request_as("RASHID"))
    assert family_service.call_count == 1
    family_cache.mark_changed("fam-a")
    get_family_context(request_as("RASHID"))
    assert family_service.call_count == 2


def test_while_the_cache_is_away_family_service_is_asked(monkeypatch):
    """G-050: Redis being down is neither "no family" nor "family-service is away"."""

    def down(*args, **kwargs):
        raise ConnectionError("redis")

    for name in ("get", "get_many", "set"):
        monkeypatch.setattr(family_cache.cache, name, down)

    remember()
    assert family_cache.get("k", "CUST-P2") is None


def test_a_change_that_cannot_be_noted_is_not_swallowed(monkeypatch):
    """The consumer has to see it, to get the event again."""

    def down(*args, **kwargs):
        raise ConnectionError("redis")

    monkeypatch.setattr(family_cache.cache, "set_many", down)
    with pytest.raises(ConnectionError):
        family_cache.mark_changed(FAMILY)
