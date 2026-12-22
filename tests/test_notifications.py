from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone

from notifications.models import MemberDeviceToken, MemberNotification, StaffAnnouncement
from notifications.services import (
    CATALOG,
    create_notification,
    format_push,
    format_sms,
    has_unread,
    mark_all_read,
    mark_read,
    notify_membership_expiry_batch,
    notify_payment_received,
    register_device,
    send_fcm_for_notification,
    send_sms_for_notification,
)
from payments.models import Payment


@pytest.mark.django_db
def test_create_list_mark_read(client, member):
    create_notification(
        member,
        code="fingerprint_ready",
        push=False,
    )
    assert has_unread(member) is True

    client.force_authenticate(member)
    listed = client.get("/api/v1/member/notifications/")
    assert listed.status_code == 200
    assert len(listed.data) == 1
    assert listed.data[0]["code"] == "fingerprint_ready"
    assert listed.data[0]["is_unread"] is True

    dash = client.get("/api/v1/member/dashboard/")
    assert dash.data["has_unread_notifications"] is True

    nid = listed.data[0]["id"]
    read = client.post(f"/api/v1/member/notifications/{nid}/read/")
    assert read.status_code == 200
    assert read.data["is_unread"] is False
    assert has_unread(member) is False


@pytest.mark.django_db
def test_mark_all_read(client, member):
    create_notification(member, code="fingerprint_ready", push=False)
    create_notification(member, code="membership_expired", push=False)
    client.force_authenticate(member)
    result = client.post("/api/v1/member/notifications/read-all/")
    assert result.status_code == 200
    assert result.data["updated"] == 2
    assert has_unread(member) is False


@pytest.mark.django_db
def test_payment_received_dedupe(member, plan):
    payment = Payment.objects.create(
        member=member.member_profile,
        plan=plan,
        catalog_id=plan.catalog_id,
        channel="cash",
        kind="first_payment",
        is_first_payment=True,
        amount_taka=3000,
        paid_at=timezone.now(),
    )
    notify_payment_received(member, payment)
    notify_payment_received(member, payment)
    assert MemberNotification.objects.filter(user=member, code="payment_received").count() == 1
    assert MemberNotification.objects.filter(user=member, code="membership_activated").count() == 1


@pytest.mark.django_db
def test_cash_reject_notifies(client, member, staff, plan):
    from payments.models import CashPaymentRequest
    from payments.services import reject_cash_request

    profile = member.member_profile
    profile.membership_status = "pending_payment"
    profile.profile_complete = True
    profile.save()
    req = CashPaymentRequest.objects.create(
        member=profile,
        plan=plan,
        kind="first_payment",
        amount_taka=3000,
        pricing_snapshot={"amount_taka": 3000, "catalog_id": plan.catalog_id, "line_items": []},
        status="pending",
    )
    reject_cash_request(staff, req.pk)
    assert MemberNotification.objects.filter(user=member, code="cash_request_rejected").exists()


@pytest.mark.django_db
def test_cash_reject_queues_sms(member, staff, plan, django_capture_on_commit_callbacks, settings):
    from payments.models import CashPaymentRequest
    from payments.services import reject_cash_request

    settings.SMS_NET_BD_API_KEY = "test-key"
    profile = member.member_profile
    profile.membership_status = "pending_payment"
    profile.profile_complete = True
    profile.save()
    req = CashPaymentRequest.objects.create(
        member=profile,
        plan=plan,
        kind="first_payment",
        amount_taka=3000,
        pricing_snapshot={"amount_taka": 3000, "catalog_id": plan.catalog_id, "line_items": []},
        status="pending",
    )
    with patch("accounts.providers.send_sms_message") as send_sms:
        with patch("notifications.services.send_fcm_for_notification"):
            with django_capture_on_commit_callbacks(execute=True):
                reject_cash_request(staff, req.pk)
    send_sms.assert_called_once()
    assert "not approved" in send_sms.call_args.args[1]


@pytest.mark.django_db
def test_cash_request_pushes_staff(member, staff, plan, django_capture_on_commit_callbacks):
    from payments.services import create_cash_request

    profile = member.member_profile
    profile.membership_status = "none"
    profile.profile_complete = True
    profile.save()
    staff.preferred_language = "en"
    staff.save(update_fields=["preferred_language", "updated_at"])
    register_device(staff, "staff-fcm-token", "android", language="en")
    with patch(
        "notifications.services._send_fcm",
    ) as send_fcm:
        with django_capture_on_commit_callbacks(execute=True):
            create_cash_request(member, {"plan_id": plan.pk})
    send_fcm.assert_called()
    kwargs = send_fcm.call_args.kwargs
    assert kwargs["data"]["type"] == "cash_request"
    assert kwargs["data"]["member_id"] == str(member.pk)
    assert "Cash payment request" in kwargs["title"]
    assert MemberNotification.objects.filter(
        user=staff, code="cash_request", is_unread=True
    ).exists()


@pytest.mark.django_db
def test_cash_request_notify_only_permitted_staff(
    member, staff, plan, django_capture_on_commit_callbacks
):
    from accounts.models import StaffProfile, User
    from payments.services import create_cash_request

    limited = User.objects.create_user("+8801911111111", role="admin", full_name="No Cash")
    StaffProfile.objects.create(user=limited, short_id="S-NOCASH", permissions=["members.view"])
    register_device(staff, "staff-ok-token", "android")
    register_device(limited, "staff-deny-token", "android")

    profile = member.member_profile
    profile.membership_status = "none"
    profile.profile_complete = True
    profile.save()

    with patch("notifications.services._send_fcm") as send_fcm:
        with django_capture_on_commit_callbacks(execute=True):
            create_cash_request(member, {"plan_id": plan.pk})

    assert MemberNotification.objects.filter(user=staff, code="cash_request").exists()
    assert not MemberNotification.objects.filter(user=limited, code="cash_request").exists()
    tokens = {c.args[0] for c in send_fcm.call_args_list}
    assert "staff-ok-token" in tokens
    assert "staff-deny-token" not in tokens


@pytest.mark.django_db
def test_staff_can_list_notifications(client, staff):
    create_notification(
        staff,
        code="cash_request",
        title="Cash payment request",
        body="Member · ৳3000 · awaiting reception",
        push=False,
    )
    client.force_authenticate(staff)
    listed = client.get("/api/v1/member/notifications/")
    assert listed.status_code == 200
    assert len(listed.data) == 1
    assert listed.data[0]["code"] == "cash_request"


@pytest.mark.django_db
def test_cash_request_resolve_marks_staff_notif_read(member, staff, plan):
    from payments.models import CashPaymentRequest
    from payments.services import reject_cash_request

    profile = member.member_profile
    profile.membership_status = "pending_payment"
    profile.profile_complete = True
    profile.save()
    req = CashPaymentRequest.objects.create(
        member=profile,
        plan=plan,
        kind="first_payment",
        amount_taka=3000,
        pricing_snapshot={"amount_taka": 3000, "catalog_id": plan.catalog_id, "line_items": []},
        status="pending",
    )
    create_notification(
        staff,
        code="cash_request",
        title="Cash payment request",
        body="test",
        related_object_id=str(req.pk),
        body_params={"member_id": str(member.pk)},
        push=False,
    )
    reject_cash_request(staff, req.pk)
    notif = MemberNotification.objects.get(user=staff, code="cash_request")
    assert notif.is_unread is False
    profile.refresh_from_db()
    assert profile.membership_status == "none"


@pytest.mark.django_db
def test_cash_request_accept_notifies_actor_and_peer_staff(
    member, staff, plan, django_capture_on_commit_callbacks
):
    from accounts.models import StaffProfile, User
    from payments.services import accept_cash_request, create_cash_request

    peer = User.objects.create_user(
        "+8801911222333", role="admin", full_name="Peer Admin", is_superuser=True
    )
    StaffProfile.objects.create(user=peer, short_id="S-PEER")
    limited = User.objects.create_user("+8801911444555", role="admin", full_name="No Cash View")
    StaffProfile.objects.create(user=limited, short_id="S-LIMIT", permissions=["members.view"])

    profile = member.member_profile
    profile.membership_status = "none"
    profile.profile_complete = True
    profile.save()
    staff.full_name = "Acting Admin"
    staff.save(update_fields=["full_name", "updated_at"])

    with patch("notifications.services._send_fcm"):
        with django_capture_on_commit_callbacks(execute=True):
            req = create_cash_request(member, {"plan_id": plan.pk})
        with django_capture_on_commit_callbacks(execute=True):
            accept_cash_request(staff, req.pk)

    actor_row = MemberNotification.objects.get(
        user=staff, code="cash_request_accepted", related_object_id=str(req.pk)
    )
    peer_row = MemberNotification.objects.get(
        user=peer, code="cash_request_accepted", related_object_id=str(req.pk)
    )
    assert actor_row.body_params.get("self") is True
    assert actor_row.body_key == "notifCashRequestAcceptedSelfBody"
    assert peer_row.body_params.get("self") is False
    assert peer_row.body_params.get("adminName") == "Acting Admin"
    assert peer_row.body_key == "notifCashRequestAcceptedPeerBody"
    assert not MemberNotification.objects.filter(
        user=limited, code="cash_request_accepted"
    ).exists()


@pytest.mark.django_db
def test_cash_request_reject_staff_peer_keeps_member_reject(
    member, staff, plan, django_capture_on_commit_callbacks
):
    from accounts.models import StaffProfile, User
    from payments.services import create_cash_request, reject_cash_request

    peer = User.objects.create_user(
        "+8801911666777", role="admin", full_name="Peer Reject", is_superuser=True
    )
    StaffProfile.objects.create(user=peer, short_id="S-REJ")

    profile = member.member_profile
    profile.membership_status = "none"
    profile.profile_complete = True
    profile.save()

    with patch("notifications.services._send_fcm"):
        with patch("notifications.services.send_sms_for_notification"):
            with django_capture_on_commit_callbacks(execute=True):
                req = create_cash_request(member, {"plan_id": plan.pk})
            with django_capture_on_commit_callbacks(execute=True):
                reject_cash_request(staff, req.pk)

    assert MemberNotification.objects.filter(user=member, code="cash_request_rejected").exists()
    assert MemberNotification.objects.filter(
        user=staff, code="cash_request_staff_rejected", related_object_id=str(req.pk)
    ).exists()
    assert MemberNotification.objects.filter(
        user=peer, code="cash_request_staff_rejected", related_object_id=str(req.pk)
    ).exists()
    actor = MemberNotification.objects.get(user=staff, code="cash_request_staff_rejected")
    assert actor.body_params.get("self") is True


@pytest.mark.django_db
def test_backfill_cash_request_notifications_skips_existing(
    member, staff, plan, django_capture_on_commit_callbacks
):
    from django.core.management import call_command
    from io import StringIO

    from payments.services import create_cash_request

    profile = member.member_profile
    profile.membership_status = "none"
    profile.profile_complete = True
    profile.save()

    with patch("notifications.services._send_fcm"):
        with django_capture_on_commit_callbacks(execute=True):
            create_cash_request(member, {"plan_id": plan.pk})

    before = MemberNotification.objects.filter(code="cash_request").count()
    out = StringIO()
    call_command("backfill_cash_request_notifications", stdout=out)
    after = MemberNotification.objects.filter(code="cash_request").count()
    assert after == before
    assert "skipped_existing=1" in out.getvalue()


@pytest.mark.django_db
def test_music_request_pushes_staff(member, staff, monkeypatch, django_capture_on_commit_callbacks):
    from music.services import add_song_to_queue

    monkeypatch.setattr(
        "music.services.resolve_youtube_metadata",
        lambda vid: {
            "video_id": vid,
            "youtube_url": f"https://www.youtube.com/watch?v={vid}",
            "title": f"Track {vid}",
            "channel_title": "Gym Artist",
            "thumbnail_url": f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg",
            "duration_text": "3:30",
            "duration_seconds": 210,
            "age_restricted": False,
        },
    )
    register_device(staff, "staff-music-fcm", "android")
    with patch("notifications.services._send_fcm") as send_fcm:
        with django_capture_on_commit_callbacks(execute=True):
            result = add_song_to_queue(
                member,
                {"youtube_url": "https://www.youtube.com/watch?v=eVTXPUF4Oz4"},
            )
    assert result["item"]["status"] == "pending_approval"
    send_fcm.assert_called()
    kwargs = send_fcm.call_args.kwargs
    assert kwargs["data"]["type"] == "music_request"
    assert kwargs["data"]["music_queue_item_id"] == str(result["item"]["id"])
    assert "member_id" not in kwargs["data"]
    assert "New FloorCue request" in kwargs["title"]
    assert MemberNotification.objects.filter(
        user=staff, code="music_request", is_unread=True
    ).exists()


@pytest.mark.django_db
def test_music_request_notify_only_permitted_staff(
    member, staff, monkeypatch, django_capture_on_commit_callbacks
):
    from accounts.models import StaffProfile, User
    from music.services import add_song_to_queue

    limited = User.objects.create_user("+8801911112222", role="admin", full_name="No Music")
    StaffProfile.objects.create(user=limited, short_id="S-NOMUSIC", permissions=["members.view"])
    monkeypatch.setattr(
        "music.services.resolve_youtube_metadata",
        lambda vid: {
            "video_id": vid,
            "youtube_url": f"https://www.youtube.com/watch?v={vid}",
            "title": f"Track {vid}",
            "channel_title": "Gym Artist",
            "thumbnail_url": f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg",
            "duration_text": "3:30",
            "duration_seconds": 210,
            "age_restricted": False,
        },
    )
    register_device(staff, "staff-music-ok", "android")
    register_device(limited, "staff-music-deny", "android")
    with patch("notifications.services._send_fcm") as send_fcm:
        with django_capture_on_commit_callbacks(execute=True):
            add_song_to_queue(
                member,
                {"youtube_url": "https://www.youtube.com/watch?v=eVTXPUF4Oz4"},
            )
    assert MemberNotification.objects.filter(user=staff, code="music_request").exists()
    assert not MemberNotification.objects.filter(user=limited, code="music_request").exists()
    tokens = {c.args[0] for c in send_fcm.call_args_list}
    assert "staff-music-ok" in tokens
    assert "staff-music-deny" not in tokens


@pytest.mark.django_db
def test_music_request_no_staff_push_when_auto_queued(
    member, staff, monkeypatch, django_capture_on_commit_callbacks
):
    from music.services import add_song_to_queue, get_settings

    settings_obj = get_settings()
    settings_obj.require_approval = False
    settings_obj.save(update_fields=["require_approval", "updated_at"])
    monkeypatch.setattr(
        "music.services.resolve_youtube_metadata",
        lambda vid: {
            "video_id": vid,
            "youtube_url": f"https://www.youtube.com/watch?v={vid}",
            "title": f"Track {vid}",
            "channel_title": "Gym Artist",
            "thumbnail_url": f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg",
            "duration_text": "3:30",
            "duration_seconds": 210,
            "age_restricted": False,
        },
    )
    register_device(staff, "staff-music-auto", "android")
    with patch("notifications.services._send_fcm") as send_fcm:
        with django_capture_on_commit_callbacks(execute=True):
            result = add_song_to_queue(
                member,
                {"youtube_url": "https://www.youtube.com/watch?v=eVTXPUF4Oz4"},
            )
    assert result["item"]["status"] == "queued"
    send_fcm.assert_not_called()
    assert not MemberNotification.objects.filter(user=staff, code="music_request").exists()


@pytest.mark.django_db
def test_music_approve_notifies_member_and_marks_staff_read(
    member, staff, monkeypatch, django_capture_on_commit_callbacks
):
    from music.services import add_song_to_queue, approve_song_in_queue

    monkeypatch.setattr(
        "music.services.resolve_youtube_metadata",
        lambda vid: {
            "video_id": vid,
            "youtube_url": f"https://www.youtube.com/watch?v={vid}",
            "title": f"Track {vid}",
            "channel_title": "Gym Artist",
            "thumbnail_url": f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg",
            "duration_text": "3:30",
            "duration_seconds": 210,
            "age_restricted": False,
        },
    )
    register_device(member, "member-music-fcm", "android")
    with django_capture_on_commit_callbacks(execute=True):
        result = add_song_to_queue(
            member,
            {"youtube_url": "https://www.youtube.com/watch?v=eVTXPUF4Oz4"},
        )
    item_id = result["item"]["id"]
    staff_notif = MemberNotification.objects.get(user=staff, code="music_request")
    assert staff_notif.is_unread is True

    with patch("notifications.services._send_fcm") as send_fcm:
        with django_capture_on_commit_callbacks(execute=True):
            approve_song_in_queue(staff, item_id)
    staff_notif.refresh_from_db()
    assert staff_notif.is_unread is False
    member_notif = MemberNotification.objects.get(user=member, code="music_request_approved")
    assert member_notif.related_object_id == str(item_id)
    send_fcm.assert_called()
    member_push = next(
        c.kwargs
        for c in send_fcm.call_args_list
        if c.kwargs.get("data", {}).get("type") == "music_request_approved"
    )
    assert member_push["data"]["music_queue_item_id"] == str(item_id)
    assert "member_id" not in member_push["data"]
    staff_resolved = MemberNotification.objects.get(
        user=staff, code="music_request_staff_approved", related_object_id=str(item_id)
    )
    assert staff_resolved.body_params.get("self") is True


@pytest.mark.django_db
def test_music_approve_notifies_peer_staff(
    member, staff, monkeypatch, django_capture_on_commit_callbacks
):
    from accounts.models import StaffProfile, User
    from music.services import add_song_to_queue, approve_song_in_queue

    peer = User.objects.create_user(
        "+8801911888999", role="admin", full_name="Music Peer", is_superuser=True
    )
    StaffProfile.objects.create(user=peer, short_id="S-MUSPEER")
    limited = User.objects.create_user("+8801911000111", role="admin", full_name="No Music View")
    StaffProfile.objects.create(user=limited, short_id="S-NMV", permissions=["members.view"])
    monkeypatch.setattr(
        "music.services.resolve_youtube_metadata",
        lambda vid: {
            "video_id": vid,
            "youtube_url": f"https://www.youtube.com/watch?v={vid}",
            "title": f"Track {vid}",
            "channel_title": "Gym Artist",
            "thumbnail_url": f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg",
            "duration_text": "3:30",
            "duration_seconds": 210,
            "age_restricted": False,
        },
    )
    staff.full_name = "Approver Admin"
    staff.save(update_fields=["full_name", "updated_at"])
    with django_capture_on_commit_callbacks(execute=True):
        result = add_song_to_queue(
            member,
            {"youtube_url": "https://www.youtube.com/watch?v=eVTXPUF4Oz4"},
        )
    item_id = result["item"]["id"]
    with patch("notifications.services._send_fcm"):
        with django_capture_on_commit_callbacks(execute=True):
            approve_song_in_queue(staff, item_id)

    peer_row = MemberNotification.objects.get(
        user=peer, code="music_request_staff_approved", related_object_id=str(item_id)
    )
    assert peer_row.body_params.get("self") is False
    assert peer_row.body_params.get("adminName") == "Approver Admin"
    assert not MemberNotification.objects.filter(
        user=limited, code="music_request_staff_approved"
    ).exists()


@pytest.mark.django_db
def test_music_staff_reject_notifies_member(
    member, staff, monkeypatch, django_capture_on_commit_callbacks
):
    from music.services import add_song_to_queue, remove_song_from_queue

    monkeypatch.setattr(
        "music.services.resolve_youtube_metadata",
        lambda vid: {
            "video_id": vid,
            "youtube_url": f"https://www.youtube.com/watch?v={vid}",
            "title": f"Track {vid}",
            "channel_title": "Gym Artist",
            "thumbnail_url": f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg",
            "duration_text": "3:30",
            "duration_seconds": 210,
            "age_restricted": False,
        },
    )
    register_device(member, "member-music-rej", "android")
    with django_capture_on_commit_callbacks(execute=True):
        result = add_song_to_queue(
            member,
            {"youtube_url": "https://www.youtube.com/watch?v=eVTXPUF4Oz4"},
        )
    item_id = result["item"]["id"]
    with patch("notifications.services._send_fcm") as send_fcm:
        with django_capture_on_commit_callbacks(execute=True):
            remove_song_from_queue(staff, item_id)
    assert MemberNotification.objects.filter(user=member, code="music_request_rejected").exists()
    staff_notif = MemberNotification.objects.get(user=staff, code="music_request")
    assert staff_notif.is_unread is False
    member_push = next(
        c.kwargs
        for c in send_fcm.call_args_list
        if c.kwargs.get("data", {}).get("type") == "music_request_rejected"
    )
    assert member_push["data"]["type"] == "music_request_rejected"
    assert MemberNotification.objects.filter(
        user=staff, code="music_request_staff_rejected", related_object_id=str(item_id)
    ).exists()


@pytest.mark.django_db
def test_music_member_withdraw_marks_staff_read_without_member_push(
    member, staff, monkeypatch, django_capture_on_commit_callbacks
):
    from music.services import add_song_to_queue, remove_song_from_queue

    monkeypatch.setattr(
        "music.services.resolve_youtube_metadata",
        lambda vid: {
            "video_id": vid,
            "youtube_url": f"https://www.youtube.com/watch?v={vid}",
            "title": f"Track {vid}",
            "channel_title": "Gym Artist",
            "thumbnail_url": f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg",
            "duration_text": "3:30",
            "duration_seconds": 210,
            "age_restricted": False,
        },
    )
    register_device(member, "member-withdraw-fcm", "android")
    with django_capture_on_commit_callbacks(execute=True):
        result = add_song_to_queue(
            member,
            {"youtube_url": "https://www.youtube.com/watch?v=eVTXPUF4Oz4"},
        )
    item_id = result["item"]["id"]
    with patch("notifications.services._send_fcm") as send_fcm:
        with django_capture_on_commit_callbacks(execute=True):
            remove_song_from_queue(member, item_id)
    assert not MemberNotification.objects.filter(
        user=member, code="music_request_rejected"
    ).exists()
    staff_notif = MemberNotification.objects.get(user=staff, code="music_request")
    assert staff_notif.is_unread is False
    send_fcm.assert_not_called()


@pytest.mark.django_db
def test_staff_can_register_fcm_device(client, staff):
    client.force_authenticate(staff)
    reg = client.post(
        "/api/v1/member/devices/fcm/",
        {"token": "staff-tok", "platform": "ios"},
        format="json",
    )
    assert reg.status_code == 200
    assert MemberDeviceToken.objects.filter(user=staff, token="staff-tok").exists()


@pytest.mark.django_db
def test_fcm_register_unregister(client, member):
    client.force_authenticate(member)
    reg = client.post(
        "/api/v1/member/devices/fcm/",
        {"token": "tok-abc", "platform": "ios"},
        format="json",
    )
    assert reg.status_code == 200
    assert MemberDeviceToken.objects.filter(user=member, token="tok-abc").exists()

    deleted = client.delete(
        "/api/v1/member/devices/fcm/",
        {"token": "tok-abc"},
        format="json",
    )
    assert deleted.status_code == 200
    assert deleted.data["deleted"] == 1


@pytest.mark.django_db
def test_expiry_batch_idempotent(member, plan):
    profile = member.member_profile
    today = timezone.localdate()
    profile.membership_status = "active"
    profile.plan = plan
    profile.expires_on = today + timedelta(days=7)
    profile.save()

    first = notify_membership_expiry_batch(today=today)
    second = notify_membership_expiry_batch(today=today)
    assert first["expiring_7"] == 1
    assert second["expiring_7"] == 0
    assert MemberNotification.objects.filter(user=member, code="membership_expiring").count() == 1


@pytest.mark.django_db
def test_expiry_batch_7d_and_1d_push_sms_flags(
    member, other_member, plan, django_capture_on_commit_callbacks
):
    today = timezone.localdate()
    for user, days in ((member, 7), (other_member, 1)):
        profile = user.member_profile
        profile.membership_status = "active"
        profile.plan = plan
        profile.expires_on = today + timedelta(days=days)
        profile.push_enabled = True
        profile.sms_enabled = True
        profile.save()
        register_device(user, f"tok-expiring-{days}", "android")

    with patch("notifications.services.send_fcm_for_notification") as send_fcm:
        with patch("notifications.services.send_sms_for_notification") as send_sms:
            with django_capture_on_commit_callbacks(execute=True):
                result = notify_membership_expiry_batch(today=today)

    assert result["expiring_7"] == 1
    assert result["expiring_1"] == 1
    for user, days in ((member, 7), (other_member, 1)):
        notif = MemberNotification.objects.get(user=user, code="membership_expiring")
        assert notif.send_push is True
        assert notif.send_sms is True
        assert notif.dedupe_key == (f"expiring:{days}:{(today + timedelta(days=days)).isoformat()}")
        assert notif.body_params["days"] == days
    assert send_fcm.call_count == 2
    assert send_sms.call_count == 2


@pytest.mark.django_db
def test_expiry_batch_past_due_expired_push_and_revoke(
    member, plan, django_capture_on_commit_callbacks
):
    today = timezone.localdate()
    expired_on = today - timedelta(days=2)
    profile = member.member_profile
    profile.membership_status = "active"
    profile.plan = plan
    profile.expires_on = expired_on
    profile.push_enabled = True
    profile.save()
    register_device(member, "tok-expired", "android")

    with patch(
        "biometrics.services.revoke_member_device_access",
        return_value={"revoked": True, "queued": True, "job_id": "x"},
    ) as revoke:
        with patch("notifications.services.send_fcm_for_notification") as send_fcm:
            with patch("notifications.services.send_sms_for_notification"):
                with django_capture_on_commit_callbacks(execute=True):
                    result = notify_membership_expiry_batch(today=today)

    profile.refresh_from_db()
    assert profile.membership_status == "expired"
    assert result["expired"] == 1
    assert result["device_revoked"] == 1
    revoke.assert_called_once()
    notif = MemberNotification.objects.get(user=member, code="membership_expired")
    assert notif.send_push is True
    assert notif.send_sms is True
    assert notif.dedupe_key == f"expired:{expired_on.isoformat()}"
    send_fcm.assert_called_once_with(notif.pk)

    second = notify_membership_expiry_batch(today=today)
    assert second["expired"] == 0
    assert MemberNotification.objects.filter(user=member, code="membership_expired").count() == 1


@pytest.mark.django_db
def test_expiry_batch_already_expired_catchup_older_than_yesterday(
    member, plan, django_capture_on_commit_callbacks
):
    """Reconcile-first or multi-day lag: still create membership_expired once."""
    today = timezone.localdate()
    expired_on = today - timedelta(days=5)
    profile = member.member_profile
    profile.membership_status = "expired"
    profile.plan = plan
    profile.expires_on = expired_on
    profile.push_enabled = True
    profile.save()
    register_device(member, "tok-catchup", "android")

    with patch("notifications.services.send_fcm_for_notification") as send_fcm:
        with patch("notifications.services.send_sms_for_notification"):
            with django_capture_on_commit_callbacks(execute=True):
                first = notify_membership_expiry_batch(today=today)

    assert first["expired"] == 1
    assert first["device_revoked"] == 0
    notif = MemberNotification.objects.get(user=member, code="membership_expired")
    assert notif.dedupe_key == f"expired:{expired_on.isoformat()}"
    send_fcm.assert_called_once_with(notif.pk)

    second = notify_membership_expiry_batch(today=today)
    assert second["expired"] == 0


@pytest.mark.django_db
def test_admin_announcement_campaign_crud(client, member, staff, plan):
    profile = member.member_profile
    profile.membership_status = "active"
    profile.plan = plan
    profile.save()
    client.force_authenticate(staff)

    created = client.post(
        "/api/v1/admin/notifications/",
        {
            "scope": "active",
            "title": "Friday closed",
            "body": "Gym closed this Friday.",
            "send_push": False,
        },
        format="json",
    )
    assert created.status_code == 201
    assert created.data["created"] == 1
    assert created.data["recipient_count"] == 1
    assert created.data["push_requested"] is False
    campaign_id = created.data["id"]
    assert StaffAnnouncement.objects.filter(pk=campaign_id).exists()
    fanout = MemberNotification.objects.get(user=member, code="announcement")
    assert fanout.related_object_id == str(campaign_id)
    assert fanout.title == "Friday closed"

    listed = client.get("/api/v1/admin/notifications/")
    assert listed.status_code == 200
    assert listed.data["results"][0]["id"] == campaign_id

    patched = client.patch(
        f"/api/v1/admin/notifications/{campaign_id}/",
        {"title": "Saturday closed", "body": "Closed Sat."},
        format="json",
    )
    assert patched.status_code == 200
    assert patched.data["title"] == "Saturday closed"
    fanout.refresh_from_db()
    assert fanout.title == "Saturday closed"
    assert fanout.body == "Closed Sat."

    deleted = client.delete(f"/api/v1/admin/notifications/{campaign_id}/")
    assert deleted.status_code == 204
    assert not StaffAnnouncement.objects.filter(pk=campaign_id).exists()
    assert not MemberNotification.objects.filter(
        code="announcement", related_object_id=str(campaign_id)
    ).exists()


def _set_membership_status(user, status, plan=None):
    profile = user.member_profile
    profile.membership_status = status
    if plan is not None:
        profile.plan = plan
    profile.save()
    return profile


@pytest.mark.django_db
def test_admin_announcement_all_members_includes_non_active(
    client, member, other_member, staff, plan
):
    from accounts.services import new_member

    incomplete = new_member("+8801711111111")
    unpaid = new_member("+8801722222222")
    pending = new_member("+8801733333333")
    expired = new_member("+8801744444444")

    _set_membership_status(member, "active", plan)
    _set_membership_status(other_member, "active", plan)
    _set_membership_status(incomplete, "incomplete")
    _set_membership_status(unpaid, "none")
    _set_membership_status(pending, "pending_payment")
    _set_membership_status(expired, "expired", plan)

    client.force_authenticate(staff)
    created = client.post(
        "/api/v1/admin/notifications/",
        {
            "scope": "all",
            "title": "App update",
            "body": "Please update the app.",
            "send_push": False,
        },
        format="json",
    )
    assert created.status_code == 201
    assert created.data["scope"] == "all"
    assert created.data["member_id"] is None
    assert created.data["created"] == 6
    assert created.data["recipient_count"] == 6

    campaign_id = created.data["id"]
    recipients = set(
        MemberNotification.objects.filter(
            code="announcement", related_object_id=str(campaign_id)
        ).values_list("user_id", flat=True)
    )
    assert recipients == {
        member.pk,
        other_member.pk,
        incomplete.pk,
        unpaid.pk,
        pending.pk,
        expired.pk,
    }
    assert staff.pk not in recipients


@pytest.mark.django_db
def test_admin_announcement_active_skips_non_active(client, member, other_member, staff, plan):
    _set_membership_status(member, "active", plan)
    _set_membership_status(other_member, "expired", plan)

    client.force_authenticate(staff)
    created = client.post(
        "/api/v1/admin/notifications/",
        {
            "scope": "active",
            "title": "Holiday hours",
            "body": "Closed Friday.",
            "send_push": False,
        },
        format="json",
    )
    assert created.status_code == 201
    assert created.data["created"] == 1
    campaign_id = created.data["id"]
    assert MemberNotification.objects.filter(
        user=member, code="announcement", related_object_id=str(campaign_id)
    ).exists()
    assert not MemberNotification.objects.filter(user=other_member, code="announcement").exists()


@pytest.mark.django_db
def test_admin_announcement_rejects_invalid_scope(client, member, staff, plan):
    _set_membership_status(member, "active", plan)
    client.force_authenticate(staff)
    created = client.post(
        "/api/v1/admin/notifications/",
        {
            "scope": "everyone",
            "title": "Nope",
            "body": "Denied",
            "send_push": False,
        },
        format="json",
    )
    assert created.status_code == 400
    assert not StaffAnnouncement.objects.exists()


@pytest.mark.django_db
def test_admin_announcement_reports_no_device(client, member, staff, plan):
    profile = member.member_profile
    profile.membership_status = "active"
    profile.plan = plan
    profile.save()
    client.force_authenticate(staff)
    result = client.post(
        "/api/v1/admin/notifications/",
        {
            "scope": "member",
            "member_id": str(member.pk),
            "title": "Ping",
            "body": "Hello",
            "send_push": True,
        },
        format="json",
    )
    assert result.status_code == 201
    assert result.data["created"] == 1
    assert result.data["push_requested"] is True
    assert result.data["push_sent"] == 0
    assert result.data["push_skipped_no_device"] == 1


@pytest.mark.django_db
def test_admin_announcement_resend_push(client, member, staff, plan):
    profile = member.member_profile
    profile.membership_status = "active"
    profile.plan = plan
    profile.save()
    client.force_authenticate(staff)
    created = client.post(
        "/api/v1/admin/notifications/",
        {
            "scope": "member",
            "member_id": str(member.pk),
            "title": "Hi",
            "body": "Again",
            "send_push": False,
        },
        format="json",
    )
    campaign_id = created.data["id"]
    with patch(
        "notifications.services.send_fcm_for_notification",
        return_value={"sent": 1, "failed": 0, "skipped": None},
    ) as send:
        resend = client.post(f"/api/v1/admin/notifications/{campaign_id}/resend-push/")
    assert resend.status_code == 200
    assert resend.data["push_sent"] == 1
    send.assert_called_once()


@pytest.mark.django_db
def test_admin_announcement_permissions(client, member, staff, plan):
    profile = member.member_profile
    profile.membership_status = "active"
    profile.plan = plan
    profile.save()
    staff.staff_profile.permissions = ["notifications.view"]
    staff.staff_profile.save(update_fields=["permissions", "updated_at"])
    client.force_authenticate(staff)
    assert client.get("/api/v1/admin/notifications/").status_code == 200
    assert (
        client.post(
            "/api/v1/admin/notifications/",
            {
                "scope": "active",
                "title": "Nope",
                "body": "Denied",
                "send_push": False,
            },
            format="json",
        ).status_code
        == 403
    )


@pytest.mark.django_db
def test_mark_read_service(member):
    notif = create_notification(member, code="fingerprint_ready", push=False)
    mark_read(member, notif.pk)
    notif.refresh_from_db()
    assert notif.is_unread is False
    assert mark_all_read(member)["updated"] == 0


@pytest.mark.django_db
def test_register_device_moves_token(member, other_member):
    register_device(member, "shared-token", "android")
    register_device(other_member, "shared-token", "android")
    assert MemberDeviceToken.objects.filter(token="shared-token").count() == 1
    assert MemberDeviceToken.objects.get(token="shared-token").user_id == other_member.pk


def test_catalog_critical_sms_defaults():
    assert CATALOG["payment_received"][4] is True
    assert CATALOG["cash_request_rejected"][4] is True
    assert CATALOG["membership_expiring"][4] is True
    assert CATALOG["membership_expired"][4] is True
    assert CATALOG["fingerprint_ready"][4] is False
    assert CATALOG["membership_activated"][4] is False
    assert CATALOG["announcement"][4] is False
    assert CATALOG["music_request"][4] is False
    assert CATALOG["music_request_approved"][4] is False
    assert CATALOG["music_request_rejected"][4] is False
    assert CATALOG["music_request"][3] is True
    assert CATALOG["music_request_approved"][3] is True
    assert CATALOG["music_request_rejected"][3] is True
    assert CATALOG["cash_request_accepted"][3] is True
    assert CATALOG["cash_request_accepted"][4] is False
    assert CATALOG["cash_request_staff_rejected"][3] is True
    assert CATALOG["music_request_staff_approved"][3] is True
    assert CATALOG["music_request_staff_rejected"][3] is True


@pytest.mark.django_db
def test_create_notification_queues_sms_for_critical(member, django_capture_on_commit_callbacks):
    with patch("notifications.services.send_sms_for_notification") as send_sms:
        with patch("notifications.services.send_fcm_for_notification"):
            with django_capture_on_commit_callbacks(execute=True):
                notif = create_notification(
                    member,
                    code="payment_received",
                    body_params={"amount": 3000},
                    related_object_id="pay-1",
                    push=False,
                )
    assert notif is not None
    assert notif.send_sms is True
    send_sms.assert_called_once_with(notif.pk)


@pytest.mark.django_db
def test_create_notification_skips_sms_for_fingerprint(member, django_capture_on_commit_callbacks):
    with patch("notifications.services.send_sms_for_notification") as send_sms:
        with patch("notifications.services.send_fcm_for_notification"):
            with django_capture_on_commit_callbacks(execute=True):
                notif = create_notification(
                    member,
                    code="fingerprint_ready",
                    related_object_id="ready",
                    push=False,
                )
    assert notif is not None
    assert notif.send_sms is False
    send_sms.assert_not_called()


@pytest.mark.django_db
def test_format_sms_templates(member):
    payment = create_notification(
        member,
        code="payment_received",
        body_params={"amount": 3000},
        related_object_id="pay-sms",
        push=False,
        sms=False,
    )
    assert "৳3,000" in format_sms(payment)
    announce = create_notification(
        member,
        code="announcement",
        title="Closed",
        body="Friday off",
        related_object_id="camp-1",
        push=False,
        sms=False,
    )
    assert format_sms(announce) == "Closed: Friday off"


@pytest.mark.django_db
def test_format_push_never_returns_arb_keys(member):
    rejected = create_notification(
        member,
        code="cash_request_rejected",
        related_object_id="cash-push",
        push=False,
        sms=False,
    )
    title, body = format_push(rejected)
    assert title == "নগদ পেমেন্ট প্রত্যাখ্যান"
    assert "মেম্বারশিপ থেকে আবার চেষ্টা করুন" in body
    assert "notifCashRejected" not in title
    assert "notifCashRejected" not in body

    payment = create_notification(
        member,
        code="payment_received",
        body_params={"amount": 3000},
        related_object_id="pay-push",
        push=False,
        sms=False,
    )
    pay_title, pay_body = format_push(payment)
    assert pay_title == "পেমেন্ট গৃহীত"
    assert "৳৩,০০০" in pay_body
    assert "notifPaymentReceived" not in pay_title

    announce = create_notification(
        member,
        code="announcement",
        title="Closed",
        body="Friday off",
        related_object_id="camp-push",
        push=False,
        sms=False,
    )
    assert format_push(announce) == ("Closed", "Friday off")


@pytest.mark.django_db
def test_format_push_respects_preferred_language_and_comma_amount(member):
    from payments.services import format_taka_localized

    assert format_taka_localized(150000, "en") == "৳1,50,000"
    assert format_taka_localized(150000, "bn") == "৳১,৫০,০০০"

    member.preferred_language = "en"
    member.save(update_fields=["preferred_language", "updated_at"])
    payment = create_notification(
        member,
        code="payment_received",
        body_params={"amount": 150000},
        related_object_id="pay-en",
        push=False,
        sms=False,
    )
    title, body = format_push(payment)
    assert title == "Payment received"
    assert "৳1,50,000" in body

    member.preferred_language = "bn"
    member.save(update_fields=["preferred_language", "updated_at"])
    payment_bn = create_notification(
        member,
        code="payment_received",
        body_params={"amount": 150000},
        related_object_id="pay-bn",
        push=False,
        sms=False,
    )
    bn_title, bn_body = format_push(payment_bn)
    assert bn_title == "পেমেন্ট গৃহীত"
    assert "৳১,৫০,০০০" in bn_body


@pytest.mark.django_db
def test_fcm_register_persists_preferred_language(client, member):
    client.force_authenticate(member)
    response = client.post(
        "/api/v1/member/devices/fcm/",
        {"token": "tok-lang", "platform": "android", "language": "en"},
        format="json",
    )
    assert response.status_code == 200
    member.refresh_from_db()
    assert member.preferred_language == "en"


@pytest.mark.django_db
def test_send_fcm_uses_bangla_human_copy(member):
    register_device(member, "token-push-copy", "android")
    notif = create_notification(
        member,
        code="cash_request_rejected",
        related_object_id="cash-fcm",
        push=False,
        sms=False,
    )
    with patch("notifications.services._send_fcm") as send:
        result = send_fcm_for_notification(notif.pk)
    assert result["sent"] == 1
    send.assert_called_once()
    kwargs = send.call_args.kwargs
    assert kwargs["title"] == "নগদ পেমেন্ট প্রত্যাখ্যান"
    assert "notifCashRejectedTitle" not in kwargs["title"]
    assert "notifCashRejectedBody" not in kwargs["body"]
    assert kwargs["data"]["title_key"] == "notifCashRejectedTitle"
    assert kwargs["data"]["body_key"] == "notifCashRejectedBody"


@pytest.mark.django_db
def test_mirror_notify_allowlist_skips_other_users(settings, member, other_member, staff):
    settings.MIRROR_NOTIFY_MEMBER_ID = "PF-0005"
    member.member_profile.member_id = "PF-0005"
    member.member_profile.save(update_fields=["member_id"])
    register_device(member, "token-mirror-ok", "android")
    register_device(other_member, "token-mirror-other", "android")
    register_device(staff, "token-mirror-staff", "android")
    allowed = create_notification(
        member, code="cash_request_rejected", related_object_id="mirror-ok", push=False, sms=False
    )
    blocked_member = create_notification(
        other_member,
        code="cash_request_rejected",
        related_object_id="mirror-other",
        push=False,
        sms=False,
    )
    blocked_staff = create_notification(
        staff, code="cash_request", related_object_id="mirror-staff", push=False, sms=False
    )
    with patch("notifications.services._send_fcm") as send_fcm:
        assert send_fcm_for_notification(allowed.pk)["sent"] == 1
        assert send_fcm_for_notification(blocked_member.pk)["skipped"] == "mirror_allowlist"
        assert send_fcm_for_notification(blocked_staff.pk)["skipped"] == "mirror_allowlist"
        send_fcm.assert_called_once()
    settings.SMS_NET_BD_API_KEY = "test-key"
    with patch("accounts.providers.send_sms_message") as send_sms:
        assert send_sms_for_notification(allowed.pk)["sent"] == 1
        assert send_sms_for_notification(blocked_member.pk)["skipped"] == "mirror_allowlist"
        send_sms.assert_called_once()


@pytest.mark.django_db
def test_mirror_notify_allowlist_accepts_comma_separated_ids(settings, member, other_member):
    settings.MIRROR_NOTIFY_MEMBER_ID = "PF-0005,000000001"
    member.member_profile.member_id = "PF-0005"
    member.member_profile.save(update_fields=["member_id"])
    other_member.member_profile.member_id = "000000001"
    other_member.member_profile.save(update_fields=["member_id"])
    register_device(member, "token-mirror-ok", "android")
    register_device(other_member, "token-mirror-second", "android")
    first = create_notification(
        member, code="cash_request_rejected", related_object_id="mirror-ok", push=False, sms=False
    )
    second = create_notification(
        other_member,
        code="cash_request_rejected",
        related_object_id="mirror-second",
        push=False,
        sms=False,
    )
    with patch("notifications.services._send_fcm") as send_fcm:
        assert send_fcm_for_notification(first.pk)["sent"] == 1
        assert send_fcm_for_notification(second.pk)["sent"] == 1
        assert send_fcm.call_count == 2


@pytest.mark.django_db
def test_send_sms_for_notification_respects_opt_out(member):
    profile = member.member_profile
    profile.sms_enabled = False
    profile.save(update_fields=["sms_enabled", "updated_at"])
    notif = create_notification(
        member,
        code="cash_request_rejected",
        related_object_id="cash-1",
        push=False,
        sms=False,
    )
    with patch("accounts.providers.send_sms_message") as send:
        result = send_sms_for_notification(notif.pk)
    assert result["skipped"] == "sms_disabled"
    send.assert_not_called()


@pytest.mark.django_db
def test_admin_announcement_sms_default_off(client, member, staff, plan):
    profile = member.member_profile
    profile.membership_status = "active"
    profile.plan = plan
    profile.save()
    client.force_authenticate(staff)
    with patch("notifications.services.send_sms_for_notification") as send_sms:
        result = client.post(
            "/api/v1/admin/notifications/",
            {
                "scope": "member",
                "member_id": str(member.pk),
                "title": "Hi",
                "body": "No SMS",
                "send_push": False,
            },
            format="json",
        )
    assert result.status_code == 201
    assert result.data["sms_requested"] is False
    assert result.data["sms_sent"] == 0
    assert result.data["send_sms_requested"] is False
    send_sms.assert_not_called()
    fanout = MemberNotification.objects.get(user=member, code="announcement")
    assert fanout.send_sms is False


@pytest.mark.django_db
def test_admin_announcement_send_sms(client, member, staff, plan):
    profile = member.member_profile
    profile.membership_status = "active"
    profile.plan = plan
    profile.save()
    client.force_authenticate(staff)
    with patch(
        "notifications.services.send_sms_for_notification",
        return_value={"sent": 1, "failed": 0, "skipped": None},
    ) as send_sms:
        result = client.post(
            "/api/v1/admin/notifications/",
            {
                "scope": "member",
                "member_id": str(member.pk),
                "title": "Alert",
                "body": "Please renew",
                "send_push": False,
                "send_sms": True,
            },
            format="json",
        )
    assert result.status_code == 201
    assert result.data["sms_requested"] is True
    assert result.data["sms_sent"] == 1
    send_sms.assert_called_once()
    fanout = MemberNotification.objects.get(user=member, code="announcement")
    assert fanout.send_sms is True


@pytest.mark.django_db
def test_admin_announcement_resend_sms(client, member, staff, plan):
    profile = member.member_profile
    profile.membership_status = "active"
    profile.plan = plan
    profile.save()
    client.force_authenticate(staff)
    created = client.post(
        "/api/v1/admin/notifications/",
        {
            "scope": "member",
            "member_id": str(member.pk),
            "title": "Hi",
            "body": "Again",
            "send_push": False,
            "send_sms": False,
        },
        format="json",
    )
    campaign_id = created.data["id"]
    with patch(
        "notifications.services.send_sms_for_notification",
        return_value={"sent": 1, "failed": 0, "skipped": None},
    ) as send:
        resend = client.post(f"/api/v1/admin/notifications/{campaign_id}/resend-sms/")
    assert resend.status_code == 200
    assert resend.data["sms_sent"] == 1
    send.assert_called_once()
    fanout = MemberNotification.objects.get(code="announcement", related_object_id=str(campaign_id))
    assert fanout.send_sms is True


@pytest.mark.django_db
def test_ops_alerts_settings_super_only(client, staff, super_admin):
    client.force_authenticate(staff)
    denied = client.get("/api/v1/admin/ops-alerts/settings/")
    assert denied.status_code == 403

    client.force_authenticate(super_admin)
    ok = client.get("/api/v1/admin/ops-alerts/settings/")
    assert ok.status_code == 200
    assert ok.data["enrollment_live_enabled"] is True
    assert ok.data["daily_digest_enabled"] is True
    assert ok.data["recipients"] == []


@pytest.mark.django_db
def test_ops_alerts_settings_put_recipients(client, staff, super_admin):
    client.force_authenticate(super_admin)
    put = client.put(
        "/api/v1/admin/ops-alerts/settings/",
        {
            "enrollment_live_enabled": True,
            "daily_digest_enabled": False,
            "recipient_ids": [str(staff.pk), str(super_admin.pk)],
        },
        format="json",
    )
    assert put.status_code == 200
    assert put.data["daily_digest_enabled"] is False
    ids = {str(r["id"]) for r in put.data["recipients"]}
    assert ids == {str(staff.pk), str(super_admin.pk)}

    put2 = client.put(
        "/api/v1/admin/ops-alerts/settings/",
        {"recipient_ids": [str(staff.pk)]},
        format="json",
    )
    assert put2.status_code == 200
    assert [str(r["id"]) for r in put2.data["recipients"]] == [str(staff.pk)]


@pytest.mark.django_db
def test_notify_admin_enrollments_batch_fanout_and_dedupe(
    member, staff, plan, super_admin, django_capture_on_commit_callbacks
):
    from notifications.models import AdminOpsAlertRecipient, AdminOpsAlertSettings
    from notifications.services import notify_admin_enrollments_batch

    AdminOpsAlertSettings.load()
    AdminOpsAlertRecipient.objects.create(user=staff)
    AdminOpsAlertRecipient.objects.create(user=super_admin)

    payment = Payment.objects.create(
        member=member.member_profile,
        plan=plan,
        catalog_id=plan.catalog_id,
        channel="cash",
        kind="first_payment",
        is_first_payment=True,
        amount_taka=3000,
        paid_at=timezone.now(),
    )
    register_device(staff, "ops-staff-token", "android")

    with patch("notifications.services._send_fcm") as send_fcm:
        with django_capture_on_commit_callbacks(execute=True):
            first = notify_admin_enrollments_batch()
    assert first["sent"] == 2
    assert MemberNotification.objects.filter(code="admin_enrollment", user=staff).count() == 1
    assert MemberNotification.objects.filter(code="admin_enrollment", user=super_admin).count() == 1
    assert send_fcm.called
    assert send_fcm.call_args.kwargs["data"]["type"] == "admin_enrollment"
    assert send_fcm.call_args.kwargs["data"]["member_id"] == str(member.pk)

    second = notify_admin_enrollments_batch()
    assert second["sent"] == 0
    assert (
        MemberNotification.objects.filter(
            code="admin_enrollment", related_object_id=str(payment.pk)
        ).count()
        == 2
    )


@pytest.mark.django_db
def test_notify_admin_enrollments_respects_toggle(member, staff, plan):
    from notifications.models import AdminOpsAlertRecipient, AdminOpsAlertSettings
    from notifications.services import notify_admin_enrollments_batch

    settings_row = AdminOpsAlertSettings.load()
    settings_row.enrollment_live_enabled = False
    settings_row.save(update_fields=["enrollment_live_enabled", "updated_at"])
    AdminOpsAlertRecipient.objects.create(user=staff)
    Payment.objects.create(
        member=member.member_profile,
        plan=plan,
        catalog_id=plan.catalog_id,
        channel="cash",
        kind="first_payment",
        is_first_payment=True,
        amount_taka=2500,
        paid_at=timezone.now(),
    )
    result = notify_admin_enrollments_batch()
    assert result["skipped"] == "disabled"
    assert not MemberNotification.objects.filter(code="admin_enrollment").exists()


@pytest.mark.django_db
def test_notify_admin_daily_enrollments_digest_and_dedupe(member, staff, plan):
    from notifications.models import AdminOpsAlertRecipient, AdminOpsAlertSettings
    from notifications.services import notify_admin_daily_enrollments

    AdminOpsAlertSettings.load()
    AdminOpsAlertRecipient.objects.create(user=staff)
    Payment.objects.create(
        member=member.member_profile,
        plan=plan,
        catalog_id=plan.catalog_id,
        channel="cash",
        kind="first_payment",
        is_first_payment=True,
        amount_taka=3000,
        paid_at=timezone.now(),
    )
    day = timezone.localdate()
    first = notify_admin_daily_enrollments(for_date=day, tz_name="Asia/Dhaka")
    assert first["sent"] == 1
    assert first["count"] == 1
    assert first["amount"] == 3000
    assert first["timezone"] == "Asia/Dhaka"
    notif = MemberNotification.objects.get(user=staff, code="admin_daily_enrollments")
    assert notif.dedupe_key == f"Asia/Dhaka:{day.isoformat()}"
    assert notif.body_params["tz"] == "Dhaka"

    second = notify_admin_daily_enrollments(for_date=day, tz_name="Asia/Dhaka")
    assert second["sent"] == 0
    assert (
        MemberNotification.objects.filter(user=staff, code="admin_daily_enrollments").count() == 1
    )


@pytest.mark.django_db
def test_notify_admin_daily_enrollments_london_separate_dedupe(member, staff, plan):
    from notifications.models import AdminOpsAlertRecipient, AdminOpsAlertSettings
    from notifications.services import notify_admin_daily_enrollments

    AdminOpsAlertSettings.load()
    AdminOpsAlertRecipient.objects.create(user=staff)
    Payment.objects.create(
        member=member.member_profile,
        plan=plan,
        catalog_id=plan.catalog_id,
        channel="cash",
        kind="first_payment",
        is_first_payment=True,
        amount_taka=3000,
        paid_at=timezone.now(),
    )
    day = timezone.localdate()
    dhaka = notify_admin_daily_enrollments(for_date=day, tz_name="Asia/Dhaka")
    london = notify_admin_daily_enrollments(for_date=day, tz_name="Europe/London")
    assert dhaka["sent"] == 1
    assert london["sent"] == 1
    assert london["timezone"] == "Europe/London"
    keys = set(
        MemberNotification.objects.filter(user=staff, code="admin_daily_enrollments").values_list(
            "dedupe_key", flat=True
        )
    )
    assert keys == {
        f"Asia/Dhaka:{day.isoformat()}",
        f"Europe/London:{day.isoformat()}",
    }


@pytest.mark.django_db
def test_notify_admin_daily_enrollments_empty_day(staff):
    from notifications.models import AdminOpsAlertRecipient, AdminOpsAlertSettings
    from notifications.services import notify_admin_daily_enrollments

    AdminOpsAlertSettings.load()
    AdminOpsAlertRecipient.objects.create(user=staff)
    result = notify_admin_daily_enrollments(for_date=timezone.localdate(), tz_name="Europe/London")
    assert result["skipped"] == "empty"
    assert result["timezone"] == "Europe/London"
    assert not MemberNotification.objects.filter(code="admin_daily_enrollments").exists()


@pytest.mark.django_db
def test_staff_push_test_sends_to_own_devices(client, staff):
    staff.preferred_language = "en"
    staff.save(update_fields=["preferred_language", "updated_at"])
    register_device(staff, "staff-self-test-token", "android", language="en")
    client.force_authenticate(staff)
    with patch("notifications.services._send_fcm") as send_fcm:
        response = client.post("/api/v1/admin/notifications/test-push/", {}, format="json")
    assert response.status_code == 200
    assert response.data["push_sent"] == 1
    assert response.data["push_failed"] == 0
    assert response.data["push_skipped"] is None
    send_fcm.assert_called_once()
    kwargs = send_fcm.call_args.kwargs
    assert kwargs["data"]["type"] == "push_test"
    assert kwargs["data"]["code"] == "push_test"
    assert "member_id" not in kwargs["data"]
    assert kwargs["title"] == "Test notification"
    row = MemberNotification.objects.get(pk=response.data["notification_id"])
    assert row.user_id == staff.pk
    assert row.code == "push_test"
    assert row.send_push is True
    assert row.is_unread is True


@pytest.mark.django_db
def test_staff_push_test_member_forbidden(client, member):
    client.force_authenticate(member)
    response = client.post("/api/v1/admin/notifications/test-push/", {}, format="json")
    assert response.status_code == 403
    assert not MemberNotification.objects.filter(code="push_test").exists()


@pytest.mark.django_db
def test_staff_push_test_allowed_without_notifications_grant(client):
    from accounts.models import StaffProfile, User

    limited = User.objects.create_user("+8801912345001", role="admin", full_name="Desk")
    StaffProfile.objects.create(user=limited, short_id="S-PUSH", permissions=["members.view"])
    register_device(limited, "limited-self-test-token", "ios")
    client.force_authenticate(limited)
    with patch("notifications.services._send_fcm") as send_fcm:
        response = client.post("/api/v1/admin/notifications/test-push/", {}, format="json")
    assert response.status_code == 200
    assert response.data["push_sent"] == 1
    send_fcm.assert_called_once()


@pytest.mark.django_db
def test_staff_push_test_no_device(client, staff):
    client.force_authenticate(staff)
    with patch("notifications.services._send_fcm") as send_fcm:
        response = client.post("/api/v1/admin/notifications/test-push/", {}, format="json")
    assert response.status_code == 200
    assert response.data["push_sent"] == 0
    assert response.data["push_skipped"] == "no_device"
    send_fcm.assert_not_called()
    assert MemberNotification.objects.filter(user=staff, code="push_test").count() == 1


@pytest.mark.django_db
def test_staff_push_test_repeat_creates_second_row(client, staff):
    register_device(staff, "staff-self-test-repeat", "android")
    client.force_authenticate(staff)
    with patch("notifications.services._send_fcm"):
        first = client.post("/api/v1/admin/notifications/test-push/", {}, format="json")
        second = client.post("/api/v1/admin/notifications/test-push/", {}, format="json")
    assert first.status_code == 200
    assert second.status_code == 200
    assert first.data["notification_id"] != second.data["notification_id"]
    assert MemberNotification.objects.filter(user=staff, code="push_test").count() == 2


@pytest.mark.django_db
def test_staff_push_test_bypasses_mirror_allowlist(settings, client, staff):
    settings.MIRROR_NOTIFY_MEMBER_ID = "PF-0005"
    register_device(staff, "staff-mirror-self-test", "android")
    client.force_authenticate(staff)
    with patch("notifications.services._send_fcm") as send_fcm:
        response = client.post("/api/v1/admin/notifications/test-push/", {}, format="json")
    assert response.status_code == 200
    assert response.data["push_sent"] == 1
    assert response.data["push_skipped"] is None
    send_fcm.assert_called_once()
    blocked = create_notification(
        staff, code="cash_request", related_object_id="mirror-staff-ops", push=False, sms=False
    )
    with patch("notifications.services._send_fcm") as send_ops:
        assert send_fcm_for_notification(blocked.pk)["skipped"] == "mirror_allowlist"
        send_ops.assert_not_called()


@pytest.mark.django_db
def test_staff_push_test_unconfigured_firebase(settings, client, staff):
    settings.FIREBASE_CREDENTIALS_JSON = ""
    settings.FIREBASE_CREDENTIALS_FILE = ""
    register_device(staff, "staff-unconfigured-token", "android")
    client.force_authenticate(staff)
    response = client.post("/api/v1/admin/notifications/test-push/", {}, format="json")
    assert response.status_code == 200
    assert response.data["push_sent"] == 0
    assert response.data["push_skipped"] == "unconfigured"


@pytest.mark.django_db
def test_staff_push_test_throttled(client, staff):
    register_device(staff, "staff-self-test-throttle", "android")
    client.force_authenticate(staff)
    with patch("notifications.services._send_fcm"):
        for _ in range(5):
            ok = client.post("/api/v1/admin/notifications/test-push/", {}, format="json")
            assert ok.status_code == 200
        limited = client.post("/api/v1/admin/notifications/test-push/", {}, format="json")
    assert limited.status_code == 429
    assert MemberNotification.objects.filter(user=staff, code="push_test").count() == 5


@pytest.mark.django_db
def test_format_push_push_test_uses_preferred_language(staff):
    staff.preferred_language = "bn"
    staff.save(update_fields=["preferred_language", "updated_at"])
    notif = create_notification(staff, code="push_test", push=False, sms=False)
    title, body = format_push(notif)
    assert title == "টেস্ট নোটিফিকেশন"
    assert "পুশ" in body
