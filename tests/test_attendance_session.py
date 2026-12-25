"""Punch role labels, daily duration payload, checkout notification, admin log."""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.utils import timezone

from attendance.models import CheckIn, CheckInPunch
from biometrics.pins import ensure_device_keypad_id
from notifications.models import MemberNotification
from notifications.services import CATALOG, format_push
from payments.services import receive_cash

pytestmark = pytest.mark.django_db


def _heartbeat(client, settings, **overrides):
    settings.ATTENDANCE_DEVICE_KEY = "test-device-key"
    payload = {
        "bridge_device_id": "dev-f19",
        "online": True,
        "name": "F19",
        "serial": "SN-F19",
        "firmware": "1.0",
        "user_count": 3,
        "ip": "192.168.0.201",
        "port": 4370,
        "fp_version": 10,
        "pin_width": 9,
    }
    payload.update(overrides)
    return client.post(
        "/api/v1/internal/bridge/heartbeat/",
        payload,
        format="json",
        HTTP_X_DEVICE_KEY="test-device-key",
    )


def _activate(staff, member, plan):
    member.member_profile.profile_complete = True
    member.member_profile.save()
    receive_cash(staff, member.member_profile, plan.pk)
    return ensure_device_keypad_id(member.member_profile)


def _register_roles(client, settings):
    _heartbeat(client, settings)
    _heartbeat(
        client,
        settings,
        bridge_device_id="dev-sense",
        name="SenseFace 2A",
        serial="SN-SENSE",
        ip="192.168.0.202",
        port=4371,
        fp_version=13,
        pin_width=14,
    )


def test_month_punch_events_follow_device_roles(client, staff, member, plan, settings):
    keypad = _activate(staff, member, plan)
    _register_roles(client, settings)
    start = timezone.now()
    client.post(
        "/api/v1/internal/attendance/check-in/",
        {
            "member_id": keypad,
            "checked_in_at": start.isoformat(),
            "source": "device",
            "bridge_device_id": "dev-f19",
        },
        format="json",
        HTTP_X_DEVICE_KEY="test-device-key",
    )
    client.post(
        "/api/v1/internal/attendance/check-in/",
        {
            "member_id": keypad,
            "checked_in_at": (start + timedelta(minutes=45)).isoformat(),
            "source": "device",
            "bridge_device_id": "dev-sense",
        },
        format="json",
        HTTP_X_DEVICE_KEY="test-device-key",
    )
    visit = CheckIn.objects.get(member=member.member_profile)
    punches = list(CheckInPunch.objects.filter(check_in=visit).order_by("punched_at"))
    assert punches[0].attendance_role == "check_in"
    assert punches[-1].attendance_role == "check_out"

    client.force_authenticate(member)
    month = client.get(
        "/api/v1/member/attendance/",
        {"year": visit.check_in_date.year, "month": visit.check_in_date.month},
    )
    assert month.status_code == 200
    session = month.data["sessions"][0]
    assert session["duration_minutes"] >= 45
    assert session["checked_out_at"] is not None
    events = session["punch_events"]
    assert events[0]["role"] == "check_in"
    assert events[0]["device_name"] == "F19"
    assert events[-1]["role"] == "check_out"
    assert events[-1]["device_name"] == "SenseFace 2A"
    assert session["punches"][0] == session["checked_in_at"]


def test_checkout_creates_one_session_notification(client, staff, member, plan, settings):
    keypad = _activate(staff, member, plan)
    _register_roles(client, settings)
    start = timezone.now()
    client.post(
        "/api/v1/internal/attendance/check-in/",
        {
            "member_id": keypad,
            "checked_in_at": start.isoformat(),
            "source": "device",
            "bridge_device_id": "dev-f19",
        },
        format="json",
        HTTP_X_DEVICE_KEY="test-device-key",
    )
    too_soon = client.post(
        "/api/v1/internal/attendance/check-in/",
        {
            "member_id": keypad,
            "checked_in_at": (start + timedelta(seconds=30)).isoformat(),
            "source": "device",
            "bridge_device_id": "dev-sense",
        },
        format="json",
        HTTP_X_DEVICE_KEY="test-device-key",
    )
    assert too_soon.data["recorded"] is False
    assert not MemberNotification.objects.filter(
        user=member, code="attendance_session_complete"
    ).exists()

    out = client.post(
        "/api/v1/internal/attendance/check-in/",
        {
            "member_id": keypad,
            "checked_in_at": (start + timedelta(minutes=35)).isoformat(),
            "source": "device",
            "bridge_device_id": "dev-sense",
        },
        format="json",
        HTTP_X_DEVICE_KEY="test-device-key",
    )
    assert out.status_code == 200
    notes = MemberNotification.objects.filter(user=member, code="attendance_session_complete")
    assert notes.count() == 1
    note = notes.get()
    assert note.kind == "attendance"
    assert int(note.body_params["minutes"]) >= 35
    title, body = format_push(note)
    assert title
    assert str(note.body_params["minutes"]) in body or "মিনিট" in body or "minutes" in body

    again = client.post(
        "/api/v1/internal/attendance/check-in/",
        {
            "member_id": keypad,
            "checked_in_at": (start + timedelta(minutes=50)).isoformat(),
            "source": "device",
            "bridge_device_id": "dev-sense",
        },
        format="json",
        HTTP_X_DEVICE_KEY="test-device-key",
    )
    assert again.status_code == 200
    assert (
        MemberNotification.objects.filter(user=member, code="attendance_session_complete").count()
        == 1
    )
    assert CATALOG["attendance_session_complete"][0] == "attendance"
    assert CATALOG["attendance_session_complete"][3] is True
    assert CATALOG["attendance_session_complete"][4] is False


def test_admin_member_attendance_requires_staff(client, staff, member, plan, settings):
    keypad = _activate(staff, member, plan)
    _register_roles(client, settings)
    start = timezone.now()
    client.post(
        "/api/v1/internal/attendance/check-in/",
        {
            "member_id": keypad,
            "checked_in_at": start.isoformat(),
            "source": "device",
            "bridge_device_id": "dev-f19",
        },
        format="json",
        HTTP_X_DEVICE_KEY="test-device-key",
    )
    visit = CheckIn.objects.get(member=member.member_profile)
    url = f"/api/v1/admin/members/{member.pk}/attendance/"
    query = {"year": visit.check_in_date.year, "month": visit.check_in_date.month}

    client.force_authenticate(member)
    assert client.get(url, query).status_code == 403

    client.force_authenticate(staff)
    resp = client.get(url, query)
    assert resp.status_code == 200
    assert resp.data["visit_count"] == 1
    assert resp.data["sessions"][0]["punch_events"][0]["role"] == "check_in"


def test_same_day_check_in_after_checkout_reopens_and_logs(client, staff, member, plan, settings):
    keypad = _activate(staff, member, plan)
    _register_roles(client, settings)
    start = timezone.now()
    client.post(
        "/api/v1/internal/attendance/check-in/",
        {
            "member_id": keypad,
            "checked_in_at": start.isoformat(),
            "source": "device",
            "bridge_device_id": "dev-f19",
        },
        format="json",
        HTTP_X_DEVICE_KEY="test-device-key",
    )
    client.post(
        "/api/v1/internal/attendance/check-in/",
        {
            "member_id": keypad,
            "checked_in_at": (start + timedelta(minutes=20)).isoformat(),
            "source": "device",
            "bridge_device_id": "dev-sense",
        },
        format="json",
        HTTP_X_DEVICE_KEY="test-device-key",
    )
    again = client.post(
        "/api/v1/internal/attendance/check-in/",
        {
            "member_id": keypad,
            "checked_in_at": (start + timedelta(minutes=40)).isoformat(),
            "source": "device",
            "bridge_device_id": "dev-f19",
        },
        format="json",
        HTTP_X_DEVICE_KEY="test-device-key",
    )
    assert again.status_code == 200
    visit = CheckIn.objects.get(member=member.member_profile)
    visit.refresh_from_db()
    assert visit.checked_out_at is None
    punches = list(CheckInPunch.objects.filter(check_in=visit).order_by("punched_at"))
    assert len(punches) == 3
    assert punches[-1].attendance_role == "check_in"

    client.force_authenticate(member)
    month = client.get(
        "/api/v1/member/attendance/",
        {"year": visit.check_in_date.year, "month": visit.check_in_date.month},
    )
    session = month.data["sessions"][0]
    assert session["is_active_session"] is True
    assert session["punch_events"][-1]["role"] == "check_in"
    assert session["checked_out_at"] is None


def test_clear_device_logs_deletes_matching_server_punches(client, staff, member, plan, settings):
    keypad = _activate(staff, member, plan)
    _register_roles(client, settings)
    start = timezone.now()
    client.post(
        "/api/v1/internal/attendance/check-in/",
        {
            "member_id": keypad,
            "checked_in_at": start.isoformat(),
            "source": "device",
            "bridge_device_id": "dev-f19",
        },
        format="json",
        HTTP_X_DEVICE_KEY="test-device-key",
    )
    client.post(
        "/api/v1/internal/attendance/check-in/",
        {
            "member_id": keypad,
            "checked_in_at": (start + timedelta(minutes=25)).isoformat(),
            "source": "device",
            "bridge_device_id": "dev-sense",
        },
        format="json",
        HTTP_X_DEVICE_KEY="test-device-key",
    )
    cleared = client.post(
        "/api/v1/internal/attendance/clear/",
        {"bridge_device_id": "dev-f19"},
        format="json",
        HTTP_X_DEVICE_KEY="test-device-key",
    )
    assert cleared.status_code == 200
    assert cleared.data["deleted_member_punches"] == 1
    assert not CheckInPunch.objects.filter(bridge_device_id="dev-f19").exists()
    remaining = list(CheckInPunch.objects.filter(check_in__member=member.member_profile))
    assert len(remaining) == 1
    assert remaining[0].bridge_device_id == "dev-sense"

    wiped = client.post(
        "/api/v1/internal/attendance/clear/",
        {"bridge_device_id": "dev-sense"},
        format="json",
        HTTP_X_DEVICE_KEY="test-device-key",
    )
    assert wiped.status_code == 200
    assert not CheckIn.objects.filter(member=member.member_profile).exists()
