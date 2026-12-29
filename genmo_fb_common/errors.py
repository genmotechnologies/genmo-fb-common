"""
One error body for every service (G-126, CONV-08, FC-04): what the gateway, the BFF and the
bank adapter already answer.

    {"error": {"code": "NOT_YOUR_CHILD", "message": "This child is not in your family.",
               "retryable": false, "request_id": "..."}}

    MIDDLEWARE = [
        "genmo_fb_common.middleware.RequestIDMiddleware",
        "genmo_fb_common.errors.ErrorBodyMiddleware",   # right after it
        ...
    ]

A middleware and not a DRF exception handler, so it also covers the errors a view returns by
itself, the ones another middleware answers (a refused token) and Django's own 404 and 500.

It adds, it does not take away: the other keys of the answer (`detail`, `code`, the fields of
a validation error) stay where they were, so a reader of the old body keeps working. Two
things do change: an `error` that was a text becomes the object above, and a body that was a
bare list becomes an object, with the list in `error.details`.

`code` is, in this order: the one the answer names (`error.code`, a text `error` such as
"LIMIT_EXCEEDED", `code`), the code of the DRF exception (`default_code = "NOT_YOUR_CHILD"`),
or the one of the status. `retryable` is the one the answer names, or true for 429, 502, 503
and 504. What a validation error says of each field is in `error.details` too.

Settings (optional):
    GENMO_ERROR_BODY_EXEMPT   paths left as they are, e.g. an OAuth token endpoint, whose
                              error body is fixed by RFC 6749

Reading another service's error: `error_code(body)` and `error_message(body)` take the old
bodies and the new one, so services can be deployed in any order.
"""

import json
import re
from http import HTTPStatus
from typing import Any, Optional

from django.conf import settings

CODES = {
    400: "VALIDATION_ERROR",
    401: "UNAUTHORIZED",
    403: "PERMISSION_DENIED",
    404: "NOT_FOUND",
    405: "METHOD_NOT_ALLOWED",
    406: "NOT_ACCEPTABLE",
    409: "CONFLICT",
    413: "PAYLOAD_TOO_LARGE",
    415: "UNSUPPORTED_MEDIA_TYPE",
    422: "BUSINESS_RULE_VIOLATION",
    429: "RATE_LIMITED",
    500: "INTERNAL_ERROR",
    501: "NOT_SUPPORTED",
    502: "BAD_GATEWAY",
    503: "SERVICE_UNAVAILABLE",
    504: "GATEWAY_TIMEOUT",
}
RETRYABLE = frozenset({429, 502, 503, 504})
# names Django and DRF give an error, as the codes above
ALIASES = {
    "ERROR": None,  # DRF's code when the exception names none
    "INVALID": "VALIDATION_ERROR",
    "PARSE_ERROR": "VALIDATION_ERROR",
    "NOT_AUTHENTICATED": "UNAUTHORIZED",
    "AUTHENTICATION_FAILED": "UNAUTHORIZED",
    "HTTP404": "NOT_FOUND",
    "THROTTLED": "RATE_LIMITED",
    "INTERNAL_SERVER_ERROR": "INTERNAL_ERROR",
}
API_PREFIX = "/api/"
_CODE = re.compile(r"^[A-Za-z][A-Za-z0-9]*(_[A-Za-z0-9]+)*$")
_WORD_START = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
MAX_CODE = 64


def _as_code(value: Any) -> Optional[str]:
    """`not_found`, `NotFound` and `NOT_FOUND` as NOT_FOUND; None for a sentence."""
    if not isinstance(value, str) or len(value) > MAX_CODE or not _CODE.match(value):
        return None
    code = _WORD_START.sub("_", value).upper()
    return ALIASES.get(code, code)


def _is_code(value: str) -> bool:
    """A text `error` that is a code ("LIMIT_EXCEEDED", "NotFound"), not a word of prose."""
    return bool(_CODE.match(value)) and (
        value.isupper()
        or "_" in value
        or value == "Http404"
        or bool(_WORD_START.search(value))
    )


def _flat(data: Any) -> str:
    """A validation error as one readable line: "amount: Enter a number."."""
    if isinstance(data, dict):
        parts = []
        for field, problem in data.items():
            label = "" if field in ("detail", "non_field_errors") else f"{field}: "
            parts.append(f"{label}{_flat(problem)}")
        return "; ".join(parts)
    if isinstance(data, (list, tuple)):
        return " ".join(_flat(item) for item in data)
    return str(data)


def _status_text(status: int) -> str:
    try:
        return HTTPStatus(status).phrase
    except ValueError:
        return "Error"


def error_code(body: Any) -> Optional[str]:
    """The code in another service's error answer, in the old bodies and the new one."""
    if not isinstance(body, dict):
        return None
    error = body.get("error")
    if isinstance(error, dict):
        error = error.get("code")
    elif not (isinstance(error, str) and _is_code(error)):
        error = body.get("code")
    return error if isinstance(error, str) and error else None


def error_message(body: Any) -> Optional[str]:
    """What another service's error answer says, in the old bodies and the new one."""
    if not isinstance(body, dict):
        return None
    detail = body.get("detail")
    if isinstance(detail, str) and detail:
        return detail
    error = body.get("error")
    message = error.get("message") if isinstance(error, dict) else body.get("message")
    return message if isinstance(message, str) and message else None


def shared_body(
    body: Any, status: int, request_id: Optional[str], raised_code: Any = None
) -> dict:
    """
    `body`, an error answer of any shape, with the shared `error` block. `raised_code` is
    the code of the exception behind it, when there is one.
    """
    default = CODES.get(status, "INTERNAL_ERROR" if status >= 500 else "ERROR")
    rest = dict(body) if isinstance(body, dict) else {}
    error = rest.pop("error", None)
    details = None

    if isinstance(error, dict):
        shared = dict(error)
        code, message = error.get("code"), error.get("message")
    else:
        shared = {}
        code = message = None
        if isinstance(error, str):
            if _is_code(error):
                code = _as_code(error)
            else:
                message = error
        elif error is not None:
            details = {"error": error}  # a field that happens to be named "error"
        code = code or _as_code(rest.get("code")) or _as_code(raised_code)
        for key in ("detail", "message"):
            if not message and isinstance(rest.get(key), str):
                message = rest[key]
        if "details" in rest:
            details = rest["details"]
        elif isinstance(body, list):
            details = body
        elif not message and rest:
            details = {**rest, **(details or {})}
        if not message and details and status in (400, 422):
            message = _flat(details)  # what a validation error says of each field

    shared["code"] = code or default
    shared["message"] = message or _status_text(status)
    if not isinstance(shared.get("retryable"), bool):
        shared["retryable"] = status in RETRYABLE
    shared["request_id"] = request_id
    if details:
        shared.setdefault("details", details)
    return {**rest, "error": shared}


def _raised_code(response) -> Any:
    """The DRF exception's code: `detail` in the unrendered data still carries it."""
    data = getattr(response, "data", None)
    detail = data.get("detail") if isinstance(data, dict) else None
    return getattr(detail, "code", None)


class ErrorBodyMiddleware:
    """Gives every error answer the shared body (see the module's text)."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        if response.status_code < 400 or getattr(response, "streaming", False):
            return response
        if request.path in getattr(settings, "GENMO_ERROR_BODY_EXEMPT", ()):
            return response

        kind = response.headers.get("Content-Type", "").split(";")[0].strip().lower()
        if kind == "application/json":
            try:
                body = json.loads(response.content)
            except ValueError:
                return response
        elif request.path.startswith(API_PREFIX) and not settings.DEBUG:
            # Django's own page (an unknown path, a crash): an API answers JSON. With
            # DEBUG it is the developer's page and stays.
            body = {}
        else:
            return response

        shared = shared_body(
            body,
            response.status_code,
            getattr(request, "request_id", None),
            _raised_code(response),
        )
        response.content = json.dumps(shared, ensure_ascii=False).encode("utf-8")
        response.headers["Content-Type"] = "application/json"
        if response.has_header("Content-Length"):
            response.headers["Content-Length"] = str(len(response.content))
        return response
