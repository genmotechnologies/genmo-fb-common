"""
What a service remembers of a family, and when it must forget it (G-028, FA-06).

Services keep family-service's answer about the caller (role, permissions, children) for a
minute, so that not every request asks again. A permission the holder takes away must not
work for the rest of that minute, so an answer is remembered with this module:

    asked_at = family_cache.now()                       # before family-service is asked
    family = family_cache.get(key, bank_customer_id)
    if family is None:
        family = ask_family_service()
        family_cache.put(key, family, bank_customer_id, family["family_id"], asked_at)

The key is the service's own (per token or per customer): nothing needs to know it to make it
stale. family-service says every change with an event (family.member.added, .updated,
.removed, family.created, family.deleted). `manage.py consume_session_revocations`, which
every service runs already, hears it and notes the time for that family and that customer
(`mark_changed`); `get` then refuses an answer asked for before it.

If the consumer is down the old limit applies: an answer is used for at most `TTL` seconds.
The consumer and the web workers must share the "default" cache (Redis, not the in-memory
cache).
"""

import time

from django.core.cache import cache

TTL = 60  # seconds an answer is used when nothing changes
KEY_PREFIX = "genmo:family-changed:"
MARK_SECONDS = 10 * 60  # longer than any answer is kept
# the consumer and the web worker may be two machines whose clocks differ a little
CLOCK_SKEW = 2

EVENT_KEYS = ("family.created", "family.deleted", "family.member.#")
_CUSTOMER_FIELDS = ("bank_customer_id", "created_by_bank_customer_id")


def now() -> float:
    return time.time()


def _mark(who) -> str:
    return f"{KEY_PREFIX}{who}"


def get(key: str, bank_customer_id):
    """The answer kept under `key`, or None when there is none or the family changed since."""
    mine = _mark(bank_customer_id)
    found = cache.get_many([key, mine])
    kept = found.get(key)
    if not isinstance(kept, dict) or "asked_at" not in kept:
        return None  # nothing, or an entry an older version wrote
    changed = [found.get(mine)]
    if kept["family_id"]:
        changed.append(cache.get(_mark(kept["family_id"])))
    if any(at is not None and kept["asked_at"] <= at + CLOCK_SKEW for at in changed):
        return None
    return kept["value"]


def put(key: str, value, bank_customer_id, family_id, asked_at: float, ttl: int = TTL):
    """
    Keep `value`, asked for at `asked_at` (`now()` taken before the call, so a change that
    happens while family-service answers is not missed). `family_id` is None for a customer
    with no family: joining one makes the entry stale through `bank_customer_id`.
    """
    cache.set(
        key,
        {
            "value": value,
            "family_id": str(family_id) if family_id else None,
            "asked_at": asked_at,
        },
        min(ttl, MARK_SECONDS),
    )


def mark_changed(*who) -> None:
    """Everything remembered so far about these families and customers is stale."""
    at = now()
    marks = {_mark(one): at for one in who if one}
    if marks:
        cache.set_many(marks, MARK_SECONDS)


def is_family_change(event_type: str) -> bool:
    return event_type in ("family.created", "family.deleted") or event_type.startswith(
        "family.member."
    )


def handle_family_changed(event) -> None:
    """The consumer's handler for one of the events above (parsed with parse_event)."""
    data = event.data
    mark_changed(data["family_id"], *(data.get(name) for name in _CUSTOMER_FIELDS))
