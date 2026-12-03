from django.shortcuts import get_object_or_404
from drf_spectacular.utils import OpenApiExample, extend_schema, extend_schema_view
from rest_framework import generics
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from core.api import MemberOnly, StaffPermission
from plans import services
from plans.models import Offer, Plan
from plans.serializers import (
    OfferInput,
    OfferReplicateInput,
    OfferReplicateOutput,
    OfferSerializer,
    PlanInput,
    PlanSerializer,
)

_PLAN_ID = "a1b2c3d4-e5f6-7890-abcd-ef1234567890"
_OFFER_ID = "22222222-2222-2222-2222-222222222222"
_OTHER_PLAN_ID = "44444444-4444-4444-4444-444444444444"
_OTHER_OFFER_ID = "33333333-3333-3333-3333-333333333333"

_PLAN_CREATE_REQUEST = OpenApiExample(
    "Create quarterly plan",
    value={
        "name": "Quarterly",
        "duration_months": 3,
        "monthly_rate_taka": 1500,
        "admission_fee_taka": 1000,
        "discount_type": "amount",
        "discount_value": 500,
        "is_active": True,
    },
    request_only=True,
)

_PLAN_CREATE_RESPONSE = OpenApiExample(
    "Quarterly plan created",
    value={
        "id": _PLAN_ID,
        "name": "Quarterly",
        "catalog_id": None,
        "monthly_rate_taka": 1500,
        "admission_fee_taka": 1000,
        "duration_months": 3,
        "discount_type": "amount",
        "discount_value": 500,
        "is_active": True,
        "renewal_taka": 4500,
        "period_coverage_taka": 4500,
        "standing_discount_taka": 500,
        "offer_discount_taka": 0,
        "effective_renewal_taka": 4000,
        "effective_first_payment_taka": 5000,
        "first_payment_taka": 5000,
        "admission_waived": False,
        "active_offer": None,
    },
    response_only=True,
    status_codes=["201"],
)

_PLAN_PATCH_REQUEST = OpenApiExample(
    "Deactivate plan",
    value={"is_active": False},
    request_only=True,
)

_PLAN_PATCH_RESPONSE = OpenApiExample(
    "Plan updated",
    value={
        "id": _PLAN_ID,
        "name": "Quarterly",
        "catalog_id": None,
        "monthly_rate_taka": 1500,
        "admission_fee_taka": 1000,
        "duration_months": 3,
        "discount_type": "amount",
        "discount_value": 500,
        "is_active": False,
        "renewal_taka": 4500,
        "period_coverage_taka": 4500,
        "standing_discount_taka": 500,
        "offer_discount_taka": 0,
        "effective_renewal_taka": 4000,
        "effective_first_payment_taka": 5000,
        "first_payment_taka": 5000,
        "admission_waived": False,
        "active_offer": None,
    },
    response_only=True,
    status_codes=["200"],
)

_OFFER_BODY = {
    "name": "Opening — free admission",
    "starts_on": "2026-11-01",
    "ends_on": "2026-12-31",
    "waive_admission": True,
    "extra_discount_type": "percent",
    "extra_discount_value": 10,
    "max_redemptions": 50,
    "limit_scope": "gym",
    "is_active": True,
}

_OFFER_RESPONSE = {
    "id": _OFFER_ID,
    "plan_id": "11111111-1111-1111-1111-111111111111",
    **_OFFER_BODY,
    "redeemed_count": 0,
    "remaining": 50,
    "admission_waived": True,
}

_OFFER_CREATE_GYM_EXAMPLE = OpenApiExample(
    "Limited offer (gym seat scope)",
    summary=(
        "Creates an offer on THIS plan only. limit_scope=gym shares first-N seats "
        "gym-wide; it does not copy pricing to other plans. Use POST …/offers/replicate/ "
        "to apply the same deal to other durations in one transaction."
    ),
    value=_OFFER_BODY,
    request_only=True,
)

_OFFER_CREATE_OFFER_SCOPE_EXAMPLE = OpenApiExample(
    "Limited offer (per-offer seats)",
    summary="Seats burn only for paid first joins linked to this offer id.",
    value={
        "name": "Plan-only opening",
        "starts_on": "2026-11-01",
        "ends_on": "2026-12-31",
        "waive_admission": True,
        "max_redemptions": 50,
        "limit_scope": "offer",
        "is_active": True,
    },
    request_only=True,
)

_OFFER_CREATE_RESPONSE = OpenApiExample(
    "Offer created",
    value=_OFFER_RESPONSE,
    response_only=True,
    status_codes=["201"],
)

_OFFER_PATCH_FULL_REQUEST = OpenApiExample(
    "Update opening offer",
    summary="Full field update on a single plan's offer. Multi-plan apply uses replicate.",
    value={
        "name": "Opening Offer",
        "starts_on": "2026-12-03",
        "ends_on": "2026-12-20",
        "waive_admission": True,
        "extra_discount_type": "none",
        "extra_discount_value": 0,
        "max_redemptions": 20,
        "limit_scope": "gym",
        "is_active": True,
    },
    request_only=True,
)

_OFFER_PATCH_DEACTIVATE_REQUEST = OpenApiExample(
    "Deactivate offer",
    value={"is_active": False},
    request_only=True,
)

_OFFER_PATCH_RESPONSE = OpenApiExample(
    "Offer updated",
    value={
        "id": _OFFER_ID,
        "plan_id": "11111111-1111-1111-1111-111111111111",
        "name": "Opening Offer",
        "starts_on": "2026-12-03",
        "ends_on": "2026-12-20",
        "waive_admission": True,
        "extra_discount_type": "none",
        "extra_discount_value": 0,
        "max_redemptions": 20,
        "limit_scope": "gym",
        "is_active": True,
        "redeemed_count": 0,
        "remaining": 20,
        "admission_waived": True,
    },
    response_only=True,
    status_codes=["200"],
)

_OFFER_REPLICATE_EXAMPLE = OpenApiExample(
    "Replicate offer to all other plans",
    summary=(
        "One transactional call: upsert on the path plan, then create the same "
        "writable fields on every other plan (or explicit target_plan_ids)."
    ),
    value={**_OFFER_BODY, "apply_to": "all_other_plans"},
    request_only=True,
)

_OFFER_REPLICATE_RESPONSE = OpenApiExample(
    "Offers replicated",
    value={
        "offers": [
            _OFFER_RESPONSE,
            {
                "id": _OTHER_OFFER_ID,
                "plan_id": _OTHER_PLAN_ID,
                **_OFFER_BODY,
                "redeemed_count": 0,
                "remaining": 50,
                "admission_waived": True,
            },
        ]
    },
    response_only=True,
    status_codes=["201", "200"],
)


def _plan_method_permissions(mapping):
    def get_permissions(self):
        code = mapping.get(self.request.method, "plans.view")
        return [StaffPermission(code)()]

    return get_permissions


@extend_schema_view(
    post=extend_schema(
        # Use PlanSerializer in the schema — payments also exports PlanInput.
        request=PlanSerializer,
        responses={201: PlanSerializer},
        examples=[_PLAN_CREATE_REQUEST, _PLAN_CREATE_RESPONSE],
    )
)
class PlanList(generics.ListCreateAPIView):
    serializer_class = PlanSerializer
    get_permissions = _plan_method_permissions({"GET": "plans.view", "POST": "plans.create"})

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return Plan.objects.none()
        services.expire_offers()
        return Plan.objects.all()

    def create(self, request, *args, **kwargs):
        data = PlanInput(data=request.data)
        data.is_valid(raise_exception=True)
        obj = services.save_plan(request.user, data.validated_data)
        return Response(PlanSerializer(obj).data, status=201)


@extend_schema_view(
    patch=extend_schema(
        request=PlanSerializer,
        responses=PlanSerializer,
        examples=[_PLAN_PATCH_REQUEST, _PLAN_PATCH_RESPONSE],
    ),
)
class PlanDetail(generics.GenericAPIView):
    serializer_class = PlanSerializer
    queryset = Plan.objects.all()
    get_permissions = _plan_method_permissions(
        {"GET": "plans.view", "PATCH": "plans.update", "DELETE": "plans.delete"}
    )

    def patch(self, request, *args, **kwargs):
        data = PlanInput(data=request.data, partial=True)
        data.is_valid(raise_exception=True)
        obj = services.save_plan(request.user, data.validated_data, self.get_object())
        return Response(PlanSerializer(obj).data)

    def delete(self, request, *args, **kwargs):
        services.delete_plan(request.user, self.get_object())
        return Response(status=204)


class MemberPlanList(generics.ListAPIView):
    permission_classes = [MemberOnly]
    serializer_class = PlanSerializer

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return Plan.objects.none()
        services.expire_offers()
        return Plan.objects.filter(is_active=True)


class PublicPlanList(MemberPlanList):
    """The published catalogue contains pricing only, never member data."""

    permission_classes = [AllowAny]
    authentication_classes = []


class MemberPlanDetail(generics.RetrieveAPIView):
    permission_classes = [MemberOnly]
    serializer_class = PlanSerializer

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return Plan.objects.none()
        services.expire_offers()
        return Plan.objects.filter(is_active=True)


@extend_schema_view(
    post=extend_schema(
        request=OfferInput,
        responses={201: OfferSerializer},
        examples=[
            _OFFER_CREATE_GYM_EXAMPLE,
            _OFFER_CREATE_OFFER_SCOPE_EXAMPLE,
            _OFFER_CREATE_RESPONSE,
        ],
        description=(
            "Create a special offer on this plan. Pricing/waiver apply only to this "
            "plan_id. limit_scope controls first-N seat counting (offer|plan|gym), not "
            "cross-plan fan-out. Prefer POST …/offers/replicate/ to apply the same deal "
            "to other durations in one transaction — see docs/features/plans.md."
        ),
    )
)
class OfferList(generics.ListCreateAPIView):
    serializer_class = OfferSerializer
    get_permissions = _plan_method_permissions({"GET": "plans.view", "POST": "plans.create"})

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return Offer.objects.none()
        services.expire_offers()
        return Offer.objects.filter(plan=get_object_or_404(Plan, pk=self.kwargs["pk"]))

    def create(self, request, *args, **kwargs):
        data = OfferInput(data=request.data)
        data.is_valid(raise_exception=True)
        obj = services.save_offer(
            request.user, get_object_or_404(Plan, pk=kwargs["pk"]), data.validated_data
        )
        return Response(OfferSerializer(obj).data, status=201)


@extend_schema_view(
    patch=extend_schema(
        request=OfferInput,
        responses={200: OfferSerializer},
        examples=[
            _OFFER_PATCH_FULL_REQUEST,
            _OFFER_PATCH_DEACTIVATE_REQUEST,
            _OFFER_PATCH_RESPONSE,
        ],
        description=(
            "Update one offer on this plan. Partial bodies are allowed. To apply the "
            "same fields to other durations, use POST …/offers/replicate/ with offer_id."
        ),
    )
)
class OfferDetail(generics.GenericAPIView):
    serializer_class = OfferSerializer
    get_permissions = _plan_method_permissions(
        {"GET": "plans.view", "PATCH": "plans.update", "DELETE": "plans.delete"}
    )

    def get_object(self):
        return get_object_or_404(Offer, pk=self.kwargs["offer_id"], plan_id=self.kwargs["pk"])

    def patch(self, request, *args, **kwargs):
        obj = self.get_object()
        data = OfferInput(data=request.data, partial=True)
        data.is_valid(raise_exception=True)
        return Response(
            OfferSerializer(
                services.save_offer(request.user, obj.plan, data.validated_data, obj)
            ).data
        )

    def delete(self, request, *args, **kwargs):
        services.delete_offer(request.user, self.get_object())
        return Response(status=204)


class OfferReplicate(APIView):
    """Upsert one offer on the path plan and create copies on other plans."""

    permission_classes = [StaffPermission("plans.create")]

    @extend_schema(
        tags=["plans"],
        request=OfferReplicateInput,
        responses={201: OfferReplicateOutput, 200: OfferReplicateOutput},
        examples=[_OFFER_REPLICATE_EXAMPLE, _OFFER_REPLICATE_RESPONSE],
        description=(
            "Atomic apply-to-other-plans: upsert the offer on this plan "
            "(create, or update when offer_id is set) and create the same writable "
            "fields on every other plan (apply_to=all_other_plans) or on "
            "target_plan_ids. Overlap or amount-discount failures roll back all rows. "
            "Updating the source offer also requires plans.update."
        ),
    )
    def post(self, request, pk):
        data = OfferReplicateInput(data=request.data)
        data.is_valid(raise_exception=True)
        values = data.validated_data
        offer_id = values.pop("offer_id", None)
        apply_to = values.pop("apply_to", None)
        target_plan_ids = values.pop("target_plan_ids", [])
        created_source = offer_id is None
        offers = services.replicate_offer(
            request.user,
            get_object_or_404(Plan, pk=pk),
            values,
            offer_id=offer_id,
            target_plan_ids=target_plan_ids,
            apply_to=apply_to,
        )
        body = {"offers": OfferSerializer(offers, many=True).data}
        return Response(body, status=201 if created_source else 200)
