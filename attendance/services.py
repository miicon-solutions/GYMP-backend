from datetime import timedelta

from django.db import transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError

from accounts.models import StaffProfile
from accounts.seed_super import LEGACY_SEED_SHORT_IDS, SEED_SUPER_SHORT_ID
from attendance.models import CheckIn, CheckInPunch, StaffCheckIn, StaffCheckInPunch
from fitness.services import get_profile
from members.models import MemberProfile
from members.services import owned_profile
from operations.models import Holiday, WeekdayHours
from operations.services import DHAKA
from schedules.models import SplitPlannerCycle
from workouts.models import WorkoutSession, WorkoutSet

AUTO_SESSION_CAP_MINUTES = 120
PUNCH_DEBOUNCE_SECONDS = 8
MIN_CHECKOUT_MINUTES = 2


def _punch_device_id(data) -> str:
    return str(data.get("bridge_device_id") or "").strip()


def _attendance_role(data) -> str:
    return _device_meta(data)[1]


def _device_meta(data) -> tuple[str, str, str]:
    from biometrics.models import FingerprintDevice

    device_id = _punch_device_id(data)
    if not device_id:
        return "", FingerprintDevice.ROLE_BOTH, ""
    device = FingerprintDevice.objects.filter(bridge_device_id=device_id).first()
    if device is None:
        return device_id, FingerprintDevice.ROLE_BOTH, ""
    return (
        device_id,
        device.attendance_role or FingerprintDevice.ROLE_BOTH,
        device.name or "",
    )


def _member_punch_defaults(data, source: str) -> dict:
    device_id, role, _name = _device_meta(data)
    return {
        "source": source,
        "bridge_device_id": device_id,
        "attendance_role": role,
    }


def _device_lookup() -> dict:
    from biometrics.models import FingerprintDevice

    return {
        device.bridge_device_id: device
        for device in FingerprintDevice.objects.exclude(bridge_device_id="")
    }


def _fallback_punch_role(*, index: int, punched_at, checkin: CheckIn) -> str:
    if index == 0:
        return "check_in"
    if checkin.checked_out_at is not None and punched_at == checkin.checked_out_at:
        return "check_out"
    return "both"


def _session_punches(checkin: CheckIn, devices: dict) -> tuple[list, list[dict]]:
    punches = list(checkin.punches.all())
    if not punches:
        events = [
            {
                "punched_at": checkin.checked_in_at,
                "role": "check_in",
                "device_name": "",
            }
        ]
        times = [checkin.checked_in_at]
        last = checkin.last_punch_at
        if last and last != checkin.checked_in_at:
            times.append(last)
            events.append(
                {
                    "punched_at": last,
                    "role": (
                        "check_out"
                        if checkin.checked_out_at is not None and last == checkin.checked_out_at
                        else "both"
                    ),
                    "device_name": "",
                }
            )
        return times, events

    times = []
    events = []
    for index, punch in enumerate(punches):
        device = devices.get(punch.bridge_device_id)
        role = (punch.attendance_role or "").strip()
        if role not in {"check_in", "check_out", "both"}:
            role = (device.attendance_role if device is not None else "") or _fallback_punch_role(
                index=index, punched_at=punch.punched_at, checkin=checkin
            )
        times.append(punch.punched_at)
        events.append(
            {
                "punched_at": punch.punched_at,
                "role": role,
                "device_name": (device.name if device is not None else "") or "",
            }
        )
    return times, events


def _recent_same_device_punch(punches, *, at, device_id: str) -> bool:
    if not device_id:
        return False
    window_start = at - timedelta(seconds=PUNCH_DEBOUNCE_SECONDS)
    return punches.filter(
        bridge_device_id=device_id,
        punched_at__gte=window_start,
        punched_at__lte=at,
    ).exists()


def _punch_role(punch, devices: dict | None = None) -> str:
    role = (getattr(punch, "attendance_role", None) or "").strip()
    if role in {"check_in", "check_out", "both"}:
        return role
    device_id = (getattr(punch, "bridge_device_id", None) or "").strip()
    if device_id:
        lookup = devices if devices is not None else _device_lookup()
        device = lookup.get(device_id)
        if device is not None:
            return (device.attendance_role or "").strip()
    return ""


def _is_checkout_punch(punch, checkin: CheckIn, devices: dict | None = None) -> bool:
    if _punch_role(punch, devices) == "check_out":
        return True
    return checkin.checked_out_at is not None and punch.punched_at == checkin.checked_out_at


def _session_started_at(checkin: CheckIn):
    """Start of the current (or last closed) gym session on this visit day."""
    punches = list(checkin.punches.all())
    if not punches:
        return checkin.checked_in_at
    devices = _device_lookup()
    last_out_idx = None
    for index, punch in enumerate(punches):
        if _is_checkout_punch(punch, checkin, devices):
            last_out_idx = index
    if checkin.checked_out_at is None and last_out_idx is not None:
        window = punches[last_out_idx + 1 :]
    elif last_out_idx is not None:
        window = punches[:last_out_idx]
    else:
        window = punches
    if not window:
        return checkin.checked_in_at
    start = window[0].punched_at
    for punch in window:
        if _punch_role(punch, devices) == "check_in":
            start = punch.punched_at
    return start


def _heal_visit_after_later_checkin(checkin: CheckIn) -> None:
    """Reopen a closed visit when a later same-day check-in punch was stored."""
    if checkin.checked_out_at is None:
        return
    later = [punch for punch in checkin.punches.all() if punch.punched_at > checkin.checked_out_at]
    if not later:
        return
    devices = _device_lookup()
    if _punch_role(later[-1], devices) == "check_out":
        return
    checkin.checked_out_at = None
    checkin.auto_closed = False
    checkin.check_out_source = ""
    checkin.save(update_fields=["checked_out_at", "auto_closed", "check_out_source", "updated_at"])


def this_session_minutes(checkin: CheckIn, now=None) -> int:
    now = now or timezone.now()
    start = _session_started_at(checkin)
    end = checkin.checked_out_at or now
    return max(1, int((end - start).total_seconds() // 60))


def resolve_visit_duration(checkin: CheckIn, now=None) -> tuple[int, bool]:
    """Calculate visit duration in minutes and auto-end missed exit scans after 2 hours (120m)."""
    now = now or timezone.now()
    if checkin.checked_out_at is not None:
        if checkin.duration_minutes is not None:
            return int(checkin.duration_minutes), False
        mins = max(
            1, min(720, int((checkin.checked_out_at - checkin.checked_in_at).total_seconds() // 60))
        )
        checkin.duration_minutes = mins
        checkin.save(update_fields=["duration_minutes", "updated_at"])
        return mins, False

    start = _session_started_at(checkin)
    elapsed = max(0, int((now - start).total_seconds() // 60))
    closed_before = int(checkin.duration_minutes or 0)
    today_dhaka = now.astimezone(DHAKA).date()
    if elapsed >= AUTO_SESSION_CAP_MINUTES or checkin.check_in_date < today_dhaka:
        checkin.checked_out_at = start + timedelta(minutes=AUTO_SESSION_CAP_MINUTES)
        checkin.duration_minutes = closed_before + AUTO_SESSION_CAP_MINUTES
        checkin.auto_closed = True
        checkin.check_out_source = "auto_cap"
        checkin.save(
            update_fields=[
                "checked_out_at",
                "duration_minutes",
                "auto_closed",
                "check_out_source",
                "updated_at",
            ]
        )
        return int(checkin.duration_minutes), False

    return max(1, closed_before + max(1, elapsed) if closed_before else max(1, elapsed)), True


def count_members_inside(now=None) -> int:
    """Members whose visit is still an active session (checked in, not checked out)."""
    now = now or timezone.now()
    today_dhaka = now.astimezone(DHAKA).date()
    visits = CheckIn.objects.filter(
        Q(checked_out_at__isnull=True) | Q(check_in_date=today_dhaka)
    ).prefetch_related("punches")
    inside = 0
    for checkin in visits:
        _heal_visit_after_later_checkin(checkin)
        if checkin.checked_out_at is not None:
            continue
        _duration, is_active = resolve_visit_duration(checkin, now=now)
        if is_active:
            inside += 1
    return inside


def occupancy():
    return {"members_inside": count_members_inside()}


def _get_protected_day_info(
    day, closed_weekdays: set[int], holiday_names: dict, active_cycle, rest_indices: set[int]
):
    """Determine if a date is excused/protected (gym closed, holiday, or Routine Planner rest day)."""
    if day in holiday_names:
        h_name = holiday_names[day] or "Gym Holiday"
        return True, f"Gym closed ({h_name})", f"জিম বন্ধ ({h_name})"
    if day.isoweekday() in closed_weekdays:
        return True, "Gym weekly closed day", "জিমের সাপ্তাহিক বন্ধের দিন"
    if active_cycle and active_cycle.day_index_for(day) in rest_indices:
        return True, "Planned rest day (Routine Planner)", "পরিকল্পিত বিশ্রামের দিন (রুটিন প্ল্যানার)"
    return False, "", ""


def build_motivation_payload(user, member_profile: MemberProfile | None = None, now=None) -> dict:
    """Build Duolingo-style motivation avatar state, protected streak, and personal insights (Suggestion 1)."""
    now = now or timezone.now()
    today_dhaka = now.astimezone(DHAKA).date()
    mp = member_profile or getattr(user, "member_profile", None)
    fp = get_profile(user)

    closed_weekdays = set(
        WeekdayHours.objects.filter(is_open=False).values_list("weekday", flat=True)
    )
    if not WeekdayHours.objects.exists():
        closed_weekdays = {5}

    lookback_start = today_dhaka - timedelta(days=365)
    holiday_names = {
        h.date: h.name
        for h in Holiday.objects.filter(
            date__gte=lookback_start, date__lte=today_dhaka + timedelta(days=7)
        )
    }

    active_cycle = (
        SplitPlannerCycle.objects.filter(user=user, is_active=True).prefetch_related("days").first()
    )
    rest_indices = set()
    today_scheduled_label = ""
    if active_cycle:
        for d in active_cycle.days.all():
            if d.is_rest_day:
                rest_indices.add(d.day_index)
            if d.day_index == active_cycle.day_index_for(today_dhaka):
                today_scheduled_label = "Rest Day" if d.is_rest_day else (d.label or "Training")

    attended_dates = set()
    if mp:
        attended_dates.update(
            mp.check_ins.filter(check_in_date__gte=lookback_start).values_list(
                "check_in_date", flat=True
            )
        )
    workout_dates = {
        s.start_time.astimezone(DHAKA).date()
        for s in WorkoutSession.objects.filter(
            user=user, status="completed", start_time__date__gte=lookback_start
        ).only("start_time")
    }
    active_dates = attended_dates | workout_dates

    # Calculate current streak (walking backwards from today; protected days never break a streak!)
    current_streak = 0
    protected_rest_days = 0
    cursor = today_dhaka
    for _ in range(365):
        if cursor in active_dates:
            current_streak += 1
        elif cursor == today_dhaka:
            # Today is still ongoing; don't break yesterday's streak
            pass
        else:
            is_prot, _, _ = _get_protected_day_info(
                cursor, closed_weekdays, holiday_names, active_cycle, rest_indices
            )
            if is_prot:
                if current_streak > 0 or (today_dhaka - cursor).days <= 7:
                    protected_rest_days += 1
            else:
                break
        cursor -= timedelta(days=1)

    # Calculate longest streak over the past year using the same protected-day rules
    longest_streak = current_streak
    if active_dates:
        earliest = min(active_dates)
        run = 0
        d = earliest
        while d <= today_dhaka:
            if d in active_dates:
                run += 1
                longest_streak = max(longest_streak, run)
            else:
                is_prot, _, _ = _get_protected_day_info(
                    d, closed_weekdays, holiday_names, active_cycle, rest_indices
                )
                if not is_prot and d < today_dhaka:
                    run = 0
            d += timedelta(days=1)

    days_since_last = (today_dhaka - max(active_dates)).days if active_dates else None
    today_is_protected, prot_reason_en, prot_reason_bn = _get_protected_day_info(
        today_dhaka, closed_weekdays, holiday_names, active_cycle, rest_indices
    )

    week_start = today_dhaka - timedelta(days=today_dhaka.weekday())
    workouts_this_week = WorkoutSession.objects.filter(
        user=user, status="completed", start_time__date__gte=week_start
    ).count()
    prs_this_month = WorkoutSet.objects.filter(
        user=user,
        is_pr=True,
        performed_at__year=today_dhaka.year,
        performed_at__month=today_dhaka.month,
    ).count()

    trained_today = today_dhaka in active_dates
    first_name = (user.full_name or "").strip().split(" ")[0] or "Athlete"

    # Determine Avatar Mood & Headline
    if trained_today and (current_streak >= 3 or prs_this_month > 0):
        avatar_mood = "on_fire"
        headline = f"Unstoppable, {first_name}! {current_streak}-day active streak!"
        headline_bn = f"অপ্রতিরোধ্য, {first_name}! আপনার {current_streak} দিনের অ্যাক্টিভ স্ট্রিক চলছে!"
        subheadline = "You showed up today and kept your momentum burning bright."
        subheadline_bn = "আপনি আজ জিমে এসেছেন এবং আপনার ধারাবাহিকতা অক্ষুণ্ণ রেখেছেন।"
    elif trained_today:
        avatar_mood = "proud"
        headline = f"Great work showing up today, {first_name}!"
        headline_bn = f"আজ জিমে আসার জন্য দারুণ অভিনন্দন, {first_name}!"
        subheadline = f"Current streak: {current_streak} day{'s' if current_streak != 1 else ''}. Every session counts!"
        subheadline_bn = (
            f"বর্তমান স্ট্রিক: {current_streak} দিন। প্রতিটি সেশনই আপনাকে লক্ষ্যের কাছে নিয়ে যায়!"
        )
    elif today_is_protected:
        avatar_mood = "resting"
        headline = f"Streak Shield Active ({current_streak}-day streak safe!)"
        headline_bn = f"স্ট্রিক শিল্ড চালু আছে ({current_streak} দিনের স্ট্রিক সুরক্ষিত!)"
        subheadline = f"{prot_reason_en}. Rest and recovery never break your streak!"
        subheadline_bn = f"{prot_reason_bn}। পরিকল্পিত বিশ্রাম বা জিম বন্ধের দিনে আপনার স্ট্রিক ভাঙবে না!"
    elif days_since_last is not None and days_since_last >= 3 and current_streak == 0:
        avatar_mood = "missed_you"
        headline = f"We missed you at the gym, {first_name}!"
        headline_bn = f"জিমে আপনাকে মিস করছি, {first_name}!"
        subheadline = f"It's been {days_since_last} days since your last session. Even a 30-minute workout today restarts your streak!"
        subheadline_bn = f"আপনার শেষ সেশনের পর {days_since_last} দিন কেটে গেছে। আজ মাত্র ৩০ মিনিটের একটি ওয়ার্কআউট দিয়েই আবার নতুন স্ট্রিক শুরু করুন!"
    else:
        avatar_mood = "encouraging"
        headline = (
            f"Keep your {current_streak}-day streak alive today, {first_name}!"
            if current_streak > 0
            else f"Ready to kick off a new gym streak today, {first_name}?"
        )
        headline_bn = (
            f"আজ আপনার {current_streak} দিনের স্ট্রিক ধরে রাখুন, {first_name}!"
            if current_streak > 0
            else f"আজই কি নতুন জিম স্ট্রিক শুরু করতে প্রস্তুত, {first_name}?"
        )
        subheadline = (
            f"Today's plan: {today_scheduled_label}."
            if today_scheduled_label
            else "Check in at the scanner or log a workout to build your streak."
        )
        subheadline_bn = (
            f"আজকের রুটিন: {today_scheduled_label}।"
            if today_scheduled_label
            else "স্ট্রিক বাড়াতে জিমে চেক-ইন করুন অথবা একটি ওয়ার্কআউট লগ করুন।"
        )

    insights = [
        {
            "category": "streak",
            "title": f"{current_streak}-Day Streak (Best: {longest_streak})",
            "title_bn": f"{current_streak} দিনের স্ট্রিক (সর্বোচ্চ: {longest_streak})",
            "body": (
                f"Planned rest days and gym closed days automatically protect your streak ({protected_rest_days} rest/closed days bridged)."
            ),
            "body_bn": (
                f"রুটিন প্ল্যানারের বিশ্রামের দিন এবং জিম বন্ধের দিনগুলো আপনার স্ট্রিক সুরক্ষিত রাখে ({protected_rest_days}টি বিশ্রাম/বন্ধের দিন যুক্ত)।"
            ),
            "tone": "success" if current_streak > 0 else "info",
        },
        {
            "category": "workouts",
            "title": f"{workouts_this_week} Workouts This Week • {prs_this_month} PRs This Month",
            "title_bn": f"এই সপ্তাহে {workouts_this_week}টি ওয়ার্কআউট • এই মাসে {prs_this_month}টি নতুন রেকর্ড (PR)",
            "body": (
                "Amazing strength progression! Keep logging your sets and timed exercises."
                if workouts_this_week > 0
                else "Log your next workout session to track estimated calories and strength gains."
            ),
            "body_bn": (
                "দারুণ শক্তির অগ্রগতি! আপনার সেট এবং টাইমড ব্যায়ামগুলো নিয়মিত লগ করুন।"
                if workouts_this_week > 0
                else "ক্যালোরি ও শক্তির উন্নতি ট্র্যাক করতে আপনার পরবর্তী ওয়ার্কআউট লগ করুন।"
            ),
            "tone": "success" if workouts_this_week > 0 else "neutral",
        },
    ]
    if today_scheduled_label:
        insights.append(
            {
                "category": "routine",
                "title": f"Today's Routine: {today_scheduled_label}",
                "title_bn": f"আজকের রুটিন: {today_scheduled_label}",
                "body": (
                    "Today is a scheduled recovery day — rest up guilt-free without losing your streak!"
                    if today_is_protected
                    else f"Your Routine Planner has '{today_scheduled_label}' lined up for today."
                ),
                "body_bn": (
                    "আজ আপনার নির্ধারিত বিশ্রামের দিন — স্ট্রিক হারানোর চিন্তা ছাড়াই বিশ্রাম নিন!"
                    if today_is_protected
                    else f"আপনার রুটিন প্ল্যানারে আজ '{today_scheduled_label}' নির্ধারিত আছে।"
                ),
                "tone": "info",
            }
        )

    if fp.motivation_frequency == "minimal":
        insights = insights[:1]
    elif fp.motivation_frequency == "off" or not fp.motivation_notifications_enabled:
        insights = []

    return {
        "current_streak": current_streak,
        "longest_streak": longest_streak,
        "protected_rest_days": protected_rest_days,
        "days_since_last_activity": days_since_last,
        "today_is_protected": today_is_protected,
        "today_protection_reason": prot_reason_en,
        "today_protection_reason_bn": prot_reason_bn,
        "avatar_mood": avatar_mood,
        "avatar_name": "Coach Tiger",
        "headline": headline,
        "headline_bn": headline_bn,
        "subheadline": subheadline,
        "subheadline_bn": subheadline_bn,
        "notifications_enabled": fp.motivation_notifications_enabled,
        "notification_frequency": fp.motivation_frequency,
        "workouts_this_week": workouts_this_week,
        "prs_this_month": prs_this_month,
        "insights": insights,
    }


def month_attendance(user, year, month):
    return month_attendance_for_profile(owned_profile(user), year, month)


def admin_month_attendance(member: MemberProfile, year, month):
    return month_attendance_for_profile(member, year, month)


def month_attendance_for_profile(p: MemberProfile, year, month):
    user = p.user
    now = timezone.now()
    today_dhaka = now.astimezone(DHAKA).date()
    week_start = today_dhaka - timedelta(days=today_dhaka.weekday())
    devices = _device_lookup()

    month_checkins = list(
        p.check_ins.filter(check_in_date__year=year, check_in_date__month=month)
        .prefetch_related("punches")
        .order_by("check_in_date")
    )
    days = [c.check_in_date for c in month_checkins]
    sessions = []
    for c in month_checkins:
        _heal_visit_after_later_checkin(c)
        dur, is_active = resolve_visit_duration(c, now=now)
        punch_times, punch_events = _session_punches(c, devices)
        sessions.append(
            {
                "date": c.check_in_date,
                "checked_in_at": c.checked_in_at,
                "last_punch_at": c.last_punch_at or c.checked_in_at,
                "punches": punch_times,
                "punch_events": punch_events,
                "checked_out_at": c.checked_out_at,
                "duration_minutes": dur,
                "session_minutes": this_session_minutes(c, now=now),
                "auto_closed": c.auto_closed,
                "check_out_source": c.check_out_source,
                "is_active_session": is_active,
            }
        )

    # Calculate today's time spent and this week's total time spent (Suggestion 2)
    week_checkins = list(
        p.check_ins.filter(check_in_date__gte=week_start, check_in_date__lte=today_dhaka)
    )
    today_minutes = 0
    week_minutes = 0
    for c in week_checkins:
        dur, _ = resolve_visit_duration(c, now=now)
        week_minutes += dur
        if c.check_in_date == today_dhaka:
            today_minutes += dur

    closed = WeekdayHours.objects.filter(is_open=False).order_by("weekday").first()
    return {
        "year": year,
        "month": month,
        "attended_days": days,
        "visit_count": len(days),
        "closed_weekday": closed.weekday if closed else 5,
        "today_minutes": today_minutes,
        "week_minutes": week_minutes,
        "week_hours": round(week_minutes / 60.0, 2),
        "auto_cap_minutes": AUTO_SESSION_CAP_MINUTES,
        "sessions": sessions,
        "motivation": build_motivation_payload(user, member_profile=p, now=now),
    }


@transaction.atomic
def record_checkout(data):
    """Record-only exit scan. Exit is never blocked behind a scan or membership status (Suggestion 2)."""
    display_id = str(data.get("member_id") or "").strip()
    member = None
    if display_id.isdigit():
        from biometrics.pins import keypad_lookup_ids

        member = (
            MemberProfile.objects.select_for_update()
            .filter(device_keypad_id__in=keypad_lookup_ids(display_id))
            .first()
        )
    if member is None:
        member = get_object_or_404(MemberProfile.objects.select_for_update(), member_id=display_id)
    at = data.get("checked_out_at") or data.get("checked_in_at") or timezone.now()
    day = at.astimezone(DHAKA).date()
    source = data.get("source", "device")

    row = CheckIn.objects.filter(member=member, check_in_date=day).first()
    was_open = row is None or row.checked_out_at is None
    session_mins = 60
    if row:
        session_start = _session_started_at(row)
        close_at = max(at, row.checked_in_at)
        session_mins = min(max(1, int((close_at - session_start).total_seconds() // 60)), 480)
        row.checked_out_at = close_at
        if was_open:
            closed_before = int(row.duration_minutes or 0)
            # First close of the day stores this session; a later close adds the new session.
            row.duration_minutes = min(
                (closed_before + session_mins) if closed_before else session_mins, 480
            )
        row.auto_closed = False
        row.check_out_source = source
        update_fields = [
            "checked_out_at",
            "duration_minutes",
            "auto_closed",
            "check_out_source",
            "updated_at",
        ]
        prior = row.last_punch_at or row.checked_in_at
        if at >= prior:
            row.last_punch_at = at
            update_fields.append("last_punch_at")
        row.save(update_fields=update_fields)
    else:
        # Record-only exit when arrival scan was missed
        in_at = at - timedelta(minutes=60)
        row = CheckIn.objects.create(
            member=member,
            check_in_date=day,
            checked_in_at=in_at,
            last_punch_at=at,
            checked_out_at=at,
            source=source,
            check_out_source=source,
            duration_minutes=60,
            auto_closed=False,
        )

    CheckInPunch.objects.get_or_create(
        check_in=row,
        punched_at=at,
        defaults=_member_punch_defaults(data, source),
    )
    if was_open and source == "device":
        from notifications.services import notify_attendance_session_complete

        notify_attendance_session_complete(member.user, row, minutes=session_mins)
    punches = list(row.punches.order_by("punched_at").values_list("punched_at", flat=True))
    return {
        "member_uuid": str(member.user_id),
        "member_id": member.member_id,
        "day": row.check_in_date,
        "recorded": True,
        "checked_in_at": row.checked_in_at,
        "last_punch_at": row.last_punch_at or row.checked_in_at,
        "punches": punches,
        "checked_out_at": row.checked_out_at,
        "duration_minutes": row.duration_minutes,
        "exit_only_record": True,
        "subject": "member",
    }


@transaction.atomic
def record_staff_checkin(staff: StaffProfile, data) -> dict:
    if not staff.user.is_active:
        raise PermissionDenied("Inactive staff cannot check in.")
    at = data.get("checked_in_at") or timezone.now()
    day = at.astimezone(DHAKA).date()
    source = data.get("source", "device")
    role = _attendance_role(data)
    device_id = _punch_device_id(data)
    existing = StaffCheckIn.objects.filter(staff=staff, check_in_date=day).first()
    if existing and _recent_same_device_punch(existing.punches, at=at, device_id=device_id):
        return _staff_checkin_payload(staff, existing, recorded=False)
    if role == "check_out":
        if (
            existing
            and existing.checked_out_at is None
            and (at - existing.checked_in_at).total_seconds() < MIN_CHECKOUT_MINUTES * 60
        ):
            return _staff_checkin_payload(staff, existing, recorded=False)
        return record_staff_checkout(staff, data, at=at, day=day, source=source)
    row, created = StaffCheckIn.objects.get_or_create(
        staff=staff,
        check_in_date=day,
        defaults={
            "checked_in_at": at,
            "last_punch_at": at,
            "source": source,
        },
    )
    if not created:
        prior = row.last_punch_at or row.checked_in_at
        update_fields = ["updated_at"]
        if at >= prior:
            row.last_punch_at = at
            update_fields.append("last_punch_at")
        if row.checked_out_at is not None and at >= row.checked_out_at:
            row.checked_out_at = None
            update_fields.append("checked_out_at")
        if len(update_fields) > 1:
            row.save(update_fields=update_fields)
    _, punch_created = StaffCheckInPunch.objects.get_or_create(
        check_in=row,
        punched_at=at,
        defaults={"source": source, "bridge_device_id": _punch_device_id(data)},
    )
    # Single-use staff PIN: rotate after a password unlock so shared creds die.
    if punch_created and source == "device":
        from biometrics.pins import is_password_verify
        from biometrics.services import consume_staff_device_pin_after_password_unlock

        if is_password_verify(data.get("verify_method")):
            staff_id = staff.pk

            def _rotate() -> None:
                fresh = StaffProfile.objects.filter(pk=staff_id).first()
                if fresh is not None:
                    consume_staff_device_pin_after_password_unlock(fresh)

            transaction.on_commit(_rotate)
    punches = list(row.punches.order_by("punched_at").values_list("punched_at", flat=True))
    return {
        "member_uuid": str(staff.user_id),
        "member_id": staff.short_id,
        "day": row.check_in_date,
        "recorded": created,
        "checked_in_at": row.checked_in_at,
        "last_punch_at": row.last_punch_at or row.checked_in_at,
        "punches": punches,
        "checked_out_at": row.checked_out_at,
        "duration_minutes": row.duration_minutes,
        "subject": "staff",
    }


def _staff_checkin_payload(staff: StaffProfile, row: StaffCheckIn, *, recorded: bool) -> dict:
    punches = list(row.punches.order_by("punched_at").values_list("punched_at", flat=True))
    return {
        "member_uuid": str(staff.user_id),
        "member_id": staff.short_id,
        "day": row.check_in_date,
        "recorded": recorded,
        "checked_in_at": row.checked_in_at,
        "last_punch_at": row.last_punch_at or row.checked_in_at,
        "punches": punches,
        "checked_out_at": row.checked_out_at,
        "duration_minutes": row.duration_minutes,
        "subject": "staff",
    }


def record_staff_checkout(staff: StaffProfile, data, *, at, day, source: str) -> dict:
    row = StaffCheckIn.objects.filter(staff=staff, check_in_date=day).first()
    if row:
        row.checked_out_at = max(at, row.checked_in_at)
        raw_mins = max(1, int((row.checked_out_at - row.checked_in_at).total_seconds() // 60))
        row.duration_minutes = min(raw_mins, 480)
        row.last_punch_at = at
        row.save(
            update_fields=[
                "checked_out_at",
                "duration_minutes",
                "last_punch_at",
                "updated_at",
            ]
        )
    else:
        row = StaffCheckIn.objects.create(
            staff=staff,
            check_in_date=day,
            checked_in_at=at - timedelta(minutes=60),
            last_punch_at=at,
            checked_out_at=at,
            source=source,
            duration_minutes=60,
        )
    StaffCheckInPunch.objects.get_or_create(
        check_in=row,
        punched_at=at,
        defaults={"source": source, "bridge_device_id": _punch_device_id(data)},
    )
    return _staff_checkin_payload(staff, row, recorded=True)


@transaction.atomic
def record_checkin(data):
    if data.get("action") == "check_out" or data.get("checked_out_at"):
        return record_checkout(data)

    display_id = str(data["member_id"] or "").strip()
    # Legacy seed pins truncated by ZK PIN width 9 (S-ADM-7400 → S-ADM-740).
    if display_id in LEGACY_SEED_SHORT_IDS:
        display_id = SEED_SUPER_SHORT_ID

    # Digits-only keypad id (preferred) then legacy short_id / member_id.
    # Match zero-padded legacy keypad rows (0003) when the punch is "3".
    from biometrics.pins import keypad_lookup_ids

    staff = None
    if display_id.isdigit():
        staff = (
            StaffProfile.objects.select_related("user")
            .select_for_update()
            .filter(device_keypad_id__in=keypad_lookup_ids(display_id))
            .first()
        )
    if staff is None:
        staff = (
            StaffProfile.objects.select_related("user")
            .select_for_update()
            .filter(short_id=display_id)
            .first()
        )
    if staff is not None:
        return record_staff_checkin(staff, data)

    member = None
    if display_id.isdigit():
        member = (
            MemberProfile.objects.select_for_update()
            .filter(device_keypad_id__in=keypad_lookup_ids(display_id))
            .first()
        )
    if member is None:
        member = get_object_or_404(MemberProfile.objects.select_for_update(), member_id=display_id)
    at = data.get("checked_in_at") or timezone.now()
    day = at.astimezone(DHAKA).date()
    role = _attendance_role(data)
    if role != "check_out":
        if member.membership_status in {"incomplete", "none", "pending_payment"}:
            raise PermissionDenied("Membership payment is required before checking in.")
        if member.membership_status == "expired":
            raise PermissionDenied("Membership has expired. Renew before checking in.")
        # Status lag: still marked active but expires_on already passed (Dhaka calendar).
        if (
            member.membership_status == "active"
            and member.expires_on is not None
            and member.expires_on < day
        ):
            raise PermissionDenied("Membership has expired. Renew before checking in.")
    source = data.get("source", "device")
    device_id = _punch_device_id(data)
    existing = CheckIn.objects.filter(member=member, check_in_date=day).first()
    if existing and _recent_same_device_punch(existing.punches, at=at, device_id=device_id):
        return {
            "member_uuid": str(member.user_id),
            "member_id": member.member_id,
            "day": existing.check_in_date,
            "recorded": False,
            "checked_in_at": existing.checked_in_at,
            "last_punch_at": existing.last_punch_at or existing.checked_in_at,
            "punches": list(
                existing.punches.order_by("punched_at").values_list("punched_at", flat=True)
            ),
            "checked_out_at": existing.checked_out_at,
            "duration_minutes": existing.duration_minutes,
            "subject": "member",
        }
    if role == "check_out":
        session_start = _session_started_at(existing) if existing is not None else at
        if (
            existing
            and existing.checked_out_at is None
            and (at - session_start).total_seconds() < MIN_CHECKOUT_MINUTES * 60
        ):
            return {
                "member_uuid": str(member.user_id),
                "member_id": member.member_id,
                "day": existing.check_in_date,
                "recorded": False,
                "checked_in_at": existing.checked_in_at,
                "last_punch_at": existing.last_punch_at or existing.checked_in_at,
                "punches": list(
                    existing.punches.order_by("punched_at").values_list("punched_at", flat=True)
                ),
                "checked_out_at": existing.checked_out_at,
                "duration_minutes": existing.duration_minutes,
                "subject": "member",
            }
        checkout = dict(data)
        checkout["member_id"] = member.member_id
        checkout["checked_out_at"] = at
        return record_checkout(checkout)
    row, created = CheckIn.objects.get_or_create(
        member=member,
        check_in_date=day,
        defaults={
            "checked_in_at": at,
            "last_punch_at": at,
            "source": source,
        },
    )
    if not created:
        prior = row.last_punch_at or row.checked_in_at
        update_fields = ["updated_at"]
        if at >= prior:
            row.last_punch_at = at
            update_fields.append("last_punch_at")
        if row.checked_out_at is not None and at >= row.checked_out_at:
            # Same Dhaka day: a new check-in after checkout starts another session.
            row.checked_out_at = None
            row.auto_closed = False
            row.check_out_source = ""
            update_fields.extend(["checked_out_at", "auto_closed", "check_out_source"])
        if len(update_fields) > 1:
            row.save(update_fields=update_fields)
    _, punch_created = CheckInPunch.objects.get_or_create(
        check_in=row,
        punched_at=at,
        defaults=_member_punch_defaults(data, source),
    )
    # Single-use member PIN: rotate after a password unlock so shared creds die.
    if punch_created and source == "device":
        from biometrics.pins import is_password_verify
        from biometrics.services import consume_member_device_pin_after_password_unlock

        if is_password_verify(data.get("verify_method")):
            member_pk = member.pk

            def _rotate() -> None:
                fresh = MemberProfile.objects.filter(pk=member_pk).first()
                if fresh is not None:
                    consume_member_device_pin_after_password_unlock(fresh)

            transaction.on_commit(_rotate)
    punches = list(row.punches.order_by("punched_at").values_list("punched_at", flat=True))
    return {
        "member_uuid": str(member.user_id),
        "member_id": member.member_id,
        "day": row.check_in_date,
        "recorded": created,
        "checked_in_at": row.checked_in_at,
        "last_punch_at": row.last_punch_at or row.checked_in_at,
        "punches": punches,
        "checked_out_at": row.checked_out_at,
        "duration_minutes": row.duration_minutes,
        "subject": "member",
    }


@transaction.atomic
def member_adjust_session(user, data):
    """Allow a member to manually end their gym session or correct session duration if they forgot to scan on exit."""
    p = owned_profile(user)
    now = timezone.now()
    target_date = data.get("date") or now.astimezone(DHAKA).date()
    row = CheckIn.objects.select_for_update().filter(member=p, check_in_date=target_date).first()
    if not row:
        raise NotFound("No gym visit found for that date to adjust.")

    action = data.get("action", "adjust_duration")
    if action == "check_out" and "duration_minutes" not in data:
        out_at = data.get("checked_out_at") or now
        if out_at <= row.checked_in_at:
            out_at = row.checked_in_at + timedelta(minutes=60)
        mins = max(5, min(360, int((out_at - row.checked_in_at).total_seconds() // 60)))
        row.checked_out_at = row.checked_in_at + timedelta(minutes=mins)
        row.duration_minutes = mins
    else:
        mins = data.get("duration_minutes")
        if not mins:
            raise ValidationError(
                {"duration_minutes": "Specify the time spent in minutes (5–360)."}
            )
        row.duration_minutes = int(mins)
        row.checked_out_at = row.checked_in_at + timedelta(minutes=int(mins))

    row.auto_closed = False
    row.check_out_source = "manual"
    row.save(
        update_fields=[
            "checked_out_at",
            "duration_minutes",
            "auto_closed",
            "check_out_source",
            "updated_at",
        ]
    )
    return month_attendance(user, target_date.year, target_date.month)


def _rebuild_member_visit(visit: CheckIn) -> None:
    punches = list(visit.punches.order_by("punched_at"))
    if not punches:
        visit.delete()
        return
    visit.checked_in_at = punches[0].punched_at
    visit.last_punch_at = punches[-1].punched_at
    last = punches[-1]
    if _punch_role(last) == "check_out":
        visit.checked_out_at = last.punched_at
        visit.check_out_source = last.source or "device"
        visit.auto_closed = False
        visit.duration_minutes = max(
            1, int((visit.checked_out_at - _session_started_at(visit)).total_seconds() // 60)
        )
    else:
        visit.checked_out_at = None
        visit.check_out_source = ""
        visit.auto_closed = False
        visit.duration_minutes = None
    visit.save(
        update_fields=[
            "checked_in_at",
            "last_punch_at",
            "checked_out_at",
            "check_out_source",
            "auto_closed",
            "duration_minutes",
            "updated_at",
        ]
    )


def _rebuild_staff_visit(visit: StaffCheckIn) -> None:
    punches = list(visit.punches.order_by("punched_at"))
    if not punches:
        visit.delete()
        return
    visit.checked_in_at = punches[0].punched_at
    visit.last_punch_at = punches[-1].punched_at
    still_closed = visit.checked_out_at is not None and any(
        punch.punched_at == visit.checked_out_at for punch in punches
    )
    if still_closed:
        visit.duration_minutes = max(
            1, int((visit.checked_out_at - visit.checked_in_at).total_seconds() // 60)
        )
    else:
        visit.checked_out_at = None
        visit.duration_minutes = None
    visit.save(
        update_fields=[
            "checked_in_at",
            "last_punch_at",
            "checked_out_at",
            "duration_minutes",
            "updated_at",
        ]
    )


@transaction.atomic
def clear_device_attendance_logs(data) -> dict:
    """Drop server punches that came from one scanner after its device log is cleared."""
    device_id = str(data.get("bridge_device_id") or "").strip()
    if not device_id:
        raise ValidationError({"bridge_device_id": "Required."})

    member_punches = CheckInPunch.objects.filter(bridge_device_id=device_id)
    staff_punches = StaffCheckInPunch.objects.filter(bridge_device_id=device_id)
    member_visit_ids = list(member_punches.values_list("check_in_id", flat=True).distinct())
    staff_visit_ids = list(staff_punches.values_list("check_in_id", flat=True).distinct())
    deleted_member = member_punches.count()
    deleted_staff = staff_punches.count()
    member_punches.delete()
    staff_punches.delete()

    for visit in CheckIn.objects.filter(pk__in=member_visit_ids):
        _rebuild_member_visit(visit)
    for visit in StaffCheckIn.objects.filter(pk__in=staff_visit_ids):
        _rebuild_staff_visit(visit)

    return {
        "bridge_device_id": device_id,
        "deleted_member_punches": deleted_member,
        "deleted_staff_punches": deleted_staff,
    }
