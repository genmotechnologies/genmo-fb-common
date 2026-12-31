"""
Somebody left a family, or the family was closed (G-130): what a service must clean up.

family-service says `family.member.removed` for every member who goes (also for each one of a
family that is closed) and then `family.deleted`. Each service closes its own rows:

    from genmo_fb_common.family_departure import EVENT_KEYS, Departure

    def on_family_event(event_type, data):
        left = Departure.of(event_type, data)
        left.rows(LimitRule.objects.all(), "applies_to_bank_customer_id").update(...)

`rows` finds what is of this family and names the member in one of the given fields; for a
closed family, everything of the family. A row made after the departure is never touched: an
event that comes late (a dead letter moved back) must not undo what a child who came back to
the family has now. Doing it twice changes nothing, so no event ids have to be kept.
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Optional

from django.db.models import Q
from django.utils.dateparse import parse_datetime

MEMBER_REMOVED = "family.member.removed"
FAMILY_DELETED = "family.deleted"
EVENT_KEYS = (MEMBER_REMOVED, FAMILY_DELETED)


@dataclass(frozen=True)
class Departure:
    family_id: str
    bank_customer_id: Optional[str]  # None: the whole family was closed
    by: str  # who removed the member or closed the family
    at: datetime

    @classmethod
    def of(cls, event_type: str, data: dict) -> "Departure":
        """Raises KeyError or ValueError for an event that does not say who left and when."""
        if event_type == MEMBER_REMOVED:
            who = data["bank_customer_id"]
            by, at = data["removed_by_bank_customer_id"], data["removed_at"]
        elif event_type == FAMILY_DELETED:
            who = None
            by, at = data["created_by_bank_customer_id"], data["deleted_at"]
        else:
            raise ValueError(f"not a departure: {event_type}")
        moment = parse_datetime(at)
        if moment is None or moment.tzinfo is None:
            raise ValueError("a departure needs a moment with a time zone")
        return cls(data["family_id"], who, by, moment)

    @property
    def whole_family(self) -> bool:
        return self.bank_customer_id is None

    def rows(self, queryset, *customer_fields: str):
        """
        The rows of `queryset` (a model with `family_id` and `created_at`) this departure
        ends: those that name the member in one of `customer_fields`.
        """
        found = queryset.filter(family_id=self.family_id, created_at__lte=self.at)
        if self.whole_family:
            return found
        if not customer_fields:
            raise ValueError("name the field that holds the member")
        names_member = Q()
        for field in customer_fields:
            names_member |= Q(**{field: self.bank_customer_id})
        return found.filter(names_member)
