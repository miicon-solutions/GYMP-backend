import json
import logging
import secrets
from datetime import UTC, timedelta
from urllib.parse import urljoin

from django.conf import settings
from django.core.files.base import ContentFile
from django.db import transaction
from django.db.models.functions import Coalesce
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied, Throttled, ValidationError

from accounts import providers
from accounts.crypto import normalize_phone
from accounts.models import Challenge, User
from accounts.services import (
    bind_apple,
    bind_google,
    check_proof,
    consume_challenge,
    ensure_new_phone,
    lock_key,
    member_data,
)
from core.api import BadGateway, Conflict, require_admin
from core.images import read_image
from members.models import MemberProfile
from operations.services import DHAKA, gym_status, record

log = logging.getLogger(__name__)

# App/API hard-delete allowlist only. Django /admin/ stays unrestricted.
ALLOWED_HARD_DELETE_PHONE = "+8801307482200"


def owned_profile(user):
    if not user or user.role != "member" or not user.is_active:
        raise PermissionDenied()
    return MemberProfile.objects.select_related("user", "plan").get(user=user)


def _has_unread_notifications(user) -> bool:
    from notifications.services import has_unread

    return has_unread(user)


def get_member(member_id):
    return get_object_or_404(
        MemberProfile.objects.select_related("user", "plan"), user_id=member_id
    )


def profile_data(user):
    p = owned_profile(user)
    fp = getattr(user, "fitness_profile", None)
    # Member app never sees keypad credentials — admin member detail does.
    return {
        **member_data(user),
        "emergency_name": p.emergency_name,
        "emergency_relationship": p.emergency_relationship,
        "emergency_phone_e164": p.emergency_phone_e164,
        "blood_group": p.blood_group,
        "height_cm": p.height_cm if p.height_cm is not None else (fp.height_cm if fp else None),
        "weight_kg": p.weight_kg if p.weight_kg is not None else (fp.weight_kg if fp else None),
        "age": p.age if p.age is not None else (fp.age if fp else None),
        "sex": p.sex or (fp.sex if fp else ""),
        "photo_url": urljoin(settings.PUBLIC_BASE_URL + "/", p.photo.url) if p.photo else None,
    }


def _admin_member_device_credentials(profile):
    """Ensure keypad + PIN for admin visibility; sync when newly provisioned."""
    from biometrics.pins import (
        DEVICE_PIN_LENGTH,
        decrypt_device_pin,
        ensure_device_keypad_id,
        ensure_device_pin,
    )

    keypad = (profile.device_keypad_id or "").strip()
    pin = ""
    # Enroll assigns keypad/PIN before capture. Hide them until a finger is stored.
    enrolled = profile.fingerprint_status == "ready" or profile.biometric_templates.exists()
    if not enrolled:
        return None, None
    previous_keypad = keypad
    existing_pin = decrypt_device_pin(profile)
    had_usable_pin = (
        bool(existing_pin)
        and existing_pin.isdigit()
        and len(existing_pin) == DEVICE_PIN_LENGTH
        and not existing_pin.startswith("0")
    )
    keypad = ensure_device_keypad_id(profile)
    pin = ensure_device_pin(profile)
    migrated = bool(previous_keypad and previous_keypad != keypad)
    if migrated or (pin and not had_usable_pin):
        from biometrics.services import (
            enqueue_owner_pin_sync,
            migrate_owner_keypad_on_device,
        )

        if migrated:
            migrate_owner_keypad_on_device(profile, previous=previous_keypad, keypad=keypad)
        else:
            enqueue_owner_pin_sync(profile)
    return keypad or None, pin or None


def plan_brief(profile):
    return (
        {
            "id": str(profile.plan_id),
            "catalog_id": profile.plan.catalog_id,
            "name": profile.plan.name,
        }
        if profile.plan_id and profile.membership_status in {"active", "expired"}
        else None
    )


def admin_member_data(p):
    last = p.payments.filter(status="paid").order_by("-paid_at").first()
    data = profile_data(p.user)
    keypad, pin = _admin_member_device_credentials(p)
    return {
        **data,
        "fingerprint_status": p.fingerprint_status,
        "plan": plan_brief(p),
        "expires_on": p.expires_on if p.membership_status in {"active", "expired"} else None,
        "last_paid_at": last.paid_at if last else None,
        # Admin-only scanner keypad access (hidden from member profile).
        "device_keypad_id": keypad,
        "device_pin": pin,
    }


@transaction.atomic
def save_profile(user, data, complete=False):
    owned_profile(user)
    user = User.objects.select_for_update().get(pk=user.pk)
    p = MemberProfile.objects.select_for_update().get(user=user)
    if complete and p.profile_complete:
        raise Conflict("Your profile is already complete.")
    if not complete and not p.profile_complete:
        raise ValidationError({"profile": "Complete your profile first."})
    if data["emergency_phone_e164"] == user.phone_e164:
        raise ValidationError(
            {"emergency_phone_e164": "Emergency phone cannot match your phone number."}
        )
    user.full_name = data["full_name"]
    user.save(update_fields=["full_name"])
    old_weight = p.weight_kg
    for key, value in data.items():
        if key != "full_name":
            setattr(p, key, value)
    p.profile_complete = True
    if p.membership_status == "incomplete":
        p.membership_status = "none"
    p.save()

    # Sync body data with FitnessProfile and auto-recalculate suggested targets (Suggestions 6 & 9)
    from fitness.models import AnthropometryLog, FitnessProfile
    from fitness.services import apply_suggested_targets_to_profile

    fp, _ = FitnessProfile.objects.get_or_create(user=user)
    body_changed = False
    for attr in ("height_cm", "weight_kg", "age", "sex"):
        val = getattr(p, attr, None)
        if val is not None and val != "" and getattr(fp, attr, None) != val:
            setattr(fp, attr, val)
            body_changed = True
    if body_changed:
        if not fp.has_custom_targets or (p.weight_kg is not None and p.weight_kg != old_weight):
            apply_suggested_targets_to_profile(user, fp, save=False)
        fp.save()
    if p.weight_kg is not None and p.weight_kg != old_weight:
        AnthropometryLog.objects.create(
            user=user,
            weight=p.weight_kg,
            weight_unit="kg",
            logged_at=timezone.now(),
        )
    return profile_data(user)


@transaction.atomic
def change_phone(user, proof):
    owned_profile(user)
    user = User.objects.select_for_update().get(pk=user.pk)
    claims = check_proof(user, proof, "changePhone")
    phone = normalize_phone(claims.get("phone_e164", ""))
    lock_key("phone:" + phone)
    ensure_new_phone(user, phone)
    user.phone_e164 = phone
    user.save(update_fields=["phone_e164"])
    return profile_data(user)


def link_google(user, raw):
    owned_profile(user)
    identity = providers.verify_google(raw)
    with transaction.atomic():
        user = User.objects.select_for_update().get(pk=user.pk)
        lock_key("google:" + identity["uid"])
        return bind_google(user, identity)


def link_apple(user, raw, full_name=""):
    owned_profile(user)
    identity = providers.verify_apple(raw)
    name = (full_name or identity.get("name") or "").strip()
    with transaction.atomic():
        user = User.objects.select_for_update().get(pk=user.pk)
        lock_key("apple:" + identity["uid"])
        return bind_apple(user, {**identity, "name": name})


def admin_link_phone(actor, profile, data):
    require_admin(actor)
    otp = consume_challenge(
        data["otp_session_id"], data["code"], ["adminLinkMemberPhone"], actor, profile.user
    )
    with transaction.atomic():
        user = User.objects.select_for_update().get(pk=profile.user_id)
        lock_key("phone:" + otp.phone_e164)
        ensure_new_phone(user, otp.phone_e164)
        previous = user.phone_e164
        user.phone_e164 = otp.phone_e164
        user.save(update_fields=["phone_e164"])
        record(
            actor,
            "member",
            "update",
            "adminActivityMemberPhoneLinked",
            {"memberId": profile.member_id, "fromPhone": previous, "toPhone": user.phone_e164},
        )
        return admin_member_data(get_member(user.pk))


@transaction.atomic
def set_fingerprint(actor, profile, status):
    require_admin(actor)
    profile = MemberProfile.objects.select_for_update().get(pk=profile.pk)
    previous = profile.fingerprint_status
    profile.fingerprint_status = status
    profile.save()
    record(
        actor,
        "member",
        "update",
        "adminActivityMemberFingerprintUpdated",
        {"memberId": profile.member_id, "status": status},
    )
    if status == "ready" and previous != "ready":
        from notifications.services import notify_fingerprint_ready

        notify_fingerprint_ready(profile.user)
    return admin_member_data(get_member(profile.user_id))


def _scrub_member_soft_refs(
    *,
    user_id,
    user_id_str: str,
    phone: str,
    display_ids: set[str],
    keypad_ids: set[str],
    keep_activity_ids: set,
) -> None:
    """Remove soft references that survive User CASCADE (scoped to one member)."""
    from biometrics.models import BridgeDeviceJob
    from notifications.models import StaffAnnouncement
    from operations.models import Activity

    if phone:
        Challenge.objects.filter(phone_e164=phone).delete()

    StaffAnnouncement.objects.filter(member_id=user_id).delete()

    tokens = {user_id_str, *display_ids, *keypad_ids}
    tokens.discard("")

    activity_ids = []
    for row in Activity.objects.exclude(pk__in=keep_activity_ids).iterator():
        params = row.summary_params if isinstance(row.summary_params, dict) else {}
        blob = json.dumps(params, default=str)
        if any(token in blob for token in tokens):
            activity_ids.append(row.pk)
    if activity_ids:
        Activity.objects.filter(pk__in=activity_ids).delete()

    job_ids = []
    for job in BridgeDeviceJob.objects.all().iterator():
        blob = json.dumps(
            {"payload": job.payload or {}, "result": job.result or {}},
            default=str,
        )
        if any(token in blob for token in tokens):
            job_ids.append(job.pk)
    if job_ids:
        BridgeDeviceJob.objects.filter(pk__in=job_ids).delete()


def hard_delete_member(actor, profile: MemberProfile) -> None:
    """Super-only app hard-delete for the allowlisted phone only.

    Revokes scanner access, scrubs soft refs, then cascades the User. Django
    admin delete is separate and unrestricted.
    """
    require_admin(actor, super_only=True)
    user = User.objects.select_related("member_profile").get(pk=profile.user_id)
    if user.role != "member":
        raise PermissionDenied()
    phone = user.phone_e164 or ""
    if phone != ALLOWED_HARD_DELETE_PHONE:
        raise PermissionDenied("This member cannot be deleted from the app.")

    profile = user.member_profile
    user_id = user.pk
    user_id_str = str(user_id)
    member_id = (profile.member_id or "").strip()
    keypad_id = (profile.device_keypad_id or "").strip()
    full_name = user.full_name or ""

    audit = record(
        actor,
        "member",
        "delete",
        "adminActivityMemberDeleted",
        {"name": full_name, "memberId": member_id, "phone": phone},
    )

    from biometrics.services import revoke_member_device_access

    revoke_result = revoke_member_device_access(profile, wait=True)
    if not revoke_result.get("revoked"):
        log.warning(
            "hard_delete revoke incomplete member=%s result=%s",
            member_id or user_id_str,
            revoke_result,
        )

    photo_name = profile.photo.name if profile.photo else ""
    photo_storage = profile.photo.storage if profile.photo else None

    with transaction.atomic():
        _scrub_member_soft_refs(
            user_id=user_id,
            user_id_str=user_id_str,
            phone=phone,
            display_ids={member_id} if member_id else set(),
            keypad_ids={keypad_id} if keypad_id else set(),
            keep_activity_ids={audit.pk},
        )
        User.objects.filter(pk=user_id, role="member").delete()

    if photo_name and photo_storage is not None:
        try:
            photo_storage.delete(photo_name)
        except Exception:  # noqa: BLE001
            log.warning("hard_delete photo cleanup failed name=%s", photo_name)


def recover_email(user):
    owned_profile(user)
    with transaction.atomic():
        p = MemberProfile.objects.select_for_update().get(user=user)
        if not user.email or not (user.firebase_uid or user.apple_uid):
            raise PermissionDenied("Link your Google or Apple account to use email recovery.")
        now = timezone.now()
        if p.recovery_sent_at and now < p.recovery_sent_at + timedelta(minutes=1):
            raise Throttled(wait=60)
        p.recovery_sent_at = now
        p.save()
    if not settings.EMAIL_DEV_BYPASS:
        raise BadGateway("We couldn't send the email. Try again.")
    return {"sent": True, "dev_bypass": True}


def upload_photo(user, file):
    owned_profile(user)
    raw, extension = read_image(file, "photo")
    p = MemberProfile.objects.get(user=user)
    new_name = p.photo.storage.save(secrets.token_hex(16) + "." + extension, ContentFile(raw))
    try:
        with transaction.atomic():
            p = MemberProfile.objects.select_for_update().get(user=user)
            old_name = p.photo.name
            p.photo.name = new_name
            p.save(update_fields=["photo"])
            if old_name:
                transaction.on_commit(lambda: p.photo.storage.delete(old_name), robust=True)
    except Exception:
        p.photo.storage.delete(new_name)
        raise
    return profile_data(User.objects.get(pk=user.pk))


@transaction.atomic
def delete_photo(user):
    owned_profile(user)
    p = MemberProfile.objects.select_for_update().get(user=user)
    old = p.photo.name
    p.photo = ""
    p.save(update_fields=["photo"])
    if old:
        transaction.on_commit(lambda: p.photo.storage.delete(old), robust=True)


def _membership_activated_on(profile):
    """Dhaka calendar date of first paid activation (or earliest paid payment)."""
    paid = profile.payments.filter(status="paid", paid_at__isnull=False)
    first = paid.filter(is_first_payment=True).order_by("paid_at").first()
    if first is None:
        first = paid.order_by("paid_at").first()
    if first is None or first.paid_at is None:
        return None
    return first.paid_at.astimezone(DHAKA).date()


def _members_inside(now):
    from attendance.services import count_members_inside

    return count_members_inside(now=now)


def dashboard(user):
    from payments.serializers import PaymentSerializer

    p = owned_profile(user)
    now = timezone.now()
    status = gym_status(now)
    last = (
        p.check_ins.annotate(punch_at=Coalesce("last_punch_at", "checked_in_at"))
        .order_by("-punch_at")
        .first()
    )
    local = now.astimezone(DHAKA)
    include = p.membership_status in {"active", "expired"}
    today_utc = now.astimezone(UTC).date()
    if include and p.expires_on:
        remaining = (p.expires_on - today_utc).days + 1 if p.expires_on >= today_utc else 0
        days_left = min(9999, max(0, remaining))
    else:
        days_left = None
    result = {
        "member_id": p.member_id,
        "full_name": user.full_name,
        "plan": plan_brief(p),
        "status": p.membership_status,
        "expires_on": p.expires_on if include else None,
        "activated_on": _membership_activated_on(p) if include else None,
        "days_left": days_left,
        "visits_this_month": p.check_ins.filter(
            check_in_date__year=local.year, check_in_date__month=local.month
        ).count(),
        "last_check_in_at": ((last.last_punch_at or last.checked_in_at) if last else None),
        "members_inside": _members_inside(now),
        "fingerprint_status": p.fingerprint_status,
        "payment_preview": PaymentSerializer(
            p.payments.order_by("-created_at")[:5], many=True
        ).data,
        "has_unread_notifications": _has_unread_notifications(user),
    }
    result.update({k: v for k, v in status.items() if k not in {"status", "today_weekday"}})
    result["gym_status"] = status["status"]
    return result
