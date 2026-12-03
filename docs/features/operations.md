# Operations

Costs, gym hours/holidays, and admin activity log.

- **OpenAPI:** `/openapi/v1/operations.yaml`
- **Auth:** Bearer staff with matching feature permissions

## Routes

- Costs: `/api/v1/admin/costs/` (+ archive action)
- Gym hours: `GET /api/v1/admin/gym-hours/`, `PUT …/week/`, holidays CRUD
- Activity: `GET /api/v1/admin/activity/` with filters `q`, `area`, `action`, `from`, `to`, cursor

### Sample — update week hours

```http
PUT /api/v1/admin/gym-hours/week/
Authorization: Bearer <staff_token>
Content-Type: application/json

{
  "week": [
    {
      "weekday": 1,
      "is_open": true,
      "open_time": "06:00",
      "close_time": "23:00"
    }
  ]
}
```

Scalar Try-it on `/docs/` uses the same curated request examples from OpenAPI.
