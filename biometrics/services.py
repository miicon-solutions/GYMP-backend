from __future__ import annotations

import base64
import logging
import sys
import threading

from django.db.models import Prefetch, Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError

from accounts.models import StaffProfile, User
from biometrics import bridge, crypto, jobs
from biometrics.models import (
    FingerprintDevice,
    FingerprintDeviceStaffSyncState,
    FingerprintDeviceSyncState,
    MemberBiometricTemplate,
    StaffBiometricTemplate,
)
from biometrics.pins import (
    device_user_id_for_profile,
    ensure_device_keypad_id,
    ensure_device_pin,
)
from members.models import MemberProfile
from members.services import get_member
from operations.services import record

log = logging.getLogger(__name__)


def _member_device_creds(
    member: MemberProfile,
    *,
    pin_override: str = "",
    rotate_pin: bool = False,
    retire_legacy: bool = True,
) -> tuple[str, str]:
    """Return (keypad_id, pin) for ZK provision; never uses PF- display id as user_id.

    Member PINs are admin-visible only (not in the member app). Each password
    unlock rotates the PIN so shared credentials cannot be reused.

    Set ``retire_legacy=False`` during interactive enroll so revoke jobs do not
    open a second SenseFace session and drop the capture UI.
    """
    previous = (member.device_keypad_id or "").strip()
    keypad = ensure_device_keypad_id(member)
    if retire_legacy:
        if previous and previous != keypad:
            # Drop leading-zero / legacy pin so the panel matches the typable id.
            _retire_legacy_display_user(display_id=previous, keypad_id=keypad)
        # Even when DB already stores unpadded id, panel may still have 0003.
        _retire_padded_keypad_aliases(keypad_id=keypad)
    if pin_override:
        member.device_pin_enc = crypto.encrypt_bytes(pin_override.encode())
        member.device_pin_updated_at = timezone.now()
        member.save(update_fields=["device_pin_enc", "device_pin_updated_at", "updated_at"])
        pin = pin_override
    else:
        pin = ensure_device_pin(member, rotate=rotate_pin)
    return keypad, pin


def _staff_device_creds(
    staff: StaffProfile, *, rotate_pin: bool = False, retire_legacy: bool = True
) -> tuple[str, str]:
    previous = (staff.device_keypad_id or "").strip()
    keypad = ensure_device_keypad_id(staff)
    if retire_legacy:
        if previous and previous != keypad:
            _retire_legacy_display_user(display_id=previous, keypad_id=keypad)
        _retire_padded_keypad_aliases(keypad_id=keypad)
    pin = ensure_device_pin(staff, rotate=rotate_pin)
    return keypad, pin


def _retire_padded_keypad_aliases(*, keypad_id: str, device_id: str | None = None) -> None:
    """Soft-delete zero-padded forms of an unpadded keypad id (``3`` → retire ``0003``)."""
    from biometrics.pins import KEYPAD_ID_MAX_LEN, normalize_keypad_id

    keypad_id = normalize_keypad_id(keypad_id) or (keypad_id or "").strip()
    if not keypad_id.isdigit():
        return
    for width in range(len(keypad_id) + 1, KEYPAD_ID_MAX_LEN + 1):
        padded = keypad_id.zfill(width)
        if padded == keypad_id:
            continue
        _retire_legacy_display_user(display_id=padded, keypad_id=keypad_id, device_id=device_id)


def _retire_legacy_display_user(
    *,
    display_id: str,
    keypad_id: str,
    device_id: str | None = None,
) -> None:
    """Best-effort soft-delete of an old device user_id after migrating.

    Retires PF-/ADM- display pins and zero-padded keypad ids (``0003`` → ``3``).
    """
    display_id = (display_id or "").strip()
    keypad_id = (keypad_id or "").strip()
    if not display_id or display_id == keypad_id:
        return
    try:
        bridge.revoke_access(
            display_id,
            device_id=device_id,
            wait=False,
            idempotency_key=f"retire-legacy:{display_id}:{keypad_id}",
        )
    except Exception:  # noqa: BLE001
        log.debug(
            "legacy device user retire skipped display=%s keypad=%s",
            display_id,
            keypad_id,
            exc_info=True,
        )


def _staff_privilege(staff: StaffProfile, device_id: str | None = None) -> int:
    from biometrics.fanout import device_by_bridge_id, staff_privilege_for_device

    return staff_privilege_for_device(staff, device_by_bridge_id(device_id))


def staff_profile_for_user(user: User) -> StaffProfile:
    try:
        return user.staff_profile
    except StaffProfile.DoesNotExist as exc:
        raise NotFound("Staff profile not found.") from exc


def _device_status_row(device: FingerprintDevice) -> dict:
    from biometrics.jobs import heartbeat_stale_seconds

    age = None
    if device.last_seen_at is not None:
        age = max(0, int((timezone.now() - device.last_seen_at).total_seconds()))
    fresh = device.last_seen_at is not None and age is not None and age <= heartbeat_stale_seconds()
    online = bool(device.scanner_online) and fresh
    from biometrics.models import FingerprintDeviceStaffSyncState, FingerprintDeviceSyncState

    pending_sync = (
        FingerprintDeviceSyncState.objects.filter(device=device, sync_status="pending").count()
        + FingerprintDeviceStaffSyncState.objects.filter(
            device=device, sync_status="pending"
        ).count()
    )
    rejected_sync = (
        FingerprintDeviceSyncState.objects.filter(device=device, sync_status="rejected").count()
        + FingerprintDeviceStaffSyncState.objects.filter(
            device=device, sync_status="rejected"
        ).count()
    )
    return {
        "id": str(device.id),
        "bridge_device_id": device.bridge_device_id or "",
        "online": online,
        "bridge_ok": fresh,
        "name": device.name or "",
        "serial": device.serial or "",
        "firmware": device.firmware or "",
        "user_count": int(device.user_count or 0),
        "ip": device.lan_ip or "",
        "port": int(device.port or 0),
        "attendance_role": device.attendance_role or FingerprintDevice.ROLE_BOTH,
        "sync_templates": bool(device.sync_templates),
        "fp_version": device.fp_version,
        "pin_width": device.pin_width,
        "pending_sync_count": pending_sync,
        "rejected_sync_count": rejected_sync,
        "last_seen_at": device.last_seen_at,
        "heartbeat_age_sec": age,
        "message": (
            ""
            if online
            else (
                "Fingerprint device is offline. Try again when the scanner is connected."
                if fresh
                else "Fingerprint device bridge is offline. Try again when the bridge is connected."
            )
        ),
    }


def status_payload(*, device_id: str | None = None):
    st = bridge.device_status(device_id=device_id)
    devices = [
        _device_status_row(row)
        for row in FingerprintDevice.objects.filter(is_active=True).order_by("name", "lan_ip")
    ]
    return {
        "online": st.online,
        "bridge_ok": st.bridge_ok,
        "name": st.name,
        "serial": st.serial,
        "firmware": st.firmware,
        "user_count": st.user_count,
        "ip": st.ip,
        "port": st.port,
        "message": st.message,
        "last_seen_at": st.last_seen_at,
        "heartbeat_age_sec": st.heartbeat_age_sec,
        "devices": devices,
    }


def list_devices() -> dict:
    rows = [_device_status_row(row) for row in FingerprintDevice.objects.all().order_by("name")]
    return {"count": len(rows), "devices": rows}


def get_device_or_404(pk) -> FingerprintDevice:
    return get_object_or_404(FingerprintDevice, pk=pk)


def update_device(actor, device: FingerprintDevice, data: dict) -> dict:
    fields = []
    role = data.get("attendance_role")
    if role is not None:
        if role not in {
            FingerprintDevice.ROLE_CHECK_IN,
            FingerprintDevice.ROLE_CHECK_OUT,
            FingerprintDevice.ROLE_BOTH,
        }:
            raise ValidationError({"attendance_role": "Must be check_in, check_out, or both."})
        if device.attendance_role != role:
            previous = device.attendance_role
            device.attendance_role = role
            fields.append("attendance_role")
            if actor is not None:
                record(
                    actor,
                    "device",
                    "update",
                    "adminActivityDeviceRoleChanged",
                    {
                        "deviceName": device.name,
                        "deviceId": device.bridge_device_id,
                        "fromRole": previous,
                        "toRole": role,
                    },
                )
    if "sync_templates" in data and data.get("sync_templates") is not None:
        flag = bool(data.get("sync_templates"))
        if device.sync_templates != flag:
            device.sync_templates = flag
            fields.append("sync_templates")
            if actor is not None:
                record(
                    actor,
                    "device",
                    "update",
                    "adminActivityDeviceSyncTargetChanged",
                    {
                        "deviceName": device.name,
                        "deviceId": device.bridge_device_id,
                        "syncTemplates": flag,
                    },
                )
    if fields:
        fields.append("updated_at")
        device.save(update_fields=fields)
    return _device_status_row(device)


def bridge_ping_payload(*, device_id: str | None = None) -> dict:
    """Lightweight connection check for admin UIs (heartbeat freshness)."""
    st = bridge.device_status(device_id=device_id)
    if st.bridge_ok and st.online:
        message = "Bridge connected; scanner online."
    elif st.bridge_ok:
        message = st.message or "Bridge connected; scanner offline."
    else:
        message = st.message or "Bridge offline (no recent heartbeat)."
    return {
        "ok": st.bridge_ok,
        "bridge_connected": st.bridge_ok,
        "scanner_online": st.online,
        "message": message,
        "last_seen_at": st.last_seen_at,
        "heartbeat_age_sec": st.heartbeat_age_sec,
        "bridge_device_id": st.bridge_device_id,
    }


def _resolve_target_device(bridge_device_id: str | None = None) -> FingerprintDevice | None:
    if bridge_device_id:
        bid = str(bridge_device_id)
        device = FingerprintDevice.objects.filter(bridge_device_id=bid).first()
        if device:
            if not device.is_active:
                device.is_active = True
                device.save(update_fields=["is_active", "updated_at"])
            return device
        # Unique lan_ip/port placeholder so multiple bridge devices can be mirrored.
        return FingerprintDevice.objects.create(
            name=f"Bridge device {bid[:8]}",
            lan_ip=f"bridge-{bid[:32]}",
            port=4370,
            bridge_device_id=bid,
            is_active=True,
        )
    return FingerprintDevice.objects.filter(is_active=True).order_by("created_at").first()


def _finger_indexes(member: MemberProfile) -> list[int]:
    return list(
        member.biometric_templates.order_by("finger_index").values_list("finger_index", flat=True)
    )


_RECONCILE_GET_TEMPLATES_TIMEOUT = 25.0


def _bridge_error_text(exc: BaseException) -> str:
    detail = getattr(exc, "detail", None)
    if detail is not None:
        return str(detail)
    return str(exc)


def _bridge_missing_on_device(exc: BaseException) -> bool:
    return "not found on device" in _bridge_error_text(exc).lower()


def _delete_fingerprint_on_device(
    user_id: str, finger_id: int, *, device_id: str | None = None
) -> None:
    """Delete a device finger; a missing user/template is already the desired state."""
    try:
        bridge.delete_fingerprint(user_id, finger_id, device_id=device_id)
    except bridge.BridgeUnavailable as exc:
        if not _bridge_missing_on_device(exc):
            raise


def _require_enrolled_finger(templates: dict, finger_id: int) -> None:
    indexes = _template_indexes_from_payload({"templates": templates or {}})
    if int(finger_id) not in indexes:
        raise ValidationError(
            {
                "finger_id": (
                    "The scanner stored a different finger slot than the one selected. "
                    "Retry enrollment for that finger."
                )
            }
        )


def _template_indexes_from_payload(payload: dict) -> set[int]:
    templates = payload.get("templates") if isinstance(payload, dict) else None
    if not isinstance(templates, dict):
        return set()
    indexes: set[int] = set()
    for key in templates:
        try:
            finger = int(key)
        except TypeError, ValueError:
            continue
        if 0 <= finger <= 9:
            indexes.add(finger)
    return indexes


def _live_finger_indexes(user_id: str) -> set[int] | None:
    """Union of fingers on every active scanner, or None when live state is unknown."""
    from biometrics.fanout import active_devices, device_is_reachable

    user_id = (user_id or "").strip()
    if not user_id or not bridge.configured():
        return None
    devices = list(active_devices())
    if not devices or any(not device_is_reachable(device) for device in devices):
        return None

    live: set[int] = set()
    for device in devices:
        device_id = (device.bridge_device_id or "").strip() or None
        try:
            raw = bridge.get_templates(
                user_id,
                device_id=device_id,
                timeout=_RECONCILE_GET_TEMPLATES_TIMEOUT,
            )
        except bridge.BridgeUnavailable as exc:
            if _bridge_missing_on_device(exc):
                continue
            log.warning(
                "fingerprint live read failed user=%s device=%s err=%s",
                user_id,
                device_id,
                _bridge_error_text(exc),
            )
            return None
        live.update(_template_indexes_from_payload(raw if isinstance(raw, dict) else {}))
    return live


def _drop_stale_member_fingers(member: MemberProfile, live: set[int]) -> None:
    stale = [index for index in _finger_indexes(member) if index not in live]
    if not stale:
        return
    MemberBiometricTemplate.objects.filter(member=member, finger_index__in=stale).delete()
    if _finger_indexes(member):
        return
    if member.fingerprint_status != "not_required":
        member.fingerprint_status = "pending"
        member.save(update_fields=["fingerprint_status", "updated_at"])
    FingerprintDeviceSyncState.objects.filter(member=member).delete()


def _drop_stale_staff_fingers(staff: StaffProfile, live: set[int]) -> None:
    stale = [index for index in _staff_finger_indexes(staff) if index not in live]
    if not stale:
        return
    StaffBiometricTemplate.objects.filter(staff=staff, finger_index__in=stale).delete()
    if _staff_finger_indexes(staff):
        return
    if staff.fingerprint_status != "not_required":
        staff.fingerprint_status = "pending"
        staff.save(update_fields=["fingerprint_status", "updated_at"])
    FingerprintDeviceStaffSyncState.objects.filter(staff=staff).delete()


def _enroll_in_flight(user_id: str) -> bool:
    from biometrics.models import BridgeDeviceJob

    needle = (user_id or "").strip()
    if not needle:
        return False
    return BridgeDeviceJob.objects.filter(
        kind__in=(BridgeDeviceJob.KIND_ENROLL, BridgeDeviceJob.KIND_ENROLL_SESSION),
        status__in=(BridgeDeviceJob.STATUS_PENDING, BridgeDeviceJob.STATUS_CLAIMED),
        payload__user_id=needle,
    ).exists()


def _reconcile_member_templates_with_devices(member: MemberProfile) -> None:
    if not _finger_indexes(member):
        return
    user_id = device_user_id_for_profile(member)
    if _enroll_in_flight(user_id):
        return
    live = _live_finger_indexes(user_id)
    if live is None:
        return
    _drop_stale_member_fingers(member, live)
    member.refresh_from_db(fields=["fingerprint_status"])


def _reconcile_staff_templates_with_devices(staff: StaffProfile) -> None:
    if not _staff_finger_indexes(staff):
        return
    user_id = device_user_id_for_profile(staff)
    if _enroll_in_flight(user_id):
        return
    live = _live_finger_indexes(user_id)
    if live is None:
        return
    _drop_stale_staff_fingers(staff, live)
    staff.refresh_from_db(fields=["fingerprint_status"])


_reconcile_lock = threading.Lock()
_reconcile_inflight: set[str] = set()


def _reconcile_inline_for_tests() -> bool:
    """Keep list responses deterministic under pytest's mocked bridge."""
    return "pytest" in sys.modules


def _schedule_template_reconcile(*, kind: str, pk) -> None:
    """Refresh vault fingers from scanners without blocking the admin list request.

    Live get_templates waits on each scanner. SenseFace reads often exceed the
    mobile client's 15s receive timeout, which the app treats as a disconnect.
    """
    key = f"{kind}:{pk}"
    with _reconcile_lock:
        if key in _reconcile_inflight:
            return
        _reconcile_inflight.add(key)

    def run() -> None:
        from django.db import close_old_connections

        close_old_connections()
        try:
            if kind == "staff":
                staff = StaffProfile.objects.filter(pk=pk).first()
                if staff is not None:
                    _reconcile_staff_templates_with_devices(staff)
            else:
                member = MemberProfile.objects.filter(pk=pk).first()
                if member is not None:
                    _reconcile_member_templates_with_devices(member)
        except Exception:  # noqa: BLE001 — list already returned the vault snapshot
            log.exception("fingerprint reconcile failed %s", key)
        finally:
            close_old_connections()
            with _reconcile_lock:
                _reconcile_inflight.discard(key)

    threading.Thread(target=run, name=f"fp-reconcile-{key}", daemon=True).start()


def list_member_templates(member: MemberProfile) -> dict:
    from biometrics.fanout import member_sync_results

    if _finger_indexes(member):
        if _reconcile_inline_for_tests():
            _reconcile_member_templates_with_devices(member)
        else:
            _schedule_template_reconcile(kind="member", pk=member.pk)
            member.refresh_from_db(fields=["fingerprint_status"])
    return {
        "finger_indexes": _finger_indexes(member),
        "fingerprint_status": member.fingerprint_status,
        "sync_results": member_sync_results(member),
    }


def enroll_prepare(actor, member: MemberProfile, pin: str = "", *, device_id: str | None = None):
    """Ensure the member exists on the device (used internally before interactive enroll)."""
    _ = actor
    name = (member.user.full_name or member.member_id).strip() or member.member_id
    keypad, pin_value = _member_device_creds(member, pin_override=pin or "")
    _retire_legacy_display_user(display_id=member.member_id, keypad_id=keypad, device_id=device_id)
    bridge.ensure_user(user_id=keypad, name=name, pin=pin_value, device_id=device_id)
    return {
        "prepared": True,
        "message": (
            "Member is on the device. Capture the fingerprint on the scanner, "
            "then mark enrolled when done."
        ),
    }


def enroll_interactive(
    actor,
    member: MemberProfile,
    finger_id: int,
    *,
    pin: str = "",
    device_id: str | None = None,
    defer_sync: bool = False,
) -> dict:
    try:
        finger_id = int(finger_id)
    except (TypeError, ValueError) as exc:
        raise ValidationError({"finger_id": "Must be an integer 0–9."}) from exc
    if finger_id < 0 or finger_id > 9:
        raise ValidationError({"finger_id": "Must be between 0 and 9."})

    bridge.require_device_online(device_id=device_id)
    name = (member.user.full_name or member.member_id).strip() or member.member_id
    # Defer legacy/padded pin revoke until after capture — concurrent revoke jobs
    # open a second SenseFace session and drop the enroll UI.
    keypad, pin_value = _member_device_creds(member, pin_override=pin or "", retire_legacy=False)
    # Single outbound job: ensure + capture + return templates (avoids 3 poll cycles).
    session = bridge.enroll_session(
        user_id=keypad,
        name=name,
        finger_id=finger_id,
        pin=pin_value,
        device_id=device_id,
    )
    _retire_legacy_display_user(display_id=member.member_id, keypad_id=keypad, device_id=device_id)
    _retire_padded_keypad_aliases(keypad_id=keypad, device_id=device_id)
    source_id = str(session.get("device_id") or device_id or "").strip()
    source = _resolve_target_device(source_id or None)
    session_templates = session.get("templates") or {}
    _require_enrolled_finger(session_templates, finger_id)
    pulled = store_member_templates(
        actor,
        member,
        templates=session_templates,
        source_bridge_device_id=source_id or (source.bridge_device_id if source else ""),
        fp_version=(source.fp_version if source else None),
    )
    member.refresh_from_db(fields=["fingerprint_status"])
    indexes = _finger_indexes(member)
    sync_results: list[dict] = []
    if not defer_sync:
        from biometrics.fanout import fanout_member

        sync_results = fanout_member(
            member,
            keypad=keypad,
            pin=pin_value,
            name=name,
            source_bridge_device_id=source_id or (source.bridge_device_id if source else ""),
            actor=actor,
        )
    if actor is not None:
        record(
            actor,
            "member",
            "update",
            "adminActivityMemberFingerprintUpdated",
            {
                "memberId": member.member_id,
                "status": member.fingerprint_status,
                "fingerId": finger_id,
                "deviceId": source_id,
            },
        )
    return {
        "enrolled": True,
        "finger_id": finger_id,
        "stored": int(pulled.get("stored") or 0),
        "fingerprint_status": member.fingerprint_status,
        "finger_indexes": indexes,
        "source_device_id": source_id,
        "sync_results": sync_results,
    }


def cancel_enroll_interactive(
    member: MemberProfile,
    *,
    device_id: str | None = None,
) -> dict:
    keypad = (member.device_keypad_id or "").strip()
    cancelled = jobs.cancel_enroll_jobs(user_id=keypad, device_id=device_id)
    return {"cancelled": int(cancelled)}


def cancel_staff_enroll_interactive(
    staff: StaffProfile,
    *,
    device_id: str | None = None,
) -> dict:
    keypad = (staff.device_keypad_id or "").strip()
    cancelled = jobs.cancel_enroll_jobs(user_id=keypad, device_id=device_id)
    return {"cancelled": int(cancelled)}


def delete_member_template(
    actor,
    member: MemberProfile,
    finger_id: int,
    *,
    device_id: str | None = None,
    defer_fanout: bool = False,
) -> dict:
    try:
        finger_id = int(finger_id)
    except (TypeError, ValueError) as exc:
        raise ValidationError({"finger_id": "Must be an integer 0–9."}) from exc
    if finger_id < 0 or finger_id > 9:
        raise ValidationError({"finger_id": "Must be between 0 and 9."})

    bridge.require_device_online(device_id=device_id)
    device_uid = device_user_id_for_profile(member)
    _delete_fingerprint_on_device(device_uid, finger_id, device_id=device_id)
    sync_results: list[dict] = []
    if not defer_fanout:
        from biometrics.fanout import fanout_member_delete_finger

        sync_results = fanout_member_delete_finger(
            member, finger_id, keypad=device_uid, source_device_id=device_id
        )
    MemberBiometricTemplate.objects.filter(member=member, finger_index=finger_id).delete()
    indexes = _finger_indexes(member)
    if not indexes and member.fingerprint_status not in ("not_required",):
        member.fingerprint_status = "pending"
        member.save(update_fields=["fingerprint_status", "updated_at"])
        FingerprintDeviceSyncState.objects.filter(member=member).delete()
    if actor is not None:
        record(
            actor,
            "member",
            "update",
            "adminActivityMemberFingerprintUpdated",
            {
                "memberId": member.member_id,
                "status": member.fingerprint_status,
                "fingerId": finger_id,
                "deleted": True,
            },
        )
    return {
        "finger_indexes": indexes,
        "fingerprint_status": member.fingerprint_status,
        "sync_results": sync_results,
    }


def _template_source_device_id(rows, explicit: str | None) -> str:
    chosen = str(explicit or "").strip()
    if chosen:
        return chosen
    for row in rows:
        source = str(getattr(row, "source_bridge_device_id", "") or "").strip()
        if source:
            return source
    return ""


def sync_member_fingerprints(
    actor,
    member: MemberProfile,
    *,
    device_id: str | None = None,
    source_device_id: str | None = None,
) -> dict:
    name = (member.user.full_name or member.member_id).strip() or member.member_id
    keypad, pin = _member_device_creds(member)
    rows = list(member.biometric_templates.all())
    source_id = _template_source_device_id(rows, source_device_id)
    from biometrics.fanout import device_by_bridge_id, fanout_member, push_member_to_device

    target_id = str(device_id or "").strip()
    if target_id:
        device = device_by_bridge_id(target_id)
        if device is None:
            raise ValidationError({"device_id": "Unknown fingerprint device."})
        sync_results = [
            push_member_to_device(
                member,
                device,
                keypad=keypad,
                pin=pin,
                name=name,
                actor=actor,
                reason="sync-retry",
            )
        ]
    else:
        sync_results = fanout_member(
            member,
            keypad=keypad,
            pin=pin,
            name=name,
            source_bridge_device_id=source_id or None,
            actor=actor,
        )
    return {
        "fingerprint_status": member.fingerprint_status,
        "finger_indexes": _finger_indexes(member),
        "source_device_id": source_id,
        "sync_results": sync_results,
    }


def sync_member_fingerprint_delete(
    actor,
    member: MemberProfile,
    finger_id: int,
    *,
    source_device_id: str | None = None,
) -> dict:
    _ = actor
    try:
        finger_id = int(finger_id)
    except (TypeError, ValueError) as exc:
        raise ValidationError({"finger_id": "Must be an integer 0–9."}) from exc
    if finger_id < 0 or finger_id > 9:
        raise ValidationError({"finger_id": "Must be between 0 and 9."})
    keypad = device_user_id_for_profile(member)
    from biometrics.fanout import fanout_member_delete_finger

    sync_results = fanout_member_delete_finger(
        member,
        finger_id,
        keypad=keypad,
        source_device_id=str(source_device_id or "").strip() or None,
    )
    return {
        "fingerprint_status": member.fingerprint_status,
        "finger_indexes": _finger_indexes(member),
        "sync_results": sync_results,
    }


def store_member_templates(
    actor,
    member: MemberProfile,
    *,
    templates: dict,
    source_bridge_device_id: str = "",
    fp_version: int | None = None,
) -> dict:
    """Persist base64 template map into the vault (no device call)."""
    _ = actor
    stored = 0
    source_id = str(source_bridge_device_id or "").strip()
    for index_str, b64 in (templates or {}).items():
        if not isinstance(b64, str) or not b64:
            continue
        finger_index = int(index_str)
        data = base64.b64decode(b64)
        defaults = {
            "template_ciphertext": crypto.encrypt_bytes(data),
            "template_sha256": crypto.sha256_hex(data),
            "algorithm": "zk",
            "template_format": "zk",
        }
        if source_id:
            defaults["source_bridge_device_id"] = source_id
        if fp_version:
            defaults["fp_version"] = int(fp_version)
        MemberBiometricTemplate.objects.update_or_create(
            member=member,
            finger_index=finger_index,
            defaults=defaults,
        )
        stored += 1
    if stored and member.fingerprint_status != "ready":
        member.fingerprint_status = "ready"
        member.save(update_fields=["fingerprint_status", "updated_at"])
        from notifications.services import notify_fingerprint_ready

        notify_fingerprint_ready(member.user)
    return {"stored": stored, "fingerprint_status": member.fingerprint_status}


def pull_templates(actor, member: MemberProfile, *, device_id: str | None = None) -> dict:
    raw = bridge.get_templates(device_user_id_for_profile(member), device_id=device_id)
    return store_member_templates(actor, member, templates=raw.get("templates") or {})


def push_vault_to_device(
    actor, member: MemberProfile, *, bridge_device_id: str | None = None
) -> dict:
    _ = actor
    name = (member.user.full_name or member.member_id).strip() or member.member_id
    keypad, pin = _member_device_creds(member)
    templates = {
        str(row.finger_index): base64.b64encode(
            crypto.decrypt_bytes(row.template_ciphertext)
        ).decode()
        for row in member.biometric_templates.all()
    }
    device = _resolve_target_device(bridge_device_id)
    device_id = (device.bridge_device_id if device else "") or bridge_device_id
    _retire_legacy_display_user(
        display_id=member.member_id, keypad_id=keypad, device_id=device_id or None
    )
    bridge.push_user(
        user_id=keypad,
        name=name,
        pin=pin,
        templates=templates,
        device_id=device_id or None,
    )
    if device:
        FingerprintDeviceSyncState.objects.update_or_create(
            device=device,
            member=member,
            defaults={
                "templates_synced_at": timezone.now(),
                "pin_synced_at": timezone.now() if pin else None,
                "last_error": "",
            },
        )
    return {"pushed": True, "template_count": len(templates)}


def list_vault_members() -> dict:
    qs = (
        MemberProfile.objects.filter(biometric_templates__isnull=False)
        .select_related("user")
        .prefetch_related(
            Prefetch(
                "biometric_templates",
                queryset=MemberBiometricTemplate.objects.order_by("finger_index"),
            )
        )
        .distinct()
        .order_by("member_id")
    )
    members = []
    for profile in qs:
        fingers = [row.finger_index for row in profile.biometric_templates.all()]
        if not fingers:
            continue
        members.append(
            {
                "member_id": profile.member_id,
                "name": (profile.user.full_name or profile.member_id).strip(),
                "finger_indexes": fingers,
                "has_pin": bool(profile.device_pin_enc),
                "fingerprint_status": profile.fingerprint_status,
            }
        )
    return {"count": len(members), "members": members}


def push_vault_bulk(*, bridge_device_id: str, member_ids: list[str] | None) -> dict:
    """Legacy: enqueue push_user jobs per member (bridge worker applies locally)."""
    if not bridge_device_id:
        raise ValueError("bridge_device_id is required")
    qs = MemberProfile.objects.filter(biometric_templates__isnull=False).distinct()
    if member_ids is not None:
        qs = qs.filter(member_id__in=member_ids)
    pushed = 0
    failures = []
    for profile in qs.select_related("user").prefetch_related("biometric_templates"):
        if not profile.biometric_templates.exists():
            continue
        try:
            push_vault_to_device(None, profile, bridge_device_id=bridge_device_id)
            pushed += 1
        except Exception as exc:  # noqa: BLE001
            log.warning("vault bulk push failed member=%s err=%s", profile.member_id, exc)
            failures.append({"member_id": profile.member_id, "error": str(exc)})
    return {"pushed": pushed, "failed": len(failures), "failures": failures}


def export_vault(
    *,
    member_ids: list[str] | None = None,
    include_staff: bool = True,
) -> dict:
    """Return decrypted vault payloads for the bridge to push locally (no callback)."""
    users: list[dict] = []

    member_qs = MemberProfile.objects.filter(biometric_templates__isnull=False).distinct()
    if member_ids is not None:
        member_qs = member_qs.filter(member_id__in=member_ids)
    for profile in member_qs.select_related("user").prefetch_related("biometric_templates"):
        templates = {
            str(row.finger_index): base64.b64encode(
                crypto.decrypt_bytes(row.template_ciphertext)
            ).decode()
            for row in profile.biometric_templates.all()
        }
        if not templates:
            continue
        keypad, pin = _member_device_creds(profile)
        users.append(
            {
                "kind": "member",
                "user_id": keypad,
                "display_id": profile.member_id,
                "name": (profile.user.full_name or profile.member_id).strip() or profile.member_id,
                "pin": pin,
                "privilege": bridge.ZK_PRIVILEGE_DEFAULT,
                "templates": templates,
            }
        )

    if include_staff:
        staff_qs = (
            StaffProfile.objects.filter(biometric_templates__isnull=False)
            .select_related("user")
            .prefetch_related("biometric_templates")
            .distinct()
        )
        for staff in staff_qs:
            templates = {
                str(row.finger_index): base64.b64encode(
                    crypto.decrypt_bytes(row.template_ciphertext)
                ).decode()
                for row in staff.biometric_templates.all()
            }
            if not templates:
                continue
            keypad, pin = _staff_device_creds(staff)
            users.append(
                {
                    "kind": "staff",
                    "user_id": keypad,
                    "display_id": staff.short_id,
                    "name": (staff.user.full_name or staff.short_id).strip() or staff.short_id,
                    "pin": pin,
                    "privilege": _staff_privilege(staff),
                    "templates": templates,
                }
            )

    return {"count": len(users), "users": users}


def ack_vault_sync(
    *,
    bridge_device_id: str,
    member_ids: list[str] | None = None,
    staff_ids: list[str] | None = None,
    failures: list[dict] | None = None,
) -> dict:
    """Mark vault rows synced after the bridge applied templates locally."""
    if not bridge_device_id:
        raise ValidationError({"bridge_device_id": "Required."})
    device = _resolve_target_device(bridge_device_id)
    if device is None:
        raise ValidationError({"bridge_device_id": "Unknown device."})

    failure_map = {
        str(item.get("member_id") or ""): str(item.get("error") or "")
        for item in (failures or [])
        if isinstance(item, dict)
    }
    now = timezone.now()
    synced_members = 0
    synced_staff = 0

    if member_ids is not None:
        for mid in member_ids:
            profile = MemberProfile.objects.filter(member_id=mid).first()
            if not profile:
                continue
            err = failure_map.get(mid, "")
            FingerprintDeviceSyncState.objects.update_or_create(
                device=device,
                member=profile,
                defaults={
                    "templates_synced_at": None if err else now,
                    "pin_synced_at": None if err else now,
                    "last_error": err,
                },
            )
            if not err:
                synced_members += 1

    if staff_ids is not None:
        for sid in staff_ids:
            staff = StaffProfile.objects.filter(short_id=sid).first()
            if not staff:
                continue
            err = failure_map.get(sid, "")
            FingerprintDeviceStaffSyncState.objects.update_or_create(
                device=device,
                staff=staff,
                defaults={
                    "templates_synced_at": None if err else now,
                    "last_error": err,
                },
            )
            if not err:
                synced_staff += 1

    return {
        "ok": True,
        "synced_members": synced_members,
        "synced_staff": synced_staff,
    }


def get_member_for_admin(pk):
    return get_member(pk)


def _staff_finger_indexes(staff: StaffProfile) -> list[int]:
    return list(
        staff.biometric_templates.order_by("finger_index").values_list("finger_index", flat=True)
    )


def list_staff_templates(staff: StaffProfile) -> dict:
    from biometrics.fanout import staff_sync_results

    if _staff_finger_indexes(staff):
        if _reconcile_inline_for_tests():
            _reconcile_staff_templates_with_devices(staff)
        else:
            _schedule_template_reconcile(kind="staff", pk=staff.pk)
            staff.refresh_from_db(fields=["fingerprint_status"])
    return {
        "finger_indexes": _staff_finger_indexes(staff),
        "fingerprint_status": staff.fingerprint_status,
        "sync_results": staff_sync_results(staff),
    }


def enroll_staff_prepare(actor, staff: StaffProfile, *, device_id: str | None = None) -> dict:
    _ = actor
    name = (staff.user.full_name or staff.short_id).strip() or staff.short_id
    keypad, pin = _staff_device_creds(staff)
    _retire_legacy_display_user(display_id=staff.short_id, keypad_id=keypad, device_id=device_id)
    bridge.ensure_user(
        user_id=keypad,
        name=name,
        pin=pin,
        device_id=device_id,
        privilege=_staff_privilege(staff),
    )
    return {"prepared": True}


def enroll_staff_interactive(
    actor,
    staff: StaffProfile,
    finger_id: int,
    *,
    device_id: str | None = None,
    defer_sync: bool = False,
) -> dict:
    try:
        finger_id = int(finger_id)
    except (TypeError, ValueError) as exc:
        raise ValidationError({"finger_id": "Must be an integer 0–9."}) from exc
    if finger_id < 0 or finger_id > 9:
        raise ValidationError({"finger_id": "Must be between 0 and 9."})

    bridge.require_device_online(device_id=device_id)
    name = (staff.user.full_name or staff.short_id).strip() or staff.short_id
    keypad, pin = _staff_device_creds(staff, retire_legacy=False)
    session = bridge.enroll_session(
        user_id=keypad,
        name=name,
        finger_id=finger_id,
        pin=pin,
        device_id=device_id,
        privilege=_staff_privilege(staff, device_id),
    )
    _retire_legacy_display_user(display_id=staff.short_id, keypad_id=keypad, device_id=device_id)
    _retire_padded_keypad_aliases(keypad_id=keypad, device_id=device_id)
    source_id = str(session.get("device_id") or device_id or "").strip()
    source = _resolve_target_device(source_id or None)
    session_templates = session.get("templates") or {}
    _require_enrolled_finger(session_templates, finger_id)
    pulled = store_staff_templates(
        actor,
        staff,
        templates=session_templates,
        source_bridge_device_id=source_id or (source.bridge_device_id if source else ""),
        fp_version=(source.fp_version if source else None),
    )
    staff.refresh_from_db(fields=["fingerprint_status"])
    indexes = _staff_finger_indexes(staff)
    sync_results: list[dict] = []
    if not defer_sync:
        from biometrics.fanout import fanout_staff

        sync_results = fanout_staff(
            staff,
            keypad=keypad,
            pin=pin,
            name=name,
            source_bridge_device_id=source_id or (source.bridge_device_id if source else ""),
            actor=actor,
        )
    if actor is not None:
        record(
            actor,
            "staff",
            "update",
            "adminActivityStaffFingerprintUpdated",
            {
                "shortId": staff.short_id,
                "status": staff.fingerprint_status,
                "fingerId": finger_id,
                "deviceId": source_id,
            },
        )
    return {
        "enrolled": True,
        "finger_id": finger_id,
        "stored": int(pulled.get("stored") or 0),
        "fingerprint_status": staff.fingerprint_status,
        "finger_indexes": indexes,
        "source_device_id": source_id,
        "sync_results": sync_results,
    }


def delete_staff_template(
    actor,
    staff: StaffProfile,
    finger_id: int,
    *,
    device_id: str | None = None,
    defer_fanout: bool = False,
) -> dict:
    try:
        finger_id = int(finger_id)
    except (TypeError, ValueError) as exc:
        raise ValidationError({"finger_id": "Must be an integer 0–9."}) from exc
    if finger_id < 0 or finger_id > 9:
        raise ValidationError({"finger_id": "Must be between 0 and 9."})

    bridge.require_device_online(device_id=device_id)
    staff_uid = device_user_id_for_profile(staff)
    _delete_fingerprint_on_device(staff_uid, finger_id, device_id=device_id)
    sync_results: list[dict] = []
    if not defer_fanout:
        from biometrics.fanout import fanout_staff_delete_finger

        sync_results = fanout_staff_delete_finger(
            staff, finger_id, keypad=staff_uid, source_device_id=device_id
        )
    StaffBiometricTemplate.objects.filter(staff=staff, finger_index=finger_id).delete()
    indexes = _staff_finger_indexes(staff)
    if not indexes and staff.fingerprint_status not in ("not_required",):
        staff.fingerprint_status = "pending"
        staff.save(update_fields=["fingerprint_status", "updated_at"])
        FingerprintDeviceStaffSyncState.objects.filter(staff=staff).delete()
    if actor is not None:
        record(
            actor,
            "staff",
            "update",
            "adminActivityStaffFingerprintUpdated",
            {
                "shortId": staff.short_id,
                "status": staff.fingerprint_status,
                "fingerId": finger_id,
                "deleted": True,
            },
        )
    return {
        "finger_indexes": indexes,
        "fingerprint_status": staff.fingerprint_status,
        "sync_results": sync_results,
    }


def sync_staff_fingerprints(
    actor,
    staff: StaffProfile,
    *,
    device_id: str | None = None,
    source_device_id: str | None = None,
) -> dict:
    name = (staff.user.full_name or staff.short_id).strip() or staff.short_id
    keypad, pin = _staff_device_creds(staff)
    rows = list(staff.biometric_templates.all())
    source_id = _template_source_device_id(rows, source_device_id)
    from biometrics.fanout import device_by_bridge_id, fanout_staff, push_staff_to_device

    target_id = str(device_id or "").strip()
    if target_id:
        device = device_by_bridge_id(target_id)
        if device is None:
            raise ValidationError({"device_id": "Unknown fingerprint device."})
        sync_results = [
            push_staff_to_device(
                staff,
                device,
                keypad=keypad,
                pin=pin,
                name=name,
                actor=actor,
                reason="sync-retry",
            )
        ]
    else:
        sync_results = fanout_staff(
            staff,
            keypad=keypad,
            pin=pin,
            name=name,
            source_bridge_device_id=source_id or None,
            actor=actor,
        )
    return {
        "fingerprint_status": staff.fingerprint_status,
        "finger_indexes": _staff_finger_indexes(staff),
        "source_device_id": source_id,
        "sync_results": sync_results,
    }


def sync_staff_fingerprint_delete(
    actor,
    staff: StaffProfile,
    finger_id: int,
    *,
    source_device_id: str | None = None,
) -> dict:
    _ = actor
    try:
        finger_id = int(finger_id)
    except (TypeError, ValueError) as exc:
        raise ValidationError({"finger_id": "Must be an integer 0–9."}) from exc
    if finger_id < 0 or finger_id > 9:
        raise ValidationError({"finger_id": "Must be between 0 and 9."})
    keypad = device_user_id_for_profile(staff)
    from biometrics.fanout import fanout_staff_delete_finger

    sync_results = fanout_staff_delete_finger(
        staff,
        finger_id,
        keypad=keypad,
        source_device_id=str(source_device_id or "").strip() or None,
    )
    return {
        "fingerprint_status": staff.fingerprint_status,
        "finger_indexes": _staff_finger_indexes(staff),
        "sync_results": sync_results,
    }


def store_staff_templates(
    actor,
    staff: StaffProfile,
    *,
    templates: dict,
    source_bridge_device_id: str = "",
    fp_version: int | None = None,
) -> dict:
    _ = actor
    stored = 0
    source_id = str(source_bridge_device_id or "").strip()
    for index_str, b64 in (templates or {}).items():
        if not isinstance(b64, str) or not b64:
            continue
        finger_index = int(index_str)
        data = base64.b64decode(b64)
        defaults = {
            "template_ciphertext": crypto.encrypt_bytes(data),
            "template_sha256": crypto.sha256_hex(data),
            "algorithm": "zk",
            "template_format": "zk",
        }
        if source_id:
            defaults["source_bridge_device_id"] = source_id
        if fp_version:
            defaults["fp_version"] = int(fp_version)
        StaffBiometricTemplate.objects.update_or_create(
            staff=staff,
            finger_index=finger_index,
            defaults=defaults,
        )
        stored += 1
    if stored and staff.fingerprint_status != "ready":
        staff.fingerprint_status = "ready"
        staff.save(update_fields=["fingerprint_status", "updated_at"])
    return {"stored": stored, "fingerprint_status": staff.fingerprint_status}


def pull_staff_templates(actor, staff: StaffProfile, *, device_id: str | None = None) -> dict:
    raw = bridge.get_templates(device_user_id_for_profile(staff), device_id=device_id)
    return store_staff_templates(actor, staff, templates=raw.get("templates") or {})


def push_staff_vault_to_device(
    actor, staff: StaffProfile, *, bridge_device_id: str | None = None
) -> dict:
    _ = actor
    name = (staff.user.full_name or staff.short_id).strip() or staff.short_id
    keypad, pin = _staff_device_creds(staff)
    templates = {
        str(row.finger_index): base64.b64encode(
            crypto.decrypt_bytes(row.template_ciphertext)
        ).decode()
        for row in staff.biometric_templates.all()
    }
    device = _resolve_target_device(bridge_device_id)
    device_id = (device.bridge_device_id if device else "") or bridge_device_id
    _retire_legacy_display_user(
        display_id=staff.short_id, keypad_id=keypad, device_id=device_id or None
    )
    bridge.push_user(
        user_id=keypad,
        name=name,
        pin=pin,
        templates=templates,
        device_id=device_id or None,
        privilege=_staff_privilege(staff),
    )
    if device:
        FingerprintDeviceStaffSyncState.objects.update_or_create(
            device=device,
            staff=staff,
            defaults={
                "templates_synced_at": timezone.now(),
                "last_error": "",
            },
        )
    return {"pushed": True, "template_count": len(templates)}


def _controller_row(staff: StaffProfile) -> dict:
    from biometrics.fanout import controller_device_ids

    return {
        "id": str(staff.user_id),
        "short_id": staff.short_id,
        "name": (staff.user.full_name or staff.short_id).strip(),
        "is_active": staff.user.is_active,
        "fingerprint_status": staff.fingerprint_status,
        "device_admin": bool(staff.device_admin),
        "device_ids": controller_device_ids(staff),
    }


def list_device_controllers() -> dict:
    from biometrics.models import StaffDeviceGrant

    grant_staff_ids = StaffDeviceGrant.objects.filter(is_controller=True).values_list(
        "staff_id", flat=True
    )
    qs = (
        StaffProfile.objects.filter(Q(device_admin=True) | Q(pk__in=grant_staff_ids))
        .select_related("user")
        .distinct()
        .order_by("short_id")
    )
    controllers = [_controller_row(row) for row in qs]
    return {"count": len(controllers), "controllers": controllers}


def _resolve_grant_devices(device_ids) -> list[FingerprintDevice]:
    ids = [str(item).strip() for item in (device_ids or []) if str(item).strip()]
    if not ids:
        return list(FingerprintDevice.objects.filter(is_active=True).order_by("name"))
    devices = list(FingerprintDevice.objects.filter(bridge_device_id__in=ids, is_active=True))
    found = {row.bridge_device_id for row in devices}
    missing = [item for item in ids if item not in found]
    if missing:
        # Also accept FingerprintDevice UUID primary keys from admin UI.
        extra = list(FingerprintDevice.objects.filter(pk__in=missing, is_active=True))
        devices.extend(extra)
        found.update(str(row.pk) for row in extra)
        found.update(row.bridge_device_id for row in extra)
        still = [item for item in missing if item not in found]
        if still:
            raise ValidationError({"device_ids": f"Unknown device: {still[0]}"})
    return devices


def add_device_controller(actor, staff_user: User, *, device_ids=None) -> dict:
    from biometrics.fanout import (
        device_is_reachable,
        sync_device_admin_flag,
    )
    from biometrics.models import StaffDeviceGrant

    staff = staff_profile_for_user(staff_user)
    if not staff_user.is_active:
        raise PermissionDenied("Inactive staff cannot control the device.")
    devices = _resolve_grant_devices(device_ids)
    if not devices:
        bridge.require_device_online()
    name = (staff_user.full_name or staff.short_id).strip() or staff.short_id
    keypad, pin = _staff_device_creds(staff)
    _retire_legacy_display_user(display_id=staff.short_id, keypad_id=keypad)
    granted_ids = []
    if devices:
        for device in devices:
            StaffDeviceGrant.objects.update_or_create(
                staff=staff,
                device=device,
                defaults={"is_controller": True},
            )
            granted_ids.append(device.bridge_device_id or str(device.id))
            try:
                if device_is_reachable(device):
                    bridge.ensure_user(
                        user_id=keypad,
                        name=name,
                        pin=pin,
                        device_id=device.bridge_device_id or None,
                        privilege=bridge.ZK_PRIVILEGE_ADMIN,
                    )
                else:
                    log.warning(
                        "controller grant pending device=%s short_id=%s",
                        device.bridge_device_id,
                        staff.short_id,
                    )
            except bridge.BridgeUnavailable:
                log.warning(
                    "controller grant pending device=%s short_id=%s",
                    device.bridge_device_id,
                    staff.short_id,
                )
        sync_device_admin_flag(staff)
        staff.refresh_from_db(fields=["device_admin"])
    else:
        if not staff.device_admin:
            staff.device_admin = True
            staff.save(update_fields=["device_admin", "updated_at"])
        bridge.ensure_user(
            user_id=keypad,
            name=name,
            pin=pin,
            privilege=bridge.ZK_PRIVILEGE_ADMIN,
        )
    if actor is not None:
        record(
            actor,
            "staff",
            "update",
            "adminActivityDeviceControllerAdded",
            {
                "shortId": staff.short_id,
                "name": name,
                "deviceIds": ",".join(granted_ids),
            },
        )
    return _controller_row(staff)


def remove_device_controller(actor, staff_user: User, *, device_ids=None) -> dict:
    from biometrics.fanout import staff_privilege_for_device, sync_device_admin_flag
    from biometrics.models import StaffDeviceGrant

    staff = staff_profile_for_user(staff_user)
    devices = _resolve_grant_devices(device_ids) if device_ids else []
    name = (staff_user.full_name or staff.short_id).strip() or staff.short_id
    keypad, pin = _staff_device_creds(staff)
    if device_ids:
        StaffDeviceGrant.objects.filter(staff=staff, device__in=devices).update(is_controller=False)
        sync_device_admin_flag(staff)
        for device in devices:
            try:
                bridge.ensure_user(
                    user_id=keypad,
                    name=name,
                    pin=pin,
                    device_id=device.bridge_device_id or None,
                    privilege=staff_privilege_for_device(staff, device),
                )
            except bridge.BridgeUnavailable:
                log.warning(
                    "device controller demote bridge offline short_id=%s device=%s",
                    staff.short_id,
                    device.bridge_device_id,
                )
    else:
        StaffDeviceGrant.objects.filter(staff=staff).update(is_controller=False)
        if staff.device_admin:
            staff.device_admin = False
            staff.save(update_fields=["device_admin", "updated_at"])
        targets = list(FingerprintDevice.objects.filter(is_active=True))
        if not targets:
            try:
                bridge.ensure_user(
                    user_id=keypad,
                    name=name,
                    pin=pin,
                    privilege=bridge.ZK_PRIVILEGE_DEFAULT,
                )
            except bridge.BridgeUnavailable:
                log.warning("device controller demote bridge offline short_id=%s", staff.short_id)
        else:
            for device in targets:
                try:
                    bridge.ensure_user(
                        user_id=keypad,
                        name=name,
                        pin=pin,
                        device_id=device.bridge_device_id or None,
                        privilege=bridge.ZK_PRIVILEGE_DEFAULT,
                    )
                except bridge.BridgeUnavailable:
                    log.warning(
                        "device controller demote bridge offline short_id=%s",
                        staff.short_id,
                    )
    if actor is not None:
        record(
            actor,
            "staff",
            "update",
            "adminActivityDeviceControllerRemoved",
            {
                "shortId": staff.short_id,
                "name": name,
                "deviceIds": ",".join(str(item) for item in (device_ids or [])),
            },
        )
    return {"removed": True, "short_id": staff.short_id}


def list_staff_device_grants(staff_user: User) -> dict:
    from biometrics.models import StaffDeviceGrant

    staff = staff_profile_for_user(staff_user)
    grants = {
        row.device_id: row
        for row in StaffDeviceGrant.objects.filter(staff=staff).select_related("device")
    }
    devices = []
    for device in FingerprintDevice.objects.filter(is_active=True).order_by("name"):
        grant = grants.get(device.id)
        devices.append(
            {
                "device_id": str(device.id),
                "bridge_device_id": device.bridge_device_id or "",
                "name": device.name,
                "is_controller": bool(grant and grant.is_controller),
            }
        )
    return {
        "staff_id": str(staff.user_id),
        "short_id": staff.short_id,
        "device_admin": bool(staff.device_admin),
        "devices": devices,
    }


def replace_staff_device_grants(actor, staff_user: User, grants: list[dict]) -> dict:
    from biometrics.fanout import sync_device_admin_flag
    from biometrics.models import StaffDeviceGrant

    staff = staff_profile_for_user(staff_user)
    wanted: dict = {}
    for item in grants or []:
        if not isinstance(item, dict):
            continue
        device = None
        raw = str(item.get("device_id") or item.get("bridge_device_id") or "").strip()
        if raw:
            device = FingerprintDevice.objects.filter(bridge_device_id=raw).first()
            if device is None:
                device = FingerprintDevice.objects.filter(pk=raw).first()
        if device is None:
            raise ValidationError({"grants": f"Unknown device: {raw}"})
        wanted[device.pk] = bool(item.get("is_controller"))
    for device in FingerprintDevice.objects.filter(is_active=True):
        StaffDeviceGrant.objects.update_or_create(
            staff=staff,
            device=device,
            defaults={"is_controller": bool(wanted.get(device.pk, False))},
        )
    sync_device_admin_flag(staff)
    name = (staff.user.full_name or staff.short_id).strip() or staff.short_id
    keypad, pin = _staff_device_creds(staff)
    for device in FingerprintDevice.objects.filter(is_active=True):
        from biometrics.fanout import staff_privilege_for_device

        try:
            bridge.ensure_user(
                user_id=keypad,
                name=name,
                pin=pin,
                device_id=device.bridge_device_id or None,
                privilege=staff_privilege_for_device(staff, device),
            )
        except bridge.BridgeUnavailable:
            log.warning("grant privilege push skipped device=%s", device.bridge_device_id)
    if actor is not None:
        record(
            actor,
            "staff",
            "update",
            "adminActivityDeviceControllerAdded"
            if staff.device_admin
            else "adminActivityDeviceControllerRemoved",
            {
                "shortId": staff.short_id,
                "name": name,
                "deviceIds": ",".join(str(pk) for pk, flag in wanted.items() if flag),
            },
        )
    return list_staff_device_grants(staff_user)


def device_controller_input_staff(staff_id) -> User:
    return get_object_or_404(User, pk=staff_id, role="admin")


def enqueue_owner_pin_sync(profile) -> None:
    """Best-effort async push of keypad id + PIN (no template rewrite)."""
    from biometrics import jobs
    from biometrics.models import BridgeDeviceJob

    keypad = device_user_id_for_profile(profile)
    pin = ensure_device_pin(profile)
    if not keypad or not pin:
        return
    if isinstance(profile, MemberProfile):
        name = (profile.user.full_name or profile.member_id).strip() or profile.member_id
        privilege = None
        templates = {
            str(row.finger_index): base64.b64encode(
                crypto.decrypt_bytes(row.template_ciphertext)
            ).decode()
            for row in profile.biometric_templates.all()
        }
    elif isinstance(profile, StaffProfile):
        name = (profile.user.full_name or profile.short_id).strip() or profile.short_id
        privilege = _staff_privilege(profile)
        templates = {
            str(row.finger_index): base64.b64encode(
                crypto.decrypt_bytes(row.template_ciphertext)
            ).decode()
            for row in profile.biometric_templates.all()
        }
    else:
        return
    payload: dict = {
        "user_id": keypad,
        "name": name,
        "pin": pin,
        "uid": 0,
        "templates": templates,
    }
    if privilege is not None:
        payload["privilege"] = privilege
    try:
        jobs.enqueue(
            BridgeDeviceJob.KIND_PUSH_USER,
            payload,
            timeout=70.0,
            idempotency_key=f"pin-sync:{keypad}:{timezone.localdate().isoformat()}",
        )
    except Exception:  # noqa: BLE001
        log.debug("owner pin sync enqueue skipped user_id=%s", keypad, exc_info=True)


def migrate_owner_keypad_on_device(profile, *, previous: str, keypad: str) -> None:
    """Soft-delete old (e.g. leading-zero) pin and push under the typable keypad id."""
    previous = (previous or "").strip()
    keypad = (keypad or "").strip()
    if not previous or not keypad or previous == keypad:
        return
    _retire_legacy_display_user(display_id=previous, keypad_id=keypad)
    enqueue_owner_pin_sync(profile)


def regenerate_member_device_pin(member: MemberProfile) -> dict:
    """Rotate member PIN and best-effort push to the scanner (same keypad id).

    Called by admin regenerate and by single-use password-unlock rotation.
    """
    keypad, pin = _member_device_creds(member, rotate_pin=True)
    name = (member.user.full_name or member.member_id).strip() or member.member_id
    pushed = False
    try:
        _retire_legacy_display_user(display_id=member.member_id, keypad_id=keypad)
        from biometrics.fanout import fanout_member

        results = fanout_member(
            member,
            keypad=keypad,
            pin=pin,
            name=name,
            include_source=True,
        )
        pushed = any(row.get("queued") or row.get("status") == "accepted" for row in results)
        if not results:
            bridge.push_user(user_id=keypad, name=name, pin=pin, templates={})
            pushed = True
    except bridge.BridgeUnavailable:
        log.warning("regenerate pin bridge offline member=%s", member.member_id)
    except Exception:  # noqa: BLE001
        log.exception("regenerate pin push failed member=%s", member.member_id)
    return {
        "device_keypad_id": keypad,
        "device_pin": pin,
        "pushed": pushed,
    }


def reject_member_self_device_pin_regenerate() -> dict:
    """Member app must not manage keypad PINs — admin member detail only."""
    raise PermissionDenied("Scanner keypad access is managed by staff. Ask at the front desk.")


def consume_member_device_pin_after_password_unlock(member: MemberProfile) -> None:
    """Invalidate the member PIN after one password unlock and push a replacement."""
    try:
        regenerate_member_device_pin(member)
    except Exception:  # noqa: BLE001
        log.exception(
            "single-use pin rotate failed member=%s",
            getattr(member, "member_id", ""),
        )


def consume_staff_device_pin_after_password_unlock(staff: StaffProfile) -> None:
    """Invalidate the staff PIN after one password unlock and push a replacement."""
    try:
        regenerate_staff_device_pin(staff)
    except Exception:  # noqa: BLE001
        log.exception("single-use pin rotate failed staff=%s", getattr(staff, "short_id", ""))


def regenerate_staff_device_pin(staff: StaffProfile) -> dict:
    """Rotate staff PIN and best-effort push to the scanner (same keypad id)."""
    keypad, pin = _staff_device_creds(staff, rotate_pin=True)
    name = (staff.user.full_name or staff.short_id).strip() or staff.short_id
    pushed = False
    try:
        _retire_legacy_display_user(display_id=staff.short_id, keypad_id=keypad)
        from biometrics.fanout import fanout_staff

        results = fanout_staff(
            staff,
            keypad=keypad,
            pin=pin,
            name=name,
            include_source=True,
        )
        pushed = any(row.get("queued") or row.get("status") == "accepted" for row in results)
        if not results:
            bridge.push_user(
                user_id=keypad,
                name=name,
                pin=pin,
                templates={},
                privilege=_staff_privilege(staff),
            )
            pushed = True
    except bridge.BridgeUnavailable:
        log.warning("regenerate pin bridge offline staff=%s", staff.short_id)
    except Exception:  # noqa: BLE001
        log.exception("regenerate pin push failed staff=%s", staff.short_id)
    return {
        "device_keypad_id": keypad,
        "device_pin": pin,
        "pushed": pushed,
    }


def _open_bridge_job(*, kind: str, user_id: str):
    """Return a pending/claimed job for this user_id, if any."""
    from biometrics.models import BridgeDeviceJob

    return (
        BridgeDeviceJob.objects.filter(
            kind=kind,
            status__in=(
                BridgeDeviceJob.STATUS_PENDING,
                BridgeDeviceJob.STATUS_CLAIMED,
            ),
            payload__user_id=user_id,
        )
        .order_by("-created_at")
        .first()
    )


def revoke_member_device_access(
    member: MemberProfile,
    *,
    wait: bool = False,
    idempotency_key: str = "",
) -> dict:
    """Remove the member from the scanner; vault templates are kept."""
    from biometrics.models import BridgeDeviceJob

    previous = (member.device_keypad_id or "").strip()
    keypad = ensure_device_keypad_id(member) if previous or member.member_id else ""
    legacy = (member.member_id or "").strip()
    if not keypad and not legacy:
        return {"revoked": False, "reason": "missing_member_id"}
    primary = keypad or legacy

    if not wait:
        open_job = _open_bridge_job(kind=BridgeDeviceJob.KIND_REVOKE_ACCESS, user_id=primary)
        if open_job is not None:
            FingerprintDeviceSyncState.objects.filter(member=member).update(
                templates_synced_at=None,
                pin_synced_at=None,
                last_error="",
            )
            return {
                "revoked": True,
                "queued": True,
                "already_pending": True,
                "job_id": str(open_job.id),
            }

    try:
        from biometrics.fanout import active_devices, fanout_revoke_member

        devices = list(active_devices())
        result = {}
        if devices:
            fanout_revoke_member(
                member,
                keypad=primary,
                idempotency_key=idempotency_key
                or f"revoke:{primary}:{timezone.localdate().isoformat()}",
            )
        else:
            result = bridge.revoke_access(
                primary,
                wait=wait,
                idempotency_key=idempotency_key
                or f"revoke:{primary}:{timezone.localdate().isoformat()}",
            )
        # Drop zero-padded / PF- pins that may still sit on the panel.
        if previous and previous != primary:
            _retire_legacy_display_user(display_id=previous, keypad_id=primary)
        if legacy and legacy != primary:
            _retire_legacy_display_user(display_id=legacy, keypad_id=primary)
    except bridge.BridgeUnavailable as exc:
        log.warning(
            "revoke_access bridge unavailable member=%s err=%s",
            primary,
            exc,
        )
        return {"revoked": False, "reason": "bridge_unavailable", "error": str(exc)}
    except Exception as exc:  # noqa: BLE001
        log.warning("revoke_access failed member=%s err=%s", primary, exc)
        return {"revoked": False, "error": str(exc)}

    # Clear sync timestamps so reconcile knows device no longer has templates.
    FingerprintDeviceSyncState.objects.filter(member=member).update(
        templates_synced_at=None,
        pin_synced_at=None,
        last_error="",
    )
    if wait:
        return {"revoked": True, "result": result if isinstance(result, dict) else {}}
    job_id = getattr(result, "id", None)
    return {"revoked": True, "queued": True, "job_id": str(job_id) if job_id else ""}


def restore_member_device_access(
    member: MemberProfile,
    *,
    wait: bool = False,
) -> dict:
    """Re-push vault templates to the scanner after renew/activate."""
    member.refresh_from_db()
    if not member.biometric_templates.exists():
        return {"restored": False, "reason": "no_vault"}
    if member.membership_status != "active":
        return {"restored": False, "reason": "not_active"}

    name = (member.user.full_name or member.member_id).strip() or member.member_id
    keypad, pin = _member_device_creds(member)
    templates = {
        str(row.finger_index): base64.b64encode(
            crypto.decrypt_bytes(row.template_ciphertext)
        ).decode()
        for row in member.biometric_templates.all()
    }
    _retire_legacy_display_user(display_id=member.member_id, keypad_id=keypad)

    try:
        from biometrics.fanout import fanout_member

        results = fanout_member(
            member,
            keypad=keypad,
            pin=pin,
            name=name,
            include_source=True,
        )
        if results:
            return {
                "restored": True,
                "queued": not wait,
                "template_count": len(templates),
                "sync_results": results,
            }
        device = _resolve_target_device(None)
        device_id = device.bridge_device_id if device else None
        if wait:
            bridge.push_user(
                user_id=keypad,
                name=name,
                pin=pin,
                templates=templates,
                device_id=device_id or None,
            )
            if device:
                FingerprintDeviceSyncState.objects.update_or_create(
                    device=device,
                    member=member,
                    defaults={
                        "templates_synced_at": timezone.now(),
                        "pin_synced_at": timezone.now() if pin else None,
                        "last_error": "",
                    },
                )
            return {"restored": True, "template_count": len(templates)}

        from biometrics import jobs
        from biometrics.models import BridgeDeviceJob

        payload = {
            "user_id": keypad,
            "name": name,
            "pin": pin,
            "uid": 0,
            "templates": templates,
        }
        if device_id:
            payload["device_id"] = str(device_id)
        job = jobs.enqueue(
            BridgeDeviceJob.KIND_PUSH_USER,
            payload,
            bridge_device_id=device_id,
            timeout=70.0,
            idempotency_key=f"restore:{keypad}:{timezone.localdate().isoformat()}",
        )
        return {
            "restored": True,
            "queued": True,
            "job_id": str(job.id),
            "template_count": len(templates),
        }
    except bridge.BridgeUnavailable as exc:
        log.warning(
            "restore_access bridge unavailable member=%s err=%s",
            member.member_id,
            exc,
        )
        return {"restored": False, "reason": "bridge_unavailable", "error": str(exc)}
    except Exception as exc:  # noqa: BLE001
        log.warning("restore_access failed member=%s err=%s", member.member_id, exc)
        return {"restored": False, "error": str(exc)}


def reconcile_device_access(*, today=None) -> dict:
    """Ensure expired members are revoked and active+ready members are restored.

    Safe to run daily alongside membership expiry notifications. Also flips
    past-due ``active`` rows (``expires_on < today``) so device sync cannot lag
    the calendar.
    """
    from biometrics.models import BridgeDeviceJob

    today = today or timezone.localdate()
    revoked = 0
    restored = 0
    skipped = 0
    flipped = 0
    errors: list[dict] = []

    # Catch-up flip before revoke loop (same rule as notify_membership_expiry_batch).
    past_due = (
        MemberProfile.objects.filter(
            membership_status="active",
            expires_on__lt=today,
        )
        .exclude(expires_on__isnull=True)
        .select_related("user")
    )
    for profile in past_due:
        profile.membership_status = "expired"
        profile.save(update_fields=["membership_status", "updated_at"])
        flipped += 1

    # Revoke anyone expired who might still be on the panel (vault and/or ready).
    expired_qs = (
        MemberProfile.objects.filter(membership_status="expired")
        .filter(Q(biometric_templates__isnull=False) | Q(fingerprint_status="ready"))
        .distinct()
        .select_related("user")
    )
    for profile in expired_qs:
        try:
            out = revoke_member_device_access(
                profile,
                wait=False,
                idempotency_key=(f"reconcile-revoke:{profile.member_id}:{today.isoformat()}"),
            )
            if out.get("revoked"):
                revoked += 1
            else:
                skipped += 1
                if out.get("error") or out.get("reason") == "bridge_unavailable":
                    errors.append({"member_id": profile.member_id, **out})
        except Exception as exc:  # noqa: BLE001
            log.warning("reconcile revoke failed member=%s err=%s", profile.member_id, exc)
            errors.append({"member_id": profile.member_id, "error": str(exc)})

    active_ready = (
        MemberProfile.objects.filter(
            membership_status="active",
            fingerprint_status="ready",
        )
        .filter(biometric_templates__isnull=False)
        .distinct()
        .select_related("user")
        .prefetch_related("device_sync_states", "biometric_templates")
    )
    for profile in active_ready:
        synced = any(
            state.templates_synced_at is not None for state in profile.device_sync_states.all()
        )
        if synced:
            skipped += 1
            continue
        open_push = _open_bridge_job(
            kind=BridgeDeviceJob.KIND_PUSH_USER,
            user_id=device_user_id_for_profile(profile) or profile.member_id,
        )
        if open_push is not None:
            skipped += 1
            continue
        try:
            out = restore_member_device_access(profile, wait=False)
            if out.get("restored"):
                restored += 1
            else:
                skipped += 1
                if out.get("error") or out.get("reason") == "bridge_unavailable":
                    errors.append({"member_id": profile.member_id, **out})
        except Exception as exc:  # noqa: BLE001
            log.warning("reconcile restore failed member=%s err=%s", profile.member_id, exc)
            errors.append({"member_id": profile.member_id, "error": str(exc)})

    return {
        "flipped": flipped,
        "revoked": revoked,
        "restored": restored,
        "skipped": skipped,
        "errors": errors,
    }


def _digits_key(value) -> str:
    return "".join(ch for ch in str(value or "") if ch.isdigit())


def _server_roster_for_device(device: FingerprintDevice) -> list[dict]:
    """Active staff with a keypad id, plus active members with a keypad id."""
    staff_sync = {
        row.staff_id: row.sync_status or ""
        for row in FingerprintDeviceStaffSyncState.objects.filter(device=device)
    }
    rows: list[dict] = []
    staff_qs = (
        StaffProfile.objects.select_related("user")
        .filter(user__is_active=True)
        .exclude(device_keypad_id="")
        .order_by("short_id")
    )
    for staff in staff_qs:
        keypad = _digits_key(staff.device_keypad_id)
        if not keypad:
            continue
        rows.append(
            {
                "user_id": keypad,
                "name": (staff.user.full_name or staff.short_id).strip(),
                "kind": "staff",
                "subject_id": str(staff.user_id),
                "fingerprint_status": staff.fingerprint_status or "",
                "sync_status": staff_sync.get(staff.pk, ""),
            }
        )

    member_sync = {
        row.member_id: row.sync_status or ""
        for row in FingerprintDeviceSyncState.objects.filter(device=device)
    }
    members = (
        MemberProfile.objects.select_related("user")
        .filter(membership_status="active", user__is_active=True)
        .exclude(device_keypad_id="")
        .order_by("member_id")
    )
    for member in members:
        keypad = _digits_key(member.device_keypad_id)
        if not keypad:
            continue
        rows.append(
            {
                "user_id": keypad,
                "name": (member.user.full_name or member.member_id).strip(),
                "kind": "member",
                "subject_id": str(member.user_id),
                "fingerprint_status": member.fingerprint_status or "",
                "sync_status": member_sync.get(member.pk, ""),
            }
        )
    return rows


def _require_super_delete(actor) -> None:
    if actor is None or not getattr(actor, "is_superuser", False):
        raise PermissionDenied("Only a super admin can delete scanner users.")


def _normalize_delete_scope(scope: str | None) -> str:
    value = str(scope or "both").strip().lower()
    if value not in {"both", "server", "device"}:
        raise ValidationError({"scope": "Must be both, server, or device."})
    return value


def _clear_member_server_access(member: MemberProfile) -> None:
    from biometrics.pins import clear_device_pin

    MemberBiometricTemplate.objects.filter(member=member).delete()
    FingerprintDeviceSyncState.objects.filter(member=member).delete()
    clear_device_pin(member)
    member.device_keypad_id = ""
    if member.fingerprint_status != "not_required":
        member.fingerprint_status = "pending"
    member.save(update_fields=["device_keypad_id", "fingerprint_status", "updated_at"])


def _clear_staff_server_access(staff: StaffProfile) -> None:
    from biometrics.pins import clear_device_pin

    StaffBiometricTemplate.objects.filter(staff=staff).delete()
    FingerprintDeviceStaffSyncState.objects.filter(staff=staff).delete()
    clear_device_pin(staff)
    staff.device_keypad_id = ""
    if staff.fingerprint_status != "not_required":
        staff.fingerprint_status = "pending"
    staff.save(update_fields=["device_keypad_id", "fingerprint_status", "updated_at"])


def _member_by_keypad(keypad: str) -> MemberProfile | None:
    for member in MemberProfile.objects.exclude(device_keypad_id="").select_related("user"):
        if _digits_key(member.device_keypad_id) == keypad:
            return member
    return None


def _staff_by_keypad(keypad: str) -> StaffProfile | None:
    for staff in StaffProfile.objects.exclude(device_keypad_id="").select_related("user"):
        if _digits_key(staff.device_keypad_id) == keypad:
            return staff
    return None


def _wipe_devices(*, user_id: str | None = None, device: FingerprintDevice | None = None) -> list:
    devices = (
        [device]
        if device is not None
        else list(FingerprintDevice.objects.filter(is_active=True).order_by("name"))
    )
    results = []
    for row_device in devices:
        row = {
            "device_id": str(row_device.id),
            "name": row_device.name or "",
            "ok": False,
            "deleted": 0,
            "error": "",
        }
        try:
            if user_id:
                bridge.revoke_access(
                    user_id,
                    device_id=row_device.bridge_device_id or None,
                    wait=True,
                )
                row["deleted"] = 1
            else:
                result = bridge.delete_all_users(device_id=row_device.bridge_device_id or None)
                row["deleted"] = int(result.get("deleted") or 0) if isinstance(result, dict) else 0
            row["ok"] = True
        except bridge.BridgeUnavailable as exc:
            row["error"] = str(exc.detail if hasattr(exc, "detail") else exc)
        results.append(row)
    return results


def delete_all_device_users(actor, *, scope: str = "both") -> dict:
    """Delete scanner users from server, devices, or both. Keep gym accounts."""
    _require_super_delete(actor)
    scope = _normalize_delete_scope(scope)
    device_results = _wipe_devices() if scope in {"both", "device"} else []

    members_cleared = 0
    staff_cleared = 0
    if scope in {"both", "server"}:
        members = list(MemberProfile.objects.exclude(device_keypad_id="").select_related("user"))
        staff_rows = list(StaffProfile.objects.exclude(device_keypad_id="").select_related("user"))
        members_cleared = len(members)
        staff_cleared = len(staff_rows)
        for member in members:
            _clear_member_server_access(member)
        for staff in staff_rows:
            _clear_staff_server_access(staff)
        MemberBiometricTemplate.objects.all().delete()
        StaffBiometricTemplate.objects.all().delete()
        FingerprintDeviceSyncState.objects.all().delete()
        FingerprintDeviceStaffSyncState.objects.all().delete()

    if actor is not None:
        record(
            actor,
            "device",
            "delete",
            "adminActivityDeviceUsersDeleted",
            {
                "scope": scope,
                "membersCleared": members_cleared,
                "staffCleared": staff_cleared,
            },
        )
    return {
        "ok": all(row["ok"] for row in device_results) if device_results else True,
        "scope": scope,
        "members_cleared": members_cleared,
        "staff_cleared": staff_cleared,
        "devices": device_results,
    }


def delete_device_user(actor, device_pk, *, user_id: str, scope: str) -> dict:
    """Delete one keypad user from server, the selected scanner, or both."""
    _require_super_delete(actor)
    scope = _normalize_delete_scope(scope)
    keypad = _digits_key(user_id)
    if not keypad:
        raise ValidationError({"user_id": "Enter a keypad id."})
    device = get_device_or_404(device_pk)
    device_results = (
        _wipe_devices(user_id=keypad, device=device) if scope in {"both", "device"} else []
    )

    members_cleared = 0
    staff_cleared = 0
    if scope in {"both", "server"}:
        member = _member_by_keypad(keypad)
        staff = _staff_by_keypad(keypad)
        if member is not None:
            _clear_member_server_access(member)
            members_cleared = 1
        if staff is not None:
            _clear_staff_server_access(staff)
            staff_cleared = 1

    if actor is not None:
        record(
            actor,
            "device",
            "delete",
            "adminActivityDeviceUserDeleted",
            {"scope": scope, "userId": keypad, "deviceName": device.name or ""},
        )
    return {
        "ok": all(row["ok"] for row in device_results) if device_results else True,
        "scope": scope,
        "user_id": keypad,
        "members_cleared": members_cleared,
        "staff_cleared": staff_cleared,
        "devices": device_results,
    }


def list_device_users(pk) -> dict:
    """Compare the server roster with the live scanner user list."""
    device = get_device_or_404(pk)
    roster = _server_roster_for_device(device)
    by_id = {row["user_id"]: row for row in roster}
    st = bridge.device_status(device_id=device.bridge_device_id or None)
    device_unavailable = not st.online or not device.bridge_device_id
    device_by_id: dict[str, dict] = {}
    if not device_unavailable:
        try:
            result = bridge.list_users(device_id=device.bridge_device_id)
            raw = result.get("users") if isinstance(result, dict) else None
            if isinstance(raw, list):
                for row in raw:
                    if not isinstance(row, dict):
                        continue
                    keypad = _digits_key(row.get("user_id") or "")
                    if keypad:
                        device_by_id[keypad] = row
        except bridge.BridgeUnavailable:
            device_unavailable = True

    compared: list[dict] = []
    for keypad, server in by_id.items():
        on_device = (not device_unavailable) and keypad in device_by_id
        compared.append(
            {
                "user_id": keypad,
                "name": server["name"],
                "kind": server["kind"],
                "presence": "both" if on_device else "server_only",
                "subject_id": server["subject_id"],
                "fingerprint_status": server["fingerprint_status"],
                "sync_status": server["sync_status"],
                "on_device": on_device,
            }
        )
    if not device_unavailable:
        for keypad, device_row in device_by_id.items():
            if keypad in by_id:
                continue
            compared.append(
                {
                    "user_id": keypad,
                    "name": str(device_row.get("name") or keypad).strip() or keypad,
                    "kind": "unknown",
                    "presence": "device_only",
                    "subject_id": "",
                    "fingerprint_status": "",
                    "sync_status": "",
                    "on_device": True,
                }
            )

    presence_order = {"both": 0, "server_only": 1, "device_only": 2}
    compared.sort(
        key=lambda row: (
            presence_order.get(row["presence"], 9),
            str(row["name"]).lower(),
            row["user_id"],
        )
    )
    return {
        "device_id": str(device.id),
        "bridge_device_id": device.bridge_device_id or "",
        "device_name": device.name or "",
        "online": bool(st.online) and not device_unavailable,
        "device_unavailable": device_unavailable,
        "detail": (st.message or "") if device_unavailable else "",
        "count": len(compared),
        "users": compared,
    }
