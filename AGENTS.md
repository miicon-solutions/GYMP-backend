# AGENTS.md

Instructions for AI coding agents working on **GYMP-backend** (Pure Fitness Django API).

You are a senior Django / DRF engineer. The checked-out project is the source of
truth. Implement features completely and verify them. Do not invent alternate
product flows that diverge from the Go-era architecture already ported here.

## Project profile

| Setting | Value |
|---|---|
| Project | GYMP-backend |
| Stack | Python 3.14, Django 5.2 LTS, DRF, PostgreSQL |
| HTTP | `:8080` (local compose / runserver) |
| Contract | `/api/v1/…` trailing slashes, snake_case |
| Docs | `/docs/` (Scalar primary), `/docs/swagger/` (legacy), `/openapi/v1.yaml`, `docs/features/` |

## First: understand this project

1. Read `README.md`, `pyproject.toml`, `config/settings.py`, `config/urls.py`.
2. Inspect `.env` / `.env.example` — never commit or print real secrets.
3. Follow existing apps: `accounts`, `members`, `plans`, `payments`, `operations`,
   `attendance`, `reporting`, `core` (+ `biometrics` when present).
4. Match the nearest feature’s serializers → services → URL `endpoint()` style.
5. Check the Git diff before editing; preserve unrelated user changes.

## Architecture contract

```text
config/           # settings, urls, wsgi
accounts|members|plans|payments|operations|attendance|reporting|biometrics/
  models.py
  serializers.py  # validate input/output
  services.py     # business logic + DB
  …views / urls via config/urls.py endpoint() helpers
core/             # shared API helpers, middleware, permissions
```

- Serializers validate; **services own business logic**; URL handlers enforce auth.
- Do not add Celery/Redis unless requested.
- Do not redesign OTP, SSLCommerz, cash receive, membership activation, or
  attendance check-in sequences. Path/field naming follows `docs/API_MIGRATION.md`
  only.

## Clients

| Client | Role |
|---|---|
| **GYMP-mobile** (Flutter) | Member app → this API |
| **GYMP-web** (Next.js) | Public site + **staff/admin UI** (to implement/maintain there — not Flutter admin web) |
| **zkteco-bridge** (Django, standalone) | LAN device + **control-center portal** only |

## Standalone run model

- This repo’s Docker Compose is **api-only**. It does **not** start Postgres or
  the ZKTeco bridge.
- `DATABASE_URL` points at **Postgres already running in Docker** (dedicated DB
  `gyma_django` — never the legacy Go database).
- From the API container use `host.docker.internal`; from host Python use
  `localhost` and the published Postgres port.
- **Local prod-data mirror:** keep Django on localhost `gyma_django`. Dump
  production with `PROD_DATABASE_URL` via `make dump-prod` (custom-format
  `pg_dump`, read-only). `make restore-prod` / `make run-mirror` recreate the
  local DB from `data/dumps/pure_fitness.dump`, then migrate. Skip `seed_dev`
  after a restore. Never point `DATABASE_URL` at production. Mirror restore
  requires the same production `TOTP_ENCRYPTION_KEY` / `BIOMETRIC_ENCRYPTION_KEY`.
  `MIRROR_NOTIFY_MEMBER_ID` (local only) limits SMS/FCM to those comma-separated `member_id` values.
- Hardware control is **outbound-only**: the LAN `zkteco-bridge` dials this API
  (`API_BASE_URL` + `ATTENDANCE_DEVICE_KEY`) for heartbeat, device jobs, vault
  export, and attendance push. **`ZKTECO_BRIDGE_URL` is not required** (deprecated).
  Empty/no recent heartbeat = full product except hardware enroll/sync. Health
  must not call the bridge.
- Start bridge separately: sibling `zkteco-bridge/` `docker compose up` on the
  gym LAN (same network as the scanner).

## Auth and providers

- Members: phone OTP (sms.net.bd), or Firebase Google / Apple when `FIREBASE_CREDENTIALS_JSON` or `FIREBASE_CREDENTIALS_FILE` is set (otherwise Google and Apple sign-in are hidden); Bearer HS256 access JWT +
  opaque refresh rotation.
- Staff: TOTP MFA; browser operator console uses Django sessions when provisioned
  and allows CRUD on registered models (secrets stay off forms).
- **Local/dev seed super (Go parity):** `seed_dev` ensures
  `+8801700000000` / `SADM-7400` (`role=admin`, `is_superuser`, MFA unenrolled +
  one-time setup token printed). Browser `/admin/` login:
  `gym-pm` / `GYM-PM-7400` (`is_staff`). `resolve-phone` → `kind: staff`; member
  OTP → 409. Reclaims that phone if it was OTP-onboarded as a bare member. Local
  Compose runs `seed_dev` after migrate. **Production:** no fixed seed — use
  `bootstrap_admin --phone …` only (repeat for each additional super admin;
  first free short id is `SADM-7400`, later ones are `ADM-…`). An existing
  super can also create or promote others with `is_super: true` on
  `/api/v1/admin/staff/`. The last active super cannot be deactivated,
  demoted, or deleted. Super admin phones cannot be changed through that API.
- **Staff feature permissions:** `StaffProfile.permissions` is a list of
  `feature.action` codes (`accounts/staff_permissions.py`). Every
  `is_superuser` always has the full catalog. Non-super staff
  need an explicit grant; empty list → no admin feature APIs. Staff identity
  mutations (create/update/delete/activate/MFA enroll) stay **SuperOnly**.
  Unlock/refresh `staff.permissions` returns effective grants. Catalog:
  `GET /api/v1/admin/staff/permissions/catalog/`.
  `notifications` actions: `view`, `create`, `update`, `delete` (announcement
  campaigns under `/api/v1/admin/notifications/`; resend-push uses `create`).
  `cash_requests` actions: `view` (inbox + FCM for new cash requests; list
  pending), `update` (accept / reject).
- **Notifications / FCM / SMS:** member **and** staff feed + device tokens
  (`GET/POST …/member/notifications/`, `POST/DELETE …/member/devices/fcm/`)
  + staff self-test push (`POST /api/v1/admin/notifications/test-push/`,
  `AdminOnly`, `code=push_test` to the caller’s own devices; bypasses local
  `MIRROR_NOTIFY_MEMBER_ID` for that send only; 5/min throttle)
  + staff announcement campaigns — see `docs/features/notifications.md` and
  `/openapi/v1/notifications.yaml`. `StaffAnnouncement` fans out
  `MemberNotification` rows (`code=announcement`, `related_object_id=campaign`).
  Create `scope`: `member` (one `member_id`), `active` (`membership_status=active`),
  or `all` (every member account, any membership status).
  Channels: in-app always; optional FCM (`send_push`, default on for
  campaigns); optional SMS (`send_sms`, default **off** for campaigns;
  `POST …/resend-sms/`). Critical system codes also SMS by catalog:
  `payment_received`, `cash_request_rejected`, `membership_expiring`,
  `membership_expired` (not `fingerprint_ready` / `membership_activated`).
  Cash request create notifies staff with `cash_requests.view`
  (`notify_staff_cash_request`: inbox `code=cash_request` + FCM). Accept /
  reject / cancel marks those staff rows read. Accept / reject also fan out
  peer staff rows (`cash_request_accepted` / `cash_request_staff_rejected`:
  actor gets “You accepted/rejected…”, peers get “{admin} accepted/rejected…”)
  + FCM. Backfill missing pending inbox rows with
  `python manage.py backfill_cash_request_notifications` (`--dry-run` ok).
  FloorCue: member song →
  `pending_approval` notifies staff with `music.view`
  (`notify_staff_music_request`: inbox `code=music_request` + FCM;
  `type=music_request`, `music_queue_item_id` — no `member_id` in FCM data).
  Staff approve / reject-pending marks those rows read, notifies the
  member (`music_request_approved` / `music_request_rejected`, push only),
  and fans out peer staff (`music_request_staff_approved` /
  `music_request_staff_rejected`); self-withdraw marks read only. Member opt-out:
  `push_enabled` / `sms_enabled` on `MemberProfile`. SMS via
  `accounts.providers.send_sms_message` (sms.net.bd; needs
  `SMS_NET_BD_API_KEY`). OTP uses `send_sms` only — `OTP_DEV_BYPASS` skips
  OTP texts, never notification/announcement SMS. Local
  `MIRROR_NOTIFY_MEMBER_ID` skips SMS/FCM unless the recipient is one of those member ids. System SMS bodies are fixed
  English plain text (amounts comma-formatted). FCM tray copy follows
  `User.preferred_language` (`en`|`bn`, default `bn`; set via optional
  `language` on `POST …/devices/fcm/`); amounts use Indian commas + locale
  digits. FCM uses `FIREBASE_CREDENTIALS_JSON` or
  `FIREBASE_CREDENTIALS_FILE` (same project as Google auth; Infisical/prod
  prefers the JSON secret). Android payloads set
  `AndroidNotification.channel_id=pure_fitness_push` (must match the mobile
  app channel). iOS needs an APNs auth key on the Firebase iOS app whose
  bundle id matches the shipping app. Invalid/unregistered tokens are
  dropped on send; APNs/project misconfig must not delete tokens.
- Device check-in: `X-Device-Key` == `ATTENDANCE_DEVICE_KEY` on
  `POST /api/v1/internal/attendance/check-in/`. An empty key denies every
  device and bridge call; production does not require the setting.
- Bridge control plane (same `X-Device-Key`): `POST …/internal/bridge/heartbeat/`,
  `GET …/internal/bridge/jobs/` (claim), `POST …/jobs/{id}/complete/`,
  `POST …/internal/biometrics/vault-export/`, `POST …/vault-sync-ack/`.
  Admin enroll/push/delete enqueue jobs and wait until the bridge completes.
  Claim prefers pending `enroll` / `enroll_session` over older vault reads.
- Attendance is bridge→API push only. `ATTENDANCE_BRIDGE_PULL` defaults **false**
  (legacy inbound pull; needs deprecated `ZKTECO_BRIDGE_URL`).
- SSLCommerz: session → gateway → IPN/confirm; return pages never activate alone;
  IPN idempotent. Same architectural flow as the Go API.
- Member cash request (first purchase / renewal / plan change):
  `POST /api/v1/member/payments/cash-requests/` `{ "plan_id" }` — kind inferred
  via `cash_details`. First payment freezes price + sets `pending_payment`;
  renew/change keep status and cancel pending `renew`/`change_plan` sessions.
  Poll `GET …/cash-requests/{id}/`; cancel while pending. Staff
  `GET /api/v1/admin/cash-requests/`, per-member list, then accept (cash
  payment + activate/extend, frozen amount) or reject. Legacy
  `POST …/cash-payments/` auto-accepts a matching pending request.
- Local: `OTP_DEV_BYPASS` / master code only outside `APP_ENV=prod`.
- **App Review login (optional):** `APP_REVIEW_PHONE` + `APP_REVIEW_OTP` together, or both empty. Onboarding OTP for that one unused member phone is the fixed 6-digit code and SMS is skipped. Other phones keep random SMS OTP. Phone-change / Google-link OTPs stay on SMS. `dev_bypass` stays false. Production still forces `OTP_DEV_BYPASS` off. Do not use `+8801700000000` or `000000`.
- **Membership status** (`MemberProfile.membership_status`):
  `incomplete` → signup, profile not finished (default; empty `full_name` OK);
  `none` → profile complete, never paid (admin filter alias `unpaid`);
  `pending_payment` → first cash request pending;
  `active` → paid within term; `expired` → past `expires_on` after expiry cron.
  Profile complete flips `incomplete` → `none`. First cash → `pending_payment`;
  cancel/reject unpaid first cash → `none`. Payment activate → `active`.
  Renew/change cash leave `active`/`expired` unchanged until accept.
  Admin list: `?status=incomplete|unpaid|pending_payment|active|expired`
  (`unpaid` maps to wire `none` only). Check-in refuses
  `incomplete`/`none`/`pending_payment`/`expired`.

## ZKTeco / biometrics

- Vault (encrypted templates, devices, sync state) lives in **this** database.
- Admin APIs may call the standalone bridge when configured; otherwise return a
  clear unavailable response — never fail process startup.
- Display `member_id`: signup stores temporary `PFT-0001` until the first successful online or cash payment assigns `PF-0001`. Scanner keypad id is separate digits-only `device_keypad_id` (e.g. `PF-0003` → `3`).
- Control-center HTML UI lives only on `zkteco-bridge`, not here.
- Interactive enroll (`POST …/members|staff/{id}/fingerprint/enroll/` with
  `finger_id`) blocks on the bridge (~30s client timeout) while the person
  presses the scanner, then pulls templates into the vault and sets
  `fingerprint_status=ready`. The wait returns as soon as the source scanner
  stores the finger; other-scanner fan-out is a later sync. Vault store
  requires the requested `finger_id` in the returned templates. SenseFace
  BIO capture lands on slot 0 first; the bridge moves that template onto
  the selected slot before the job completes. A later finger must keep
  every previously stored slot and return the full template map so the
  vault upserts the new finger without replacing earlier ones. Pull slot
  reads can miss that relocated finger even when the bulk dump already
  lists it.
- List/delete vault fingers:
  `GET/DELETE …/fingerprint/templates/` (+ `{finger_id}/` for delete). Delete
  removes the slot on the device via bridge, then the vault row; empty vault
  returns status to `pending` (unless `not_required`). Skip live vault
  reconcile while an enroll job for that keypad is pending or claimed.
  Scanner rebind sync pushes staff only when they have vault fingers or a
  controller grant on that device.
- Staff vault: `StaffBiometricTemplate` + `StaffProfile.fingerprint_status`
  (default `pending`). Staff attendance punches land in `StaffCheckIn` /
  `StaffCheckInPunch` via the same internal check-in route (wire field still
  `member_id`; dual-resolves staff `short_id` first).
- Device controllers: per-device `StaffDeviceGrant.is_controller`.
  `StaffProfile.device_admin` is true when any grant is a controller.
  `GET/POST/DELETE …/admin/device/controllers/` (POST/DELETE may name
  `device_ids`; omit to keep the previous all-device grant). Super
  `GET|PUT …/admin/staff/{id}/device-grants/`. Controllers are ensured on the
  granted scanner with ZK `USER_ADMIN` (14); members and non-controller staff
  stay `USER_DEFAULT` (0).
- Device roles and sync: `FingerprintDevice.attendance_role`
  (`check_in` \| `check_out` \| `both`) and `sync_templates`. Super
  `GET /admin/devices/` + `PATCH /admin/devices/{id}/`. Status
  `GET …/admin/device/status/` returns `devices[]` plus the legacy top-level
  latest-device fields.
- Device user compare: `GET …/admin/devices/{id}/users/`
  (`device_controllers.view`) enqueues `list_users`, then matches active
  staff/members with a keypad id to the live scanner list. Offline scanners
  return **503** with `device_unavailable` and the server roster. Never return
  PINs or templates.
- Delete scanner users: super `POST …/admin/devices/users/delete-all/` and
  `POST …/admin/devices/{id}/users/delete/` take `scope` `both` | `server` |
  `device`. Server deletes clear keypad ids, PINs, vault templates, and sync
  state so those users leave the compare roster. Device deletes wipe scanners
  (`delete_all_users` or `revoke_access`). Gym accounts stay. Staff unlock
  still returns an already-issued keypad id and PIN when fingerprint status
  is pending.
- Device reachability: `GET …/admin/device/status/` (any authenticated staff)
  reads the latest bridge **heartbeat** (`bridge_ok` = recent heartbeat;
  `online` = scanner reachable on last probe). Fingerprint enroll/delete
  call `require_device_online` for the chosen `device_id` and return **503**
  when that scanner is unreachable — admin UIs should disable those actions
  after a status probe rather than letting staff start a wait.
- Vault fan-out copies user id, name, PIN, privilege, and compatible templates
  only. Fingerprint version mismatch skips the template and marks the
  destination rejected. Offline targets stay pending and retry on heartbeat.
  Heartbeat rebinds by `bridge_device_id` then serial.
- **Membership expiry blocks the door:** matching stays on-device; GYMP decides
  panel presence. Daily `notify_membership_expiry` flips any `active` with
  `expires_on < today` and soft-deletes via `revoke_access` (pyzk has no
  per-user disable; vault kept). Payment `activate` re-pushes vault
  (`push_user`). Run `reconcile_device_access` after expiry cron. `record_checkin`
  rejects `expired` (and active past `expires_on`).

## API docs (humans + AI agents)

Docs management lives in `core/api_docs.py`, `core/management/commands/build_api_docs.py`,
`templates/api_docs*.html`, and committed files under `docs/`. Humans browse Scalar;
agents use OpenAPI + feature packs.

| Ref | Use |
|---|---|
| `/docs/` or `/docs/v1/` | Chrome + **Scalar** in-page (feature tags = sidebar) + pack links |
| `/docs/v1/reference/` | Fullscreen Scalar (same schema; no chrome) |
| `/docs/swagger/` | Legacy Swagger UI (optional; not the default) |
| `/openapi/v1.yaml` | Full v1 OpenAPI (also `/openapi.yaml`) |
| `/openapi/v1/{feature}.yaml` | One feature only (e.g. `auth`, `payments`) |
| `/docs/features/` | Feature pack index (`?format=json` for machines) |
| `/docs/features/{feature}/` | Narrative + samples (`?format=md` for raw markdown) |
| `docs/openapi/v1.yaml` | Committed schema (from `make schema`) |
| `docs/features/*.md` + `index.json` | Offline/agent packs |

**Agent contract:** giving `/openapi/v1/auth.yaml` or `/docs/features/auth/` is enough to
wire the whole auth surface. Giving one `operationId` plus `/openapi/v1.yaml` is
enough for a single endpoint. Published schema includes only `/api/v1/` paths.

Feature tags: `auth`, `member`, `admin-members`, `plans`, `payments`,
`attendance`, `device`, `staff`, `operations`, `reports`, `fitness`, `music`,
`notifications`, `public`. Assign tags via `endpoint(..., tags=[...])` or path
rules in `core/api_docs.py`.

### When adding or changing an API (CRUD / routes) — docs update is mandatory

**Must:** every create/read/update/delete surface change (new model endpoints,
serializers, path renames, field changes, permission gates) updates docs
management before the task is done. Treat this as a blocking TODO — do not ship
code-only CRUD.

1. **TODO (required):** Update docs management — tags, schema, feature pack,
   Scalar/OpenAPI visibility.
2. Set the correct feature `tags` (and `examples` for high-traffic flows) on the
   view / `endpoint()`.
3. Extend `FEATURE_TAGS` + `_PATH_TAG_RULES` in `core/api_docs.py` when adding a
   **new** feature tag or path prefix.
4. Run `make schema` (writes `docs/openapi/v1.yaml` + `docs/features/index.json`).
5. Update `docs/features/{feature}.md` samples/flow if behavior changed; add a
   new `{feature}.md` when introducing a new tag.
6. Spot-check `/docs/` (Scalar) and `/openapi/v1/{feature}.yaml` so the
   operation appears under the right tag.
7. Keep `docs/API_MIGRATION.md` for Go→Django history only; do not grow it for
   new product work.

`make check` runs `build_api_docs --check` so stale schema/index fails CI-style
checks. Incomplete docs = incomplete CRUD work.

## Testing and quality

- `make test`, `make check`, `make lint`, `make schema` as appropriate.
- Prefer pytest coverage for new services; mock external SMS/SSLCommerz/bridge HTTP.
- Keep OpenAPI, feature packs, and Scalar (`/docs/`) current — required for any
  CRUD/API change (see checklist above).

## Keeping this file current

Update this document when run model, clients, ZKTeco contracts, notifications/FCM
contracts, **docs URL layout**, **API version** (`v2+`), or **feature tag
taxonomy** change.
