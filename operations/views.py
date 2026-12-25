from django.db.models import Q
from django.shortcuts import get_object_or_404
from drf_spectacular.utils import OpenApiExample, extend_schema, extend_schema_view
from rest_framework import generics, serializers
from rest_framework.response import Response

from accounts.identifiers import strip_member_id_prefix
from accounts.models import User
from biometrics import services as bio
from biometrics.serializers import (
    DeviceRegistryOutput,
    DeviceRegistryPatchInput,
    DeviceUserDeleteInput,
    DeviceUsersCompareOutput,
    DeviceUsersDeleteAllOutput,
    DeviceUsersDeleteInput,
)
from core.api import AdminOnly, StaffPermission, SuperOnly
from core.endpoints import query_parameters
from operations import services
from operations.models import Activity, Cost, Holiday
from operations.serializers import (
    ActivitySerializer,
    CostSerializer,
    DeviceControllerInput,
    DeviceControllerOutput,
    DeviceControllersOutput,
    HolidaySerializer,
    StaffDeviceGrantsInput,
    StaffDeviceGrantsOutput,
    StaffInput,
    StaffSerializer,
)

_STAFF_ID = "3fa85f64-5717-4562-b3fc-2c963f66afa6"
_COST_ID = "3fa85f64-5717-4562-b3fc-2c963f66afa6"
_HOLIDAY_ID = "3fa85f64-5717-4562-b3fc-2c963f66afa6"

_STAFF_CREATE_REQUEST = OpenApiExample(
    "Create staff",
    value={
        "name": "Karim Ahmed",
        "phone_e164": "+8801712345678",
        "is_active": True,
        "is_super": False,
        "permissions": ["members.view", "costs.view", "costs.create"],
    },
    request_only=True,
)

_STAFF_CREATE_RESPONSE = OpenApiExample(
    "Staff created",
    value={
        "id": _STAFF_ID,
        "short_id": "ST-0001",
        "name": "Karim Ahmed",
        "phone_e164": "+8801712345678",
        "is_active": True,
        "is_super": False,
        "mfa_enrolled": False,
        "fingerprint_status": "pending",
        "device_admin": False,
        "permissions": ["members.view", "costs.view", "costs.create"],
    },
    response_only=True,
    status_codes=["201"],
)

_STAFF_PATCH_REQUEST = OpenApiExample(
    "Update staff permissions",
    value={
        "name": "Karim Ahmed",
        "phone_e164": "+8801712345678",
        "is_active": True,
        "permissions": ["members.view", "members.update", "costs.view"],
    },
    request_only=True,
)

_STAFF_PATCH_RESPONSE = OpenApiExample(
    "Staff updated",
    value={
        "id": _STAFF_ID,
        "short_id": "ST-0001",
        "name": "Karim Ahmed",
        "phone_e164": "+8801712345678",
        "is_active": True,
        "is_super": False,
        "mfa_enrolled": True,
        "fingerprint_status": "ready",
        "device_admin": False,
        "permissions": ["members.view", "members.update", "costs.view"],
    },
    response_only=True,
    status_codes=["200"],
)

_COST_CREATE_REQUEST = OpenApiExample(
    "Create rent cost",
    value={
        "title": "November rent",
        "category": "rent",
        "amount_taka": 45000,
        "date": "2026-11-01",
        "note": "Ground floor lease",
    },
    request_only=True,
)

_COST_CREATE_RESPONSE = OpenApiExample(
    "Cost created",
    value={
        "id": _COST_ID,
        "title": "November rent",
        "category": "rent",
        "amount_taka": 45000,
        "date": "2026-11-01",
        "note": "Ground floor lease",
        "is_archived": False,
        "created_by": _STAFF_ID,
        "created_at": "2026-11-01T10:00:00+06:00",
        "updated_at": "2026-11-01T10:00:00+06:00",
    },
    response_only=True,
    status_codes=["201"],
)

_COST_PATCH_REQUEST = OpenApiExample(
    "Update cost amount",
    value={
        "title": "November rent",
        "category": "rent",
        "amount_taka": 48000,
        "date": "2026-11-01",
        "note": "Adjusted for VAT",
    },
    request_only=True,
)

_COST_PATCH_RESPONSE = OpenApiExample(
    "Cost updated",
    value={
        "id": _COST_ID,
        "title": "November rent",
        "category": "rent",
        "amount_taka": 48000,
        "date": "2026-11-01",
        "note": "Adjusted for VAT",
        "is_archived": False,
        "created_by": _STAFF_ID,
        "created_at": "2026-11-01T10:00:00+06:00",
        "updated_at": "2026-11-02T09:15:00+06:00",
    },
    response_only=True,
    status_codes=["200"],
)

_HOLIDAY_CREATE_REQUEST = OpenApiExample(
    "Create holiday",
    value={"date": "2026-12-16", "name": "Victory Day"},
    request_only=True,
)

_HOLIDAY_CREATE_RESPONSE = OpenApiExample(
    "Holiday created",
    value={"id": _HOLIDAY_ID, "date": "2026-12-16", "name": "Victory Day"},
    response_only=True,
    status_codes=["201"],
)

_HOLIDAY_PATCH_REQUEST = OpenApiExample(
    "Rename holiday",
    value={"date": "2026-12-16", "name": "Victory Day (closed)"},
    request_only=True,
)

_HOLIDAY_PATCH_RESPONSE = OpenApiExample(
    "Holiday updated",
    value={"id": _HOLIDAY_ID, "date": "2026-12-16", "name": "Victory Day (closed)"},
    response_only=True,
    status_codes=["200"],
)

_DEVICE_CONTROLLER_REQUEST = OpenApiExample(
    "Add device controller",
    value={"staff_id": _STAFF_ID},
    request_only=True,
)

_DEVICE_CONTROLLER_RESPONSE = OpenApiExample(
    "Device controller added",
    value={
        "id": _STAFF_ID,
        "short_id": "ST-0001",
        "name": "Karim Ahmed",
        "is_active": True,
        "fingerprint_status": "ready",
        "device_admin": True,
    },
    response_only=True,
    status_codes=["200"],
)


def _method_permissions(mapping):
    """Build get_permissions using feature.action codes (or SuperOnly)."""

    def get_permissions(self):
        entry = mapping.get(self.request.method)
        if entry is SuperOnly:
            return [SuperOnly()]
        if entry is None:
            return [SuperOnly()]
        return [StaffPermission(entry)()]

    return get_permissions


class StaffList(generics.ListCreateAPIView):
    serializer_class = StaffSerializer
    queryset = User.objects.filter(role="admin").select_related("staff_profile")
    get_permissions = _method_permissions({"GET": "staff.view", "POST": SuperOnly})

    @extend_schema(
        request=StaffInput,
        responses={201: StaffSerializer},
        examples=[_STAFF_CREATE_REQUEST, _STAFF_CREATE_RESPONSE],
    )
    def post(self, request, *args, **kwargs):
        services.require_admin(request.user, True)
        data = StaffInput(data=request.data)
        data.is_valid(raise_exception=True)
        return Response(
            StaffSerializer(services.save_staff(request.user, data.validated_data)).data, status=201
        )


class StaffDetail(generics.GenericAPIView):
    permission_classes = [SuperOnly]
    serializer_class = StaffSerializer
    queryset = User.objects.filter(role="admin")

    @extend_schema(
        request=StaffInput,
        responses=StaffSerializer,
        examples=[_STAFF_PATCH_REQUEST, _STAFF_PATCH_RESPONSE],
    )
    def patch(self, request, *args, **kwargs):
        data = StaffInput(data=request.data, partial=True)
        data.is_valid(raise_exception=True)
        return Response(
            StaffSerializer(
                services.save_staff(request.user, data.validated_data, self.get_object())
            ).data
        )

    def delete(self, request, *args, **kwargs):
        services.delete_staff(request.user, self.get_object())
        return Response(status=204)


class CostQuery(serializers.Serializer):
    include_archived = serializers.BooleanField(default=False)


@extend_schema_view(
    post=extend_schema(
        request=CostSerializer,
        responses={201: CostSerializer},
        examples=[_COST_CREATE_REQUEST, _COST_CREATE_RESPONSE],
    )
)
class CostList(generics.ListCreateAPIView):
    serializer_class = CostSerializer
    get_permissions = _method_permissions({"GET": "costs.view", "POST": "costs.create"})

    @extend_schema(parameters=query_parameters("include_archived"))
    def get(self, *args, **kwargs):
        return super().get(*args, **kwargs)

    def get_queryset(self):
        query = CostQuery(data=self.request.query_params)
        query.is_valid(raise_exception=True)
        return (
            Cost.objects.all()
            if query.validated_data["include_archived"]
            else Cost.objects.filter(is_archived=False)
        )

    def perform_create(self, serializer):
        serializer.instance = services.save_cost(self.request.user, serializer.validated_data)


@extend_schema_view(
    patch=extend_schema(
        request=CostSerializer,
        responses=CostSerializer,
        examples=[_COST_PATCH_REQUEST, _COST_PATCH_RESPONSE],
    )
)
class CostDetail(generics.GenericAPIView):
    serializer_class = CostSerializer
    queryset = Cost.objects.all()
    get_permissions = _method_permissions(
        {"GET": "costs.view", "PATCH": "costs.update", "DELETE": "costs.delete"}
    )

    def patch(self, request, *args, **kwargs):
        data = CostSerializer(data=request.data, partial=True)
        data.is_valid(raise_exception=True)
        return Response(
            CostSerializer(
                services.save_cost(request.user, data.validated_data, self.get_object())
            ).data
        )

    def delete(self, request, *args, **kwargs):
        services.mutate_cost(request.user, self.get_object(), "delete")
        return Response(status=204)


class ActivityQuery(serializers.Serializer):
    q = serializers.CharField(required=False, max_length=200, allow_blank=True)
    area = serializers.ChoiceField(
        choices=["member", "plan", "cost", "staff", "gym", "device"], required=False
    )
    action = serializers.ChoiceField(
        choices=["create", "update", "delete", "activate", "deactivate", "archive"], required=False
    )
    admin_id = serializers.UUIDField(required=False)
    sort = serializers.ChoiceField(choices=["newest", "oldest"], default="newest")
    from_date = serializers.DateTimeField(required=False, input_formats=["iso-8601", "%Y-%m-%d"])
    to = serializers.DateTimeField(required=False, input_formats=["iso-8601", "%Y-%m-%d"])

    def get_fields(self):
        fields = super().get_fields()
        fields["from"] = fields.pop("from_date")
        return fields


class ActivityList(generics.ListAPIView):
    permission_classes = [StaffPermission("activity.view")]
    serializer_class = ActivitySerializer

    @extend_schema(
        parameters=query_parameters("q", "area", "action", "admin_id", "sort", "from", "to")
    )
    def get(self, *args, **kwargs):
        return super().get(*args, **kwargs)

    def get_queryset(self):
        data = ActivityQuery(data=self.request.query_params)
        data.is_valid(raise_exception=True)
        filters = data.validated_data
        rows = Activity.objects.all()
        for key in ("area", "action", "admin_id"):
            if key in filters:
                rows = rows.filter(**{key: filters[key]})
        if filters.get("q"):
            q = filters["q"]
            member_q = strip_member_id_prefix(q)
            query = (
                Q(admin_name__icontains=q)
                | Q(admin_short_id__icontains=q)
                | Q(summary_key__icontains=q)
                | Q(summary_params__icontains=q)
            )
            if member_q != q:
                query |= Q(summary_params__icontains=member_q)
            rows = rows.filter(query)
        for field, lookup in (("from", "created_at__gte"), ("to", "created_at__lte")):
            if field in filters:
                rows = rows.filter(**{lookup: filters[field]})
        self.paginator.ordering = (
            ("created_at", "id") if filters["sort"] == "oldest" else ("-created_at", "-id")
        )
        return rows


@extend_schema_view(
    post=extend_schema(
        request=HolidaySerializer,
        responses={201: HolidaySerializer},
        examples=[_HOLIDAY_CREATE_REQUEST, _HOLIDAY_CREATE_RESPONSE],
    )
)
class HolidayList(generics.ListCreateAPIView):
    serializer_class = HolidaySerializer
    queryset = Holiday.objects.all()
    get_permissions = _method_permissions({"GET": "gym_hours.view", "POST": "gym_hours.create"})

    def perform_create(self, serializer):
        serializer.instance = services.save_holiday(self.request.user, serializer.validated_data)


@extend_schema_view(
    patch=extend_schema(
        request=HolidaySerializer,
        responses=HolidaySerializer,
        examples=[_HOLIDAY_PATCH_REQUEST, _HOLIDAY_PATCH_RESPONSE],
    )
)
class HolidayDetail(generics.GenericAPIView):
    serializer_class = HolidaySerializer
    queryset = Holiday.objects.all()
    get_permissions = _method_permissions(
        {
            "GET": "gym_hours.view",
            "PATCH": "gym_hours.update",
            "DELETE": "gym_hours.delete",
        }
    )

    def patch(self, request, *args, **kwargs):
        data = HolidaySerializer(data=request.data, partial=True)
        data.is_valid(raise_exception=True)
        return Response(
            HolidaySerializer(
                services.save_holiday(request.user, data.validated_data, self.get_object())
            ).data
        )

    def delete(self, request, *args, **kwargs):
        services.delete_holiday(request.user, self.get_object())
        return Response(status=204)


def staff_by_id(pk):
    return get_object_or_404(User, pk=pk, role="admin")


class DeviceControllersList(generics.GenericAPIView):
    """List/add staff who hold ZK device-admin privilege (permission-gated)."""

    get_permissions = _method_permissions(
        {"GET": "device_controllers.view", "POST": "device_controllers.create"}
    )

    @extend_schema(responses={200: DeviceControllersOutput})
    def get(self, request, *args, **kwargs):
        return Response(bio.list_device_controllers())

    @extend_schema(
        request=DeviceControllerInput,
        responses={200: DeviceControllerOutput},
        examples=[_DEVICE_CONTROLLER_REQUEST, _DEVICE_CONTROLLER_RESPONSE],
    )
    def post(self, request, *args, **kwargs):
        data = DeviceControllerInput(data=request.data)
        data.is_valid(raise_exception=True)
        staff = bio.device_controller_input_staff(data.validated_data["staff_id"])
        return Response(
            bio.add_device_controller(
                request.user,
                staff,
                device_ids=data.validated_data.get("device_ids"),
            )
        )


class AdminDeviceDetail(generics.GenericAPIView):
    """Read or update one scanner's attendance role and sync flag."""

    def get_permissions(self):
        if self.request.method == "PATCH":
            return [SuperOnly()]
        return [AdminOnly()]

    @extend_schema(responses={200: DeviceRegistryOutput})
    def get(self, request, pk, *args, **kwargs):
        return Response(bio._device_status_row(bio.get_device_or_404(pk)))

    @extend_schema(request=DeviceRegistryPatchInput, responses={200: DeviceRegistryOutput})
    def patch(self, request, pk, *args, **kwargs):
        data = DeviceRegistryPatchInput(data=request.data)
        data.is_valid(raise_exception=True)
        return Response(
            bio.update_device(request.user, bio.get_device_or_404(pk), data.validated_data)
        )


class AdminDeviceUsersDeleteAll(generics.GenericAPIView):
    """Delete scanner users from the server, every scanner, or both."""

    permission_classes = [SuperOnly]

    @extend_schema(request=DeviceUsersDeleteInput, responses={200: DeviceUsersDeleteAllOutput})
    def post(self, request, *args, **kwargs):
        data = DeviceUsersDeleteInput(data=request.data or {})
        data.is_valid(raise_exception=True)
        return Response(
            bio.delete_all_device_users(
                request.user, scope=data.validated_data.get("scope") or "both"
            )
        )


class AdminDeviceUserDelete(generics.GenericAPIView):
    """Delete one keypad user from server, the selected scanner, or both."""

    permission_classes = [SuperOnly]

    @extend_schema(request=DeviceUserDeleteInput, responses={200: DeviceUsersDeleteAllOutput})
    def post(self, request, pk, *args, **kwargs):
        data = DeviceUserDeleteInput(data=request.data)
        data.is_valid(raise_exception=True)
        return Response(
            bio.delete_device_user(
                request.user,
                pk,
                user_id=data.validated_data["user_id"],
                scope=data.validated_data["scope"],
            )
        )


class AdminDeviceUsers(generics.GenericAPIView):
    """Compare server roster with the live user list on one scanner."""

    permission_classes = [StaffPermission("device_controllers.view")]

    @extend_schema(responses={200: DeviceUsersCompareOutput, 503: DeviceUsersCompareOutput})
    def get(self, request, pk, *args, **kwargs):
        payload = bio.list_device_users(pk)
        status_code = 503 if payload["device_unavailable"] else 200
        return Response(payload, status=status_code)


class StaffDeviceGrantsView(generics.GenericAPIView):
    """Per-device controller grants for one staff member."""

    def get_permissions(self):
        if self.request.method == "PUT":
            return [SuperOnly()]
        return [StaffPermission("device_controllers.view")()]

    @extend_schema(responses={200: StaffDeviceGrantsOutput})
    def get(self, request, pk, *args, **kwargs):
        return Response(bio.list_staff_device_grants(staff_by_id(pk)))

    @extend_schema(request=StaffDeviceGrantsInput, responses={200: StaffDeviceGrantsOutput})
    def put(self, request, pk, *args, **kwargs):
        data = StaffDeviceGrantsInput(data=request.data)
        data.is_valid(raise_exception=True)
        return Response(
            bio.replace_staff_device_grants(
                request.user, staff_by_id(pk), data.validated_data.get("grants") or []
            )
        )
