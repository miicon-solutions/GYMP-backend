# Attendance

Member month calendar/session adjust and device check-in/out.

- **OpenAPI:** `/openapi/v1/attendance.yaml`
- **Auth:** Bearer member for calendar; `X-Device-Key` for internal device routes

### Sample — device check-in

```http
POST /api/v1/internal/attendance/check-in/
X-Device-Key: <ATTENDANCE_DEVICE_KEY>
Content-Type: application/json

{"member_id": "1", "source": "device", "bridge_device_id": "dev-f19"}
```

`member_id` is the punch id from the scanner. Resolution order:

1. Staff `device_keypad_id` (digits; also matches zero-padded legacy rows)
2. Member `device_keypad_id`
3. Staff `short_id` / member display `member_id` (`PF-####`)

A signup id `PFT-####` is not a scanner id. Check-in of an unpaid or incomplete member is refused.

Duplicate same Asia/Dhaka day returns `recorded: false` on a `both` or
`check_in` device after the visit is already open. `bridge_device_id` selects
the scanner role:

- `check_in`: first punch of the Dhaka day opens the visit; later punches on
  that device refresh last seen. A check-in after checkout on the same day
  reopens the visit and appears on the log
- `check_out`: closes the open visit; a missed arrival is stored as a
  record-only exit. Exit is not blocked by membership status
- `both`: first punch opens, later punches refresh last seen; visits auto-close
  after 120 minutes

A repeat punch on the same device within 8 seconds is ignored. A check-out
punch sooner than 2 minutes after check-in is ignored. Staff visits follow the
same role rules.

Member check-in is **403** when `membership_status` is `incomplete`, `none`,
`pending_payment`, or `expired` (also when still `active` but `expires_on` is
before the punch’s Dhaka date).

Member calendar: `GET /api/v1/member/attendance/?year=&month=`.
Staff view of the same month payload: `GET /api/v1/admin/members/{id}/attendance/?year=&month=`.

Gym occupancy (members currently inside): staff with `dashboard.view` call
`GET /api/v1/admin/attendance/occupancy/`. Members read the same count as
`members_inside` on `GET /api/v1/member/dashboard/`. A member counts when
their visit is still an active session: checked in, not checked out, after
the 120-minute / previous-Dhaka-day auto-cap. Staff punches are excluded.

### Sample — occupancy

```http
GET /api/v1/admin/attendance/occupancy/
Authorization: Bearer <staff_access_token>
```

```json
{ "members_inside": 12 }
```

Each session includes `punches` (timestamps) and `punch_events` (`punched_at`, `role`, `device_name`). Role is the scanner door role snapshotted at punch time.

A recorded member device check-out creates `attendance_session_complete` (push, no SMS) with duration and a short motivational line.

`POST /api/v1/internal/attendance/clear/` with `{ "bridge_device_id" }` deletes server punches from that scanner after the bridge clears the device log, then rebuilds or removes empty visit rows.
