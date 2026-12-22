"""Members-inside occupancy from open check-in visits."""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.utils import timezone

from attendance.models import CheckIn
from biometrics.pins import ensure_device_keypad_id
from operations.services import DHAKA
from payments.services import receive_cash

pytestmark = pytest.mark.django_db


def _activate(staff, member, plan):
    member.member_profile.profile_complete = True
    member.member_profile.save()
    receive_cash(staff, member.member_profile, plan.pk)
    member.member_profile.refresh_from_db()
    return ensure_device_keypad_id(member.member_profile)


def _punch(client, member_id, *, at, action="check_in"):
    payload = {
        "member_id": member_id,
        "checked_in_at": at.isoformat(),
        "source": "device",
        "action": action,
    }
    if action == "check_out":
        payload["checked_out_at"] = at.isoformat()
    return client.post(
        "/api/v1/internal/attendance/check-in/",
        payload,
        format="json",
        HTTP_X_DEVICE_KEY="test-device-key",
    )


def _occupancy(client, staff):
    client.force_authenticate(staff)
    resp = client.get("/api/v1/admin/attendance/occupancy/")
    assert resp.status_code == 200
    return resp.data["members_inside"]


def test_occupancy_counts_open_member_visits(client, staff, member, plan):
    keypad = _activate(staff, member, plan)
    start = timezone.now()
    assert _punch(client, keypad, at=start).status_code == 200
    assert _occupancy(client, staff) == 1

    client.force_authenticate(member)
    dashboard = client.get("/api/v1/member/dashboard/")
    assert dashboard.status_code == 200
    assert dashboard.data["members_inside"] == 1


def test_occupancy_drops_after_checkout(client, staff, member, plan):
    keypad = _activate(staff, member, plan)
    start = timezone.now()
    assert _punch(client, keypad, at=start).status_code == 200
    out = _punch(client, keypad, at=start + timedelta(minutes=10), action="check_out")
    assert out.status_code == 200
    assert _occupancy(client, staff) == 0


def test_occupancy_excludes_auto_capped_and_previous_day(client, staff, member, other_member, plan):
    keypad = _activate(staff, member, plan)
    other_keypad = _activate(staff, other_member, plan)
    now = timezone.now()
    assert _punch(client, keypad, at=now - timedelta(minutes=121)).status_code == 200
    assert _punch(client, other_keypad, at=now - timedelta(minutes=20)).status_code == 200

    yesterday = now.astimezone(DHAKA).date() - timedelta(days=1)
    stale = CheckIn.objects.get(member=other_member.member_profile)
    stale.check_in_date = yesterday
    stale.checked_in_at = now - timedelta(days=1, minutes=20)
    stale.last_punch_at = stale.checked_in_at
    stale.save(update_fields=["check_in_date", "checked_in_at", "last_punch_at", "updated_at"])

    assert _occupancy(client, staff) == 0
    capped = CheckIn.objects.get(member=member.member_profile)
    assert capped.checked_out_at is not None
    assert capped.auto_closed is True


def test_occupancy_counts_same_day_reentry(client, staff, member, plan):
    keypad = _activate(staff, member, plan)
    start = timezone.now()
    assert _punch(client, keypad, at=start).status_code == 200
    assert (
        _punch(client, keypad, at=start + timedelta(minutes=20), action="check_out").status_code
        == 200
    )
    assert _occupancy(client, staff) == 0
    again = _punch(client, keypad, at=start + timedelta(minutes=40))
    assert again.status_code == 200
    assert _occupancy(client, staff) == 1


def test_occupancy_ignores_staff_punches(client, staff):
    short_id = staff.staff_profile.short_id
    resp = _punch(client, short_id, at=timezone.now())
    assert resp.status_code == 200
    assert resp.data["subject"] == "staff"
    assert _occupancy(client, staff) == 0


def test_occupancy_requires_dashboard_view(client, staff):
    staff.staff_profile.permissions = ["members.view"]
    staff.staff_profile.save(update_fields=["permissions", "updated_at"])
    client.force_authenticate(staff)
    assert client.get("/api/v1/admin/attendance/occupancy/").status_code == 403
