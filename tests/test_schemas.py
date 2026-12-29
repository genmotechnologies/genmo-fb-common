"""
The published event schemas (FC-01, FC-04): every event type has one, each is a valid
schema whose own example passes, and a mismatch is caught.
"""

import json
import re

import pytest
from jsonschema import Draft202012Validator

from genmo_fb_common import schemas
from genmo_fb_common.events import EventPayload

TYPES = schemas.event_types()


def test_every_schema_file_is_a_published_event_type():
    """The list comes from the schema folder, so a new schema is covered by every test
    below with nothing to add here."""
    on_disk = sorted(path.stem for path in schemas.SCHEMA_DIR.glob("*.json"))
    assert on_disk and TYPES == on_disk
    # a schema can be added but not lost: 81 files when this guard was written
    assert len(TYPES) >= 81


@pytest.mark.parametrize("event_type", TYPES)
def test_each_schema_is_valid_and_named_after_its_file(event_type):
    schema = schemas.get_schema(event_type)
    Draft202012Validator.check_schema(schema["data"])
    assert re.fullmatch(r"[a-z_]+(\.[a-z_]+)+", event_type)
    assert schema["source_service"].endswith("-service")
    assert schema["version"] == 1 and schema["description"]


@pytest.mark.parametrize("event_type", TYPES)
def test_each_examples_makes_a_valid_event(event_type):
    event = schemas.example_event(event_type)
    schemas.validate(event)
    assert event["event_type"] == event_type
    assert event["source_service"] == schemas.get_schema(event_type)["source_service"]
    # An event survives its own JSON round trip, as it does on the bus.
    schemas.validate(json.loads(json.dumps(event)))


@pytest.mark.parametrize("event_type", TYPES)
def test_a_missing_required_field_is_caught(event_type):
    schema = schemas.get_schema(event_type)
    for name in schema["data"]["required"]:
        data = {k: v for k, v in schema["examples"][0].items() if k != name}
        with pytest.raises(schemas.EventSchemaError, match=name):
            schemas.validate_data(event_type, data)


@pytest.mark.parametrize("event_type", TYPES)
def test_an_unknown_field_is_caught(event_type):
    data = {**schemas.get_schema(event_type)["examples"][0], "sender_wallet": "x"}
    with pytest.raises(schemas.EventSchemaError, match="sender_wallet"):
        schemas.validate_data(event_type, data)


def test_the_field_names_one_event_uses_are_the_ones_its_consumers_read():
    """FC-04: transfer.completed names the payer from_bank_customer_id, as limits reads it."""
    data = schemas.get_schema("transfer.completed")["data"]["properties"]
    assert "from_bank_customer_id" in data and "to_bank_customer_id" in data
    assert "sender_bank_customer_id" not in data


def test_a_chore_sent_back_has_the_backlogs_declined_and_the_old_rejected():
    """
    CH-08 (COM-031): chore.instance.declined is the backlog's name; rejected is no longer
    published (G-076) but one that waits in a queue is still read.
    """
    declined = schemas.get_schema("chore.instance.declined")["data"]
    rejected = schemas.get_schema("chore.instance.rejected")["data"]
    assert declined == rejected


@pytest.mark.parametrize(
    "event_type",
    [
        "goal.request.created",
        "goal.request.approved",
        "goal.request.rejected",
        "goal.withdrawn",
    ],
)
def test_goal_request_events_name_the_child_owner_bank_customer_id(event_type):
    """The goal's child is its owner, as on every other goal event."""
    data = schemas.get_schema(event_type)["data"]
    assert "owner_bank_customer_id" in data["required"]
    old = data["properties"].get("child_bank_customer_id")
    if old:  # still accepted for one more release, never required
        assert old["deprecated"] and "child_bank_customer_id" not in data["required"]


@pytest.mark.parametrize(
    "amount, ok",
    [("50.00", True), ("50", True), ("-1.5", True), ("1E+2", False), ("abc", False)],
)
def test_amounts_are_decimal_strings_never_numbers_or_exponents(amount, ok):
    data = {**schemas.get_schema("transfer.completed")["examples"][0], "amount": amount}
    if ok:
        schemas.validate_data("transfer.completed", data)
    else:
        with pytest.raises(schemas.EventSchemaError):
            schemas.validate_data("transfer.completed", data)
    data["amount"] = 50.0  # a float is never allowed
    with pytest.raises(schemas.EventSchemaError):
        schemas.validate_data("transfer.completed", data)


def test_bank_event_amounts_have_exactly_two_places():
    data = {**schemas.get_schema("bank.card.authorized")["examples"][0], "amount": "5"}
    with pytest.raises(schemas.EventSchemaError):
        schemas.validate_data("bank.card.authorized", data)


@pytest.mark.parametrize(
    "event, problem",
    [
        ({"event_type": "transfer.completed"}, "envelope is missing"),
        ({"event_type": "nobody.knows"}, "envelope is missing"),
    ],
)
def test_an_incomplete_envelope_is_refused(event, problem):
    with pytest.raises(schemas.EventSchemaError, match=problem):
        schemas.validate(event)


def test_the_wrong_publisher_or_version_is_refused():
    event = schemas.example_event("transfer.completed")
    with pytest.raises(schemas.EventSchemaError, match="published by"):
        schemas.validate({**event, "source_service": "limits-service"})
    with pytest.raises(schemas.EventSchemaError, match="version"):
        schemas.validate({**event, "version": 2})


def test_example_event_lets_a_consumer_test_change_one_field():
    event = schemas.example_event("transfer.completed", amount="75.00")
    assert event["data"]["amount"] == "75.00"
    with pytest.raises(schemas.EventSchemaError):
        schemas.example_event("transfer.completed", amount="not money")


def test_an_event_built_by_the_envelope_class_passes_its_schema():
    payload = EventPayload(
        "limits.exceeded",
        "limits-service",
        schemas.get_schema("limits.exceeded")["examples"][0],
    )
    schemas.validate(payload.to_dict())


def test_what_the_services_really_send_is_allowed():
    """Found by running every service's tests and checking the events they build."""
    schemas.example_event("chore.instance.approved", reward_points=None)
    schemas.example_event("chore.reward.paid", reward_points=None)
    schemas.example_event("goal.created", deadline="2026-11-11")  # a date, not a time
    schemas.example_event("goal.created", deadline="2026-11-11T08:00:00Z")
    schemas.example_event("goal.created", deadline=None)


def test_a_family_wide_limit_rule_has_no_customer_it_applies_to():
    """A parent can set a limit for the whole family. The rule then applies to nobody in
    particular, so limits-service sends no customer (and no member) for it."""
    schemas.example_event(
        "limits.rule.changed",
        applies_to_bank_customer_id=None,
        applies_to_member_id=None,
    )
    # a customer, when there is one, is still a real value and never an empty string
    with pytest.raises(schemas.EventSchemaError):
        schemas.example_event("limits.rule.changed", applies_to_bank_customer_id="")


class TestConsumerContract:
    def test_fields_the_schema_declares_pass(self):
        schemas.check_consumer_reads(
            "transfer.completed",
            ["from_bank_customer_id", "amount", "category"],
            always=["from_bank_customer_id", "amount"],
        )

    def test_a_renamed_field_is_caught(self):
        with pytest.raises(schemas.EventSchemaError, match="sender_bank_customer_id"):
            schemas.check_consumer_reads(
                "transfer.completed", ["sender_bank_customer_id"]
            )

    def test_a_field_the_publisher_may_leave_null_must_not_be_indexed(self):
        with pytest.raises(schemas.EventSchemaError, match="category"):
            schemas.check_consumer_reads(
                "transfer.completed", ["category"], always=["category"]
            )

    def test_a_field_the_publisher_may_omit_must_not_be_indexed(self):
        with pytest.raises(schemas.EventSchemaError, match="child_bank_customer_id"):
            schemas.check_consumer_reads(
                "chore.instance.expired",
                ["child_bank_customer_id"],
                always=["child_bank_customer_id"],
            )

    def test_the_consumers_that_exist_today(self):
        """What limits-service and family-service read now, from their code."""
        schemas.check_consumer_reads(
            "transfer.completed",
            [
                "transfer_type",
                "category",
                "transfer_id",
                "from_bank_customer_id",
                "amount",
                "family_id",
                "currency",
                "completed_at",
            ],
        )
        schemas.check_consumer_reads(
            "bank.card.authorized",
            ["channel", "bank_customer_id", "amount", "currency", "occurred_at"],
            always=["channel", "bank_customer_id", "amount", "currency"],
        )
        schemas.check_consumer_reads(
            "user.session.created", ["bank_customer_id"], always=["bank_customer_id"]
        )

    def test_account_service_reads_fields_no_transfer_event_has(self):
        """account-service reads source_wallet_id and destination_wallet_id: unmatched."""
        with pytest.raises(schemas.EventSchemaError, match="source_wallet_id"):
            schemas.check_consumer_reads(
                "transfer.completed", ["source_wallet_id", "destination_wallet_id"]
            )


CARD_TYPES = [t for t in TYPES if t.startswith("card.")]
GAMIFICATION_TYPES = [t for t in TYPES if t.startswith("gamification.")]


@pytest.mark.parametrize("event_type", CARD_TYPES)
def test_card_events_name_the_child_and_never_carry_a_pin(event_type):
    data = schemas.get_schema(event_type)["data"]
    assert "child_bank_customer_id" in data["required"]
    assert not [name for name in data["properties"] if "pin" in name.split("_")]


@pytest.mark.parametrize("event_type", GAMIFICATION_TYPES)
def test_gamification_events_say_whose_progress_it_is(event_type):
    data = schemas.get_schema(event_type)["data"]
    assert "bank_customer_id" in data["required"]
    # a streak or badge without a family is sent with null, never the text "None"
    with pytest.raises(schemas.EventSchemaError):
        schemas.example_event(event_type, family_id="None")
    schemas.example_event(event_type, family_id=None)


def test_a_certificate_event_names_the_learner_and_the_module():
    # learning-service issues one certificate per learner and module (COM-049)
    assert "learning.certificate.issued" in TYPES
    schema = schemas.get_schema("learning.certificate.issued")
    assert schema["source_service"] == "learning-service"
    assert set(schema["data"]["required"]) == {
        "topic_id",
        "bank_customer_id",
        "family_id",
        "audience",
        "issued_at",
    }
    # a learner outside a family has a null family, never the text "None"
    schemas.example_event("learning.certificate.issued", family_id=None)
    with pytest.raises(schemas.EventSchemaError):
        schemas.example_event("learning.certificate.issued", family_id="None")


def test_a_planned_budget_alert_names_the_budget_and_its_days():
    # budgeting-service warns about a budget the teen planned (weekly, trip, other)
    assert "budget.planned.threshold.reached" in TYPES
    schema = schemas.get_schema("budget.planned.threshold.reached")
    assert schema["source_service"] == "budgeting-service"
    required = set(schema["data"]["required"])
    assert {"budget_name", "budget_kind", "counting_from", "counting_to"} <= required
    schemas.example_event("budget.planned.threshold.reached", family_id=None)
    with pytest.raises(schemas.EventSchemaError):
        schemas.example_event("budget.planned.threshold.reached", budget_kind="monthly")
    with pytest.raises(schemas.EventSchemaError):
        schemas.example_event("budget.planned.threshold.reached", budget_name="")


def test_a_chore_reminder_says_who_is_reminded_and_why():
    # chores-service: a parent's remind button or the scheduled reminder (CHR-047)
    assert "chore.instance.reminder" in TYPES
    schema = schemas.get_schema("chore.instance.reminder")
    assert schema["source_service"] == "chores-service"
    schemas.example_event(
        "chore.instance.reminder",
        trigger="scheduled",
        reminded_by_bank_customer_id=None,
        due_at=None,
    )
    with pytest.raises(schemas.EventSchemaError):
        schemas.example_event("chore.instance.reminder", trigger="later")
    with pytest.raises(schemas.EventSchemaError):
        schemas.example_event(
            "chore.instance.reminder", assigned_to_bank_customer_id=""
        )


def test_an_event_two_services_publish_is_valid_from_both_and_no_third():
    """G-060 / G-062: the channel switches live in limits-service, a card's screen in
    card-service; both say card.controls.updated."""
    event = schemas.example_event("card.controls.updated")
    for source in ("card-service", "limits-service"):
        schemas.validate({**event, "source_service": source})
    with pytest.raises(schemas.EventSchemaError, match="card-service and limits-serv"):
        schemas.validate({**event, "source_service": "transfer-service"})


def test_a_channel_change_names_no_card():
    schemas.validate_data(
        "card.controls.updated",
        schemas.get_schema("card.controls.updated")["examples"][1],
    )


@pytest.mark.parametrize(
    "event_type",
    [
        "chore.instance.submitted",
        "chore.instance.expired",
        "goal.created",
        "money_request.created",
        "limits.exceeded",
    ],
)
def test_events_for_the_parents_may_name_them(event_type):
    """G-074, G-223: notification-service reads the parents' ids when they are there."""
    data = schemas.get_schema(event_type)["data"]
    assert "parent_bank_customer_ids" in data["properties"]
    assert "parent_bank_customer_ids" not in data["required"]
    event = schemas.example_event(event_type, parent_bank_customer_ids=["CUST-P1"])
    schemas.validate(event)


@pytest.mark.parametrize("change", ["updated", "paused", "resumed", "deleted"])
def test_a_rule_change_may_say_whose_rule_it_is(change):
    """G-069; optional, so one from an older pocket-money-service is still valid."""
    event = schemas.example_event(f"pocket_money.rule.{change}")
    schemas.validate(event)
    for field in ("child_bank_customer_id", "parent_bank_customer_id", "child_name"):
        del event["data"][field]
    schemas.validate(event)


def test_a_completed_transfer_may_carry_the_callers_key_and_reference():
    """G-051"""
    schemas.validate(
        schemas.example_event("transfer.completed", idempotency_key="k", reference=None)
    )


def test_an_unpaid_reward_names_the_chore_and_the_parent():
    """G-075"""
    required = schemas.get_schema("chore.reward.unpaid")["data"]["required"]
    assert {"chore_title", "parent_bank_customer_id", "reward_status"} <= set(required)


def test_a_refresh_event_carries_a_hash_never_a_token():
    """G-021"""
    with pytest.raises(schemas.EventSchemaError):
        schemas.validate(
            schemas.example_event(
                "user.session.refreshed", replaced_token_hash="eyJhbGciOi.x.y"
            )
        )
