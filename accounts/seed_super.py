"""Go-parity local/dev seed super admin (+8801700000000 / SADM-7400).

Browser operator console (local/dev): username ``gym-pm`` / password ``GYM-PM-7400``.

Device PIN width is commonly 9. Legacy ``S-ADM-7400`` (10 chars) truncates on ZK
enroll to ghost ``S-ADM-740``; use ``SADM-7400`` (9) as the canonical short id.
"""

from dataclasses import dataclass

from django.conf import settings
from django.core.management.base import CommandError
from django.db import transaction
from django.utils import timezone

from accounts.models import (
    AppleLinkSession,
    Challenge,
    GoogleLinkSession,
    RefreshSession,
    StaffProfile,
    User,
)
from accounts.services import begin_mfa
from members.models import MemberProfile

SEED_SUPER_PHONE = "+8801700000000"
SEED_SUPER_SHORT_ID = "SADM-7400"
# Pre-pin-width-fix ids still seen in local DBs / devices.
LEGACY_SEED_SHORT_IDS = frozenset({"S-ADM-7400", "S-ADM-740"})
SEED_SUPER_NAME = "Seed Super"
SEED_OPERATOR_USERNAME = "gym-pm"
SEED_OPERATOR_PASSWORD = "GYM-PM-7400"


@dataclass(frozen=True)
class SeedSuperResult:
    status: str  # created | reclaimed | refreshed | unchanged
    user: User
    setup_token: str | None = None


def _short_id_owner():
    return StaffProfile.objects.filter(short_id=SEED_SUPER_SHORT_ID).select_related("user").first()


def _assert_short_id_free_or_owned_by(user: User | None):
    owner = _short_id_owner()
    if owner and (user is None or owner.user_id != user.pk):
        raise CommandError(
            f"Short id {SEED_SUPER_SHORT_ID} belongs to another staff account; "
            "cannot ensure the seed super admin."
        )


def _member_has_history(profile: MemberProfile) -> bool:
    if profile.payments.exists() or profile.check_ins.exists():
        return True
    if hasattr(profile, "biometric_templates") and profile.biometric_templates.exists():
        return True
    if hasattr(profile, "device_sync_states") and profile.device_sync_states.exists():
        return True
    from payments.models import PaymentSession

    return PaymentSession.objects.filter(member=profile).exists()


def _clear_auth_rows(user: User):
    RefreshSession.objects.filter(user=user).delete()
    Challenge.objects.filter(actor=user).delete()
    Challenge.objects.filter(target=user).delete()
    Challenge.objects.filter(phone_e164=user.phone_e164).delete()
    if user.firebase_uid:
        GoogleLinkSession.objects.filter(firebase_uid=user.firebase_uid).delete()
    if user.apple_uid:
        AppleLinkSession.objects.filter(apple_uid=user.apple_uid).delete()


def _ensure_browser_access(user: User) -> None:
    """Grant fixed local operator console credentials (is_staff + known password)."""
    user.is_staff = True
    user.set_password(SEED_OPERATOR_PASSWORD)
    user.save()


def _refresh_setup_if_needed(user: User) -> SeedSuperResult:
    _ensure_browser_access(user)
    profile = user.staff_profile
    if profile.mfa_enrolled_at:
        return SeedSuperResult(status="unchanged", user=user)
    now = timezone.now()
    needs_refresh = (
        not profile.setup_token_hash
        or not profile.setup_expires_at
        or now >= profile.setup_expires_at
    )
    if not needs_refresh:
        return SeedSuperResult(status="unchanged", user=user)
    setup = begin_mfa(user)
    return SeedSuperResult(status="refreshed", user=user, setup_token=setup["setup_token"])


def _create_staff_profile(user: User) -> SeedSuperResult:
    _assert_short_id_free_or_owned_by(user)
    user.role = "admin"
    user.is_superuser = True
    user.is_active = True
    if not user.full_name:
        user.full_name = SEED_SUPER_NAME
    user.firebase_uid = None
    user.apple_uid = None
    _ensure_browser_access(user)
    StaffProfile.objects.create(user=user, short_id=SEED_SUPER_SHORT_ID)
    setup = begin_mfa(user)
    return SeedSuperResult(status="reclaimed", user=user, setup_token=setup["setup_token"])


@transaction.atomic
def ensure_seed_super_admin() -> SeedSuperResult:
    """Ensure the Go-era seed super admin exists. Local/dev only."""
    if settings.APP_ENV == "prod":
        raise CommandError("Seed super admin is disabled in production.")

    user = User.objects.select_for_update().filter(phone_e164=SEED_SUPER_PHONE).first()
    if user is None:
        _assert_short_id_free_or_owned_by(None)
        user = User.objects.create_user(
            SEED_SUPER_PHONE,
            SEED_OPERATOR_PASSWORD,
            full_name=SEED_SUPER_NAME,
            role="admin",
            is_superuser=True,
            is_staff=True,
        )
        StaffProfile.objects.create(user=user, short_id=SEED_SUPER_SHORT_ID)
        setup = begin_mfa(user)
        return SeedSuperResult(status="created", user=user, setup_token=setup["setup_token"])

    if user.role == "admin":
        if not StaffProfile.objects.filter(user=user).exists():
            return _create_staff_profile(user)
        profile = user.staff_profile
        if profile.short_id in LEGACY_SEED_SHORT_IDS:
            _assert_short_id_free_or_owned_by(user)
            profile.short_id = SEED_SUPER_SHORT_ID
            profile.save(update_fields=["short_id", "updated_at"])
        if profile.short_id == SEED_SUPER_SHORT_ID:
            if not user.is_superuser or not user.is_active:
                user.is_superuser = True
                user.is_active = True
                user.save(update_fields=["is_superuser", "is_active"])
            return _refresh_setup_if_needed(user)
        # Different short id: leave it; keep staff auth path working.
        if not user.is_active:
            user.is_active = True
            user.save(update_fields=["is_active"])
        return _refresh_setup_if_needed(user)

    if user.role != "member":
        raise CommandError(f"Unexpected role for seed phone: {user.role}")

    profile = MemberProfile.objects.filter(user=user).first()
    if profile is None:
        _clear_auth_rows(user)
        return _create_staff_profile(user)

    if _member_has_history(profile):
        raise CommandError(
            f"{SEED_SUPER_PHONE} is a member with payment/attendance history; "
            "reclaim it manually before running seed_dev."
        )
    _clear_auth_rows(user)
    profile.delete()
    return _create_staff_profile(user)
