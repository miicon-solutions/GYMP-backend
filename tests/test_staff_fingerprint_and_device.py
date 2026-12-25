from __future__ import annotations

import base64
from unittest.mock import patch

import pytest
from django.utils import timezone

from accounts.models import StaffProfile, User
from attendance.models import StaffCheckIn
from biometrics.bridge import BridgeUnavailable
from biometrics.crypto import encrypt_bytes, sha256_hex
from biometrics.models import (
    FingerprintDevice,
    FingerprintDeviceStaffSyncState,
    StaffBiometricTemplate,
)

pytestmark = pytest.mark.django_db


def _seed_staff_template(staff: StaffProfile, finger_index: int = 0) -> StaffBiometricTemplate:
    raw = b"fake-staff-zk-template"
    return StaffBiometricTemplate.objects.create(
        staff=staff,
        finger_index=finger_index,
        template_ciphertext=encrypt_bytes(raw),
        template_sha256=sha256_hex(raw),
    )


def _online_device(**overrides) -> FingerprintDevice:
    payload = {
        "name": "SenseFace 2A",
        "lan_ip": "192.168.0.202",
        "port": 4371,
        "serial": "SN-SENSE",
        "bridge_device_id": "dev-sense",
        "is_active": True,
        "scanner_online": True,
        "last_seen_at": timezone.now(),
        "user_count": 0,
    }
    payload.update(overrides)
    return FingerprintDevice.objects.create(**payload)


def test_list_staff_templates_empty(client, staff):
    profile = staff.staff_profile
    client.force_authenticate(staff)
    resp = client.get(f"/api/v1/admin/staff/{staff.pk}/fingerprint/templates/")
    assert resp.status_code == 200
    assert resp.data["finger_indexes"] == []
    assert resp.data["fingerprint_status"] == profile.fingerprint_status


def test_list_staff_templates_clears_fingers_missing_on_devices(client, staff):
    profile = staff.staff_profile
    profile.fingerprint_status = "ready"
    profile.device_keypad_id = "1002"
    profile.save(update_fields=["fingerprint_status", "device_keypad_id", "updated_at"])
    _seed_staff_template(profile, 6)
    device = _online_device()
    FingerprintDeviceStaffSyncState.objects.create(
        device=device,
        staff=profile,
        sync_status="accepted",
    )
    client.force_authenticate(staff)
    with patch(
        "biometrics.bridge.get_templates",
        side_effect=BridgeUnavailable("user 1002 not found on device"),
    ):
        resp = client.get(f"/api/v1/admin/staff/{staff.pk}/fingerprint/templates/")
    assert resp.status_code == 200
    assert resp.data["finger_indexes"] == []
    assert resp.data["fingerprint_status"] == "pending"
    assert resp.data["sync_results"] == []
    profile.refresh_from_db()
    assert profile.fingerprint_status == "pending"
    assert not StaffBiometricTemplate.objects.filter(staff=profile).exists()
    assert not FingerprintDeviceStaffSyncState.objects.filter(staff=profile).exists()


def test_list_staff_templates_keeps_fingers_present_on_device(client, staff):
    profile = staff.staff_profile
    profile.fingerprint_status = "ready"
    profile.device_keypad_id = "1002"
    profile.save(update_fields=["fingerprint_status", "device_keypad_id", "updated_at"])
    _seed_staff_template(profile, 6)
    _online_device(user_count=1)
    client.force_authenticate(staff)
    with patch(
        "biometrics.bridge.get_templates",
        return_value={"ok": True, "templates": {"6": "dGVtcGxhdGU="}},
    ):
        resp = client.get(f"/api/v1/admin/staff/{staff.pk}/fingerprint/templates/")
    assert resp.status_code == 200
    assert resp.data["finger_indexes"] == [6]
    assert resp.data["fingerprint_status"] == "ready"
    assert StaffBiometricTemplate.objects.filter(staff=profile, finger_index=6).exists()


def test_list_staff_templates_keeps_vault_when_device_read_fails(client, staff):
    profile = staff.staff_profile
    profile.fingerprint_status = "ready"
    profile.save(update_fields=["fingerprint_status", "updated_at"])
    _seed_staff_template(profile, 6)
    _online_device()
    client.force_authenticate(staff)
    with patch(
        "biometrics.bridge.get_templates",
        side_effect=BridgeUnavailable(
            "Fingerprint device bridge did not complete the request in time."
        ),
    ):
        resp = client.get(f"/api/v1/admin/staff/{staff.pk}/fingerprint/templates/")
    assert resp.status_code == 200
    assert resp.data["finger_indexes"] == [6]
    assert StaffBiometricTemplate.objects.filter(staff=profile, finger_index=6).exists()


def test_enroll_staff_interactive_sets_ready(client, staff, super_admin, settings):
    settings.ZKTECO_BRIDGE_URL = "http://bridge.test"
    settings.ZKTECO_BRIDGE_KEY = "test-key"
    profile = staff.staff_profile
    template_b64 = base64.b64encode(b"captured-staff-template").decode()

    client.force_authenticate(super_admin)
    with (
        patch("biometrics.bridge.require_device_online", return_value=None),
        patch(
            "biometrics.bridge.enroll_session",
            return_value={"ok": True, "finger_id": 2, "templates": {"2": template_b64}},
        ) as enroll_session,
    ):
        resp = client.post(
            f"/api/v1/admin/staff/{staff.pk}/fingerprint/enroll/",
            {"finger_id": 2},
            format="json",
        )
    assert resp.status_code == 200
    assert resp.data["enrolled"] is True
    assert resp.data["finger_id"] == 2
    assert resp.data["fingerprint_status"] == "ready"
    assert resp.data["finger_indexes"] == [2]
    profile.refresh_from_db()
    assert profile.fingerprint_status == "ready"
    assert StaffBiometricTemplate.objects.filter(staff=profile, finger_index=2).exists()
    enroll_session.assert_called()
    assert enroll_session.call_args.kwargs["user_id"] == profile.device_keypad_id
    assert str(enroll_session.call_args.kwargs["user_id"]).isdigit()
    assert enroll_session.call_args.kwargs["privilege"] == 0


def test_delete_staff_template_sets_pending(client, staff, super_admin, settings):
    settings.ZKTECO_BRIDGE_URL = "http://bridge.test"
    settings.ZKTECO_BRIDGE_KEY = "test-key"
    profile = staff.staff_profile
    profile.fingerprint_status = "ready"
    profile.save(update_fields=["fingerprint_status", "updated_at"])
    _seed_staff_template(profile, 0)

    client.force_authenticate(super_admin)
    with (
        patch("biometrics.bridge.require_device_online", return_value=None),
        patch("biometrics.bridge.delete_fingerprint", return_value={"ok": True}),
    ):
        resp = client.delete(f"/api/v1/admin/staff/{staff.pk}/fingerprint/templates/0/")
    assert resp.status_code == 200
    assert resp.data["finger_indexes"] == []
    assert resp.data["fingerprint_status"] == "pending"


def test_delete_staff_template_succeeds_when_device_user_already_gone(
    client, staff, super_admin, settings
):
    settings.ZKTECO_BRIDGE_URL = "http://bridge.test"
    settings.ZKTECO_BRIDGE_KEY = "test-key"
    profile = staff.staff_profile
    profile.fingerprint_status = "ready"
    profile.device_keypad_id = "1002"
    profile.save(update_fields=["fingerprint_status", "device_keypad_id", "updated_at"])
    _seed_staff_template(profile, 6)

    client.force_authenticate(super_admin)
    with (
        patch("biometrics.bridge.require_device_online", return_value=None),
        patch(
            "biometrics.bridge.delete_fingerprint",
            side_effect=BridgeUnavailable("user 1002 not found on device"),
        ),
    ):
        resp = client.delete(f"/api/v1/admin/staff/{staff.pk}/fingerprint/templates/6/")
    assert resp.status_code == 200
    assert resp.data["finger_indexes"] == []
    assert resp.data["fingerprint_status"] == "pending"
    assert not StaffBiometricTemplate.objects.filter(staff=profile).exists()


def test_staff_defer_sync_enroll_and_sync(client, staff, super_admin, settings):
    settings.ZKTECO_BRIDGE_URL = "http://bridge.test"
    settings.ZKTECO_BRIDGE_KEY = "test-key"
    template_b64 = base64.b64encode(b"captured-staff-template").decode()
    client.force_authenticate(super_admin)
    with (
        patch("biometrics.bridge.require_device_online", return_value=None),
        patch(
            "biometrics.bridge.enroll_session",
            return_value={
                "ok": True,
                "finger_id": 2,
                "templates": {"2": template_b64},
                "device_id": "dev-f19",
            },
        ),
        patch("biometrics.fanout.fanout_staff") as fanout,
    ):
        resp = client.post(
            f"/api/v1/admin/staff/{staff.pk}/fingerprint/enroll/",
            {"finger_id": 2, "device_id": "dev-f19", "defer_sync": True},
            format="json",
        )
    assert resp.status_code == 200
    assert resp.data["enrolled"] is True
    assert resp.data["sync_results"] == []
    fanout.assert_not_called()
    assert StaffBiometricTemplate.objects.filter(staff=staff.staff_profile, finger_index=2).exists()

    with patch(
        "biometrics.fanout.fanout_staff",
        return_value=[
            {
                "device_id": "dev-sense",
                "bridge_device_id": "dev-sense",
                "device_name": "SenseFace 2A",
                "status": "pending",
                "needs_enroll": False,
            }
        ],
    ) as fanout:
        sync = client.post(
            f"/api/v1/admin/staff/{staff.pk}/fingerprint/sync/",
            {"source_device_id": "dev-f19"},
            format="json",
        )
    assert sync.status_code == 200
    assert sync.data["sync_results"][0]["bridge_device_id"] == "dev-sense"
    fanout.assert_called()


def test_device_checkin_resolves_staff_short_id(client, staff):
    short_id = staff.staff_profile.short_id
    at = timezone.now()
    resp = client.post(
        "/api/v1/internal/attendance/check-in/",
        {"member_id": short_id, "checked_in_at": at.isoformat(), "source": "device"},
        format="json",
        HTTP_X_DEVICE_KEY="test-device-key",
    )
    assert resp.status_code == 200
    assert resp.data["member_id"] == short_id
    assert resp.data["subject"] == "staff"
    assert StaffCheckIn.objects.filter(staff=staff.staff_profile).exists()


def test_device_controllers_permission_gated(client, staff, super_admin, settings):
    settings.ZKTECO_BRIDGE_URL = "http://bridge.test"
    settings.ZKTECO_BRIDGE_KEY = "test-key"

    limited = User.objects.create_user("+8801511111111", role="admin", full_name="Limited")
    StaffProfile.objects.create(user=limited, short_id="ADM-LIM", permissions=["members.view"])

    client.force_authenticate(limited)
    denied = client.get("/api/v1/admin/device/controllers/")
    assert denied.status_code == 403

    client.force_authenticate(staff)
    empty = client.get("/api/v1/admin/device/controllers/")
    assert empty.status_code == 200
    assert empty.data["count"] == 0

    with (
        patch(
            "biometrics.bridge.require_device_online",
            return_value=None,
        ),
        patch("biometrics.bridge.ensure_user", return_value={"ok": True}) as ensure,
    ):
        added = client.post(
            "/api/v1/admin/device/controllers/",
            {"staff_id": str(staff.pk)},
            format="json",
        )
    assert added.status_code == 200
    assert added.data["device_admin"] is True
    assert added.data["short_id"] == staff.staff_profile.short_id
    ensure.assert_called()
    assert ensure.call_args.kwargs["privilege"] == 14

    staff.staff_profile.refresh_from_db()
    assert staff.staff_profile.device_admin is True

    listed = client.get("/api/v1/admin/device/controllers/")
    assert listed.status_code == 200
    assert listed.data["count"] == 1

    with patch("biometrics.bridge.ensure_user", return_value={"ok": True}) as demote:
        removed = client.delete(f"/api/v1/admin/device/controllers/{staff.pk}/")
    assert removed.status_code == 200
    assert removed.data["removed"] is True
    demote.assert_called()
    assert demote.call_args.kwargs["privilege"] == 0
    staff.staff_profile.refresh_from_db()
    assert staff.staff_profile.device_admin is False
