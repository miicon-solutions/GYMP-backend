"""Vault fan-out to selected scanners: privilege, algorithm gate, retry."""

from __future__ import annotations

import base64
import logging
from datetime import timedelta
from typing import Any

from django.utils import timezone

from accounts.models import StaffProfile
from biometrics import bridge, crypto
from biometrics.models import (
    BridgeDeviceJob,
    FingerprintDevice,
    FingerprintDeviceStaffSyncState,
    FingerprintDeviceSyncState,
    StaffDeviceGrant,
)
from members.models import MemberProfile

log = logging.getLogger(__name__)

SYNC_PENDING = "pending"
SYNC_ACCEPTED = "accepted"
SYNC_REJECTED = "rejected"


def active_devices():
    return FingerprintDevice.objects.filter(is_active=True).order_by("name", "lan_ip")


def sync_target_devices(*, exclude_bridge_id: str | None = None):
    qs = active_devices().filter(sync_templates=True)
    if exclude_bridge_id:
        qs = qs.exclude(bridge_device_id=str(exclude_bridge_id))
    return qs


def device_by_bridge_id(bridge_device_id: str | None) -> FingerprintDevice | None:
    bid = str(bridge_device_id or "").strip()
    if not bid:
        return None
    return FingerprintDevice.objects.filter(bridge_device_id=bid).first()


def device_is_reachable(device: FingerprintDevice | None) -> bool:
    if device is None or not device.is_active or not device.scanner_online:
        return False
    if device.last_seen_at is None:
        return False
    from biometrics.jobs import heartbeat_stale_seconds

    cutoff = timezone.now() - timedelta(seconds=heartbeat_stale_seconds())
    return device.last_seen_at >= cutoff


def staff_is_controller(staff: StaffProfile, device: FingerprintDevice | None) -> bool:
    if device is not None:
        if StaffDeviceGrant.objects.filter(staff=staff, device=device, is_controller=True).exists():
            return True
        if staff.device_admin and not StaffDeviceGrant.objects.filter(staff=staff).exists():
            return True
        return False
    if StaffDeviceGrant.objects.filter(staff=staff, is_controller=True).exists():
        return True
    return bool(staff.device_admin)


def staff_privilege_for_device(staff: StaffProfile, device: FingerprintDevice | None) -> int:
    if staff_is_controller(staff, device):
        return bridge.ZK_PRIVILEGE_ADMIN
    return bridge.ZK_PRIVILEGE_DEFAULT


def sync_device_admin_flag(staff: StaffProfile) -> None:
    any_controller = StaffDeviceGrant.objects.filter(staff=staff, is_controller=True).exists()
    if staff.device_admin != any_controller:
        staff.device_admin = any_controller
        staff.save(update_fields=["device_admin", "updated_at"])


def controller_device_ids(staff: StaffProfile) -> list[str]:
    return list(
        StaffDeviceGrant.objects.filter(staff=staff, is_controller=True)
        .exclude(device__bridge_device_id="")
        .values_list("device__bridge_device_id", flat=True)
    )


def template_fp_version(rows) -> int | None:
    versions = {int(row.fp_version) for row in rows if row.fp_version}
    if len(versions) == 1:
        return versions.pop()
    return None


def templates_compatible(rows, device: FingerprintDevice) -> tuple[bool, str]:
    dest = device.fp_version
    if dest is None:
        return True, ""
    for row in rows:
        src = row.fp_version
        if src and int(src) != int(dest):
            return (
                False,
                (
                    f"Fingerprint version {src} cannot be written to "
                    f"{device.name or device.bridge_device_id} (version {dest}). "
                    "Enroll this person again on that scanner."
                ),
            )
    return True, ""


def _decode_templates(rows) -> dict[str, str]:
    return {
        str(row.finger_index): base64.b64encode(
            crypto.decrypt_bytes(row.template_ciphertext)
        ).decode()
        for row in rows
    }


def mark_member_sync(
    device: FingerprintDevice,
    member: MemberProfile,
    *,
    status: str,
    error: str = "",
    pin: str = "",
) -> None:
    now = timezone.now()
    accepted = status == SYNC_ACCEPTED
    FingerprintDeviceSyncState.objects.update_or_create(
        device=device,
        member=member,
        defaults={
            "templates_synced_at": now if accepted else None,
            "pin_synced_at": now if accepted and pin else None,
            "last_error": (error or "")[:2000],
            "sync_status": status,
        },
    )


def mark_staff_sync(
    device: FingerprintDevice,
    staff: StaffProfile,
    *,
    status: str,
    error: str = "",
) -> None:
    now = timezone.now()
    FingerprintDeviceStaffSyncState.objects.update_or_create(
        device=device,
        staff=staff,
        defaults={
            "templates_synced_at": now if status == SYNC_ACCEPTED else None,
            "last_error": (error or "")[:2000],
            "sync_status": status,
        },
    )


def _open_push_job(*, user_id: str, bridge_device_id: str):
    return (
        BridgeDeviceJob.objects.filter(
            kind=BridgeDeviceJob.KIND_PUSH_USER,
            status__in=(
                BridgeDeviceJob.STATUS_PENDING,
                BridgeDeviceJob.STATUS_CLAIMED,
            ),
            payload__user_id=user_id,
            bridge_device_id=bridge_device_id,
        )
        .order_by("-created_at")
        .first()
    )


def _enqueue_job(
    kind: str,
    payload: dict[str, Any],
    *,
    device: FingerprintDevice,
    timeout: float = 70.0,
    idempotency_key: str = "",
) -> BridgeDeviceJob:
    from biometrics import jobs

    bid = device.bridge_device_id or ""
    payload = dict(payload)
    if bid:
        payload["device_id"] = bid
    return jobs.enqueue(
        kind,
        payload,
        bridge_device_id=bid or None,
        timeout=timeout,
        idempotency_key=idempotency_key,
    )


def push_member_to_device(
    member: MemberProfile,
    device: FingerprintDevice,
    *,
    keypad: str,
    pin: str,
    name: str,
    actor=None,
    reason: str = "sync",
) -> dict:
    rows = list(member.biometric_templates.all())
    compatible, mismatch = templates_compatible(rows, device)
    templates = _decode_templates(rows) if compatible else {}
    result = {
        "device_id": device.bridge_device_id or str(device.id),
        "device_name": device.name,
        "bridge_device_id": device.bridge_device_id,
        "fp_version": device.fp_version,
        "compatible": compatible,
        "needs_enroll": bool(rows) and not compatible,
    }
    if not device_is_reachable(device):
        mark_member_sync(
            device,
            member,
            status=SYNC_PENDING,
            error="Scanner offline; sync will retry when it reconnects.",
            pin=pin,
        )
        result.update({"status": SYNC_PENDING, "queued": False})
        _audit_sync(actor, "member", member.member_id, device, SYNC_PENDING, result)
        return result

    existing = _open_push_job(user_id=keypad, bridge_device_id=device.bridge_device_id or "")
    if existing is None:
        _enqueue_job(
            BridgeDeviceJob.KIND_PUSH_USER,
            {
                "user_id": keypad,
                "name": name,
                "pin": pin,
                "uid": 0,
                "templates": templates,
                "privilege": bridge.ZK_PRIVILEGE_DEFAULT,
                "subject_kind": "member",
                "subject_id": member.member_id,
                "algorithm_ok": compatible,
                "reject_reason": mismatch,
                "actor_id": str(getattr(actor, "pk", "") or ""),
            },
            device=device,
            idempotency_key=f"{reason}:{keypad}:{device.bridge_device_id}",
        )
    if compatible:
        mark_member_sync(device, member, status=SYNC_PENDING, error="", pin=pin)
        result.update({"status": SYNC_PENDING, "queued": True})
    else:
        mark_member_sync(device, member, status=SYNC_REJECTED, error=mismatch, pin=pin)
        result.update({"status": SYNC_REJECTED, "queued": True, "error": mismatch})
    _audit_sync(actor, "member", member.member_id, device, result["status"], result)
    return result


def push_staff_to_device(
    staff: StaffProfile,
    device: FingerprintDevice,
    *,
    keypad: str,
    pin: str,
    name: str,
    actor=None,
    reason: str = "sync",
) -> dict:
    rows = list(staff.biometric_templates.all())
    compatible, mismatch = templates_compatible(rows, device)
    templates = _decode_templates(rows) if compatible else {}
    privilege = staff_privilege_for_device(staff, device)
    result = {
        "device_id": device.bridge_device_id or str(device.id),
        "device_name": device.name,
        "bridge_device_id": device.bridge_device_id,
        "fp_version": device.fp_version,
        "compatible": compatible,
        "needs_enroll": bool(rows) and not compatible,
        "privilege": privilege,
    }
    if not device_is_reachable(device):
        mark_staff_sync(
            device,
            staff,
            status=SYNC_PENDING,
            error="Scanner offline; sync will retry when it reconnects.",
        )
        result.update({"status": SYNC_PENDING, "queued": False})
        _audit_sync(actor, "staff", staff.short_id, device, SYNC_PENDING, result)
        return result

    existing = _open_push_job(user_id=keypad, bridge_device_id=device.bridge_device_id or "")
    if existing is None:
        _enqueue_job(
            BridgeDeviceJob.KIND_PUSH_USER,
            {
                "user_id": keypad,
                "name": name,
                "pin": pin,
                "uid": 0,
                "templates": templates,
                "privilege": privilege,
                "subject_kind": "staff",
                "subject_id": staff.short_id,
                "algorithm_ok": compatible,
                "reject_reason": mismatch,
                "actor_id": str(getattr(actor, "pk", "") or ""),
            },
            device=device,
            idempotency_key=f"{reason}:{keypad}:{device.bridge_device_id}",
        )
    if compatible:
        mark_staff_sync(device, staff, status=SYNC_PENDING, error="")
        result.update({"status": SYNC_PENDING, "queued": True})
    else:
        mark_staff_sync(device, staff, status=SYNC_REJECTED, error=mismatch)
        result.update({"status": SYNC_REJECTED, "queued": True, "error": mismatch})
    _audit_sync(actor, "staff", staff.short_id, device, result["status"], result)
    return result


def fanout_member(
    member: MemberProfile,
    *,
    keypad: str,
    pin: str,
    name: str,
    source_bridge_device_id: str | None = None,
    actor=None,
    include_source: bool = False,
) -> list[dict]:
    results: list[dict] = []
    source = str(source_bridge_device_id or "").strip()
    targets = list(sync_target_devices(exclude_bridge_id=None if include_source else source))
    if include_source and source:
        src = device_by_bridge_id(source)
        if src and src not in targets:
            targets.insert(0, src)
    if source and not include_source:
        src = device_by_bridge_id(source)
        if src is not None:
            compatible, mismatch = templates_compatible(list(member.biometric_templates.all()), src)
            mark_member_sync(
                src,
                member,
                status=SYNC_ACCEPTED if compatible else SYNC_REJECTED,
                error=mismatch,
                pin=pin,
            )
            results.append(
                {
                    "device_id": src.bridge_device_id,
                    "bridge_device_id": src.bridge_device_id,
                    "device_name": src.name,
                    "status": SYNC_ACCEPTED if compatible else SYNC_REJECTED,
                    "source": True,
                    "compatible": compatible,
                    "needs_enroll": not compatible,
                    "error": mismatch,
                }
            )
    for device in targets:
        if source and device.bridge_device_id == source and not include_source:
            continue
        results.append(
            push_member_to_device(
                member,
                device,
                keypad=keypad,
                pin=pin,
                name=name,
                actor=actor,
                reason="fanout",
            )
        )
    return results


def fanout_staff(
    staff: StaffProfile,
    *,
    keypad: str,
    pin: str,
    name: str,
    source_bridge_device_id: str | None = None,
    actor=None,
    include_source: bool = False,
) -> list[dict]:
    results: list[dict] = []
    source = str(source_bridge_device_id or "").strip()
    targets = list(sync_target_devices(exclude_bridge_id=None if include_source else source))
    if source and not include_source:
        src = device_by_bridge_id(source)
        if src is not None:
            compatible, mismatch = templates_compatible(list(staff.biometric_templates.all()), src)
            mark_staff_sync(
                src,
                staff,
                status=SYNC_ACCEPTED if compatible else SYNC_REJECTED,
                error=mismatch,
            )
            results.append(
                {
                    "device_id": src.bridge_device_id,
                    "bridge_device_id": src.bridge_device_id,
                    "device_name": src.name,
                    "status": SYNC_ACCEPTED if compatible else SYNC_REJECTED,
                    "source": True,
                    "compatible": compatible,
                    "needs_enroll": not compatible,
                    "error": mismatch,
                }
            )
    for device in targets:
        if source and device.bridge_device_id == source and not include_source:
            continue
        results.append(
            push_staff_to_device(
                staff,
                device,
                keypad=keypad,
                pin=pin,
                name=name,
                actor=actor,
                reason="fanout-staff",
            )
        )
    return results


def fanout_member_delete_finger(
    member: MemberProfile, finger_id: int, *, keypad: str, source_device_id: str | None
) -> list[dict]:
    results: list[dict] = []
    for device in active_devices():
        if source_device_id and device.bridge_device_id == source_device_id:
            continue
        if (
            not device.sync_templates
            and not FingerprintDeviceSyncState.objects.filter(device=device, member=member).exists()
        ):
            continue
        row = {
            "device_id": device.bridge_device_id or str(device.id),
            "bridge_device_id": device.bridge_device_id,
            "device_name": device.name,
        }
        if not device_is_reachable(device):
            mark_member_sync(
                device,
                member,
                status=SYNC_PENDING,
                error="Delete will retry when the scanner reconnects.",
            )
            row.update(
                {
                    "status": SYNC_PENDING,
                    "queued": False,
                    "error": "Delete will retry when the scanner reconnects.",
                }
            )
            results.append(row)
            continue
        _enqueue_job(
            BridgeDeviceJob.KIND_DELETE_FINGERPRINT,
            {"user_id": keypad, "finger_id": int(finger_id)},
            device=device,
        )
        row.update({"status": SYNC_PENDING, "queued": True, "error": ""})
        results.append(row)
    return results


def fanout_staff_delete_finger(
    staff: StaffProfile, finger_id: int, *, keypad: str, source_device_id: str | None
) -> list[dict]:
    results: list[dict] = []
    for device in active_devices():
        if source_device_id and device.bridge_device_id == source_device_id:
            continue
        if (
            not device.sync_templates
            and not FingerprintDeviceStaffSyncState.objects.filter(
                device=device, staff=staff
            ).exists()
        ):
            continue
        row = {
            "device_id": device.bridge_device_id or str(device.id),
            "bridge_device_id": device.bridge_device_id,
            "device_name": device.name,
        }
        if not device_is_reachable(device):
            mark_staff_sync(
                device,
                staff,
                status=SYNC_PENDING,
                error="Delete will retry when the scanner reconnects.",
            )
            row.update(
                {
                    "status": SYNC_PENDING,
                    "queued": False,
                    "error": "Delete will retry when the scanner reconnects.",
                }
            )
            results.append(row)
            continue
        _enqueue_job(
            BridgeDeviceJob.KIND_DELETE_FINGERPRINT,
            {"user_id": keypad, "finger_id": int(finger_id)},
            device=device,
        )
        row.update({"status": SYNC_PENDING, "queued": True, "error": ""})
        results.append(row)
    return results


def fanout_revoke_member(member: MemberProfile, *, keypad: str, idempotency_key: str = "") -> None:
    for device in active_devices():
        if not device_is_reachable(device):
            mark_member_sync(
                device,
                member,
                status=SYNC_PENDING,
                error="Revoke will retry when the scanner reconnects.",
            )
            continue
        _enqueue_job(
            BridgeDeviceJob.KIND_REVOKE_ACCESS,
            {
                "user_id": keypad,
                "subject_kind": "member",
                "subject_id": member.member_id,
            },
            device=device,
            idempotency_key=f"{idempotency_key}:{device.bridge_device_id}"
            if idempotency_key
            else "",
        )
        mark_member_sync(device, member, status=SYNC_PENDING, error="")


def retry_pending_device_sync(device: FingerprintDevice, *, reconcile: bool = False) -> dict:
    """Push missing vault users when a scanner comes back, and reconcile after rebind."""
    from biometrics.pins import device_user_id_for_profile, ensure_device_pin
    from biometrics.services import _member_device_creds, _staff_device_creds

    pushed = 0
    if not device_is_reachable(device):
        return {"retried": 0, "reconcile": reconcile}

    member_states = FingerprintDeviceSyncState.objects.filter(device=device).select_related(
        "member", "member__user"
    )
    pending_members = []
    for state in member_states:
        if state.sync_status in (SYNC_PENDING, "") or state.templates_synced_at is None:
            pending_members.append(state.member)
    if reconcile:
        pending_members = list(
            MemberProfile.objects.filter(
                membership_status="active",
                biometric_templates__isnull=False,
            )
            .distinct()
            .select_related("user")
        )

    seen_members: set = set()
    for member in pending_members:
        if member.pk in seen_members:
            continue
        seen_members.add(member.pk)
        if member.membership_status == "expired":
            keypad = device_user_id_for_profile(member)
            if keypad and device_is_reachable(device):
                _enqueue_job(
                    BridgeDeviceJob.KIND_REVOKE_ACCESS,
                    {"user_id": keypad, "subject_kind": "member", "subject_id": member.member_id},
                    device=device,
                )
            continue
        if not member.biometric_templates.exists() and not reconcile:
            continue
        try:
            keypad, pin = _member_device_creds(member)
        except Exception:  # noqa: BLE001
            keypad = device_user_id_for_profile(member)
            pin = ensure_device_pin(member)
        name = (member.user.full_name or member.member_id).strip() or member.member_id
        push_member_to_device(member, device, keypad=keypad, pin=pin, name=name, reason="retry")
        pushed += 1

    staff_states = FingerprintDeviceStaffSyncState.objects.filter(device=device).select_related(
        "staff", "staff__user"
    )
    pending_staff = [
        state.staff
        for state in staff_states
        if state.sync_status in (SYNC_PENDING, "") or state.templates_synced_at is None
    ]
    if reconcile:
        pending_staff = list(
            StaffProfile.objects.filter(user__is_active=True).select_related("user").distinct()
        )
    seen_staff: set = set()
    for staff in pending_staff:
        if staff.pk in seen_staff:
            continue
        seen_staff.add(staff.pk)
        needs_user = (
            staff.biometric_templates.exists() or staff_is_controller(staff, device) or reconcile
        )
        if not needs_user:
            continue
        try:
            keypad, pin = _staff_device_creds(staff)
        except Exception:  # noqa: BLE001
            keypad = device_user_id_for_profile(staff)
            pin = ensure_device_pin(staff)
        name = (staff.user.full_name or staff.short_id).strip() or staff.short_id
        push_staff_to_device(staff, device, keypad=keypad, pin=pin, name=name, reason="retry-staff")
        pushed += 1

    return {"retried": pushed, "reconcile": reconcile}


def apply_completed_job(job: BridgeDeviceJob) -> None:
    payload = job.payload if isinstance(job.payload, dict) else {}
    result = job.result if isinstance(job.result, dict) else {}
    bid = str(job.bridge_device_id or payload.get("device_id") or "").strip()
    device = device_by_bridge_id(bid)
    if device is None:
        return
    kind = job.kind
    subject_kind = str(payload.get("subject_kind") or "")
    subject_id = str(payload.get("subject_id") or "")
    actor = _actor_from_payload(payload)

    if kind == BridgeDeviceJob.KIND_PUSH_USER and subject_kind == "member" and subject_id:
        member = MemberProfile.objects.filter(member_id=subject_id).first()
        if member is None:
            return
        if job.status == BridgeDeviceJob.STATUS_SUCCEEDED:
            compatible = payload.get("algorithm_ok", True)
            pushed = int(result.get("templates_pushed") or 0)
            pending = int(result.get("templates_pending") or 0)
            if not compatible:
                mark_member_sync(
                    device,
                    member,
                    status=SYNC_REJECTED,
                    error=str(payload.get("reject_reason") or "Incompatible fingerprint version."),
                )
                _audit_sync(actor, "member", subject_id, device, SYNC_REJECTED, payload)
            elif pending and not pushed:
                mark_member_sync(
                    device,
                    member,
                    status=SYNC_REJECTED,
                    error="Destination did not store the fingerprint template.",
                )
                _audit_sync(actor, "member", subject_id, device, SYNC_REJECTED, payload)
            else:
                mark_member_sync(device, member, status=SYNC_ACCEPTED, error="", pin="1")
                _audit_sync(actor, "member", subject_id, device, SYNC_ACCEPTED, payload)
        else:
            mark_member_sync(
                device,
                member,
                status=SYNC_PENDING,
                error=job.error or "Push failed; will retry.",
            )
            _audit_sync(actor, "member", subject_id, device, SYNC_PENDING, payload)
        return

    if kind == BridgeDeviceJob.KIND_PUSH_USER and subject_kind == "staff" and subject_id:
        staff = StaffProfile.objects.filter(short_id=subject_id).first()
        if staff is None:
            return
        if job.status == BridgeDeviceJob.STATUS_SUCCEEDED:
            compatible = payload.get("algorithm_ok", True)
            if not compatible:
                mark_staff_sync(
                    device,
                    staff,
                    status=SYNC_REJECTED,
                    error=str(payload.get("reject_reason") or "Incompatible fingerprint version."),
                )
                _audit_sync(actor, "staff", subject_id, device, SYNC_REJECTED, payload)
            else:
                mark_staff_sync(device, staff, status=SYNC_ACCEPTED, error="")
                _audit_sync(actor, "staff", subject_id, device, SYNC_ACCEPTED, payload)
        else:
            mark_staff_sync(
                device,
                staff,
                status=SYNC_PENDING,
                error=job.error or "Push failed; will retry.",
            )
            _audit_sync(actor, "staff", subject_id, device, SYNC_PENDING, payload)


def member_sync_results(member: MemberProfile) -> list[dict]:
    if not member.biometric_templates.exists():
        return []
    rows = []
    for state in FingerprintDeviceSyncState.objects.filter(member=member).select_related("device"):
        device = state.device
        rows.append(
            {
                "device_id": device.bridge_device_id or str(device.id),
                "device_name": device.name,
                "status": state.sync_status or "",
                "error": state.last_error or "",
                "templates_synced_at": state.templates_synced_at,
                "fp_version": device.fp_version,
                "needs_enroll": state.sync_status == SYNC_REJECTED,
            }
        )
    return rows


def staff_sync_results(staff: StaffProfile) -> list[dict]:
    if not staff.biometric_templates.exists():
        return []
    rows = []
    for state in FingerprintDeviceStaffSyncState.objects.filter(staff=staff).select_related(
        "device"
    ):
        device = state.device
        rows.append(
            {
                "device_id": device.bridge_device_id or str(device.id),
                "device_name": device.name,
                "status": state.sync_status or "",
                "error": state.last_error or "",
                "templates_synced_at": state.templates_synced_at,
                "fp_version": device.fp_version,
                "needs_enroll": state.sync_status == SYNC_REJECTED,
            }
        )
    return rows


def _actor_from_payload(payload: dict):
    actor_id = str(payload.get("actor_id") or "").strip()
    if not actor_id:
        return None
    from accounts.models import User

    return User.objects.filter(pk=actor_id, role="admin").first()


def _audit_sync(
    actor, kind: str, subject_id: str, device: FingerprintDevice, status: str, extra
) -> None:
    if actor is None:
        return
    try:
        from operations.services import record

        record(
            actor,
            "device",
            "update",
            "adminActivityDeviceSyncOutcome",
            {
                "subjectKind": kind,
                "subjectId": subject_id,
                "deviceName": device.name,
                "deviceId": device.bridge_device_id,
                "status": status,
            },
        )
    except Exception:  # noqa: BLE001
        log.debug("device sync audit skipped", exc_info=True)


# Imported by jobs.record_heartbeat
retry_pending_device_sync = retry_pending_device_sync
