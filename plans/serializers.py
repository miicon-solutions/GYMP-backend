from rest_framework import serializers

from plans.models import Offer, Plan
from plans.services import active_offer, pricing, serialize_offer


class OfferSerializer(serializers.ModelSerializer):
    plan_id = serializers.UUIDField(read_only=True)
    redeemed_count = serializers.IntegerField(read_only=True, allow_null=True, required=False)
    remaining = serializers.IntegerField(read_only=True, allow_null=True, required=False)
    admission_waived = serializers.BooleanField(read_only=True, required=False)

    class Meta:
        model = Offer
        fields = [
            "id",
            "plan_id",
            "name",
            "starts_on",
            "ends_on",
            "waive_admission",
            "extra_discount_type",
            "extra_discount_value",
            "max_redemptions",
            "limit_scope",
            "is_active",
            "redeemed_count",
            "remaining",
            "admission_waived",
        ]

    def to_representation(self, instance):
        return serialize_offer(instance)


class PlanSerializer(serializers.ModelSerializer):
    duration_months = serializers.ChoiceField(choices=[1, 3, 6, 9, 12])
    catalog_id = serializers.CharField(read_only=True, allow_null=True)
    renewal_taka = serializers.IntegerField(read_only=True)
    period_coverage_taka = serializers.IntegerField(read_only=True)
    effective_renewal_taka = serializers.IntegerField(read_only=True)
    effective_first_payment_taka = serializers.IntegerField(read_only=True)
    first_payment_taka = serializers.IntegerField(read_only=True)
    active_offer = serializers.SerializerMethodField()

    class Meta:
        model = Plan
        fields = [
            "id",
            "name",
            "catalog_id",
            "monthly_rate_taka",
            "admission_fee_taka",
            "duration_months",
            "discount_type",
            "discount_value",
            "is_active",
            "renewal_taka",
            "period_coverage_taka",
            "effective_renewal_taka",
            "effective_first_payment_taka",
            "first_payment_taka",
            "active_offer",
        ]

    def get_active_offer(self, obj) -> dict | None:
        return serialize_offer(active_offer(obj))

    def to_representation(self, instance):
        result = super().to_representation(instance)
        result.update(pricing(instance))
        return result


class PlanInput(PlanSerializer):
    """Writable plan fields; computed values cannot be supplied by clients."""

    def validate(self, attrs):
        if "catalog_id" in self.initial_data:
            raise serializers.ValidationError(
                {"catalog_id": "Catalog plans cannot be created through this API."}
            )
        if not self.partial:
            for key, value in {
                "discount_type": "none",
                "discount_value": 0,
                "admission_fee_taka": 0,
                "is_active": True,
            }.items():
                attrs.setdefault(key, value)
        return attrs


class OfferInput(OfferSerializer):
    def validate(self, attrs):
        if not self.partial:
            for key, value in {
                "extra_discount_type": "none",
                "extra_discount_value": 0,
                "waive_admission": False,
                "is_active": True,
                "limit_scope": "offer",
                "max_redemptions": None,
            }.items():
                attrs.setdefault(key, value)
        return attrs


class OfferReplicateInput(serializers.Serializer):
    """Upsert an offer on the path plan and create the same deal on other plans."""

    name = serializers.CharField(max_length=200)
    starts_on = serializers.DateField()
    ends_on = serializers.DateField()
    waive_admission = serializers.BooleanField(required=False, default=False)
    extra_discount_type = serializers.ChoiceField(
        choices=["none", "amount", "percent"], required=False, default="none"
    )
    extra_discount_value = serializers.IntegerField(required=False, default=0, min_value=0)
    max_redemptions = serializers.IntegerField(required=False, allow_null=True, min_value=1)
    limit_scope = serializers.ChoiceField(
        choices=["offer", "plan", "gym"], required=False, default="offer"
    )
    is_active = serializers.BooleanField(required=False, default=True)
    offer_id = serializers.UUIDField(required=False, allow_null=True)
    apply_to = serializers.ChoiceField(
        choices=["all_other_plans"], required=False, allow_null=True
    )
    target_plan_ids = serializers.ListField(
        child=serializers.UUIDField(), required=False, default=list
    )

    def validate(self, attrs):
        apply_to = attrs.get("apply_to")
        targets = attrs.get("target_plan_ids") or []
        if apply_to is None and not targets:
            raise serializers.ValidationError(
                {
                    "target_plan_ids": (
                        "Provide target_plan_ids or apply_to=all_other_plans."
                    )
                }
            )
        if attrs["ends_on"] < attrs["starts_on"]:
            raise serializers.ValidationError(
                {"ends_on": "Must be on or after the start date."}
            )
        if attrs["extra_discount_type"] == "percent" and attrs["extra_discount_value"] > 100:
            raise serializers.ValidationError({"extra_discount_value": "Maximum is 100."})
        return attrs


class OfferReplicateOutput(serializers.Serializer):
    offers = OfferSerializer(many=True)
