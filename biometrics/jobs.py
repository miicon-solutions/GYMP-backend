"""Bridge device job queue: enqueue from admin APIs; claim/complete from LAN bridge."""

from __future__ import annotations

import logging
import time
from datetime import timedelta
from typing import Any

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from biometrics.models import BridgeDeviceJob, FingerprintDevice

log = logging.getLogger(__name__)

TERMINAL = frozenset(
    {
        BridgeDeviceJob.STATUS_SUCCEEDED,
        BridgeDeviceJob.STATUS_FAILED,
        BridgeDeviceJob.STATUS_EXPIRED,
    }
)


def heartbeat_stale_seconds() -> int:
    return max(15, int(getattr(settings, "BRIDGE_HEARTBEAT_STALE_SEC", 90) or 90))


def bridge_connected(*, device_id: str | None = None) -> bool:
    """True when a bridge worker heartbeated recently (scanner may still be offline)."""
    cutoff = timezone.now() - timedelta(seconds=heartbeat_stale_seconds())
    qs = FingerprintDevice.objects.filter(is_active=True, last_seen_at__gte=cutoff)
    if device_id:
        qs = qs.filter(bridge_device_id=str(device_id))
    return qs.exists()


def record_heartbeat(data: dict[str, Any]) -> FingerprintDevice:
    """Upsert FingerprintDevice reachability from the outbound bridge worker."""
    bridge_device_id = str(data.get("bridge_device_id") or "").strip()
    online = bool(data.get("online"))
    name = str(data.get("name") or "").strip()
    serial = str(data.get("serial") or "").strip()
    firmware = str(data.get("firmware") or "").strip()
    ip = str(data.get("ip") or "").strip()
    try:
        port = int(data.get("port") or 4370)
    except TypeError, ValueError:
        port = 4370
    try:
        user_count = int(data.get("user_count") or 0)
    except TypeError, ValueError:
        user_count = 0
    fp_version = _optional_positive_int(data.get("fp_version"))
    pin_width = _optional_positive_int(data.get("pin_width"))

    now = timezone.now()
    device: FingerprintDevice | None = None
    if bridge_device_id:
        device = FingerprintDevice.objects.filter(bridge_device_id=bridge_device_id).first()
    if device is None and serial:
        device = FingerprintDevice.objects.filter(serial=serial).exclude(serial="").first()
    if device is None and ip:
        device = FingerprintDevice.objects.filter(lan_ip=ip, port=port).first()

    created = device is None
    if device is None:
        lan = ip or (f"bridge-{(bridge_device_id or 'default')[:32]}")
        # Avoid unique collision on placeholder lan_ip/port.
        if FingerprintDevice.objects.filter(lan_ip=lan, port=port).exists():
            lan = f"{lan}-{now.strftime('%H%M%S')}"
        device = FingerprintDevice(
            name=name or f"Bridge device {(bridge_device_id or 'default')[:8]}",
            lan_ip=lan,
            port=port,
            bridge_device_id=bridge_device_id,
            is_active=True,
            attendance_role=_default_attendance_role(name=name, ip=ip),
        )

    was_online = bool(device.scanner_online) and not created
    rebound = bool(not created and ip and (device.lan_ip != ip or int(device.port or 0) != port))
    if name:
        device.name = name
    if serial:
        device.serial = serial
    if firmware:
        device.firmware = firmware
    if ip:
        conflict = (
            FingerprintDevice.objects.filter(lan_ip=ip, port=port).exclude(pk=device.pk).first()
        )
        if conflict is not None:
            conflict.lan_ip = f"replaced-{str(conflict.pk)[:8]}"
            conflict.is_active = False
            conflict.save(update_fields=["lan_ip", "is_active", "updated_at"])
        device.lan_ip = ip
    device.port = port
    device.user_count = max(0, user_count)
    device.scanner_online = online
    device.last_seen_at = now
    device.is_active = True
    if bridge_device_id:
        device.bridge_device_id = bridge_device_id
    if fp_version is not None:
        device.fp_version = fp_version
    if pin_width is not None:
        device.pin_width = pin_width
    if created and device.attendance_role == FingerprintDevice.ROLE_BOTH:
        device.attendance_role = _default_attendance_role(name=name, ip=ip)
    device.save()
    if online and (rebound or not was_online):
        from biometrics.fanout import retry_pending_device_sync

        retry_pending_device_sync(device, reconcile=rebound or created)
    return device


def _optional_positive_int(value) -> int | None:
    if value in (None, ""):
        return None
    try:
        number = int(value)
    except TypeError, ValueError:
        return None
    return number if number > 0 else None


def _default_attendance_role(*, name: str, ip: str) -> str:
    if ip == "192.168.0.201" or name == "F19":
        return FingerprintDevice.ROLE_CHECK_IN
    if ip == "192.168.0.202" or name == "SenseFace 2A":
        return FingerprintDevice.ROLE_CHECK_OUT
    return FingerprintDevice.ROLE_BOTH


def enqueue(
    kind: str,
    payload: dict[str, Any] | None = None,
    *,
    bridge_device_id: str | None = None,
    timeout: float = 70.0,
    idempotency_key: str = "",
) -> BridgeDeviceJob:
    now = timezone.now()
    expires = now + timedelta(seconds=max(5.0, float(timeout)))
    return BridgeDeviceJob.objects.create(
        kind=kind,
        status=BridgeDeviceJob.STATUS_PENDING,
        payload=payload or {},
        bridge_device_id=str(bridge_device_id or "").strip(),
        idempotency_key=(idempotency_key or "")[:120],
        expires_at=expires,
    )


def _expire_if_needed(job: BridgeDeviceJob) -> BridgeDeviceJob:
    if job.status in TERMINAL:
        return job
    if job.expires_at and job.expires_at <= timezone.now():
        BridgeDeviceJob.objects.filter(
            pk=job.pk,
            status__in=(BridgeDeviceJob.STATUS_PENDING, BridgeDeviceJob.STATUS_CLAIMED),
        ).update(
            status=BridgeDeviceJob.STATUS_EXPIRED,
            error=job.error or "Bridge job expired before completion.",
            completed_at=timezone.now(),
        )
        job.refresh_from_db()
    return job


def _job_failure(job: BridgeDeviceJob):
    from biometrics.bridge import BridgeJobFailed, BridgeUnavailable

    error = job.error or "Bridge job failed."
    if job.kind in (BridgeDeviceJob.KIND_ENROLL, BridgeDeviceJob.KIND_ENROLL_SESSION):
        return BridgeJobFailed(error)
    return BridgeUnavailable(error)


def enqueue_and_wait(
    kind: str,
    payload: dict[str, Any] | None = None,
    *,
    bridge_device_id: str | None = None,
    timeout: float = 70.0,
    poll_interval: float | None = None,
) -> dict[str, Any]:
    """Create a job and block until the bridge completes it (or timeout)."""
    from biometrics.bridge import BridgeUnavailable

    device_id = str(bridge_device_id or (payload or {}).get("device_id") or "").strip() or None
    if not bridge_connected(device_id=device_id):
        raise BridgeUnavailable(
            "Fingerprint device bridge is offline. Try again when the bridge is connected."
        )

    job = enqueue(
        kind,
        payload,
        bridge_device_id=device_id,
        timeout=timeout,
    )
    interval = poll_interval
    if interval is None:
        interval = float(getattr(settings, "BRIDGE_JOB_POLL_INTERVAL_SEC", 0.4) or 0.4)
    interval = max(0.1, interval)
    deadline = time.monotonic() + max(5.0, float(timeout))

    while time.monotonic() < deadline:
        job.refresh_from_db()
        job = _expire_if_needed(job)
        if job.status == BridgeDeviceJob.STATUS_SUCCEEDED:
            return job.result if isinstance(job.result, dict) else {"ok": True}
        if job.status == BridgeDeviceJob.STATUS_FAILED:
            # #region agent log
            try:
                import json as _json, time as _time
                with open("/Users/alif/Development/GitHub/project_gym/.cursor/debug-533a2f.log", "a", encoding="utf-8") as _fh:
                    _fh.write(_json.dumps({"sessionId": "533a2f", "runId": "pre", "hypothesisId": "C", "location": "jobs.py:enqueue_and_wait", "message": "bridge job failed", "data": {"job_id": str(job.id), "kind": job.kind, "error": job.error, "device_id": job.bridge_device_id, "status": job.status}, "timestamp": int(_time.time() * 1000)}) + "\n")
            except Exception:
                pass
            # #endregion
            raise _job_failure(job)
        if job.status == BridgeDeviceJob.STATUS_EXPIRED:
            raise BridgeUnavailable(
                job.error or "Fingerprint device bridge did not complete the request in time."
            )
        time.sleep(interval)

    job = _expire_if_needed(job)
    if job.status == BridgeDeviceJob.STATUS_SUCCEEDED:
        return job.result if isinstance(job.result, dict) else {"ok": True}
    if job.status == BridgeDeviceJob.STATUS_FAILED:
        raise _job_failure(job)

    BridgeDeviceJob.objects.filter(
        pk=job.pk,
        status__in=(BridgeDeviceJob.STATUS_PENDING, BridgeDeviceJob.STATUS_CLAIMED),
    ).update(
        status=BridgeDeviceJob.STATUS_EXPIRED,
        error="Fingerprint device bridge did not complete the request in time.",
        completed_at=timezone.now(),
    )
    raise BridgeUnavailable("Fingerprint device bridge did not complete the request in time.")


def _claim_once(*, bridge_device_id: str | None = None, limit: int = 1) -> list[BridgeDeviceJob]:
    """Single atomic claim attempt (no wait)."""
    now = timezone.now()
    BridgeDeviceJob.objects.filter(
        status__in=(BridgeDeviceJob.STATUS_PENDING, BridgeDeviceJob.STATUS_CLAIMED),
        expires_at__lte=now,
    ).update(
        status=BridgeDeviceJob.STATUS_EXPIRED,
        error="Bridge job expired before completion.",
        completed_at=now,
    )

    with transaction.atomic():
        qs = (
            BridgeDeviceJob.objects.select_for_update(skip_locked=True)
            .filter(status=BridgeDeviceJob.STATUS_PENDING)
            .order_by("created_at")
        )
        bid = str(bridge_device_id or "").strip()
        if bid:
            qs = qs.filter(bridge_device_id=bid)
        take = max(1, int(limit))
        # Interactive enroll must not wait behind vault reconcile reads.
        claimed = list(
            qs.filter(
                kind__in=(
                    BridgeDeviceJob.KIND_ENROLL,
                    BridgeDeviceJob.KIND_ENROLL_SESSION,
                )
            )[:take]
        )
        if not claimed:
            # Long-poll without a device id may return any job; the worker
            # executes it on the job's own bridge_device_id.
            claimed = list(qs[:take])

        out: list[BridgeDeviceJob] = []
        for job in claimed:
            job.status = BridgeDeviceJob.STATUS_CLAIMED
            job.claimed_at = now
            job.save(update_fields=["status", "claimed_at", "updated_at"])
            out.append(job)
        return out


def claim_next(
    *,
    bridge_device_id: str | None = None,
    limit: int = 1,
    wait_sec: float = 0.0,
) -> list[BridgeDeviceJob]:
    """Claim pending jobs; optionally long-poll until one appears."""
    wait_sec = max(0.0, min(25.0, float(wait_sec or 0)))
    deadline = time.monotonic() + wait_sec
    while True:
        claimed = _claim_once(bridge_device_id=bridge_device_id, limit=limit)
        if claimed or wait_sec <= 0 or time.monotonic() >= deadline:
            return claimed
        time.sleep(0.05)


def job_status(job_id) -> dict[str, Any]:
    try:
        job = BridgeDeviceJob.objects.get(pk=job_id)
    except BridgeDeviceJob.DoesNotExist as exc:
        from rest_framework.exceptions import NotFound

        raise NotFound("Bridge job not found.") from exc
    job = _expire_if_needed(job)
    return {
        "id": str(job.id),
        "kind": job.kind,
        "status": job.status,
        "error": job.error or "",
    }


def cancel_enroll_jobs(*, user_id: str, device_id: str | None = None) -> int:
    """Stop pending/claimed interactive enroll jobs for this keypad user."""
    user_id = (user_id or "").strip()
    if not user_id:
        return 0
    now = timezone.now()
    qs = BridgeDeviceJob.objects.filter(
        kind__in=(BridgeDeviceJob.KIND_ENROLL, BridgeDeviceJob.KIND_ENROLL_SESSION),
        status__in=(BridgeDeviceJob.STATUS_PENDING, BridgeDeviceJob.STATUS_CLAIMED),
        payload__user_id=user_id,
    )
    device_id = str(device_id or "").strip()
    if device_id:
        qs = qs.filter(bridge_device_id=device_id)
    return qs.update(
        status=BridgeDeviceJob.STATUS_FAILED,
        error="Enrollment cancelled.",
        completed_at=now,
        updated_at=now,
    )


def complete_job(
    job_id,
    *,
    status: str,
    result: dict[str, Any] | None = None,
    error: str = "",
) -> BridgeDeviceJob:
    try:
        job = BridgeDeviceJob.objects.get(pk=job_id)
    except BridgeDeviceJob.DoesNotExist as exc:
        from rest_framework.exceptions import NotFound

        raise NotFound("Bridge job not found.") from exc

    if job.status in TERMINAL:
        return job

    status = (status or "").strip().lower()
    if status not in (BridgeDeviceJob.STATUS_SUCCEEDED, BridgeDeviceJob.STATUS_FAILED):
        from rest_framework.exceptions import ValidationError

        raise ValidationError({"status": "Must be succeeded or failed."})

    job.status = status
    job.result = result if isinstance(result, dict) else {}
    job.error = (error or "")[:2000]
    job.completed_at = timezone.now()
    job.save(update_fields=["status", "result", "error", "completed_at", "updated_at"])
    try:
        from biometrics.fanout import apply_completed_job

        apply_completed_job(job)
    except Exception:  # noqa: BLE001
        log.exception("bridge job completion sync update failed job=%s", job.id)
    return job


def job_wire(job: BridgeDeviceJob) -> dict[str, Any]:
    return {
        "id": str(job.id),
        "kind": job.kind,
        "status": job.status,
        "payload": job.payload if isinstance(job.payload, dict) else {},
        "bridge_device_id": job.bridge_device_id or "",
        "expires_at": job.expires_at.isoformat() if job.expires_at else None,
        "created_at": job.created_at.isoformat() if job.created_at else None,
    }
