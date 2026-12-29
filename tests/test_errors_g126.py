"""G-126: one error body for every service, whatever the view answered."""

import json
from http import HTTPStatus

import pytest
from django.http import Http404, HttpResponse, JsonResponse
from django.test import RequestFactory, override_settings
from rest_framework import exceptions, serializers
from rest_framework.decorators import api_view

from genmo_fb_common.errors import (
    ErrorBodyMiddleware,
    error_code,
    error_message,
    shared_body,
)
from genmo_fb_common.middleware import RequestIDMiddleware


class NotYourChild(exceptions.PermissionDenied):
    default_detail = "This child is not in your family."
    default_code = "NOT_YOUR_CHILD"


class AmountSerializer(serializers.Serializer):
    amount = serializers.DecimalField(max_digits=6, decimal_places=2)


def answer(view, path="/api/v1/things/"):
    """The view's answer as the client gets it: request id outside, error body inside."""

    def rendered(request):
        response = view(request)
        return response.render() if hasattr(response, "render") else response

    request = RequestFactory().get(path, HTTP_X_REQUEST_ID="req-1")
    return RequestIDMiddleware(ErrorBodyMiddleware(rendered))(request)


def body(response):
    return json.loads(response.content)


def raising(error):
    @api_view(["GET"])
    def view(request):
        raise error

    return view


def test_a_drf_refusal_keeps_its_detail_and_gets_its_code():
    response = answer(raising(NotYourChild()))

    assert response.status_code == 403
    assert body(response) == {
        "detail": "This child is not in your family.",
        "error": {
            "code": "NOT_YOUR_CHILD",
            "message": "This child is not in your family.",
            "retryable": False,
            "request_id": "req-1",
        },
    }


@pytest.mark.parametrize(
    "error, status, code",
    [
        (exceptions.PermissionDenied(), 403, "PERMISSION_DENIED"),
        (exceptions.NotFound(), 404, "NOT_FOUND"),
        (Http404(), 404, "NOT_FOUND"),
        (exceptions.MethodNotAllowed("GET"), 405, "METHOD_NOT_ALLOWED"),
        (exceptions.Throttled(), 429, "RATE_LIMITED"),
        (exceptions.ParseError(), 400, "VALIDATION_ERROR"),
    ],
)
def test_the_frameworks_own_errors_have_stable_codes(error, status, code):
    response = answer(raising(error))

    assert response.status_code == status
    assert body(response)["error"]["code"] == code


def test_a_validation_error_keeps_its_fields_and_has_them_in_details():
    @api_view(["GET"])
    def view(request):
        AmountSerializer(data={"amount": "x"}).is_valid(raise_exception=True)

    got = body(answer(view))

    assert got["amount"] == ["A valid number is required."]
    assert got["error"]["code"] == "VALIDATION_ERROR"
    assert got["error"]["message"] == "amount: A valid number is required."
    assert got["error"]["details"] == {"amount": ["A valid number is required."]}


def test_a_bare_list_becomes_an_object():
    got = body(answer(raising(serializers.ValidationError("Too late."))))

    assert got == {
        "error": {
            "code": "VALIDATION_ERROR",
            "message": "Too late.",
            "retryable": False,
            "request_id": "req-1",
            "details": ["Too late."],
        }
    }


@pytest.mark.parametrize(
    "old, status, code, message",
    [
        # transfer-service: a text code (or an exception's name) beside the detail
        ({"error": "LIMIT_EXCEEDED", "detail": "Over"}, 400, "LIMIT_EXCEEDED", "Over"),
        ({"error": "NotFound", "detail": "No"}, 404, "NOT_FOUND", "No"),
        ({"error": "ValidationError", "detail": "x"}, 400, "VALIDATION_ERROR", "x"),
        ({"error": "Http404", "detail": "x"}, 404, "NOT_FOUND", "x"),
        ({"error": "InternalServerError", "detail": "x"}, 500, "INTERNAL_ERROR", "x"),
        # a sentence, or a plain word, is the message
        ({"error": "Token has expired"}, 401, "UNAUTHORIZED", "Token has expired"),
        ({"error": "Expired"}, 401, "UNAUTHORIZED", "Expired"),
        # learning and budgeting: detail and code
        ({"detail": "No", "code": "not_found"}, 404, "NOT_FOUND", "No"),
        ({"detail": "No", "code": "LESSON_LOCKED"}, 403, "LESSON_LOCKED", "No"),
        # nothing to go by
        ({}, 503, "SERVICE_UNAVAILABLE", "Service Unavailable"),
        ({}, 418, "ERROR", "I'm a Teapot"),
        ({}, 507, "INTERNAL_ERROR", "Insufficient Storage"),
    ],
)
def test_the_old_bodies(old, status, code, message):
    shared = shared_body(old, status, "r")["error"]

    assert (shared["code"], shared["message"]) == (code, message)


def test_details_a_service_sends_stay_and_are_in_the_block():
    old = {"error": "LIMIT_EXCEEDED", "detail": "Over", "details": {"available": "1"}}

    got = shared_body(old, 400, "r")

    assert got["detail"] == "Over" and got["details"] == {"available": "1"}
    assert got["error"]["details"] == {"available": "1"}


def test_a_block_that_is_there_is_only_completed():
    old = {"error": {"code": "BANK_TIMEOUT", "message": "Late", "details": {"a": 1}}}

    assert shared_body(old, 504, "r")["error"] == {
        "code": "BANK_TIMEOUT",
        "message": "Late",
        "details": {"a": 1},
        "retryable": True,
        "request_id": "r",
    }
    old["error"]["retryable"] = False
    assert shared_body(old, 504, "r")["error"]["retryable"] is False


def test_fields_named_like_the_blocks_keys_are_still_fields():
    got = shared_body({"code": ["Required."], "error": ["Bad."]}, 400, "r")

    assert got["code"] == ["Required."]
    assert got["error"]["code"] == "VALIDATION_ERROR"
    assert got["error"]["details"] == {"code": ["Required."], "error": ["Bad."]}


@pytest.mark.parametrize("status", [401, 403, 500, 503])
def test_facts_beside_another_error_are_details_not_its_message(status):
    """A health answer or `{"valid": false}` is not what a validation error says."""
    shared = shared_body({"broker": "down"}, status, "r")["error"]

    assert shared["message"] == HTTPStatus(status).phrase
    assert shared["details"] == {"broker": "down"}


@pytest.mark.parametrize("status", [429, 502, 503, 504])
def test_what_may_be_tried_again(status):
    assert shared_body({}, status, "r")["error"]["retryable"] is True


@pytest.mark.parametrize("status", [400, 401, 403, 404, 409, 422, 500])
def test_what_may_not(status):
    assert shared_body({}, status, "r")["error"]["retryable"] is False


def test_a_success_is_not_touched():
    response = answer(lambda request: JsonResponse({"error": "none"}))

    assert body(response) == {"error": "none"}


def test_the_length_header_follows_the_new_body():
    def view(request):
        response = JsonResponse({"detail": "Non trouvé"}, status=404)
        response["Content-Length"] = str(len(response.content))
        return response

    response = answer(view)

    assert response["Content-Length"] == str(len(response.content))
    assert "Non trouvé" in response.content.decode("utf-8")


@override_settings(GENMO_ERROR_BODY_EXEMPT=("/api/v1/auth/token/",))
def test_an_exempt_path_keeps_its_own_body():
    def view(request):
        return JsonResponse({"error": "invalid_client"}, status=401)

    assert body(answer(view, "/api/v1/auth/token/")) == {"error": "invalid_client"}
    assert body(answer(view, "/api/v1/other/"))["error"]["code"] == "INVALID_CLIENT"


def crash_page(request):
    return HttpResponse("<h1>Server Error (500)</h1>", status=500)


@override_settings(DEBUG=False)
def test_djangos_own_page_is_json_under_the_api():
    response = answer(crash_page)

    assert response["Content-Type"] == "application/json"
    assert body(response)["error"]["code"] == "INTERNAL_ERROR"
    assert answer(crash_page, "/admin/").content.startswith(b"<h1>")


@override_settings(DEBUG=True)
def test_the_developers_page_stays():
    assert answer(crash_page).content.startswith(b"<h1>")


def test_a_body_that_is_not_the_json_it_says_is_left_alone():
    response = answer(
        lambda r: HttpResponse("oops", status=500, content_type="application/json")
    )

    assert response.content == b"oops"


@pytest.mark.parametrize(
    "answered, code, message",
    [
        ({"error": {"code": "A_B", "message": "m"}}, "A_B", "m"),
        ({"error": {"code": "A_B", "message": "m"}, "detail": "d"}, "A_B", "d"),
        ({"error": "LIMIT_EXCEEDED", "detail": "d"}, "LIMIT_EXCEEDED", "d"),
        ({"error": "Not a code", "detail": "d"}, None, "d"),
        ({"detail": "d", "code": "x_y"}, "x_y", "d"),
        ({"amount": ["bad"]}, None, None),
        ([], None, None),
        (None, None, None),
    ],
)
def test_reading_another_services_error_in_any_shape(answered, code, message):
    assert error_code(answered) == code
    assert error_message(answered) == message
