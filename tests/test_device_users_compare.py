"""Admin device user comparison against the live scanner roster."""

from __future__ import annotations

import json
from unittest.mock import patch

import pytest

from biometrics.crypto import encrypt_bytes, sha256_hex
from biometrics.models import FingerprintDevice, MemberBiometricTemplate
from biometrics.pins import ensure_device_keypad_id, ensure_device_pin
from payments.services import receive_cash

pytestmark = pytest.mark.django_db

_SECRET_KEYS = {
    "pin",
    "password",
    "device_pin",
    "templates",
    "template",
    "device_pin_enc",
}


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


def _walk_keys(value):
    if isinstance(value, dict):
        for key, item in value.items():
            yield str(key)
            yield from _walk_keys(item)
    elif isinstance(value, list):
        for item in value:
            yield from _walk_keys(item)


def _payload_has_secret(payload) -> bool:
    return any(key.lower() in _SECRET_KEYS for key in _walk_keys(payload))


def test_device_users_match_server_and_device(client, staff, member, plan, settings):
    _heartbeat(client, settings)
    keypad = _activate(staff, member, plan)
    staff.staff_profile.device_keypad_id = "1002"
    staff.staff_profile.save(update_fields=["device_keypad_id"])
    device = FingerprintDevice.objects.get(bridge_device_id="dev-f19")

    live = {
        "ok": True,
        "users": [
            {"uid": 1, "user_id": keypad, "name": "Test Member"},
            {"uid": 2, "user_id": "1002", "name": "Staff"},
            {"uid": 9, "user_id": "777", "name": "Ghost"},
        ],
    }
    client.force_authenticate(staff)
    with patch("biometrics.bridge.list_users", return_value=live):
        resp = client.get(f"/api/v1/admin/devices/{device.pk}/users/")

    assert resp.status_code == 200
    assert resp.data["device_unavailable"] is False
    by_id = {row["user_id"]: row for row in resp.data["users"]}
    assert by_id[keypad]["presence"] == "both"
    assert by_id[keypad]["kind"] == "member"
    assert by_id[keypad]["subject_id"] == str(member.pk)
    assert by_id["1002"]["presence"] == "both"
    assert by_id["1002"]["kind"] == "staff"
    assert by_id["777"]["presence"] == "device_only"
    assert by_id["777"]["kind"] == "unknown"
    assert not _payload_has_secret(resp.data)


def test_device_users_server_only_when_missing_on_scanner(client, staff, member, plan, settings):
    _heartbeat(client, settings)
    keypad = _activate(staff, member, plan)
    device = FingerprintDevice.objects.get(bridge_device_id="dev-f19")
    client.force_authenticate(staff)
    with patch("biometrics.bridge.list_users", return_value={"ok": True, "users": []}):
        resp = client.get(f"/api/v1/admin/devices/{device.pk}/users/")

    assert resp.status_code == 200
    row = next(item for item in resp.data["users"] if item["user_id"] == keypad)
    assert row["presence"] == "server_only"
    assert row["on_device"] is False


def test_device_users_offline_returns_503_with_server_roster(client, staff, member, plan, settings):
    _heartbeat(client, settings, online=False)
    keypad = _activate(staff, member, plan)
    device = FingerprintDevice.objects.get(bridge_device_id="dev-f19")
    client.force_authenticate(staff)
    with patch("biometrics.bridge.list_users") as live:
        resp = client.get(f"/api/v1/admin/devices/{device.pk}/users/")

    live.assert_not_called()
    assert resp.status_code == 503
    assert resp.data["device_unavailable"] is True
    row = next(item for item in resp.data["users"] if item["user_id"] == keypad)
    assert row["presence"] == "server_only"


def test_device_users_omits_inactive_members_and_pins(client, staff, member, plan, settings):
    _heartbeat(client, settings)
    keypad = _activate(staff, member, plan)
    pin = ensure_device_pin(member.member_profile)
    member.member_profile.membership_status = "expired"
    member.member_profile.save(update_fields=["membership_status"])
    device = FingerprintDevice.objects.get(bridge_device_id="dev-f19")
    client.force_authenticate(staff)
    live = {"ok": True, "users": [{"uid": 1, "user_id": keypad, "name": "Expired"}]}
    with patch("biometrics.bridge.list_users", return_value=live):
        resp = client.get(f"/api/v1/admin/devices/{device.pk}/users/")

    assert resp.status_code == 200
    row = next(item for item in resp.data["users"] if item["user_id"] == keypad)
    assert row["presence"] == "device_only"
    assert row["kind"] == "unknown"
    assert pin not in json.dumps(resp.data, default=str)
    assert not _payload_has_secret(resp.data)


def test_delete_all_users_clears_vault_and_calls_devices(
    client, staff, super_admin, member, plan, settings
):
    _heartbeat(client, settings)
    _activate(staff, member, plan)
    raw = b"fake-zk-template-delete-all"
    MemberBiometricTemplate.objects.create(
        member=member.member_profile,
        finger_index=0,
        template_ciphertext=encrypt_bytes(raw),
        template_sha256=sha256_hex(raw),
    )
    member.member_profile.fingerprint_status = "ready"
    member.member_profile.save(update_fields=["fingerprint_status"])

    client.force_authenticate(staff)
    denied = client.post("/api/v1/admin/devices/users/delete-all/")
    assert denied.status_code == 403

    client.force_authenticate(super_admin)
    with patch(
        "biometrics.bridge.delete_all_users", return_value={"ok": True, "deleted": 3}
    ) as wipe:
        resp = client.post(
            "/api/v1/admin/devices/users/delete-all/",
            {"scope": "both"},
            format="json",
        )

    assert resp.status_code == 200
    assert resp.data["ok"] is True
    assert resp.data["members_cleared"] == 1
    wipe.assert_called()
    assert MemberBiometricTemplate.objects.count() == 0
    member.member_profile.refresh_from_db()
    assert member.member_profile.fingerprint_status == "pending"
    assert member.member_profile.device_keypad_id == ""
    assert not _payload_has_secret(resp.data)


def test_delete_all_server_only_keeps_device_wipe_unsent(
    client, super_admin, staff, member, plan, settings
):
    _heartbeat(client, settings)
    keypad = _activate(staff, member, plan)
    client.force_authenticate(super_admin)
    with patch("biometrics.bridge.delete_all_users") as wipe:
        resp = client.post(
            "/api/v1/admin/devices/users/delete-all/",
            {"scope": "server"},
            format="json",
        )
    wipe.assert_not_called()
    assert resp.status_code == 200
    member.member_profile.refresh_from_db()
    assert member.member_profile.device_keypad_id == ""
    assert keypad
    device = FingerprintDevice.objects.get(bridge_device_id="dev-f19")
    with patch("biometrics.bridge.list_users", return_value={"ok": True, "users": []}):
        compare = client.get(f"/api/v1/admin/devices/{device.pk}/users/")
    assert all(row["user_id"] != keypad for row in compare.data["users"])


def test_delete_all_device_only_keeps_server_roster(
    client, super_admin, staff, member, plan, settings
):
    _heartbeat(client, settings)
    keypad = _activate(staff, member, plan)
    client.force_authenticate(super_admin)
    with patch(
        "biometrics.bridge.delete_all_users", return_value={"ok": True, "deleted": 2}
    ) as wipe:
        resp = client.post(
            "/api/v1/admin/devices/users/delete-all/",
            {"scope": "device"},
            format="json",
        )
    wipe.assert_called()
    assert resp.status_code == 200
    member.member_profile.refresh_from_db()
    assert member.member_profile.device_keypad_id == keypad


def test_delete_one_user_from_server(client, super_admin, staff, member, plan, settings):
    _heartbeat(client, settings)
    keypad = _activate(staff, member, plan)
    device = FingerprintDevice.objects.get(bridge_device_id="dev-f19")
    client.force_authenticate(super_admin)
    with patch("biometrics.bridge.revoke_access") as revoke:
        resp = client.post(
            f"/api/v1/admin/devices/{device.pk}/users/delete/",
            {"user_id": keypad, "scope": "server"},
            format="json",
        )
    revoke.assert_not_called()
    assert resp.status_code == 200
    member.member_profile.refresh_from_db()
    assert member.member_profile.device_keypad_id == ""


def test_device_users_requires_controller_view(client, staff, settings):
    _heartbeat(client, settings)
    device = FingerprintDevice.objects.get(bridge_device_id="dev-f19")
    staff.staff_profile.permissions = []
    staff.staff_profile.save(update_fields=["permissions"])
    client.force_authenticate(staff)
    resp = client.get(f"/api/v1/admin/devices/{device.pk}/users/")
    assert resp.status_code == 403
