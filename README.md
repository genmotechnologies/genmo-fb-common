# genmo-fb-common

Shared library for GenMo Family Banking platform. This is a pip-installable Python package that contains shared code used by all GenMo services.

## Installation
```bash
# From GitHub (recommended for services). Always pin a release tag, never main.
pip install git+https://github.com/genmotechnologies/genmo-fb-common.git@v1.14.0

# For local development (editable mode)
pip install -e /path/to/genmo-fb-common
```

## Usage

### BaseModel
```python
from genmo_fb_common.models import BaseModel
from django.db import models

class Family(BaseModel):
    name = models.CharField(max_length=100)
    
    class Meta(BaseModel.Meta):
        db_table = 'families'
```

### ServiceClient
```python
from genmo_fb_common.clients import ServiceClient
from django.conf import settings

class LimitsClient(ServiceClient):
    base_url = settings.LIMITS_SERVICE_URL
    
    def validate(self, amount: str) -> dict:
        return self.post('/api/v1/limits/validate/', {'amount': amount})
```

Retries (3 tries, growing wait) happen only when asking again is safe: a read (`get`), a call
that carries an `idempotency_key`, or a failure before the request left (connection refused).
A write without a key is not repeated after a timeout or a 5xx answer, because the other
service may already have done it; the client raises `ServiceUnavailableError` and the caller
decides. For a write that must survive a blip, send a key the other service honours
(the `Idempotency-Key` header):

```python
self.post('/api/v1/transfers/', payload, idempotency_key=str(transfer_id))
```

### Events (FC-01 to FC-04)

Every event has the same envelope: `event_id`, `event_type`, `occurred_at` (UTC), `version`,
`source_service` and a `data` block. Each event type has one schema in
`genmo_fb_common/event_schemas/<event_type>.json`, and that file is the single source for
the event's name and fields, for the publisher and every consumer.

**Publish from the outbox.** An event that reports a change is written to your own database
in the same transaction as the change, and a worker sends it, so it is not lost if the
message bus is down:

```python
# settings.py
INSTALLED_APPS = [..., "genmo_fb_common.outbox"]     # then: manage.py migrate
GENMO_EVENT_SCHEMA_ENFORCEMENT = "error"             # "warn" (default) logs, "off" skips

from genmo_fb_common.events import enqueue_event

with transaction.atomic():
    chore.approve()
    enqueue_event("chore.instance.approved", {...}, "chores-service")
```

Run the worker beside the web process: `python manage.py publish_outbox` (a loop, `--once`
for one round). It keeps trying while the bus is down and sends each event with the
broker's confirmation. Delivery is at-least-once: an event can arrive twice, so consumers
must handle repeats.

**Consume once.** Record the `event_id`s a consumer has handled and ignore repeats:

```python
from genmo_fb_common.consumers import handle_once, parse_event

def on_message(body):
    event = parse_event(body)                      # checks the schema, reads old or new envelope
    handle_once("gamification.chore-rewards", event, pay_the_reward)
```

**Contract tests.** Publishers validate what they send (`publish_event` and `enqueue_event`
do it; `genmo_fb_common.schemas.validate(event)` does it in a test). Consumers test
themselves against `genmo_fb_common.schemas.example_event("chore.instance.approved")`, and
name the fields they read with `schemas.check_consumer_reads(event_type, fields, always=...)`,
which fails when a field is not in the schema (a renamed or invented one) or may be missing or
null where the consumer indexes it. `publish_event` still sends straight away and returns
`False` if the bus is down: use it only for notices that may be lost.

Tests: `pytest` runs on SQLite. Set `GFC_TEST_DATABASE_URL=postgres://user:pass@host:5432/db` to
run on PostgreSQL, and `GFC_TEST_RABBITMQ_URL=amqp://user:pass@host:5672/` to also run the
real-broker outbox test (bus down, then up: delivered once).

`timestamp` is the old name of `occurred_at`. It is still sent for one release and
`parse_event` accepts either, so a publisher and its consumers can be upgraded separately.

### No event is lost (G-125)

An event a consumer cannot handle goes back to its queue once; when it fails again it is kept in
the durable queue `<queue>.dead`, with the headers `original_routing_key`, `reason` and
`failed_at`, never dropped. In a pika consumer:

```python
from genmo_fb_common.consumers import declare_dead_queue, refuse

declare_dead_queue(channel, QUEUE)          # at start
...
except json.JSONDecodeError:                # no retry can fix it
    refuse(channel, method, body, QUEUE, "not JSON", retry=False)
except Exception as error:
    refuse(channel, method, body, QUEUE, type(error).__name__)
```

`declare_dead_queue_kombu(connection, QUEUE)` and `refuse_kombu(message, QUEUE, reason)` are the
same for kombu, and `keep_dead(QUEUE, event,
routing_key, reason)` is for a Celery task that has used its retries. Watch the length of the
`.dead` queues: an event there needs somebody to look at it and to move it back to its queue. It
holds the event as it came, so treat the queue as customer data.

**A whole consumer.** A service that has none yet needs only a management command:

```python
from genmo_fb_common.consumers import consume

consume("chores-service.family-events", {"family.deleted": clean_up})     # clean_up(event)
```

It binds the queue, makes its `.dead` queue, and treats a failure as above. When the database
or the broker is away the process ends with the event unanswered, so run it with a restart policy.

### Somebody left the family (G-130)

`family.member.removed` and `family.deleted` mean that every service closes its own rows of that
member or family. `family_departure.Departure` reads both events and finds the rows:

```python
from genmo_fb_common.family_departure import EVENT_KEYS, Departure

def clean_up(event):
    left = Departure.of(event.event_type, event.data)      # .by, .at, .whole_family
    left.rows(Chore.objects.all(), "assigned_to_bank_customer_id").update(is_active=False)
```

The model needs `family_id` and `created_at`: a row made after the departure is left alone, so an
event that comes late does not undo what a child who came back to the family has now.

### Old events are deleted (G-131)

The tables of `genmo_fb_common.outbox` would only grow. `publish_outbox` deletes old rows when it
starts and then once a day; `manage.py purge_events` does it by hand. A setting or an environment
variable says how long they are kept, 0 is for ever:

| Name | Default | What |
|---|---|---|
| `GENMO_OUTBOX_KEEP_DAYS` | 30 | an event, after it was sent. One still waiting is never deleted |
| `GENMO_PROCESSED_EVENT_KEEP_DAYS` | 90 | the id of a handled event. Longer than a dead letter may wait |

### Amounts in a request (G-221)

`genmo_fb_common.serializers.StrictDecimalField` is a `DecimalField` that takes a decimal string
(`"10.50"`) and refuses a JSON number, which may have lost digits on the way.

### Errors (G-126)

Every error answer has one body, `{"error": {code, message, retryable, request_id}}`:

```python
MIDDLEWARE = [
    ...,
    "genmo_fb_common.middleware.RequestIDMiddleware",
    "genmo_fb_common.errors.ErrorBodyMiddleware",
    ...,
]
```

The keys the answer had (`detail`, the fields of a validation error) stay beside `error`. To
read another service's error use `error_code(body)` and `error_message(body)` from
`genmo_fb_common.errors`; they take the old bodies too.

### Bank configuration (FC-09)
The bank's currency, time zone and languages come from settings, never from code.

| Setting | Default |
|---|---|
| `BANK_CURRENCY` | `MRU` |
| `BANK_CURRENCY_DECIMALS` | the currency's ISO number of decimals (2 for MRU, 3 for KWD, 0 for JPY) |
| `BANK_TIMEZONE` | `Africa/Nouakchott` |
| `BANK_WEEK_START` | `0` (Monday; `6` is Sunday) |
| `BANK_LANGUAGES` | `("en", "fr", "ar")` |
| `BANK_DEFAULT_LANGUAGE` | `en` |

```python
from genmo_fb_common.bank_config import (
    amount_str, bank_month_start, bank_today, bank_week_start, format_amount,
    round_amount, to_amount, utc_now,
)

amount = to_amount("50")               # Decimal("50.00"); a float is a TypeError
amount_str(amount)                     # "50.00"          for events and JSON
format_amount(amount, language="fr")   # "50,00 MRU"      for text people read
round_amount("33.333")                 # Decimal("33.33") rounding is always on purpose

utc_now()            # now in UTC, time zone attached (no datetime.utcnow())
bank_today()         # today's date at the bank, which is not always UTC's date
bank_week_start()    # when this week began at the bank, in UTC (also bank_day_start,
bank_month_start()   # bank_month_start): limit periods, payout days, streaks
```

Amounts are `Decimal`, `int` or `str`, never `float`. `to_amount` refuses more decimals than
the currency has instead of rounding them away. `resolve_language("fr-FR")` gives the offered
language or the bank's default, and `is_rtl("ar")` is true.

### Ownership (FC-06)
A parent reaches only their own family's children, a child only themselves. The caller comes
from `JwtAuthMiddleware` (`request.bank_customer_id`); the family comes from
family-service (`GET /api/v1/families/` with the caller's token): one call per request at most,
cached 60 seconds per token, and no call when callers ask about themselves. Set
`FAMILY_SERVICE_URL` (default `http://family-service:8002`).

```python
from genmo_fb_common.ownership import (
    ensure_parent_permission,
    ensure_self_or_own_child,
    get_family_context,
)

child = ensure_self_or_own_child(request, bank_customer_id=child_id)  # None when it's the caller
ensure_parent_permission(request, "approve")  # FA-06: approve, limits_and_cards, send_money
family = get_family_context(request)  # family_id, role, permissions, members (each with role, permissions, age), children
```

DRF permission classes (`genmo_fb_common.permissions`): `IsParent`, `IsChild`,
`IsParentOrReadOnly`, `IsFamilyMember` and the object-level `IsSelfOrOwnChild` /
`IsOwnerOrParent` (the owner is `obj.bank_customer_id`, or the view's
`get_owner_bank_customer_id(obj)`).

| Answer | When |
|---|---|
| `403 NOT_YOUR_CHILD` | somebody who is not the caller or their own child (Parent A asking for Parent B's child) |
| `403 FAMILY_PERMISSION_MISSING` | a co-parent without the FA-06 permission for the action |
| `503 FAMILY_UNAVAILABLE` | family-service unreachable: a child can't be confirmed, so nothing is shown |
| `401` | no signed-in caller |

A service's own family middleware asks family-service itself. `family_is_away(error)` says whether
an error of that call means "could not answer" (and not "no family"); the middleware then returns
`family_unavailable_response()`, the same `503 FAMILY_UNAVAILABLE`, instead of a 403 (G-050).

### Token validation (FC-05)
`JwtAuthMiddleware` checks the caller's GenMo access token inside the service, with
identity-service's public key only (RS256): signature, expiry, issuer and audience. It makes
no call to identity-service per request; the key set (`GET /api/v1/auth/jwks/`) is fetched
once and kept for 5 minutes.

```python
MIDDLEWARE = [
    "genmo_fb_common.middleware.RequestIDMiddleware",
    "genmo_fb_common.jwt_auth.JwtAuthMiddleware",
    ...
]
```

It sets `request.bank_customer_id`, `request.bank_id`, `request.session_id` and
`request.token_claims`, so views, permission classes and the
ownership helpers work unchanged. The token carries no role or family; those come from
family-service through the ownership helpers above.

| Setting | Default |
|---|---|
| `IDENTITY_SERVICE_URL` | `http://identity-service:8001` |
| `JWT_JWKS_URL` | `{IDENTITY_SERVICE_URL}/api/v1/auth/jwks/` |
| `JWT_PUBLIC_KEYS` | not set; `{key id: PEM public key}` to check tokens without fetching the key set |
| `JWT_ISSUER` | `genmo-identity` |
| `JWT_AUDIENCE` | `genmo-services` |
| `JWT_LEEWAY_SECONDS` | `30` |
| `JWT_JWKS_CACHE_SECONDS` | `300` |

| Answer | When |
|---|---|
| request goes on, no caller | no `Authorization: Bearer` header (views answer 401 themselves) |
| `401 INVALID_TOKEN` | tampered, expired, wrong issuer or audience, not an access token, not RS256 |
| `503 AUTH_UNAVAILABLE` | the key set can't be fetched and none is held: nothing can be checked |
| `401 SESSION_ENDED` | the token is genuine but its session ended (needs the consumer below) |

A token is trusted until it expires (15 minutes by default, identity-service's
`ACCESS_TOKEN_MINUTES`) unless the service runs the session-revocation consumer below.
`verify_access_token(token)` gives the claims outside a request.

#### Sessions that end (COM-045)
identity-service publishes `user.session.ended` whenever a session ends (sign-out, revoke,
expiry, a reused refresh token). With the consumer running, the middleware refuses the tokens
of that session at once instead of after the 15 minutes:

```python
INSTALLED_APPS += ["genmo_fb_common.session_revocation"]   # no tables
```

```bash
python manage.py consume_session_revocations --queue account-service.session-revocations
```

Run it as its own process, one queue per service (the queue is bound to `user.session.ended`
and to the family changes below, nothing else). The consumer keeps the session id in the cache for the token life (plus
`JWT_LEEWAY_SECONDS`); the middleware reads it once per request after the token checks out,
and does not call identity-service. The consumer and the web workers must share the cache
(Redis, not the in-memory cache).

| Setting | Default |
|---|---|
| `GENMO_SESSION_REVOCATION` | `True`; `False` skips the check in the middleware |
| `GENMO_REVOCATION_CACHE` | `"default"`, the cache alias that holds the ended sessions |
| `GENMO_ACCESS_TOKEN_SECONDS` | `900`, identity-service's `ACCESS_TOKEN_MINUTES` in seconds |

If the cache can't be read the request goes on (the old 15-minute limit applies for that
moment); if the consumer is down the events wait in its queue and are applied when it is back.

A refresh replaces the access token (G-021): identity-service publishes
`user.session.refreshed` with the SHA-256 of the old token, the same consumer keeps it, and the
middleware answers `401 TOKEN_REPLACED` for that one token. Nothing to set up.

#### Families that change (G-028)
What family-service answered about a caller (role, permissions, children) is remembered for 60
seconds. The same consumer hears `family.member.added`, `.updated` and `.removed`,
`family.created` and `family.deleted`, and the remembered answers of that family are no longer
used: a permission the holder takes away stops working at once. `ownership` does this by
itself; a service with a family cache of its own keeps it through
`genmo_fb_common.family_cache` (`now`, `get`, `put`). With the consumer down the 60 seconds apply.

## Updating genmo-fb-common

To add new functionality:

```bash
# Create branch
git checkout -b feature/COM-XXX-new-feature

# Make changes...

# Test
pytest

# Commit and push
git add .
git commit -m "COM-XXX: Add new feature"
git push origin feature/COM-XXX-new-feature

# Create PR, get approval, merge

# Tag new version
git checkout main
git pull origin main
git tag vX.Y.Z   # the version in pyproject.toml and __init__.py
git push origin vX.Y.Z
```
## Testing installation
```bash
# Create a test directory
mkdir /tmp/test-install
cd /tmp/test-install

# Create virtual environment
python -m venv venv
source venv/bin/activate
## Logging and redaction (FC-08)

A service's logs leave as JSON lines with no card number, PIN, OTP, token or phone number
in them. In the Django settings:

```python
from genmo_fb_common.logs import logging_settings

LOGGING = logging_settings("account-service")
```

Everything the service logs, with `logging.getLogger` or structlog, gets the time, level,
logger, service, request ID and trace ID, and is redacted before it is written. Records go
to stdout, and also to the file named by `LOG_FILE` when it is set. CI sets it for the test
run and then checks the file:

```bash
LOG_FILE=test.log pytest
python -m genmo_fb_common.logscan test.log   # exits 1 on anything left unredacted
```

A Celery worker keeps these handlers only with `CELERY_WORKER_HIJACK_ROOT_LOGGER = False`.

## Service tokens (PL6 / FC-07)

A scheduled job or an event consumer has no parent or child signed in. It calls another
service's internal endpoints (`/api/v1/internal/...`) with a service token from
identity-service (client credentials, ID-04):

```python
from genmo_fb_common.service_auth import get_service_token

client = TransferServiceClient(auth_token=get_service_token())  # fetched once, kept
```

Settings: `SERVICE_CLIENT_ID`, `SERVICE_CLIENT_SECRET`, `IDENTITY_SERVICE_URL`.

A token for another audience: `get_service_token(audience="bank-adapter")`. Identity-service
gives it only to a client whose `SERVICE_CLIENTS` entry lists that audience; otherwise the call
raises `ServiceTokenUnavailableError`. For the bank adapter use `bank_adapter_token()`: it returns
`BANK_ADAPTER_SERVICE_TOKEN` (a fixed token for a developer's machine) when it is set and
`ENVIRONMENT` is not `production`, and otherwise a `bank-adapter` token from identity-service
(audience from `BANK_ADAPTER_TOKEN_AUDIENCE`, default `bank-adapter`), kept and renewed a
minute before it expires. A service with no `SERVICE_CLIENT_ID` or `SERVICE_CLIENT_SECRET` gets
`ServiceTokenNotConfiguredError` (a setup error, a kind of `ServiceTokenUnavailableError`); one
whose identity-service cannot be reached or refuses it gets the plain
`ServiceTokenUnavailableError`.

The receiving view:

```python
from genmo_fb_common.service_auth import HasServiceScope, ServiceTokenAuthentication

class InternalTransferView(APIView):
    authentication_classes = [ServiceTokenAuthentication]
    permission_classes = [HasServiceScope]
    required_scope = "transfers:scheduled"
```

No token, or a user's token: 401. A service token without the scope: 403. A service token
on a user endpoint: 401 (it can't act as a parent or child).

## Languages and texts (PL8 / XC-01 / NO-01)

User-facing text is kept by message key, in the bank's languages (`BANK_LANGUAGES`,
default English, French and Arabic), in one catalog per service loaded once at start-up:
no file, database or network per request, and no compile step.

```python
from genmo_fb_common.i18n import Messages

MESSAGES = Messages({"goal.not_found": {"en": "...", "fr": "...", "ar": "..."}})
MESSAGES.text("goal.not_found")              # in the request's language
MESSAGES.text("goal.not_found", language="ar")
assert MESSAGES.missing() == []              # every key in every language (a test)
```

`genmo_fb_common.i18n.LanguageMiddleware` picks the request's language from
Accept-Language (only the bank's languages, otherwise `BANK_DEFAULT_LANGUAGE`), turns on
Django's own translations and answers with Content-Language. For somebody who is not the
caller (a notification), pass their language or use `use_language(...)`. Amounts:
`bank_config.format_amount`; dates: `i18n.format_date`, on the bank's clock. Arabic is
right to left (`is_rtl`); laying it out is the app's job.

## Tracing and metrics (FC-08)

Tracing follows the W3C `traceparent` header. Add the middleware after
`RequestIDMiddleware`; the trace and span IDs go to the logs, `X-Trace-Id` goes on the
response, and `ServiceClient` forwards the trace to the next service with a new span ID:

```python
MIDDLEWARE = [
    ...,
    "genmo_fb_common.middleware.RequestIDMiddleware",
    "genmo_fb_common.tracing.TraceContextMiddleware",
    "genmo_fb_common.metrics.MetricsMiddleware",
]

from genmo_fb_common.metrics import metrics_view
urlpatterns = [..., path("metrics/", metrics_view)]
```

Metrics are `http_requests_total` and `http_request_duration_seconds`, in the Prometheus
text format, labelled by method, URL pattern (never the raw path) and status. Set
`METRICS_TOKEN` to make the endpoint need `Authorization: Bearer <token>`. No tracing
backend or metrics library is needed; the numbers are per process.
