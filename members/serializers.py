import unicodedata

from rest_framework import serializers

from accounts.serializers import MemberOutput, PhoneField
from operations.serializers import GymStatusOutput
from payments.serializers import PaymentSerializer


class BloodGroupField(serializers.ChoiceField):
    def to_internal_value(self, data):
        return super().to_internal_value(str(data).replace("−", "-"))


class ProfileInput(serializers.Serializer):
    full_name = serializers.CharField(min_length=2, max_length=50)
    emergency_name = serializers.CharField(min_length=2, max_length=50)
    emergency_relationship = serializers.ChoiceField(
        choices=["parent", "spouse", "sibling", "friend", "other"]
    )
    emergency_phone_e164 = PhoneField()
    blood_group = BloodGroupField(
        choices=["A+", "A-", "B+", "B-", "AB+", "AB-", "O+", "O-", "Unknown"]
    )
    height_cm = serializers.DecimalField(
        max_digits=5,
        decimal_places=1,
        min_value=50,
        max_value=260,
        required=False,
        allow_null=True,
    )
    weight_kg = serializers.DecimalField(
        max_digits=5,
        decimal_places=2,
        min_value=20,
        max_value=350,
        required=False,
        allow_null=True,
    )
    age = serializers.IntegerField(
        min_value=10,
        max_value=120,
        required=False,
        allow_null=True,
    )
    sex = serializers.ChoiceField(
        choices=["", "male", "female", "other"],
        required=False,
        allow_blank=True,
    )

    def validate(self, attrs):
        for field in ("full_name", "emergency_name"):
            name = attrs[field]
            if not name[0].isalpha() or any(
                not (unicodedata.category(c)[0] in "LM" or c.isspace() or c in "'.-") for c in name
            ):
                raise serializers.ValidationError({field: "Enter a valid name."})
            attrs[field] = name
        return attrs


class PhotoInput(serializers.Serializer):
    photo = serializers.FileField()


class FingerprintInput(serializers.Serializer):
    status = serializers.ChoiceField(choices=["pending", "ready", "failed"])


class ProfileOutput(MemberOutput):
    emergency_name = serializers.CharField(allow_blank=True)
    emergency_relationship = serializers.CharField(allow_blank=True)
    emergency_phone_e164 = serializers.CharField(allow_blank=True)
    blood_group = serializers.CharField()
    height_cm = serializers.DecimalField(
        max_digits=5, decimal_places=1, allow_null=True, required=False
    )
    weight_kg = serializers.DecimalField(
        max_digits=5, decimal_places=2, allow_null=True, required=False
    )
    age = serializers.IntegerField(allow_null=True, required=False)
    sex = serializers.CharField(allow_blank=True, required=False)
    photo_url = serializers.CharField(allow_null=True)
    device_keypad_id = serializers.CharField(
        allow_null=True,
        required=False,
        help_text=(
            "Admin-only digits-only scanner keypad id (no leading zeros). "
            "Omitted from member self profile."
        ),
    )
    device_pin = serializers.CharField(
        allow_null=True,
        required=False,
        help_text=(
            "Admin-only plaintext 4-digit device PIN (single-use). "
            "Omitted from member self profile."
        ),
    )


class PlanBrief(serializers.Serializer):
    id = serializers.UUIDField()
    catalog_id = serializers.CharField(allow_null=True)
    name = serializers.CharField()


class AdminMemberOutput(ProfileOutput):
    fingerprint_status = serializers.CharField()
    plan = PlanBrief(allow_null=True)
    expires_on = serializers.DateField(allow_null=True)
    last_paid_at = serializers.DateTimeField(allow_null=True)


class RecoveryOutput(serializers.Serializer):
    sent = serializers.BooleanField()
    dev_bypass = serializers.BooleanField(required=False)


class DashboardOutput(GymStatusOutput):
    member_id = serializers.CharField()
    full_name = serializers.CharField()
    plan = PlanBrief(allow_null=True)
    status = serializers.CharField()
    expires_on = serializers.DateField(allow_null=True)
    activated_on = serializers.DateField(
        allow_null=True,
        help_text="Dhaka date membership was first activated by payment.",
    )
    days_left = serializers.IntegerField(allow_null=True)
    visits_this_month = serializers.IntegerField()
    last_check_in_at = serializers.DateTimeField(allow_null=True)
    members_inside = serializers.IntegerField(
        help_text="Members currently in the gym: checked in and not checked out."
    )
    fingerprint_status = serializers.CharField()
    gym_status = serializers.CharField()
    payment_preview = PaymentSerializer(many=True)
    has_unread_notifications = serializers.BooleanField()

    def get_fields(self):
        fields = super().get_fields()
        fields.pop("today_weekday", None)
        return fields
