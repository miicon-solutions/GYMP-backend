from django.db.models import Q
from drf_spectacular.utils import OpenApiExample, extend_schema
from rest_framework import generics, serializers
from rest_framework.response import Response

from accounts.identifiers import strip_member_id_prefix
from core.api import MemberOnly, StaffPermission, SuperOnly
from members import services
from members.models import MemberProfile
from members.serializers import AdminMemberOutput, ProfileInput, ProfileOutput

_MEMBER_ID = "3fa85f64-5717-4562-b3fc-2c963f66afa6"

_PROFILE_PUT_REQUEST = OpenApiExample(
    "Complete profile",
    value={
        "full_name": "Rahim Uddin",
        "emergency_name": "Karim Uddin",
        "emergency_relationship": "parent",
        "emergency_phone_e164": "+8801712345678",
        "blood_group": "B+",
        "height_cm": "175.0",
        "weight_kg": "72.50",
        "age": 28,
        "sex": "male",
    },
    request_only=True,
)

_PROFILE_PUT_RESPONSE = OpenApiExample(
    "Profile saved",
    value={
        "id": _MEMBER_ID,
        "member_id": "PF-0001",
        "phone_e164": "+8801712345678",
        "full_name": "Rahim Uddin",
        "email": None,
        "signed_in_with_google": False,
        "signed_in_with_apple": False,
        "profile_complete": True,
        "membership_status": "active",
        "emergency_name": "Karim Uddin",
        "emergency_relationship": "parent",
        "emergency_phone_e164": "+8801712345678",
        "blood_group": "B+",
        "height_cm": "175.0",
        "weight_kg": "72.50",
        "age": 28,
        "sex": "male",
        "photo_url": None,
    },
    response_only=True,
    status_codes=["200"],
)


class ProfileView(generics.GenericAPIView):
    permission_classes = [MemberOnly]
    serializer_class = ProfileInput

    @extend_schema(responses=ProfileOutput)
    def get(self, request):
        return Response(services.profile_data(request.user))

    @extend_schema(
        request=ProfileInput,
        responses=ProfileOutput,
        examples=[_PROFILE_PUT_REQUEST, _PROFILE_PUT_RESPONSE],
    )
    def put(self, request):
        data = ProfileInput(data=request.data)
        data.is_valid(raise_exception=True)
        return Response(services.save_profile(request.user, data.validated_data))


class AdminMemberSerializer(AdminMemberOutput):
    def to_representation(self, obj):
        return services.admin_member_data(obj)


class MemberSearch(serializers.Serializer):
    q = serializers.CharField(required=False, allow_blank=True, max_length=200)
    status = serializers.ChoiceField(
        choices=["incomplete", "unpaid", "pending_payment", "active", "expired"],
        required=False,
    )


class AdminMemberList(generics.ListAPIView):
    permission_classes = [StaffPermission("members.view")]
    serializer_class = AdminMemberSerializer

    @extend_schema(parameters=[MemberSearch])
    def get(self, *args, **kwargs):
        return super().get(*args, **kwargs)

    def get_queryset(self):
        data = MemberSearch(data=self.request.query_params)
        data.is_valid(raise_exception=True)
        q = data.validated_data.get("q", "")
        member_q = strip_member_id_prefix(q)
        rows = MemberProfile.objects.select_related("user", "plan").filter(
            Q(member_id__icontains=member_q)
            | Q(user__full_name__icontains=q)
            | Q(user__phone_e164__icontains=q)
        )
        status = data.validated_data.get("status")
        if status == "unpaid":
            return rows.filter(membership_status="none")
        return rows.filter(membership_status=status) if status else rows


class AdminMemberDetail(generics.GenericAPIView):
    serializer_class = AdminMemberSerializer

    def get_permissions(self):
        if self.request.method == "DELETE":
            return [SuperOnly()]
        return [StaffPermission("members.view")()]

    def get(self, request, pk):
        return Response(services.admin_member_data(services.get_member(pk)))

    @extend_schema(responses={204: None})
    def delete(self, request, pk):
        """Hard-delete allowlisted member only (+8801307482200). Super admin app path."""
        services.hard_delete_member(request.user, services.get_member(pk))
        return Response(status=204)


class PhotoView(generics.GenericAPIView):
    from rest_framework.parsers import FormParser, MultiPartParser

    from members.serializers import PhotoInput

    permission_classes = [MemberOnly]
    serializer_class = PhotoInput
    parser_classes = [MultiPartParser, FormParser]

    @extend_schema(responses=ProfileOutput)
    def post(self, request):
        data = self.get_serializer(data=request.data)
        data.is_valid(raise_exception=True)
        return Response(services.upload_photo(request.user, data.validated_data["photo"]))

    def delete(self, request):
        services.delete_photo(request.user)
        return Response(status=204)
