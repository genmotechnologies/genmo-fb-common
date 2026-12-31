"""
Base serializers for GenMo services.
"""

from decimal import Decimal

from rest_framework import serializers


class StrictDecimalField(serializers.DecimalField):
    """
    An amount of money as this API takes it: a string ("10.50"). A JSON number is refused with
    400 (G-221): 10.5 has been a float on its way here, and a float does not hold money
    exactly. DRF's own field takes it.
    """

    def to_internal_value(self, data):
        if not isinstance(data, (str, Decimal)):
            self.fail("invalid")
        return super().to_internal_value(data)


class BaseModelSerializer(serializers.ModelSerializer):
    """
    Base serializer with common fields.

    Automatically includes id, created_at, updated_at.
    Excludes deleted_at from output.

    Usage:
        class FamilySerializer(BaseModelSerializer):
            class Meta(BaseModelSerializer.Meta):
                model = Family
                fields = BaseModelSerializer.Meta.fields + ['name', 'created_by']
    """

    id = serializers.UUIDField(read_only=True)
    created_at = serializers.DateTimeField(read_only=True)
    updated_at = serializers.DateTimeField(read_only=True)

    class Meta:
        fields = ["id", "created_at", "updated_at"]
        read_only_fields = ["id", "created_at", "updated_at"]


class ErrorSerializer(serializers.Serializer):
    """
    Serializer for error responses.

    Used by exception handler.
    """

    code = serializers.CharField()
    message = serializers.CharField()
    details = serializers.DictField(required=False)
