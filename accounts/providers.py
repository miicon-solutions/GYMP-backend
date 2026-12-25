import json
import logging
from functools import lru_cache

import httpx
from django.conf import settings
from rest_framework.exceptions import AuthenticationFailed, NotFound

from core.api import BadGateway

logger = logging.getLogger(__name__)


def mirror_notify_member_ids() -> set[str]:
    if settings.PRODUCTION:
        return set()
    raw = (getattr(settings, "MIRROR_NOTIFY_MEMBER_ID", "") or "").strip()
    if not raw:
        return set()
    return {part.strip() for part in raw.split(",") if part.strip()}


def mirror_notify_member_id() -> str:
    ids = mirror_notify_member_ids()
    return next(iter(ids), "") if len(ids) == 1 else ",".join(sorted(ids))


def mirror_sms_allowed(phone: str) -> bool:
    member_ids = mirror_notify_member_ids()
    if not member_ids:
        return True
    from members.models import MemberProfile

    return MemberProfile.objects.filter(member_id__in=member_ids, user__phone_e164=phone).exists()


def mirror_push_allowed(user) -> bool:
    member_ids = mirror_notify_member_ids()
    if not member_ids:
        return True
    profile = getattr(user, "member_profile", None)
    return bool(profile and profile.member_id in member_ids)


def send_sms_message(phone, msg: str) -> None:
    if not mirror_sms_allowed(phone):
        logger.info("SMS skipped by mirror allowlist for …%s", str(phone)[-4:])
        return
    if not settings.SMS_NET_BD_API_KEY:
        raise BadGateway("Text message service is unavailable.")
    form = {
        "api_key": settings.SMS_NET_BD_API_KEY,
        "to": phone.lstrip("+"),
        "msg": msg,
    }
    if settings.SMS_NET_BD_SENDER_ID:
        form["sender_id"] = settings.SMS_NET_BD_SENDER_ID
    try:
        response = httpx.post("https://api.sms.net.bd/sendsms", data=form, timeout=10)
        response.raise_for_status()
        body = response.json()
        if body.get("error") != 0:
            raise ValueError
    except (httpx.HTTPError, ValueError, AttributeError) as exc:
        raise BadGateway("Text message service is unavailable.") from exc


def send_sms(phone, code, purpose="onboarding"):
    """OTP verification SMS only. Honors OTP_DEV_BYPASS; notification SMS must use send_sms_message."""
    if settings.OTP_DEV_BYPASS:
        return
    if purpose == "onboarding" and settings.APP_REVIEW_PHONE and phone == settings.APP_REVIEW_PHONE:
        return
    send_sms_message(
        phone,
        f"Your Pure Fitness verification code is {code}. Do not share this code.",
    )


def google_sign_in_enabled():
    return bool(settings.FIREBASE_CREDENTIALS_JSON or settings.FIREBASE_CREDENTIALS_FILE)


@lru_cache(maxsize=1)
def firebase_app():
    import firebase_admin
    from firebase_admin import credentials

    raw_json = settings.FIREBASE_CREDENTIALS_JSON
    if raw_json:
        try:
            cert = json.loads(raw_json)
        except json.JSONDecodeError as exc:
            raise RuntimeError("Firebase credentials JSON is invalid.") from exc
        if not isinstance(cert, dict):
            raise RuntimeError("Firebase credentials JSON must be an object.")
        return firebase_admin.initialize_app(credentials.Certificate(cert), name="gyma")
    path = settings.FIREBASE_CREDENTIALS_FILE
    if not path:
        raise RuntimeError("Firebase credentials are not configured.")
    return firebase_admin.initialize_app(credentials.Certificate(path), name="gyma")


def apple_sign_in_enabled():
    return google_sign_in_enabled()


def _verify_firebase_token(raw, *, provider, unavailable, failed, require_email):
    from firebase_admin import auth

    if not google_sign_in_enabled():
        raise NotFound(unavailable)
    try:
        result = auth.verify_id_token(raw, app=firebase_app(), check_revoked=True)
        email = result.get("email")
        if (
            result.get("firebase", {}).get("sign_in_provider") != provider
            or not result.get("uid")
            or (require_email and (not result.get("email_verified") or not email))
            or (email and not result.get("email_verified"))
        ):
            raise ValueError
        return result
    except (
        ValueError,
        auth.InvalidIdTokenError,
        auth.RevokedIdTokenError,
        auth.UserDisabledError,
    ) as exc:
        raise AuthenticationFailed(failed) from exc
    except Exception as exc:
        raise BadGateway(unavailable.replace("not available.", "unavailable. Try again.")) from exc


def verify_google(raw):
    return _verify_firebase_token(
        raw,
        provider="google.com",
        unavailable="Google sign-in is not available.",
        failed="Google sign-in failed. Try again.",
        require_email=True,
    )


def verify_apple(raw):
    return _verify_firebase_token(
        raw,
        provider="apple.com",
        unavailable="Apple sign-in is not available.",
        failed="Apple sign-in failed. Try again.",
        require_email=False,
    )
