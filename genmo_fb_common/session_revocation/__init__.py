"""
A session that ends is noticed at once (COM-045, FC-05).

A service checks an access token with identity-service's public key only (jwt_auth), so a
token stays good until it expires (15 minutes) even after its session ended. identity-service
says every end of a session with the event `user.session.ended` (ID-05); this module turns that
event into a refusal:

    1. `manage.py consume_session_revocations` listens for the event and, for each one,
       keeps the session id in the cache for as long as a token of that session could still
       live (`mark_ended`).
    2. `JwtAuthMiddleware` asks the cache (`is_ended`) after it verified the token and answers
       401 SESSION_ENDED. One cache read per request; identity-service is not called.

A refresh ends the access token it replaces, not the session (G-021): identity-service says so
with `user.session.refreshed`, which carries the hash of the old token. The same consumer keeps
it (`mark_replaced`) and the middleware answers 401 TOKEN_REPLACED for that one token.

The same process also hears that a family changed, and makes the service forget what it
remembered of that family (genmo_fb_common.family_cache, G-028).

Set up, per service:
    INSTALLED_APPS += ["genmo_fb_common.session_revocation"]
    run `python manage.py consume_session_revocations --queue <service>.session-revocations`
    as its own process (like `publish_outbox`).

Settings (all optional):
    GENMO_SESSION_REVOCATION      True (default) checks the cache in the middleware; False skips it
    GENMO_REVOCATION_CACHE        the cache alias holding the ended sessions (default "default");
                                  the consumer and the web workers must share it (Redis, not
                                  the in-memory cache)
    GENMO_ACCESS_TOKEN_SECONDS    how long an access token lives (default 900, identity-service's
                                  ACCESS_TOKEN_MINUTES); an ended session is kept this long
                                  plus JWT_LEEWAY_SECONDS

If the cache cannot be read the request goes on (the token is still genuine): the old limit,
a session ended at identity-service is noticed when its token expires, applies for that
moment. If the consumer is down the event waits in its queue and is applied when it is back.
"""

import hashlib
from datetime import datetime, timezone
from typing import Optional

import structlog
from django.conf import settings
from django.core.cache import caches

logger = structlog.get_logger(__name__)

EVENT_TYPE = "user.session.ended"
REFRESHED_EVENT_TYPE = "user.session.refreshed"
KEY_PREFIX = "genmo:session-ended:"
REPLACED_PREFIX = "genmo:token-replaced:"
ENDED = "ended"
REPLACED = "replaced"
DEFAULT_ACCESS_TOKEN_SECONDS = 15 * 60


def _cache():
    return caches[getattr(settings, "GENMO_REVOCATION_CACHE", "default")]


def _key(session_id: str) -> str:
    return f"{KEY_PREFIX}{session_id}"


def _keep_seconds(ended_at: Optional[datetime], now: datetime) -> int:
    """How much longer a token of a session that ended at `ended_at` could still be accepted."""
    lifetime = getattr(
        settings, "GENMO_ACCESS_TOKEN_SECONDS", DEFAULT_ACCESS_TOKEN_SECONDS
    ) + getattr(settings, "JWT_LEEWAY_SECONDS", 30)
    elapsed = (now - ended_at).total_seconds() if ended_at else 0
    return int(lifetime - elapsed)


def _parse_time(value) -> Optional[datetime]:
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def mark_ended(session_id: str, ended_at=None) -> bool:
    """
    Remember that this session ended. Returns False when no token of it can be alive any
    more (it ended long ago, e.g. a session that ran out), so nothing is stored.
    """
    now = datetime.now(timezone.utc)
    keep = _keep_seconds(_parse_time(ended_at) if ended_at else None, now)
    if keep <= 0:
        return False
    _cache().set(_key(session_id), 1, timeout=keep)
    return True


def token_hash(token: str) -> str:
    """How a token is named in `user.session.refreshed` and in the cache: never as itself."""
    return hashlib.sha256(token.encode()).hexdigest()


def mark_replaced(replaced_token_hash: str, refreshed_at=None) -> bool:
    """
    Remember that a refresh replaced this access token. Returns False when the token has
    expired by now, so nothing is stored.
    """
    now = datetime.now(timezone.utc)
    keep = _keep_seconds(_parse_time(refreshed_at) if refreshed_at else None, now)
    if keep <= 0:
        return False
    _cache().set(f"{REPLACED_PREFIX}{replaced_token_hash}", 1, timeout=keep)
    return True


def cache_keys(session_id: str, token: str) -> tuple:
    """
    (ended, replaced): the cache keys that hold a value when the token must be refused. For
    a caller that reads other keys in the same trip (the gateway); others use `refusal`.
    """
    return _key(session_id), f"{REPLACED_PREFIX}{token_hash(token)}"


def refusal(session_id: str, token: str) -> Optional[str]:
    """
    Why a genuine token is no longer good: ENDED (its session), REPLACED (by a refresh) or
    None. One cache read for both. An unreadable cache answers None.
    """
    if not getattr(settings, "GENMO_SESSION_REVOCATION", True):
        return None
    ended, replaced = cache_keys(session_id, token)
    try:
        found = _cache().get_many([ended, replaced])
    except (
        Exception
    ) as exc:  # noqa: BLE001 - the cache being down must not stop every request
        logger.warning("session_revocation_cache_unreadable", error=str(exc))
        return None
    if ended in found:
        return ENDED
    return REPLACED if replaced in found else None


def is_ended(session_id: str) -> bool:
    """True when the session is known to have ended. An unreadable cache answers False."""
    if not getattr(settings, "GENMO_SESSION_REVOCATION", True):
        return False
    try:
        return _cache().get(_key(session_id)) is not None
    except (
        Exception
    ) as exc:  # noqa: BLE001 - the cache being down must not stop every request
        logger.warning("session_revocation_cache_unreadable", error=str(exc))
        return False


def handle_session_ended(event) -> bool:
    """The consumer's handler for one `user.session.ended` event (parsed with parse_event)."""
    data = event.data
    stored = mark_ended(data["session_id"], data.get("ended_at"))
    logger.info(
        "session_revoked", session_id=data["session_id"], event_id=event.event_id
    )
    return stored


def handle_session_refreshed(event) -> bool:
    """The consumer's handler for one `user.session.refreshed` event."""
    data = event.data
    stored = mark_replaced(data["replaced_token_hash"], data.get("refreshed_at"))
    logger.info(
        "session_token_replaced",
        session_id=data["session_id"],
        event_id=event.event_id,
    )
    return stored
