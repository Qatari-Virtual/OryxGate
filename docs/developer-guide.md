# OryxGate Developer Integration Guide

This guide is for downstream service developers (Discord bots, Live Radar backends, and dashboards) integrating with **OryxGate**.

> [!NOTE]
> **Currently Supported Scope:** **`GET /api/v1/health`**, **`GET /api/v1/fleet/live`**, **`GET /api/v1/fleet/stopped`**, **`GET /api/v1/fleet/schedules`**, **`GET /api/v1/fleet/aircraft/{registration_or_id}`**, **`GET /api/v1/fleet/aircraft/{registration_or_id}/schedules`**, **`POST /api/v1/fleet/aircraft/{registration_or_id}/claim`**, **`POST /api/v1/fleet/aircraft/{registration_or_id}/release`**, **`GET /api/v1/flights/{flight_id}/route`**, **`GET /api/v1/flights/{flight_id}/flightplan`**, **`POST /api/v1/pireps`**, **`GET /api/v1/aircraft/catalog`**, **`GET /api/v1/pilots/{identifier}`**, **`GET /api/v1/pilots/{if_user_id}/flights`**, and **`POST /api/v1/pilots/identify`** are verified and ready for integration. (`/api/v1/fleet/events` is still undergoing testing.)

---

## 1. Base URLs & Authentication

| Consumer Location | Base URL |
| :--- | :--- |
| **Same VPS** (e.g. Oryxie bot, `qrvlive-backend`) | `http://127.0.0.1:8003/api/v1` |
| **External services** (via Nginx HTTPS) | `https://oryxgate.qatarivirtual.com/api/v1` |

All fleet endpoints require a Bearer token from `GATEWAY_API_TOKENS`:
```http
Authorization: Bearer <GATEWAY_API_TOKEN>
```

- **Never** embed gateway tokens in browser/frontend JavaScript; proxy requests through your backend.
- Standard consumers should only use `GATEWAY_API_TOKENS`. `ADMIN_API_TOKENS` are reserved for staff/admin tooling (required for `force_refresh=true`).

---

## 2. Available Endpoints

### `GET /api/v1/health`
Unauthenticated health check for uptime monitors and startup probes.

```bash
curl -s https://oryxgate.qatarivirtual.com/api/v1/health
```

---

### `GET /api/v1/fleet/live`
Returns the consolidated live fleet snapshot (organization aircraft fused with Infinite Flight multiplayer telemetry, pilot metadata, and active schedules).

**Query Parameters:**
- `status` *(optional)*: Filter aircraft by state — `STOPPED`, `IN_FLIGHT`, or `ON_GROUND`.
- `force_refresh` *(optional, default `false`)*: Bypass cache. **Requires an `ADMIN_API_TOKENS` token** and is globally debounced to once every **15 seconds** (non-admin tokens ignore this flag).

**Example:**
```bash
curl -s -H "Authorization: Bearer <GATEWAY_API_TOKEN>" \
  "https://oryxgate.qatarivirtual.com/api/v1/fleet/live?status=IN_FLIGHT"
```

**Response Envelope:**
```json
{
  "success": true,
  "data": {
    "aircraft": [
      {
        "aircraft_id": "...",
        "registration": "A7-ABC",
        "state": "IN_FLIGHT",
        "is_stopped": false,
        "stopped_at_tod": false,
        "telemetry": { ... },
        "pilot": { ... },
        "active_schedule": { ... }
      }
    ]
  },
  "meta": {
    "cached": true,
    "cache_age_seconds": 4.2,
    "timestamp": "2026-12-08T15:00:00Z",
    "request_id": "req_01hxyz123"
  }
}
```

---

### `GET /api/v1/fleet/stopped`
Returns only aircraft currently stopped in the air (`is_stopped == true`), along with human-readable stopped duration and last-known pilot/schedule metadata.

**Example:**
```bash
curl -s -H "Authorization: Bearer <GATEWAY_API_TOKEN>" \
  "https://oryxgate.qatarivirtual.com/api/v1/fleet/stopped"
```

**Response Envelope:**
```json
{
  "success": true,
  "data": {
    "count": 1,
    "stopped_aircraft": [
      {
        "aircraft_id": "...",
        "registration": "A7-XYZ",
        "stopped_since": "2026-12-08T13:45:00Z",
        "stopped_duration_seconds": 4320.0,
        "stopped_display_time": "1.2h ago",
        "stopped_at_tod": true,
        "telemetry": { ... },
        "last_pilot": { ... },
        "active_schedule": { ... }
      }
    ]
  },
  "meta": {
    "cached": true,
    "cache_age_seconds": 2.1,
    "timestamp": "2026-12-08T15:00:00Z",
    "request_id": "req_01hxyz124"
  }
}
```

---

### `GET /api/v1/fleet/aircraft/{registration_or_id}`
Returns the consolidated `LiveAircraftState` for a single airframe by registration (e.g. `A7-APE`) or organization aircraft UUID.

> [!IMPORTANT]
> **Persistent Aircraft Behavior (`ON_GROUND`):** In Infinite Flight, persistent organization aircraft remain in multiplayer on the ground (`state: "ON_GROUND"`, `multiplayer.is_in_multiplayer: true`, `ground_speed: 0.0`) after the previous pilot parks and disconnects. A populated `pilot` on an `ON_GROUND` aircraft may therefore be the **previous** pilot who parked it, not an active claim on the next flight.
>
> **Primary `active_schedule` Selection & Crew Status:** When an aircraft has multiple upcoming schedules, `active_schedule` prefers active-status schedules (`InFlight`, `Boarding`, etc.) first, then schedules assigned to the matched pilot, then any schedule with assigned crew, and finally unassigned `Scheduled` entries. `active_schedule` includes `status`, `is_assigned` (`bool`), and `crew` (`[{user_id, username}]`) so consumers can tell immediately whether the schedule is unassigned or claimed.

---

### `GET /api/v1/fleet/schedules` & `GET /api/v1/fleet/aircraft/{registration_or_id}/schedules`
Returns all upcoming organization schedules (or all schedules for a single airframe) from the **60-second** `upstream:v3:schedules` cache, enriched with `registration`, `status`, `is_assigned`, `crew`, and `sequence`.

**Query Parameters:**
- `registration_or_id` *(optional on `/fleet/schedules`)*: Filter by aircraft registration (e.g. `A7-APA`) or UUID.
- `unassigned_only` *(optional, default `false`)*: Return only schedules where `is_assigned == false`.
- `include_inactive` *(optional, default `false`)*: Include `Cancelled`, `Arrived`, and `Completed` schedules.

**Example:**
```bash
curl -s -H "Authorization: Bearer <GATEWAY_API_TOKEN>" \
  "https://oryxgate.qatarivirtual.com/api/v1/fleet/aircraft/A7-APE/schedules?unassigned_only=true"
```

**Response Envelope:**
```json
{
  "success": true,
  "data": {
    "count": 1,
    "schedules": [
      {
        "id": "376bf899-3fdc-4b2e-ad55-9fbee7e7eeb3",
        "aircraft_id": "1676fb85-f25d-41c1-9647-45839444a323",
        "registration": "A7-APE",
        "callsign": "QRV861",
        "origin_icao": "OTHH",
        "destination_icao": "LFPG",
        "status": "Scheduled",
        "is_assigned": false,
        "crew": [],
        "sequence": 1
      }
    ]
  },
  "meta": {
    "cached": true,
    "cache_age_seconds": 12.4,
    "timestamp": "2026-12-09T16:00:00Z",
    "request_id": "req_01hxyz126"
  }
}
```

---

### `POST /api/v1/fleet/aircraft/{registration_or_id}/claim` & `/release`
Assigns (`claim`) or removes (`release`) crew on an organization aircraft's IF v3 schedule (requires `write` scope; standard `GATEWAY_API_TOKENS` include `write`).

- **Claim an existing unassigned schedule** (recommended when a schedule already exists):
  ```bash
  curl -s -X POST -H "Authorization: Bearer <GATEWAY_API_TOKEN>" \
    -H "Content-Type: application/json" \
    -d '{"pilot_if_user_id": "<IF_USER_UUID>", "schedule_id": "<SCHEDULE_UUID>"}' \
    "https://oryxgate.qatarivirtual.com/api/v1/fleet/aircraft/A7-APE/claim"
  ```
- **Claim with an ad-hoc schedule** (when no `schedule_id` is passed and no active schedule exists): provide `callsign`, `origin_icao`, and `destination_icao`.
- **`409 Conflict` guards:** Returns `409` if the aircraft is `IN_FLIGHT` or `STOPPED`, or if the target schedule already has crew assigned. (`ON_GROUND` persistent aircraft with a previous parked `pilot` can still be claimed on an unassigned schedule.)
- **Release:**
  ```bash
  curl -s -X POST -H "Authorization: Bearer <GATEWAY_API_TOKEN>" \
    -H "Content-Type: application/json" \
    -d '{"pilot_if_user_id": "<IF_USER_UUID>", "schedule_id": "<SCHEDULE_UUID>"}' \
    "https://oryxgate.qatarivirtual.com/api/v1/fleet/aircraft/A7-APE/release"
  ```
  Both `/claim` and `/release` invalidate the fleet and schedule caches immediately.

---

### `GET /api/v1/flights/{flight_id}/route` & `/flightplan`
Returns breadcrumb route points (`/route`) or filed flight plan waypoints (`/flightplan`) for an active `multiplayer.flight_id` from `/fleet/live` (cached for **60 seconds**).

```bash
curl -s -H "Authorization: Bearer <GATEWAY_API_TOKEN>" \
  "https://oryxgate.qatarivirtual.com/api/v1/flights/<FLIGHT_ID>/route"

curl -s -H "Authorization: Bearer <GATEWAY_API_TOKEN>" \
  "https://oryxgate.qatarivirtual.com/api/v1/flights/<FLIGHT_ID>/flightplan"
```

---

### `GET /api/v1/pilots/{identifier}`, `GET /api/v1/pilots/{if_user_id}/flights`, & `POST /api/v1/pilots/identify`
Resolves VA pilots by `pilot_id`, `discord_id`, `if_user_id`, or `callsign` (including live flight state), queries cached IF flight history (`?since=...&limit=...`) for takeoff verification, or links/identifies pilot records (`write` scope).

```bash
curl -s -H "Authorization: Bearer <GATEWAY_API_TOKEN>" \
  "https://oryxgate.qatarivirtual.com/api/v1/pilots/QRV101"

curl -s -H "Authorization: Bearer <GATEWAY_API_TOKEN>" \
  "https://oryxgate.qatarivirtual.com/api/v1/pilots/<IF_USER_ID>/flights?limit=20"

curl -s -X POST -H "Authorization: Bearer <GATEWAY_API_TOKEN>" \
  -H "Content-Type: application/json" \
  -d '{"ifc_username": "PilotIFCUsername", "discord_id": "123456789012345678"}' \
  "https://oryxgate.qatarivirtual.com/api/v1/pilots/identify"
```

---

### `GET /api/v1/aircraft/catalog`
Returns the cached mapping of aircraft ICAO types and names to Crew Center numeric database IDs (cached for **300 seconds**). Requires `CC_API_BASE_URL` to point to Flare's `/api.php` entrypoint (e.g. `https://crew.qatarairwaysvirtual.com/api.php`).

```bash
curl -s -H "Authorization: Bearer <GATEWAY_API_TOKEN>" \
  "https://oryxgate.qatarivirtual.com/api/v1/aircraft/catalog"
```

---

### `POST /api/v1/pireps`
Validates and submits a PIREP to the Crew Center PHP API (requires `write` scope; standard `GATEWAY_API_TOKENS` include `write`).

**Example (standard 1x flight):**
```bash
curl -s -X POST -H "Authorization: Bearer <GATEWAY_API_TOKEN>" \
  -H "Content-Type: application/json" \
  -d '{
    "pilot_id": 2,
    "flight_num": "1234",
    "departure": "EGLL",
    "arrival": "OTHH",
    "flight_time": "06:45",
    "date": "2026-12-09",
    "aircraft_id": 297,
    "fuel_used": 28500.0
  }' \
  "https://oryxgate.qatarivirtual.com/api/v1/pireps"
```

> [!NOTE]
> - **`aircraft_id`**: Resolve from `GET /api/v1/aircraft/catalog`. The pilot's rank in Crew Center must be permitted to fly the selected aircraft.
> - **`multiplier`** *(optional)*: Omit (or set `null`) for standard 1x flights (Crew Center defaults to `"None"`). If provided, it must match a valid Crew Center multiplier code (do not pass `"1x"`, which Crew Center rejects with `400`).
> - **`if_aircraft_id`** *(optional)*: Infinite Flight organization aircraft UUID. Forwarded to Crew Center under the same field name; omitted from the upstream form when not supplied. Requires Crew Center to accept the field (see Qatari-Virtual/OryxOps#189).
> - **`if_flight_id`** *(optional)*: Infinite Flight flight log UUID. Forwarded to Crew Center under the same field name; omitted from the upstream form when not supplied. Requires Crew Center to accept the field (see Qatari-Virtual/OryxOps#189).

**Response Envelope:**
```json
{
  "success": true,
  "data": {
    "status": 0,
    "pirep_id": null,
    "message": "PIREP submitted successfully."
  },
  "meta": {
    "timestamp": "2026-12-09T17:00:00Z",
    "request_id": "req_01hxyz127"
  }
}
```
Returns `422 VALIDATION_ERROR` on invalid fields (e.g. non-4-letter ICAO, invalid `HH:MM` flight time, or invalid `YYYY-MM-DD` date) and `502`/`504` if Crew Center is unreachable or rejects the submission (`UPSTREAM_ERROR` / `CC_PHP_ERROR`).
---

## 3. Error Handling

Failed requests return a structured JSON envelope (never HTML tracebacks):
```json
{
  "success": false,
  "error": {
    "code": "UPSTREAM_UNAVAILABLE",
    "message": "...",
    "detail": null
  },
  "meta": {
    "timestamp": "2026-12-08T15:00:00Z",
    "request_id": "req_01hxyz125"
  }
}
```
Log `meta.request_id` on `4xx`/`5xx` responses so errors can be traced in OryxGate logs.

---

## 4. Consumer Code Examples

### Python (`httpx`)
```python
import httpx

BASE_URL = "http://127.0.0.1:8003/api/v1"  # Same-VPS loopback
HEADERS = {"Authorization": "Bearer YOUR_GATEWAY_API_TOKEN"}

async def fetch_stopped_fleet() -> list[dict]:
    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.get(f"{BASE_URL}/fleet/stopped", headers=HEADERS)
        resp.raise_for_status()
        payload = resp.json()
        return payload["data"]["stopped_aircraft"]
```

### TypeScript / Node (`fetch`)
```ts
const BASE_URL = "http://127.0.0.1:8003/api/v1"; // or https://oryxgate.qatarivirtual.com/api/v1

export async function fetchLiveFleet() {
  const res = await fetch(`${BASE_URL}/fleet/live`, {
    headers: { Authorization: `Bearer ${process.env.ORYXGATE_API_TOKEN}` },
  });
  if (!res.ok) throw new Error(`OryxGate error: ${res.status}`);
  const body = await res.json();
  return body.data;
}
```

---

## 5. Polling & Best Practices
- **Poll at `>= 20s` intervals:** OryxGate caches the live fleet snapshot for at least 20 seconds (`meta.cached` / `meta.cache_age_seconds`).
- **Do not use `force_refresh=true` in polling loops:** It is strictly for manual/admin refresh triggers.
- **No direct Infinite Flight calls:** Let OryxGate handle IF v2/v3 rate limits, caching, and TOD-hold detection.
