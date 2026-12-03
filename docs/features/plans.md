# Plans

Public plan catalog plus admin plan/offer CRUD. Member-facing plan list/detail also land here.

- **OpenAPI:** `/openapi/v1/plans.yaml`
- **Paths:** `/api/v1/public/plans/`, `/api/v1/member/plans/`, `/api/v1/admin/plans/`
- **Auth:** public list is open; member/admin require Bearer (`plans.view` /
  `plans.create` / `plans.update` / `plans.delete` for admin writes)

## Admin plan CRUD

| Method | Path | Permission |
|---|---|---|
| `GET` | `/api/v1/admin/plans/` | `plans.view` |
| `POST` | `/api/v1/admin/plans/` | `plans.create` |
| `PATCH` | `/api/v1/admin/plans/{id}/` | `plans.update` |
| `DELETE` | `/api/v1/admin/plans/{id}/` | `plans.delete` |

There is no admin single-plan `GET` — use the list. At most **one plan per**
`duration_months` (`1` \| `3` \| `6` \| `9` \| `12`). Lists order longest
duration first. `catalog_id` is server-owned (seeded catalog); clients must not
send it on create (400).

Writable: `name`, `monthly_rate_taka`, `admission_fee_taka`, `duration_months`,
`discount_type` (`none` \| `amount` \| `percent`), `discount_value`, `is_active`.

Computed on every plan read (admin, member, public): `period_coverage_taka`,
`renewal_taka`, `standing_discount_taka`, `offer_discount_taka`,
`effective_renewal_taka`, `effective_first_payment_taka`, `first_payment_taka`,
`admission_waived`, `active_offer`.

Delete behavior: catalog plans soft-deactivate (`is_active=false`); custom plans
hard-delete, or **409** when payment/membership history still references them.

### Sample — create plan

```http
POST /api/v1/admin/plans/
Authorization: Bearer <staff_access_token>
Content-Type: application/json

{
  "name": "Quarterly",
  "duration_months": 3,
  "monthly_rate_taka": 1500,
  "admission_fee_taka": 1000,
  "discount_type": "amount",
  "discount_value": 500,
  "is_active": true
}
```

```json
{
  "id": "a1b2c3d4-e5f6-7890-abcd-ef1234567890",
  "name": "Quarterly",
  "catalog_id": null,
  "monthly_rate_taka": 1500,
  "admission_fee_taka": 1000,
  "duration_months": 3,
  "discount_type": "amount",
  "discount_value": 500,
  "is_active": true,
  "renewal_taka": 4500,
  "period_coverage_taka": 4500,
  "standing_discount_taka": 500,
  "offer_discount_taka": 0,
  "effective_renewal_taka": 4000,
  "effective_first_payment_taka": 5000,
  "first_payment_taka": 5000,
  "admission_waived": false,
  "active_offer": null
}
```

Math: `period = monthly_rate × duration` → standing discount → live offer
discount → `effective_renewal_taka`; first payment adds admission unless the live
offer waives it.

### Sample — public / member list

```http
GET /api/v1/public/plans/
```

Same plan shape as admin (pricing + `active_offer` only). Public needs no auth;
member list/detail require Bearer and return **active** plans only.

## Special offers

Offers are date-bounded on **one** base plan (`starts_on`/`ends_on` inclusive,
Asia/Dhaka). Active date ranges on the **same** plan cannot overlap (**409**).

| Method | Path | Permission |
|---|---|---|
| `GET` | `/api/v1/admin/plans/{id}/offers/` | `plans.view` |
| `POST` | `/api/v1/admin/plans/{id}/offers/` | `plans.create` |
| `PATCH` | `/api/v1/admin/plans/{id}/offers/{offer_id}/` | `plans.update` |
| `DELETE` | `/api/v1/admin/plans/{id}/offers/{offer_id}/` | `plans.delete` |

Writable: `name`, `starts_on`, `ends_on`, `waive_admission`,
`extra_discount_type`, `extra_discount_value`, `max_redemptions` (null =
unlimited; if set ≥ 1), `limit_scope` (`offer` \| `plan` \| `gym`, default
`offer`), `is_active`.

Computed on read (offer list/detail and plan `active_offer`): `redeemed_count`,
`remaining`, `admission_waived`.

### Pricing vs seats (read this first)

An offer only changes **catalog pricing** for the plan it is attached to.
`active_offer` is resolved per plan: `plan.offers` filtered to active + date
window. Creating an offer on Monthly does **not** waive admission on Quarterly.

`limit_scope` only controls how **first-N seats** (`max_redemptions`) are
counted for that offer’s `remaining` / `admission_waived`. It is **not**
“apply this deal to other plans.”

| `limit_scope` | What burns a seat |
|---|---|
| `offer` (default) | Paid first joins linked to **this offer id** |
| `plan` | Paid first joins on **this plan** with `paid_at` on/after `starts_on` |
| `gym` | **All** paid first joins gym-wide with `paid_at` on/after `starts_on` |

Rules:

- Admission waiver applies only while `waive_admission` is true **and** seats
  remain (`remaining` is null or > 0).
- Extra period discount still applies when seats are exhausted.
- Seats reserve only when payment succeeds (online IPN settle or admin cash
  accept) — **not** on browse, pending sessions, or pending cash requests.
- Only paid true first joins (`is_first_payment=True`) count. Re-admission after
  a 180-day lapse (`is_first_payment=False`) never burns seats.
- Checkout freezes amounts in `pricing_snapshot` (`offer_id`, `admission_waived`);
  settlement honors the freeze even if seats later exhaust.
- Past-`ends_on` active offers are auto-deactivated on read paths.

### Sample — create offer on one plan (`limit_scope=gym`)

Staff Bearer. Offer lives on Monthly only; gym scope shares the seat pool
gym-wide, but waiver/discount still apply **only** when a member buys Monthly.

```http
POST /api/v1/admin/plans/11111111-1111-1111-1111-111111111111/offers/
Authorization: Bearer <staff_access_token>
Content-Type: application/json

{
  "name": "Opening — free admission",
  "starts_on": "2026-11-01",
  "ends_on": "2026-12-31",
  "waive_admission": true,
  "extra_discount_type": "percent",
  "extra_discount_value": 10,
  "max_redemptions": 50,
  "limit_scope": "gym",
  "is_active": true
}
```

```json
{
  "id": "22222222-2222-2222-2222-222222222222",
  "plan_id": "11111111-1111-1111-1111-111111111111",
  "name": "Opening — free admission",
  "starts_on": "2026-11-01",
  "ends_on": "2026-12-31",
  "waive_admission": true,
  "extra_discount_type": "percent",
  "extra_discount_value": 10,
  "max_redemptions": 50,
  "limit_scope": "gym",
  "is_active": true,
  "redeemed_count": 0,
  "remaining": 50,
  "admission_waived": true
}
```

**Resulting catalog behavior**

| Plan | Has this offer row? | First-pay waiver / 10%? | Seat burn |
|---|---|---|---|
| Monthly (`…1111`) | yes | yes (while seats remain) | gym-wide first joins reduce `remaining` |
| Quarterly | no | no (full admission) | a Quarterly first join still reduces Monthly offer `remaining` when scope is `gym` |
| Yearly | no | no | same as Quarterly |

### Sample — same seat limit, `limit_scope=offer`

Same body with `"limit_scope": "offer"` (or omit; default). Only paid first joins
that settle against **this** `offer_id` reduce `remaining`. A first join on
another plan never burns these seats.

### Sample — patch offer (full update)

Partial bodies are allowed. This updates **one** plan’s offer only. Multi-plan
apply uses `POST …/offers/replicate/` with `offer_id`.

```http
PATCH /api/v1/admin/plans/11111111-1111-1111-1111-111111111111/offers/22222222-2222-2222-2222-222222222222/
Authorization: Bearer <staff_access_token>
Content-Type: application/json

{
  "name": "Opening Offer",
  "starts_on": "2026-12-03",
  "ends_on": "2026-12-20",
  "waive_admission": true,
  "extra_discount_type": "none",
  "extra_discount_value": 0,
  "max_redemptions": 20,
  "limit_scope": "gym",
  "is_active": true
}
```

```json
{
  "id": "22222222-2222-2222-2222-222222222222",
  "plan_id": "11111111-1111-1111-1111-111111111111",
  "name": "Opening Offer",
  "starts_on": "2026-12-03",
  "ends_on": "2026-12-20",
  "waive_admission": true,
  "extra_discount_type": "none",
  "extra_discount_value": 0,
  "max_redemptions": 20,
  "limit_scope": "gym",
  "is_active": true,
  "redeemed_count": 0,
  "remaining": 20,
  "admission_waived": true
}
```

### Sample — deactivate offer

```http
PATCH /api/v1/admin/plans/11111111-1111-1111-1111-111111111111/offers/22222222-2222-2222-2222-222222222222/
Authorization: Bearer <staff_access_token>
Content-Type: application/json

{ "is_active": false }
```

```json
{
  "id": "22222222-2222-2222-2222-222222222222",
  "plan_id": "11111111-1111-1111-1111-111111111111",
  "name": "Opening Offer",
  "starts_on": "2026-12-03",
  "ends_on": "2026-12-20",
  "waive_admission": true,
  "extra_discount_type": "none",
  "extra_discount_value": 0,
  "max_redemptions": 20,
  "limit_scope": "gym",
  "is_active": false,
  "redeemed_count": 0,
  "remaining": 20,
  "admission_waived": false
}
```

`DELETE …/offers/{offer_id}/` → **204** empty body.

## Replicate: “Apply to other plans” (one call)

Prefer **`POST /api/v1/admin/plans/{id}/offers/replicate/`** when the same deal
must land on multiple durations. This is independent of `limit_scope` (seats
only): pricing/waiver still need one offer **row per plan**.

| Method | Path | Permission |
|---|---|---|
| `POST` | `/api/v1/admin/plans/{id}/offers/replicate/` | `plans.create` (+ `plans.update` when `offer_id` is set) |

Writable offer fields (same as create) plus:

| Field | Notes |
|---|---|
| `offer_id` | Optional. When set, **update** that offer on the path plan; otherwise **create** on the path plan. |
| `apply_to` | `all_other_plans` — create on every plan except the path plan |
| `target_plan_ids` | Explicit UUID list (must not include the path plan). Required unless `apply_to` is set |

Server locks all involved plans, validates amount discounts against the
**smallest** period among source + targets, checks overlaps per plan, and
commits **atomically** (a mid-list **409** rolls back the source upsert too).

Response: `{ "offers": [ … ] }` — source first, then targets (longest duration
first). Status **201** when the source row was created, **200** when
`offer_id` updated the source.

| UI / client | API |
|---|---|
| Apply **off** | `POST/PATCH …/offers/` on the current plan only |
| Apply **on** (create) | `POST …/offers/replicate/` with `apply_to=all_other_plans` (no `offer_id`) |
| Apply **on** (edit) | `POST …/offers/replicate/` with `offer_id` + `apply_to` or `target_plan_ids` |

### Sample — replicate to all other plans

```http
POST /api/v1/admin/plans/11111111-1111-1111-1111-111111111111/offers/replicate/
Authorization: Bearer <staff_access_token>
Content-Type: application/json

{
  "name": "Opening — free admission",
  "starts_on": "2026-11-01",
  "ends_on": "2026-12-31",
  "waive_admission": true,
  "extra_discount_type": "percent",
  "extra_discount_value": 10,
  "max_redemptions": 50,
  "limit_scope": "gym",
  "is_active": true,
  "apply_to": "all_other_plans"
}
```

```json
{
  "offers": [
    {
      "id": "22222222-2222-2222-2222-222222222222",
      "plan_id": "11111111-1111-1111-1111-111111111111",
      "name": "Opening — free admission",
      "starts_on": "2026-11-01",
      "ends_on": "2026-12-31",
      "waive_admission": true,
      "extra_discount_type": "percent",
      "extra_discount_value": 10,
      "max_redemptions": 50,
      "limit_scope": "gym",
      "is_active": true,
      "redeemed_count": 0,
      "remaining": 50,
      "admission_waived": true
    },
    {
      "id": "33333333-3333-3333-3333-333333333333",
      "plan_id": "44444444-4444-4444-4444-444444444444",
      "name": "Opening — free admission",
      "starts_on": "2026-11-01",
      "ends_on": "2026-12-31",
      "waive_admission": true,
      "extra_discount_type": "percent",
      "extra_discount_value": 10,
      "max_redemptions": 50,
      "limit_scope": "gym",
      "is_active": true,
      "redeemed_count": 0,
      "remaining": 50,
      "admission_waived": true
    }
  ]
}
```

Legacy multi-`POST …/offers/` fan-out still works but is not transactional.

## Errors

| Status | When |
|---|---|
| `400` | Validation (discount bounds, `max_redemptions` &lt; 1, `catalog_id` on create, bad dates) |
| `401` / `403` | Missing token or `plans.*` permission |
| `404` | Unknown plan / offer id |
| `409` | Duplicate `duration_months`; overlapping active offer on the same plan; delete blocked by history |
