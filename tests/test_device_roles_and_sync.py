"""Device roles, controller grants, vault fan-out, and rebind."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone

from attendance.models import CheckIn, CheckInPunch
from biometrics.crypto import encrypt_bytes, sha256_hex
from biometrics.fanout import SYNC_PENDING, SYNC_REJECTED, retry_pending_device_sync
from biometrics.models import (
    BridgeDeviceJob,
    FingerprintDevice,
    FingerprintDeviceSyncState,
    MemberBiometricTemplate,
    StaffDeviceGrant,
)
from biometrics.pins import ensure_device_keypad_id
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


def test_heartbeat_sets_default_roles_and_status_lists_devices(client, staff, settings):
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
    f19 = FingerprintDevice.objects.get(bridge_device_id="dev-f19")
    sense = FingerprintDevice.objects.get(bridge_device_id="dev-sense")
    assert f19.attendance_role == "check_in"
    assert sense.attendance_role == "check_out"
    assert f19.fp_version == 10
    assert sense.pin_width == 14

    client.force_authenticate(staff)
    resp = client.get("/api/v1/admin/device/status/")
    assert resp.status_code == 200
    assert len(resp.data["devices"]) == 2
    roles = {row["bridge_device_id"]: row["attendance_role"] for row in resp.data["devices"]}
    assert roles["dev-f19"] == "check_in"
    assert roles["dev-sense"] == "check_out"


def test_heartbeat_rebinds_same_serial_when_ip_changes(client, settings):
    _heartbeat(client, settings)
    first = FingerprintDevice.objects.get(serial="SN-F19")
    _heartbeat(client, settings, ip="192.168.0.210", port=4370)
    assert FingerprintDevice.objects.filter(serial="SN-F19").count() == 1
    rebound = FingerprintDevice.objects.get(serial="SN-F19")
    assert rebound.pk == first.pk
    assert rebound.lan_ip == "192.168.0.210"
    assert rebound.bridge_device_id == "dev-f19"


def test_super_can_patch_device_role(client, staff, super_admin, settings):
    _heartbeat(client, settings)
    device = FingerprintDevice.objects.get(bridge_device_id="dev-f19")
    client.force_authenticate(staff)
    denied = client.patch(
        f"/api/v1/admin/devices/{device.pk}/",
        {"attendance_role": "both"},
        format="json",
    )
    assert denied.status_code == 403

    client.force_authenticate(super_admin)
    ok = client.patch(
        f"/api/v1/admin/devices/{device.pk}/",
        {"attendance_role": "both", "sync_templates": False},
        format="json",
    )
    assert ok.status_code == 200
    device.refresh_from_db()
    assert device.attendance_role == "both"
    assert device.sync_templates is False


def test_check_in_and_check_out_roles(client, staff, member, plan, settings):
    keypad = _activate(staff, member, plan)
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
    start = timezone.now()
    inn = client.post(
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
    assert inn.status_code == 200
    assert inn.data["recorded"] is True
    visit = CheckIn.objects.get(member=member.member_profile)
    assert visit.checked_out_at is None
    assert CheckInPunch.objects.filter(check_in=visit, bridge_device_id="dev-f19").exists()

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
    assert too_soon.status_code == 200
    visit.refresh_from_db()
    assert visit.checked_out_at is None

    out = client.post(
        "/api/v1/internal/attendance/check-in/",
        {
            "member_id": keypad,
            "checked_in_at": (start + timedelta(minutes=5)).isoformat(),
            "source": "device",
            "bridge_device_id": "dev-sense",
        },
        format="json",
        HTTP_X_DEVICE_KEY="test-device-key",
    )
    assert out.status_code == 200
    visit.refresh_from_db()
    assert visit.checked_out_at is not None
    assert CheckInPunch.objects.filter(check_in=visit, bridge_device_id="dev-sense").exists()


def test_repeat_punch_same_device_debounced(client, staff, member, plan, settings):
    keypad = _activate(staff, member, plan)
    _heartbeat(client, settings)
    start = timezone.now()
    first = client.post(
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
    assert first.status_code == 200
    second = client.post(
        "/api/v1/internal/attendance/check-in/",
        {
            "member_id": keypad,
            "checked_in_at": (start + timedelta(seconds=3)).isoformat(),
            "source": "device",
            "bridge_device_id": "dev-f19",
        },
        format="json",
        HTTP_X_DEVICE_KEY="test-device-key",
    )
    assert second.status_code == 200
    assert second.data["recorded"] is False
    assert CheckInPunch.objects.filter(check_in__member=member.member_profile).count() == 1


def test_controller_grant_is_per_device(client, staff, super_admin, settings):
    _heartbeat(client, settings)
    _heartbeat(
        client,
        settings,
        bridge_device_id="dev-sense",
        name="SenseFace 2A",
        serial="SN-SENSE",
        ip="192.168.0.202",
        port=4371,
    )
    client.force_authenticate(super_admin)
    with patch("biometrics.bridge.ensure_user", return_value={"ok": True}) as ensure:
        added = client.post(
            "/api/v1/admin/device/controllers/",
            {"staff_id": str(staff.pk), "device_ids": ["dev-f19"]},
            format="json",
        )
    assert added.status_code == 200
    assert added.data["device_admin"] is True
    assert added.data["device_ids"] == ["dev-f19"]
    assert StaffDeviceGrant.objects.filter(
        staff=staff.staff_profile, device__bridge_device_id="dev-f19", is_controller=True
    ).exists()
    assert not StaffDeviceGrant.objects.filter(
        staff=staff.staff_profile, device__bridge_device_id="dev-sense", is_controller=True
    ).exists()
    ensure.assert_called()
    assert ensure.call_args.kwargs["privilege"] == 14
    assert ensure.call_args.kwargs["device_id"] == "dev-f19"


def test_enroll_fanout_rejects_mismatched_fp_version(client, staff, member, plan, settings):
    _activate(staff, member, plan)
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
    template_b64 = "Y2FwdHVyZWQ="
    client.force_authenticate(staff)
    with (
        patch("biometrics.bridge.require_device_online", return_value=None),
        patch(
            "biometrics.bridge.enroll_session",
            return_value={
                "ok": True,
                "finger_id": 1,
                "templates": {"1": template_b64},
                "device_id": "dev-f19",
            },
        ),
    ):
        resp = client.post(
            f"/api/v1/admin/members/{member.pk}/fingerprint/enroll/",
            {"finger_id": 1, "device_id": "dev-f19"},
            format="json",
        )
    assert resp.status_code == 200
    results = {
        row.get("bridge_device_id") or row.get("device_id"): row
        for row in resp.data["sync_results"]
    }
    assert results["dev-f19"]["status"] == "accepted"
    assert results["dev-sense"]["status"] == SYNC_REJECTED
    assert results["dev-sense"]["needs_enroll"] is True
    job = BridgeDeviceJob.objects.filter(
        kind=BridgeDeviceJob.KIND_PUSH_USER, bridge_device_id="dev-sense"
    ).first()
    assert job is not None
    assert job.payload["templates"] == {}
    stored = MemberBiometricTemplate.objects.get(member=member.member_profile, finger_index=1)
    assert stored.fp_version == 10
    assert stored.source_bridge_device_id == "dev-f19"


def test_offline_sync_target_stays_pending_until_heartbeat(client, staff, member, plan, settings):
    _activate(staff, member, plan)
    _heartbeat(client, settings)
    _heartbeat(
        client,
        settings,
        bridge_device_id="dev-sense",
        name="SenseFace 2A",
        serial="SN-SENSE",
        ip="192.168.0.202",
        port=4371,
        online=False,
        fp_version=10,
        pin_width=9,
    )
    raw = b"vault-template"
    MemberBiometricTemplate.objects.create(
        member=member.member_profile,
        finger_index=0,
        template_ciphertext=encrypt_bytes(raw),
        template_sha256=sha256_hex(raw),
        fp_version=10,
        source_bridge_device_id="dev-f19",
    )
    sense = FingerprintDevice.objects.get(bridge_device_id="dev-sense")
    FingerprintDeviceSyncState.objects.create(
        device=sense,
        member=member.member_profile,
        sync_status=SYNC_PENDING,
        last_error="offline",
    )
    _heartbeat(
        client,
        settings,
        bridge_device_id="dev-sense",
        name="SenseFace 2A",
        serial="SN-SENSE",
        ip="192.168.0.202",
        port=4371,
        online=True,
        fp_version=10,
        pin_width=9,
    )
    assert BridgeDeviceJob.objects.filter(
        kind=BridgeDeviceJob.KIND_PUSH_USER, bridge_device_id="dev-sense"
    ).exists()
    retry_pending_device_sync(sense, reconcile=False)


def test_rebind_does_not_push_staff_without_fingerprint_or_controller(
    client, staff, super_admin, settings
):
    _heartbeat(client, settings)
    profile = super_admin.staff_profile
    profile.device_keypad_id = "7400"
    profile.fingerprint_status = "pending"
    profile.device_admin = False
    profile.save(
        update_fields=["device_keypad_id", "fingerprint_status", "device_admin", "updated_at"]
    )
    staff.staff_profile.device_keypad_id = "1002"
    staff.staff_profile.save(update_fields=["device_keypad_id", "updated_at"])
    _heartbeat(
        client,
        settings,
        ip="192.168.0.210",
        port=4370,
    )
    pushed = set(
        BridgeDeviceJob.objects.filter(kind=BridgeDeviceJob.KIND_PUSH_USER).values_list(
            "payload__user_id", flat=True
        )
    )
    assert "7400" not in pushed
    assert "1002" not in pushed


def test_claim_does_not_steal_other_device_jobs(client, settings):
    _heartbeat(client, settings)
    job = BridgeDeviceJob.objects.create(
        kind=BridgeDeviceJob.KIND_ENSURE_USER,
        status=BridgeDeviceJob.STATUS_PENDING,
        payload={"user_id": "3", "name": "Pat"},
        bridge_device_id="dev-sense",
        expires_at=timezone.now() + timedelta(seconds=60),
    )
    claim = client.get(
        "/api/v1/internal/bridge/jobs/",
        {"bridge_device_id": "dev-f19", "limit": 1},
        HTTP_X_DEVICE_KEY="test-device-key",
    )
    assert claim.status_code == 200
    assert claim.data["count"] == 0
    job.refresh_from_db()
    assert job.status == BridgeDeviceJob.STATUS_PENDING


def test_targeted_claim_does_not_take_blank_jobs(client, settings):
    _heartbeat(client, settings)
    blank = BridgeDeviceJob.objects.create(
        kind=BridgeDeviceJob.KIND_ENSURE_USER,
        status=BridgeDeviceJob.STATUS_PENDING,
        payload={"user_id": "3", "name": "Pat"},
        bridge_device_id="",
        expires_at=timezone.now() + timedelta(seconds=60),
    )
    claim = client.get(
        "/api/v1/internal/bridge/jobs/",
        {"bridge_device_id": "dev-f19", "limit": 1},
        HTTP_X_DEVICE_KEY="test-device-key",
    )
    assert claim.status_code == 200
    assert claim.data["count"] == 0
    blank.refresh_from_db()
    assert blank.status == BridgeDeviceJob.STATUS_PENDING
    assert blank.bridge_device_id == ""


def _enroll_capture(client, member, *, defer_sync=False, finger_id=1):
    template_b64 = "Y2FwdHVyZWQ="
    with (
        patch("biometrics.bridge.require_device_online", return_value=None),
        patch(
            "biometrics.bridge.enroll_session",
            return_value={
                "ok": True,
                "finger_id": finger_id,
                "templates": {str(finger_id): template_b64},
                "device_id": "dev-f19",
            },
        ),
    ):
        payload = {"finger_id": finger_id, "device_id": "dev-f19"}
        if defer_sync:
            payload["defer_sync"] = True
        return client.post(
            f"/api/v1/admin/members/{member.pk}/fingerprint/enroll/",
            payload,
            format="json",
        )


def test_defer_sync_enroll_stores_template_and_skips_fanout(client, staff, member, plan, settings):
    _activate(staff, member, plan)
    _heartbeat(client, settings)
    _heartbeat(
        client,
        settings,
        bridge_device_id="dev-sense",
        name="SenseFace 2A",
        serial="SN-SENSE",
        ip="192.168.0.202",
        port=4371,
        fp_version=10,
        pin_width=9,
    )
    client.force_authenticate(staff)
    jobs_before = BridgeDeviceJob.objects.filter(
        kind=BridgeDeviceJob.KIND_PUSH_USER, bridge_device_id="dev-sense"
    ).count()
    resp = _enroll_capture(client, member, defer_sync=True)
    assert resp.status_code == 200
    assert resp.data["enrolled"] is True
    assert resp.data["sync_results"] == []
    assert MemberBiometricTemplate.objects.filter(
        member=member.member_profile, finger_index=1
    ).exists()
    assert (
        BridgeDeviceJob.objects.filter(
            kind=BridgeDeviceJob.KIND_PUSH_USER, bridge_device_id="dev-sense"
        ).count()
        == jobs_before
    )


def test_fingerprint_sync_returns_per_device_results(client, staff, member, plan, settings):
    _activate(staff, member, plan)
    _heartbeat(client, settings)
    _heartbeat(
        client,
        settings,
        bridge_device_id="dev-sense",
        name="SenseFace 2A",
        serial="SN-SENSE",
        ip="192.168.0.202",
        port=4371,
        fp_version=10,
        pin_width=9,
    )
    client.force_authenticate(staff)
    enroll = _enroll_capture(client, member, defer_sync=True)
    assert enroll.status_code == 200
    resp = client.post(
        f"/api/v1/admin/members/{member.pk}/fingerprint/sync/",
        {"source_device_id": "dev-f19"},
        format="json",
    )
    assert resp.status_code == 200
    results = {
        row.get("bridge_device_id") or row.get("device_id"): row
        for row in resp.data["sync_results"]
    }
    assert "dev-sense" in results
    assert results["dev-sense"]["status"] in {SYNC_PENDING, "accepted"}
    assert BridgeDeviceJob.objects.filter(
        kind=BridgeDeviceJob.KIND_PUSH_USER, bridge_device_id="dev-sense"
    ).exists()


def test_fingerprint_sync_mismatch_still_needs_enroll(client, staff, member, plan, settings):
    _activate(staff, member, plan)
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
    client.force_authenticate(staff)
    enroll = _enroll_capture(client, member, defer_sync=True)
    assert enroll.status_code == 200
    stored = MemberBiometricTemplate.objects.get(member=member.member_profile, finger_index=1)
    original_hash = stored.template_sha256
    resp = client.post(
        f"/api/v1/admin/members/{member.pk}/fingerprint/sync/",
        {"source_device_id": "dev-f19"},
        format="json",
    )
    assert resp.status_code == 200
    results = {
        row.get("bridge_device_id") or row.get("device_id"): row
        for row in resp.data["sync_results"]
    }
    assert results["dev-sense"]["status"] == SYNC_REJECTED
    assert results["dev-sense"]["needs_enroll"] is True
    stored.refresh_from_db()
    assert stored.template_sha256 == original_hash
    assert stored.fp_version == 10
    job = BridgeDeviceJob.objects.filter(
        kind=BridgeDeviceJob.KIND_PUSH_USER, bridge_device_id="dev-sense"
    ).first()
    assert job is not None
    assert job.payload["templates"] == {}


def test_defer_fanout_delete_then_delete_sync(client, staff, member, plan, settings):
    _activate(staff, member, plan)
    _heartbeat(client, settings)
    _heartbeat(
        client,
        settings,
        bridge_device_id="dev-sense",
        name="SenseFace 2A",
        serial="SN-SENSE",
        ip="192.168.0.202",
        port=4371,
        fp_version=10,
        pin_width=9,
    )
    raw = b"vault-template"
    MemberBiometricTemplate.objects.create(
        member=member.member_profile,
        finger_index=0,
        template_ciphertext=encrypt_bytes(raw),
        template_sha256=sha256_hex(raw),
        fp_version=10,
        source_bridge_device_id="dev-f19",
    )
    client.force_authenticate(staff)
    with (
        patch("biometrics.bridge.require_device_online", return_value=None),
        patch("biometrics.bridge.delete_fingerprint", return_value={"ok": True}) as delete_fp,
    ):
        resp = client.delete(
            f"/api/v1/admin/members/{member.pk}/fingerprint/templates/0/",
            {"device_id": "dev-f19", "defer_fanout": True},
            format="json",
        )
    assert resp.status_code == 200
    assert resp.data["finger_indexes"] == []
    assert resp.data.get("sync_results") == []
    assert delete_fp.call_args.kwargs["device_id"] == "dev-f19"
    assert not BridgeDeviceJob.objects.filter(
        kind=BridgeDeviceJob.KIND_DELETE_FINGERPRINT, bridge_device_id="dev-sense"
    ).exists()

    sync = client.post(
        f"/api/v1/admin/members/{member.pk}/fingerprint/delete-sync/",
        {"finger_id": 0, "source_device_id": "dev-f19"},
        format="json",
    )
    assert sync.status_code == 200
    results = {
        row.get("bridge_device_id") or row.get("device_id"): row
        for row in sync.data["sync_results"]
    }
    assert "dev-sense" in results
    assert BridgeDeviceJob.objects.filter(
        kind=BridgeDeviceJob.KIND_DELETE_FINGERPRINT, bridge_device_id="dev-sense"
    ).exists()
