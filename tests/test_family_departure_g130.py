"""G-130: which rows a member who left, or a closed family, ends."""

import pytest
from django.db.models import Q

from genmo_fb_common import schemas
from genmo_fb_common.family_departure import (
    FAMILY_DELETED,
    MEMBER_REMOVED,
    Departure,
)


class Rows:
    """Stands for a queryset: keeps the filters it was given."""

    def __init__(self, *filters):
        self.filters = filters

    def filter(self, *args, **kwargs):
        return Rows(*self.filters, *args, *([kwargs] if kwargs else []))


def data_of(event_type):
    return schemas.example_event(event_type)["data"]


def test_a_member_who_left_ends_the_rows_that_name_them():
    data = data_of(MEMBER_REMOVED)
    left = Departure.of(MEMBER_REMOVED, data)
    assert left.by == data["removed_by_bank_customer_id"] and not left.whole_family
    mine, named = left.rows(Rows(), "child", "parent").filters
    assert mine == {"family_id": data["family_id"], "created_at__lte": left.at}
    who = data["bank_customer_id"]
    assert named == Q(child=who) | Q(parent=who)


def test_a_closed_family_ends_every_row_of_it():
    left = Departure.of(FAMILY_DELETED, data_of(FAMILY_DELETED))
    assert left.whole_family
    assert len(left.rows(Rows(), "child").filters) == 1


def test_a_member_needs_a_field_so_the_whole_family_is_never_ended_by_mistake():
    with pytest.raises(ValueError):
        Departure.of(MEMBER_REMOVED, data_of(MEMBER_REMOVED)).rows(Rows())


@pytest.mark.parametrize("at", ["yesterday", "2026-12-30T10:00:00"])
def test_a_departure_without_a_clear_moment_is_refused(at):
    with pytest.raises(ValueError):
        Departure.of(MEMBER_REMOVED, {**data_of(MEMBER_REMOVED), "removed_at": at})


def test_another_event_is_no_departure():
    with pytest.raises(ValueError):
        Departure.of("family.member.added", {})
