from drf_spectacular.utils import OpenApiExample, extend_schema
from rest_framework import generics, status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from schedules import services
from schedules.serializers import (
    AutoPopulateInput,
    CreateCycleInput,
    ScheduledDayUpdateSerializer,
    SplitPlannerCycleSerializer,
)

_UUID = "3fa85f64-5717-4562-b3fc-2c963f66afa6"

_CREATE_CYCLE_EXAMPLE = OpenApiExample(
    "Create 7-day PPL cycle",
    value={
        "name": "Hypertrophy Block A",
        "mesocycle_phase": "accumulation",
        "cycle_length_days": 7,
        "starts_on": "2026-12-01",
        "days": [
            {
                "day_index": 0,
                "label": "Push",
                "assigned_routine_id": _UUID,
                "is_rest_day": False,
                "target_focus_tags": ["push", "hypertrophy"],
            },
            {
                "day_index": 3,
                "label": "Rest",
                "is_rest_day": True,
                "target_focus_tags": ["recovery"],
            },
        ],
    },
    request_only=True,
)

_UPDATE_DAY_EXAMPLE = OpenApiExample(
    "Assign routine to day",
    value={
        "label": "Upper Strength",
        "assigned_routine_id": _UUID,
        "is_rest_day": False,
        "target_focus_tags": ["upper", "strength"],
        "split_category": "upper",
        "focus_tag": "strength",
    },
    request_only=True,
)

_AUTO_POPULATE_EXAMPLE = OpenApiExample(
    "Auto-fill with PPL template",
    value={"template": "ppl", "prefer_custom": True},
    request_only=True,
)


class ActiveCycleView(generics.GenericAPIView):
    """Retrieve or configure the user's active periodization / split planner cycle."""

    permission_classes = [IsAuthenticated]
    serializer_class = SplitPlannerCycleSerializer

    @extend_schema(responses=SplitPlannerCycleSerializer)
    def get(self, request):
        cycle = services.active_cycle(request.user)
        return Response(SplitPlannerCycleSerializer(cycle).data)

    @extend_schema(
        request=CreateCycleInput,
        responses={201: SplitPlannerCycleSerializer},
        examples=[_CREATE_CYCLE_EXAMPLE],
    )
    def post(self, request):
        serializer = CreateCycleInput(data=request.data, context={"request": request})
        serializer.is_valid(raise_exception=True)
        cycle = services.create_cycle(request.user, serializer.validated_data)
        return Response(SplitPlannerCycleSerializer(cycle).data, status=status.HTTP_201_CREATED)

    @extend_schema(
        request=CreateCycleInput,
        responses=SplitPlannerCycleSerializer,
        examples=[_CREATE_CYCLE_EXAMPLE],
    )
    def patch(self, request):
        serializer = CreateCycleInput(data=request.data, partial=True, context={"request": request})
        serializer.is_valid(raise_exception=True)
        cycle = services.update_cycle(request.user, serializer.validated_data)
        return Response(SplitPlannerCycleSerializer(cycle).data)


class ActiveCycleDayView(generics.GenericAPIView):
    """Assign or swap a routine on a specific day of the active microcycle."""

    permission_classes = [IsAuthenticated]
    serializer_class = ScheduledDayUpdateSerializer

    @extend_schema(
        request=ScheduledDayUpdateSerializer,
        responses=SplitPlannerCycleSerializer,
        examples=[_UPDATE_DAY_EXAMPLE],
    )
    def put(self, request, day_index):
        serializer = ScheduledDayUpdateSerializer(data=request.data, context={"request": request})
        serializer.is_valid(raise_exception=True)
        cycle = services.update_day(request.user, day_index, serializer.validated_data)
        return Response(SplitPlannerCycleSerializer(cycle).data)


class AutoPopulateCycleView(generics.GenericAPIView):
    """Auto-fill active cycle days with matching routines based on split templates (PPL, Upper/Lower, Full Body)."""

    permission_classes = [IsAuthenticated]
    serializer_class = AutoPopulateInput

    @extend_schema(
        request=AutoPopulateInput,
        responses=SplitPlannerCycleSerializer,
        examples=[_AUTO_POPULATE_EXAMPLE],
    )
    def post(self, request):
        serializer = AutoPopulateInput(data=request.data)
        serializer.is_valid(raise_exception=True)
        cycle = services.auto_populate(
            request.user,
            template=serializer.validated_data["template"],
            prefer_custom=serializer.validated_data.get("prefer_custom", True),
        )
        return Response(SplitPlannerCycleSerializer(cycle).data)
