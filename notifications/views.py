from drf_spectacular.utils import OpenApiExample, extend_schema
from rest_framework import generics
from rest_framework.response import Response
from rest_framework.views import APIView

from core.api import AdminOnly, StaffPermission, SuperOnly
from notifications import services
from notifications.models import StaffAnnouncement
from notifications.serializers import (
    AdminAnnouncementCreateOutput,
    AdminAnnouncementInput,
    AdminAnnouncementResendOutput,
    AdminAnnouncementResendSmsOutput,
    AdminAnnouncementSerializer,
    AdminAnnouncementUpdateInput,
    OpsAlertSettingsSerializer,
    OpsAlertSettingsUpdateInput,
    StaffPushTestOutput,
    announcement_payload,
)

_ANNOUNCEMENT_ID = "3fa85f64-5717-4562-b3fc-2c963f66afa6"
_MEMBER_ID = "3fa85f64-5717-4562-b3fc-2c963f66afa6"
_STAFF_ID = "3fa85f64-5717-4562-b3fc-2c963f66afa6"

_ANNOUNCEMENT_CREATE_MEMBER_REQUEST = OpenApiExample(
    "Announce to one member",
    value={
        "scope": "member",
        "member_id": _MEMBER_ID,
        "title": "Payment reminder",
        "body": "Your membership renews in 3 days.",
        "send_push": True,
        "send_sms": False,
    },
    request_only=True,
)

_ANNOUNCEMENT_CREATE_ACTIVE_REQUEST = OpenApiExample(
    "Announce to active members",
    value={
        "scope": "active",
        "title": "Holiday hours",
        "body": "The gym is closed on Victory Day.",
        "send_push": True,
        "send_sms": True,
    },
    request_only=True,
)

_ANNOUNCEMENT_CREATE_ALL_REQUEST = OpenApiExample(
    "Announce to all members",
    value={
        "scope": "all",
        "title": "App update",
        "body": "Please update Pure Fitness to the latest version.",
        "send_push": True,
        "send_sms": False,
    },
    request_only=True,
)

_ANNOUNCEMENT_CREATE_RESPONSE = OpenApiExample(
    "Announcement sent",
    value={
        "id": _ANNOUNCEMENT_ID,
        "title": "Holiday hours",
        "body": "The gym is closed on Victory Day.",
        "scope": "active",
        "member_id": None,
        "recipient_count": 42,
        "send_push_requested": True,
        "send_sms_requested": True,
        "created_at": "2026-12-01T09:00:00+06:00",
        "created_by": {
            "id": _STAFF_ID,
            "name": "Karim Ahmed",
            "short_id": "ST-0001",
        },
        "created": 42,
        "push_requested": True,
        "push_sent": 40,
        "push_failed": 0,
        "push_skipped_no_device": 2,
        "push_skipped_disabled": 0,
        "sms_requested": True,
        "sms_sent": 38,
        "sms_failed": 1,
        "sms_skipped_disabled": 0,
        "sms_skipped_no_phone": 3,
    },
    response_only=True,
    status_codes=["201"],
)

_ANNOUNCEMENT_PATCH_REQUEST = OpenApiExample(
    "Update announcement copy",
    value={
        "title": "Holiday hours (updated)",
        "body": "The gym is closed on Victory Day — see you the 17th.",
    },
    request_only=True,
)

_ANNOUNCEMENT_PATCH_RESPONSE = OpenApiExample(
    "Announcement updated",
    value={
        "id": _ANNOUNCEMENT_ID,
        "title": "Holiday hours (updated)",
        "body": "The gym is closed on Victory Day — see you the 17th.",
        "scope": "active",
        "member_id": None,
        "recipient_count": 42,
        "send_push_requested": True,
        "send_sms_requested": True,
        "created_at": "2026-12-01T09:00:00+06:00",
        "created_by": {
            "id": _STAFF_ID,
            "name": "Karim Ahmed",
            "short_id": "ST-0001",
        },
    },
    response_only=True,
    status_codes=["200"],
)

_RESEND_PUSH_RESPONSE = OpenApiExample(
    "Push resent",
    value={
        "push_sent": 40,
        "push_failed": 0,
        "push_skipped_no_device": 2,
        "push_skipped_disabled": 0,
    },
    response_only=True,
    status_codes=["200"],
)

_RESEND_SMS_RESPONSE = OpenApiExample(
    "SMS resent",
    value={
        "sms_sent": 38,
        "sms_failed": 1,
        "sms_skipped_disabled": 0,
        "sms_skipped_no_phone": 3,
    },
    response_only=True,
    status_codes=["200"],
)

_OPS_ALERT_PUT_REQUEST = OpenApiExample(
    "Update ops alert settings",
    value={
        "enrollment_live_enabled": True,
        "daily_digest_enabled": True,
        "recipient_ids": [_STAFF_ID],
    },
    request_only=True,
)

_OPS_ALERT_PUT_RESPONSE = OpenApiExample(
    "Ops alert settings saved",
    value={
        "enrollment_live_enabled": True,
        "daily_digest_enabled": True,
        "recipients": [
            {
                "id": _STAFF_ID,
                "name": "Karim Ahmed",
                "short_id": "ST-0001",
                "phone": "+8801712345678",
            }
        ],
    },
    response_only=True,
    status_codes=["200"],
)


def _method_permissions(mapping):
    def get_permissions(self):
        code = mapping.get(self.request.method)
        if code is None:
            return [StaffPermission("notifications.view")()]
        return [StaffPermission(code)()]

    return get_permissions


class AnnouncementList(generics.ListCreateAPIView):
    serializer_class = AdminAnnouncementSerializer
    get_permissions = _method_permissions(
        {"GET": "notifications.view", "POST": "notifications.create"}
    )

    def get_queryset(self):
        return services.list_announcements()

    def list(self, request, *args, **kwargs):
        queryset = self.filter_queryset(self.get_queryset())
        page = self.paginate_queryset(queryset)
        rows = page if page is not None else queryset
        data = [announcement_payload(c) for c in rows]
        if page is not None:
            return self.get_paginated_response(data)
        return Response(data)

    @extend_schema(
        request=AdminAnnouncementInput,
        responses={201: AdminAnnouncementCreateOutput},
        examples=[
            _ANNOUNCEMENT_CREATE_MEMBER_REQUEST,
            _ANNOUNCEMENT_CREATE_ACTIVE_REQUEST,
            _ANNOUNCEMENT_CREATE_ALL_REQUEST,
            _ANNOUNCEMENT_CREATE_RESPONSE,
        ],
    )
    def post(self, request, *args, **kwargs):
        serializer = AdminAnnouncementInput(data=request.data)
        serializer.is_valid(raise_exception=True)
        payload = services.send_announcement(request.user, serializer.validated_data)
        return Response(payload, status=201)


class AnnouncementDetail(generics.GenericAPIView):
    serializer_class = AdminAnnouncementSerializer
    queryset = StaffAnnouncement.objects.all()
    get_permissions = _method_permissions(
        {
            "GET": "notifications.view",
            "PATCH": "notifications.update",
            "DELETE": "notifications.delete",
        }
    )

    def get_object(self):
        return services.get_announcement(self.kwargs["pk"])

    def get(self, request, *args, **kwargs):
        return Response(announcement_payload(self.get_object()))

    @extend_schema(
        request=AdminAnnouncementUpdateInput,
        responses=AdminAnnouncementSerializer,
        examples=[_ANNOUNCEMENT_PATCH_REQUEST, _ANNOUNCEMENT_PATCH_RESPONSE],
    )
    def patch(self, request, *args, **kwargs):
        data = AdminAnnouncementUpdateInput(data=request.data, partial=True)
        data.is_valid(raise_exception=True)
        return Response(
            services.update_announcement(request.user, self.kwargs["pk"], data.validated_data)
        )

    def delete(self, request, *args, **kwargs):
        services.delete_announcement(request.user, self.kwargs["pk"])
        return Response(status=204)


class AnnouncementResendPush(generics.GenericAPIView):
    serializer_class = AdminAnnouncementResendOutput
    permission_classes = [StaffPermission("notifications.create")]

    @extend_schema(
        request=None,
        responses=AdminAnnouncementResendOutput,
        examples=[_RESEND_PUSH_RESPONSE],
    )
    def post(self, request, *args, **kwargs):
        return Response(services.resend_announcement_push(request.user, self.kwargs["pk"]))


class AnnouncementResendSms(generics.GenericAPIView):
    serializer_class = AdminAnnouncementResendSmsOutput
    permission_classes = [StaffPermission("notifications.create")]

    @extend_schema(
        request=None,
        responses=AdminAnnouncementResendSmsOutput,
        examples=[_RESEND_SMS_RESPONSE],
    )
    def post(self, request, *args, **kwargs):
        return Response(services.resend_announcement_sms(request.user, self.kwargs["pk"]))


_STAFF_PUSH_TEST_RESPONSE = OpenApiExample(
    "Self-test delivered",
    value={
        "notification_id": _STAFF_ID,
        "push_sent": 1,
        "push_failed": 0,
        "push_skipped": None,
    },
    response_only=True,
    status_codes=["200"],
)


class StaffPushTestView(APIView):
    """Send a test FCM to the signed-in staff user's own registered devices."""

    permission_classes = [AdminOnly]

    @extend_schema(
        request=None,
        responses={200: StaffPushTestOutput},
        tags=["notifications"],
        operation_id="admin_notifications_test_push",
        examples=[_STAFF_PUSH_TEST_RESPONSE],
    )
    def post(self, request):
        return Response(services.send_staff_push_test(request.user))


class OpsAlertSettingsView(APIView):
    """Super-only shared ops-alert recipient list + event toggles."""

    permission_classes = [SuperOnly]

    @extend_schema(
        responses=OpsAlertSettingsSerializer,
        tags=["notifications"],
        operation_id="admin_ops_alerts_settings_get",
    )
    def get(self, request):
        return Response(services.get_ops_alert_settings())

    @extend_schema(
        request=OpsAlertSettingsUpdateInput,
        responses=OpsAlertSettingsSerializer,
        tags=["notifications"],
        operation_id="admin_ops_alerts_settings_put",
        examples=[_OPS_ALERT_PUT_REQUEST, _OPS_ALERT_PUT_RESPONSE],
    )
    def put(self, request):
        serializer = OpsAlertSettingsUpdateInput(data=request.data)
        serializer.is_valid(raise_exception=True)
        return Response(services.update_ops_alert_settings(request.user, serializer.validated_data))
