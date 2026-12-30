# OryxGate API Specification (v1)

## 1. General Principles & Protocols

- **Base URL:** `/api/v1`
- **Protocol:** HTTP/1.1 and HTTP/2 (via ASGI/Uvicorn)
- **Content-Type:** `application/json; charset=utf-8`
- **Authentication:** HTTP Bearer token via `Authorization: Bearer <GATEWAY_API_TOKEN>` header.

### Standard Response Envelope
All successful JSON responses are wrapped in a standard envelope:

```json
{
  "success": true,
  "data": { ... },
  "meta": {
    "cached": true,
    "cache_age_seconds": 4.15,
    "timestamp": "2026-11-04T15:30:00Z",
    "request_id": "req_01hxyz123"
  }
}
```

### Standard Error Envelope
Failed responses return appropriate HTTP status codes and a structured error object with `ORJSONResponse`:

```json
{
  "success": false,
  "error": {
    "code": "AIRCRAFT_NOT_FOUND",
    "message": "Aircraft with registration 'A7-XYZ' was not found in the organization fleet.",
    "detail": null
  },
  "meta": {
    "timestamp": "2026-11-04T15:30:00Z",
    "request_id": "req_01hxyz124"
  }
}
```

#### Global Error Handling & Codes
All exceptions across OryxGate are intercepted by global exception handlers to guarantee that **no unhandled HTML tracebacks** are ever returned to clients:
- **Unhandled Exceptions (`500 Internal Server Error`):** Returns code `"INTERNAL_SERVER_ERROR"` with a generic safe message and request ID in the meta object.
- **HTTP Exceptions (`4xx`/`5xx`):** Returns the corresponding code (e.g. `"NOT_FOUND"`, `"UNAUTHORIZED"`, `"FORBIDDEN"`), preserving HTTP status and headers (e.g. `WWW-Authenticate: Bearer`).
- **Validation Exceptions (`422 Unprocessable Content`):** Returns code `"VALIDATION_ERROR"` with structured detail describing field validation errors.

---

## 2. Authentication & Authorization

All endpoints except `GET /api/v1/health` require a valid gateway authentication token.

### 2.1. Standard Service-to-Service Header Format
Server-side consumers (Discord bot, WebApp backend, internal automation) authenticate using standard HTTP Bearer tokens:
```http
Authorization: Bearer <GATEWAY_API_TOKEN>
```

### 2.2. Upstream Infinite Flight OAuth Decoupling
Downstream clients do not pass or manage Infinite Flight OAuth tokens. OryxGate acts as a secure proxy using a rotating pool of signed-in Organization Admin accounts in `live_if_oauth_tokens` (each with organization permissions: `live:schedules.read`, `live:schedules.write`, `live:aircraft.read`, `live:organizations.read`), scaling throughput as `signed_in_valid_admins × 20 req/min`.

OryxGate automatically monitors, refreshes, and tracks validity (`is_valid`) for each admin token upstream, failing over automatically if any single admin's session is revoked. Downstream clients only need a valid `GATEWAY_API_TOKEN`.

### 2.3. Error Codes
- `401 Unauthorized`: Missing or malformed `Authorization` header, or invalid token.
- `403 Forbidden`: Token is valid but lacks the required permission scope (e.g. read-only token attempting `POST /api/v1/pireps`, or non-admin attempting `force_refresh=true`).

---

## 3. Endpoints Reference

### 3.1. System & Cache

#### `GET /api/v1/health`
Checks the service health and upstream connectivity status.
- **Auth Required:** No
- **Response (200 OK):**
```json
{
  "success": true,
  "status": "healthy",
  "uptime": 86420.5,
  "data": {
    "status": "healthy",
    "uptime": 86420.5,
    "uptime_seconds": 86420.5,
    "upstream_status": {
      "if_v3": "connected",
      "if_v2": "connected",
      "crew_center": "connected",
      "database": "connected"
    }
  },
  "meta": {
    "timestamp": "2026-11-04T15:30:00Z",
    "request_id": "req_01hxyz123"
  }
}
```

#### `GET /api/v1/cache/stats`
Returns cache metrics, hit rates, cached fleet counts, and upstream API call counts.
- **Auth Required:** Yes
- **Response (200 OK):**
```json
{
  "success": true,
  "data": {
    "refetch_count": 142,
    "cache_hits": 9820,
    "cache_misses": 142,
    "stale_hits": 0,
    "hit_ratio": 0.985,
    "active_keys": 4,
    "total_keys": 4,
    "last_refetch_time": "2026-11-04T15:28:45Z",
    "cached_aircraft_count": 48,
    "cached_active_flights_count": 6,
    "api_call_counts": {
      "v3_aircraft": 142,
      "v3_schedules": 284,
      "v3_positions": 142,
      "v2_sessions": 24,
      "v2_flights": 720,
      "v2_routes": 45
    }
  },
  "meta": {
    "timestamp": "2026-11-04T15:30:00Z",
    "request_id": "req_01hxyz123"
  }
}
```

#### `POST /api/v1/cache/invalidate`
Forcefully evicts all in-memory cache entries. Future queries will refetch fresh data upstream.
- **Auth Required:** Yes (Requires `admin` scope; returns `403 Forbidden` for non-admin tokens)
- **Response (200 OK):**
```json
{
  "success": true,
  "data": {
    "message": "Cache invalidated successfully.",
    "evicted_keys": 4
  },
  "meta": {
    "timestamp": "2026-11-04T15:30:00Z",
    "request_id": "req_01hxyz123"
  }
}
```

#### `GET /dev` *(Development / Testing Only)*
Serves the lightweight Developer Verification Web UI HTML page for visually inspecting and exercising all OryxGate endpoints against `live.infiniteflight.com`.
- **Auth Required:** No (for the HTML shell itself; all API calls triggered from the UI require a Bearer token entered by the developer)
- **Safety Guardrail:** Enabled only when `ENVIRONMENT` is `development`, `dev`, `local`, or `testing` (or `DEBUG=true`). Returns `404 Not Found` in `production` and `staging`.

---

### 3.2. Live Fleet & Telemetry

#### `GET /api/v1/fleet/live`
- `is_hangared`: the aircraft is in Infinite Flight's virtual hangar. It keeps the `telemetry` of where it was last parked when that is known ([fleet-fusion-engine.md](fleet-fusion-engine.md) section 5b).
- `next_departure_icao`: for a hangared aircraft with an upcoming schedule, where that flight leaves from. Use it when `telemetry` is `null`.
Returns the consolidated live snapshot of the entire organization fleet, including parked ground aircraft, active multiplayer flights, and stopped aircraft.
- **Auth Required:** Yes
- **Query Parameters:**
  - `force_refresh` (boolean, optional, default `false`):
    > [!WARNING]
    > **Admin Only & Debounced:** To prevent triggering upstream Infinite Flight rate-limit bans, `force_refresh=true` is **strictly restricted to tokens with `admin` scope** and is limited by a **mandatory global 15-second debounce window**. Non-admin requests with `force_refresh=true` will ignore this flag and receive cached data; multiple admin requests within 15 seconds will receive cached data with `meta.cached: true`.
  - `status` (string, optional): Filter by state (`STOPPED`, `IN_FLIGHT`, `ON_GROUND`).
- **Traffic-Gated Background Refresh:** While clients are actively querying `/fleet/live` or `/fleet/stopped` (within a **180-second / 3-minute** activity window), a single-flight background warmer proactively refreshes `fleet:live:snapshot` shortly before its TTL expires (`cache.set` on completion) so clients continue receiving `< 5ms` cached responses. If no client requests arrive for 3 minutes, the warmer stops automatically until the next client request.
- **`on_ground_since`:** for a parked aircraft (`ON_GROUND`), the UTC time it came to rest. Parked aircraft stay in the live flights feed, so this is the first point of the standstill at the end of the flight's track (cached 10 minutes). For an aircraft that is not in the feed it is the last persisted v3 position (`updatedAt`). `null` for aircraft in the air or taxiing, and when there is no track or position.
- **Response (200 OK):**
```json
{
  "success": true,
  "data": {
    "total_aircraft": 48,
    "active_flights_count": 5,
    "stopped_aircraft_count": 1,
    "parked_aircraft_count": 42,
    "aircraft": [
      {
        "aircraft_id": "c1f1076b-df2b-4ba5-8968-3e4dfcf23d9b",
        "registration": "A7-APA",
        "livery_content_id": "9df4a329-873b-419b-a3ea-ecfa7cf130a0",
        "state": "IN_FLIGHT",
        "is_on_ground": false,
        "is_stopped": false,
        "is_actively_flying": true,
        "is_hangared": false,
        "telemetry": {
          "latitude": 25.2609,
          "longitude": 51.5651,
          "altitude": 38000,
          "ground_speed": 472.5,
          "heading": 135.0,
          "vertical_speed": 0.0
        },
        "multiplayer": {
          "is_in_multiplayer": true,
          "flight_id": "890d7973-c603-455b-bf92-49eeceb1e227",
          "session_name": "Expert Server",
          "callsign": "QTR101"
        },
        "pilot": {
          "user_id": "2d65f573-0ceb-4139-bf8c-4ae039367468",
          "username": "Ayush"
        },
        "active_schedule": {
          "id": "7df...",
          "callsign": "QTR101",
          "origin_icao": "OTHH",
          "destination_icao": "EGLL",
          "status": "InFlight",
          "is_assigned": true,
          "crew": [
            {
              "user_id": "2d65f573-0ceb-4139-bf8c-4ae039367468",
              "username": "Ayush"
            }
          ]
        }
      }
    ]
  }
}
```

#### `GET /api/v1/fleet/stopped`
Returns only aircraft that are currently stopped in the air (requiring a pilot intervention, e.g. AP+ holding at TOD or paused).
- **Auth Required:** Yes
- **Response (200 OK):**
```json
{
  "success": true,
  "data": {
    "count": 1,
    "stopped_aircraft": [
      {
        "aircraft_id": "b8f047e1-8408-4122-83b3-8cbfa094dbe1",
        "registration": "A7-APC",
        "stopped_since": "2026-11-04T14:15:00Z",
        "stopped_duration_seconds": 4500.0,
        "stopped_display_time": "1.2h ago",
        "stopped_at_tod": true,
        "telemetry": {
          "latitude": 51.1537,
          "longitude": -0.1821,
          "altitude": 12000,
          "ground_speed": 0.0,
          "heading": 260.0
        },
        "last_pilot": {
          "user_id": "9e2c...",
          "username": "PilotAhmed"
        },
        "active_schedule": {
          "callsign": "QTR003",
          "origin_icao": "OTHH",
          "destination_icao": "EGLL",
          "status": "InFlight",
          "is_assigned": true,
          "crew": [
            {
              "user_id": "9e2c...",
              "username": "PilotAhmed"
            }
          ]
        }
      }
    ]
  }
}
```

#### `GET /api/v1/fleet/aircraft/{registration_or_id}`
Returns telemetry, persistence state, and schedule status for a single aircraft.
- **Auth Required:** Yes
- **Path Parameters:**
  - `registration_or_id`: Registration (e.g. `A7-APC` or `A7APC`) or aircraft UUID.

#### `GET /api/v1/fleet/events`
Returns recent state-transition and ACARS events detected across fusion polling cycles (`TAKEOFF`, `LANDING`, `STOPPED_TOD`, `RESUMED`).
- **Auth Required:** Yes (`read` scope)
- **Traffic-Gated Background Refresh:** Polling `/fleet/events` also keeps the 180-second background snapshot warmer active so state transitions continue to be detected even if no other fleet endpoints are queried.
- **Query Parameters:**
  - `since` (string, optional): ISO-8601 UTC timestamp; returns events strictly after this timestamp.
  - `event_type` (string, optional): Filter by `TAKEOFF`, `LANDING`, `STOPPED_TOD`, or `RESUMED`.
  - `limit` (integer, optional, default `100`, max `500`): Maximum number of events returned (ordered newest-first).
- **Response (200 OK):**
```json
{
  "success": true,
  "data": {
    "count": 2,
    "events": [
      {
        "event_id": "evt_01hxyz901",
        "event_type": "TAKEOFF",
        "occurred_at": "2026-11-28T16:42:10Z",
        "aircraft_id": "c1f1076b-df2b-4ba5-8968-3e4dfcf23d9b",
        "registration": "A7-APA",
        "flight_id": "890d7973-c603-455b-bf92-49eeceb1e227",
        "callsign": "QTR101",
        "pilot": {
          "user_id": "2d65f573-0ceb-4139-bf8c-4ae039367468",
          "username": "Ayush"
        },
        "telemetry": {
          "latitude": 25.2731,
          "longitude": 51.6081,
          "altitude": 1850,
          "ground_speed": 168.0
        }
      }
    ]
  }
}
```
- **Discord Bot Usage (Cursor Polling):**
  1. On bot startup, initialize `last_cursor` to the current UTC ISO-8601 timestamp (so historical startup events are skipped, or omit `since` to inspect recent events).
  2. Every `30–60s`, poll `GET /api/v1/fleet/events?since={last_cursor}&limit=100` (polling `/fleet/events` automatically keeps the 180s background snapshot warmer alive).
  3. Because events are returned newest-first and `since` filters strictly (`occurred_at > since`), iterate `reversed(data.events)` to post Discord notifications in chronological order (`TAKEOFF`, `LANDING`, `STOPPED_TOD`, `RESUMED`), then advance `last_cursor = data.events[0].occurred_at` when `data.count > 0`.

#### `POST /api/v1/fleet/aircraft/{registration_or_id}/claim`
Claims an organization aircraft / assigns crew to an IF v3 schedule (`live:schedules.write` via the rotating admin token pool).
- **Auth Required:** Yes (`write` scope)
- **Path Parameters:**
  - `registration_or_id`: Registration (e.g. `A7-APA`) or aircraft UUID.
- **Request Body:**
```json
{
  "pilot_if_user_id": "2d65f573-0ceb-4139-bf8c-4ae039367468",
  "schedule_id": "7df12345-0000-0000-0000-000000000001",
  "callsign": "QTR101",
  "origin_icao": "OTHH",
  "destination_icao": "EGLL"
}
```
  *(Note: `schedule_id`, `callsign`, `origin_icao`, and `destination_icao` are optional when claiming an existing open schedule or creating an ad-hoc assignment.)*
- **Response (200 OK):**
```json
{
  "success": true,
  "data": {
    "aircraft_id": "c1f1076b-df2b-4ba5-8968-3e4dfcf23d9b",
    "registration": "A7-APA",
    "schedule_id": "7df12345-0000-0000-0000-000000000001",
    "assigned_pilot_if_user_id": "2d65f573-0ceb-4139-bf8c-4ae039367468",
    "status": "CLAIMED"
  }
}
```
- **Error Responses:** `404 AIRCRAFT_NOT_FOUND`, `409 AIRCRAFT_ALREADY_CLAIMED`.

#### `POST /api/v1/fleet/aircraft/{registration_or_id}/schedules/reorder`
Moves open schedules directly below the assigned block, so they can be claimed next. No crew changes; claim afterwards.
- **Auth Required:** Yes (`write` scope)
- **Request Body:**
```json
{ "schedule_ids": ["7df12345-0000-0000-0000-000000000001"] }
```
- **Behaviour:**
  1. Reads the aircraft's schedules from Infinite Flight (not the cache), ordered by `sequence`, de-duplicated, without cancelled, arrived or completed ones.
  2. The assigned block is the run of schedules with crew counted from the top. `after_id` is its last ID, or `null`.
  3. If the requested IDs already follow it in order, nothing moves (`moved: false`).
  4. Otherwise moves them one at a time with `PUT /live/aircraft/{aircraftId}/schedules/reorder`, each after the previous one.
  5. Reads the schedules again to verify, and drops the cached schedules and live snapshot.
- **Response (200 OK):**
```json
{
  "success": true,
  "data": {
    "aircraft_id": "c1f1076b-df2b-4ba5-8968-3e4dfcf23d9b",
    "registration": "A7-APA",
    "schedule_ids": ["7df12345-0000-0000-0000-000000000001"],
    "after_id": null,
    "moved": true
  }
}
```
- **Error Responses:** `404` unknown aircraft, or a schedule that is not on it; `409` a requested schedule has crew; `422` empty or repeated IDs; `502` Infinite Flight rejected a move or the order did not verify (the message says how many may have moved).
- Reorders of one aircraft run one at a time.

#### `POST /api/v1/fleet/aircraft/{registration_or_id}/release`
Releases an active aircraft claim / unassigns crew from the IF v3 schedule.
- **Auth Required:** Yes (`write` scope)
- **Path Parameters:**
  - `registration_or_id`: Registration (e.g. `A7-APA`) or aircraft UUID.
- **Request Body:**
```json
{
  "pilot_if_user_id": "2d65f573-0ceb-4139-bf8c-4ae039367468",
  "schedule_id": "7df12345-0000-0000-0000-000000000001",
  "reason": "Pilot released aircraft"
}
```
  *(Note: `pilot_if_user_id`, `schedule_id`, and `reason` are optional when releasing the aircraft's currently active pilot and schedule.)*
- **Response (200 OK):**
```json
{
  "success": true,
  "data": {
    "aircraft_id": "c1f1076b-df2b-4ba5-8968-3e4dfcf23d9b",
    "registration": "A7-APA",
    "released_schedule_id": "7df12345-0000-0000-0000-000000000001",
    "status": "AVAILABLE"
  }
}
```

#### `POST /api/v1/fleet/aircraft/{registration_or_id}/takeover`
Hands a flight that is stopped in the air to another pilot: removes the current crew from the schedule in progress and assigns the new pilot.
- **Auth Required:** Yes (`write` scope)
- **Request Body:** `{ "pilot_if_user_id": "<IF user UUID>" }`
- **Response (200 OK):** `data` is `{ aircraft_id, registration, schedule_id, assigned_pilot_if_user_id, status: "TAKEN_OVER" }`.
- **Error Responses:**
  - `404 NOT_FOUND`: unknown aircraft.
  - `409 CONFLICT`: the aircraft is not stopped in the air (resumed or landed); it has no schedule in flight; or the flight was already taken over (the schedule has crew and the last pilot is not among them).
- If assigning the new pilot fails, the removed crew is put back.
- How long a flight must have been stopped is the caller's policy (OryxOps requires 6 hours).

#### `POST /api/v1/fleet/refresh`
Drops the cached live data (fleet snapshot, schedules, live flights, positions, flight tracks), so the next read asks Infinite Flight again. The roster, sessions and tracks of parked aircraft stay cached.
- **Auth Required:** Yes (`write` scope)
- **Response (200 OK):** `data` is `{ refreshed, retry_after_seconds }`.
- Shared by all callers and limited to once every 30 seconds; inside that window `refreshed` is `false` and nothing is dropped.

#### `GET /api/v1/fleet/schedules`
Returns all organization schedules from the cached IF v3 schedules feed (`upstream:v3:schedules`, 60s TTL), enriched with resolved airframe `registration`, `status`, `is_assigned`, and `crew`.
- **Auth Required:** Yes (`read` scope)
- **Query Parameters:**
  - `registration_or_id` (string, optional): Filter schedules to a specific aircraft registration (e.g. `A7-APA` or `A7APA`) or aircraft UUID.
  - `unassigned_only` (boolean, optional, default `false`): When `true`, return only schedules with no assigned crew (`is_assigned == false`).
  - `include_inactive` (boolean, optional, default `false`): When `true`, include inactive schedules (`Cancelled`, `Arrived`, `Completed`).
- **Response (200 OK):**
```json
{
  "success": true,
  "data": {
    "count": 2,
    "schedules": [
      {
        "id": "7df12345-0000-0000-0000-000000000001",
        "aircraft_id": "c1f1076b-df2b-4ba5-8968-3e4dfcf23d9b",
        "registration": "A7-APA",
        "callsign": "QRV861",
        "origin_icao": "OTHH",
        "destination_icao": "LFPG",
        "status": "Scheduled",
        "is_assigned": false,
        "crew": [],
        "sequence": 1
      },
      {
        "id": "52833dd9-0dd7-46f2-810f-7b53c757d9a0",
        "aircraft_id": "c1f1076b-df2b-4ba5-8968-3e4dfcf23d9b",
        "registration": "A7-APA",
        "callsign": "QRV357",
        "origin_icao": "LFPG",
        "destination_icao": "OTHH",
        "status": "Scheduled",
        "is_assigned": true,
        "crew": [
          {
            "user_id": "2d65f573-0ceb-4139-bf8c-4ae039367468",
            "username": "Ayush"
          }
        ],
        "sequence": 2
      }
    ]
  },
  "meta": {
    "cached": true,
    "cache_age_seconds": 4.15,
    "timestamp": "2026-12-09T12:00:00Z",
    "request_id": "req_01hxyz125"
  }
}
```

#### `GET /api/v1/fleet/aircraft/{registration_or_id}/schedules`
Returns all schedules for a single organization aircraft, backed by the cached IF v3 schedules feed (`upstream:v3:schedules`, 60s TTL) and roster (`upstream:v3:roster`, 300s TTL).
- **Auth Required:** Yes (`read` scope)
- **Path Parameters:**
  - `registration_or_id`: Registration (e.g. `A7-APA` or `A7APA`) or aircraft UUID.
- **Query Parameters:**
  - `unassigned_only` (boolean, optional, default `false`): When `true`, return only unassigned schedules (`is_assigned == false`).
  - `include_inactive` (boolean, optional, default `false`): When `true`, include inactive schedules (`Cancelled`, `Arrived`, `Completed`).
- **Response (200 OK):** Same envelope as `GET /api/v1/fleet/schedules`.
- **Error Responses:** `404 AIRCRAFT_NOT_FOUND` if `registration_or_id` does not match any aircraft in the organization roster.

#### `GET /api/v1/fleet/aircraft/{registration_or_id}/flights`
Returns one aircraft's Infinite Flight flight log — completed and active legs, newest first — with the pilots who flew each leg and how long each of them was in control. Backed on demand by IF v3 `GET /live/aircraft/{aircraftId}/flights` ([upstream-integrations.md](upstream-integrations.md)).
- **Auth Required:** Yes (`read` scope)
- **Path Parameters:**
  - `registration_or_id`: Registration (e.g. `A7-APA` or `A7APA`) or aircraft UUID.
- **Query Parameters:**
  - `page` (integer, optional, default `1`): One-based page number of the log.
  - `page_size` (integer, optional, default `25`): Flights per page, `1`–`100`.
- **Data rules (Infinite Flight usage and data rules):** the flight log is Infinite Flight data. OryxGate fetches it only when asked and keeps only the **latest upstream response per (aircraft, page, page size) in memory** — for at least **5 minutes** and at most **1 hour** (`CACHE_TTL_FLIGHT_LOG`, default 300, clamped to 300–3540 seconds). Within that window every caller is served from that shared cache. Expired pages are removed from memory every 30 seconds and are never served as a stale fallback. Nothing from the log is written to a database, file, or log, and there is no background warming or backfill.
- **Response (200 OK):**
```json
{
  "success": true,
  "data": {
    "aircraft_id": "c1f1076b-df2b-4ba5-8968-3e4dfcf23d9b",
    "registration": "A7-APA",
    "page": 1,
    "page_size": 25,
    "total_count": 1,
    "total_pages": 1,
    "count": 1,
    "fetched_at": "2026-12-30T12:00:05Z",
    "flights": [
      {
        "flight_id": "0b8cc273-d97d-4223-afac-907d09d8ca8b",
        "registration": "A7-APA",
        "callsign": "QTR101",
        "origin_icao": "OTHH",
        "destination_icao": "EGLL",
        "actual_departure_utc": "2026-07-03T18:42:00Z",
        "actual_arrival_utc": "2026-07-03T23:51:00Z",
        "status": "Completed",
        "flight_time_minutes": 309,
        "crew": [
          { "user_id": "3f8b28bf-bbb1-4024-80ae-2a0ea9b30685", "username": "Chhettri22" }
        ],
        "pilot_flight_times": [
          {
            "user_id": "3f8b28bf-bbb1-4024-80ae-2a0ea9b30685",
            "username": "Chhettri22",
            "flight_time_seconds": 10800,
            "start_seconds": 0,
            "end_seconds": 10800
          }
        ]
      }
    ]
  },
  "meta": {
    "cached": false,
    "cache_age_seconds": 0.0,
    "timestamp": "2026-12-30T12:00:05Z",
    "request_id": "req_01hxyz126"
  }
}
```
- **Field notes:**
  - `registration` is the airframe's current organization registration, resolved from the cached roster; `callsign` is the callsign Infinite Flight recorded for that leg (often the registration flown at the time, e.g. a pre-fleet `N`-number).
  - `status`: `Active` (leg still in the air), `Completed`, or `Cancelled` (also used when the aircraft crashed). Unknown codes pass through verbatim.
  - `actual_arrival_utc` is `null` while the leg is still active; `origin_icao` / `destination_icao` can be `null`.
  - `crew` lists each pilot who flew the leg, in the order they joined. `pilot_flight_times` has one entry per control period, in time order: a pilot who flies, leaves, and returns has several entries; sum `flight_time_seconds` per `user_id` for that pilot's total time on the leg.
  - `fetched_at` is when this page was last fetched from Infinite Flight (equivalently `meta.timestamp - meta.cache_age_seconds` on a cache hit). Expire derived results when it falls outside your freshness window.
- **Error Responses:** `401 Unauthorized`; `404 NOT_FOUND` unknown aircraft; `422 Unprocessable Content` (`page < 1` or `page_size` outside 1–100); `429 RATE_LIMITED`, `502 Bad Gateway`, or `503 Service Unavailable` when Infinite Flight is rate-limited, failing, or no admin is signed in.

#### `GET /api/v1/fleet/flights?since=`
Returns the flights of the whole organization fleet that departed at or after `since`, grouped per aircraft. Used by OryxOps for on-demand staff statistics and for filing Live Fleet PIREPs.
- **Auth Required:** Yes (`read` scope)
- **Query Parameters:**
  - `since` (string, required): ISO-8601 UTC timestamp. A flight belongs to the window when its `actual_departure_utc` is at or after `since` (a leg still in the air that departed inside the window is included with `actual_arrival_utc: null`). A naive timestamp is read as UTC.
- **How it reads:** on demand only (no scheduled warming, no backfill). For every aircraft in the cached roster, in roster order, OryxGate reads that aircraft's log newest first and stops at `since` — usually **one upstream request per aircraft** (up to 100 flights each), continuing to older pages only while flights are still newer than `since`, and at most 10 pages per aircraft per call.
- **Shared cache:** one in-memory cache for all callers — each (aircraft, page) response is single-flighted, so two staff members asking at once do not fetch twice upstream. Responses are kept for at least 5 minutes and at most 1 hour (`CACHE_TTL_FLIGHT_LOG`), latest response only, never persisted. A retry after a partial result refetches only the aircraft that were missing.
- **Rate limits:** requests are spread over the signed-in admin logins (round-robin, 20 req/min each with Pro) with concurrency at most 2, so live telemetry keeps its budget. The upstream client honours `429` and `Retry-After`; when the whole admin pool is cooling down, the sweep stops instead of hammering.
- **Partial results:** if the sweep cannot finish in one call, OryxGate returns what it read with `complete: false` and the aircraft it could not read in `missing_aircraft`, so the caller can ask again (already-read aircraft then come from the shared cache).
- **Response (200 OK):**
```json
{
  "success": true,
  "data": {
    "since": "2026-12-29T00:00:00Z",
    "complete": false,
    "count": 17,
    "oldest_fetched_at": "2026-12-30T12:00:05Z",
    "aircraft": [
      {
        "aircraft_id": "c1f1076b-df2b-4ba5-8968-3e4dfcf23d9b",
        "registration": "A7-APA",
        "count": 3,
        "fetched_at": "2026-12-30T12:00:05Z",
        "flights": [
          {
            "flight_id": "0b8cc273-d97d-4223-afac-907d09d8ca8b",
            "registration": "A7-APA",
            "callsign": "QTR101",
            "origin_icao": "OTHH",
            "destination_icao": "EGLL",
            "actual_departure_utc": "2026-12-30T06:42:00Z",
            "actual_arrival_utc": "2026-12-30T11:51:00Z",
            "status": "Completed",
            "flight_time_minutes": 309,
            "crew": [
              { "user_id": "2d65f573-0ceb-4139-bf8c-4ae039367468", "username": "Ayush" }
            ],
            "pilot_flight_times": [
              {
                "user_id": "2d65f573-0ceb-4139-bf8c-4ae039367468",
                "username": "Ayush",
                "flight_time_seconds": 18540,
                "start_seconds": 0,
                "end_seconds": 18540
              }
            ]
          }
        ]
      }
    ],
    "missing_aircraft": [
      {
        "aircraft_id": "b8f047e1-8408-4122-83b3-8cbfa094dbe1",
        "registration": "A7-APC",
        "reason": "rate_limited"
      }
    ]
  },
  "meta": {
    "timestamp": "2026-12-30T12:00:07Z",
    "request_id": "req_01hxyz127"
  }
}
```
- **Field notes:**
  - `aircraft` holds every roster aircraft whose log was read for the window, in roster order — **including aircraft with zero flights in the window** (`count: 0`, empty `flights`), so "no flights" is distinguishable from "not read". Each entry's `flights` uses the same per-flight fields as the per-aircraft endpoint.
  - `missing_aircraft` lists, in roster order, the aircraft that could not be read, with `reason`:
    - `rate_limited` — the admin pool was rate-limited before this aircraft was read (remaining aircraft were not attempted);
    - `upstream_error` — Infinite Flight failed for this aircraft;
    - `page_limit` — more than 10 pages of flights newer than `since`; narrow the window. This aircraft also appears in `aircraft` with the newest flights that were read (partial).
  - `complete` is `true` only when `missing_aircraft` is empty.
  - `fetched_at` per aircraft is when that aircraft's oldest used page was fetched; `oldest_fetched_at` is the oldest of them across the whole response (`null` when no aircraft could be read). Callers expire derived results when `oldest_fetched_at` falls outside their freshness window, and never keep them longer than the caller's own policy for Infinite Flight data.
  - `meta.cached` is not meaningful for this endpoint (many pages are combined); use `oldest_fetched_at` instead.
- **Error Responses:** `401 Unauthorized`; `422 Unprocessable Content` (missing or invalid `since`); `502 Bad Gateway` or `503 Service Unavailable` when the roster itself cannot be read. Per-aircraft failures never fail the response — they land in `missing_aircraft`.

---

### 3.3. Flights & Routes

#### `GET /api/v1/flights/{flight_id}/route`
Fetches the chronological route breadcrumb trail for an active flight, filtering out Null Island `(0.0, 0.0)` coordinate artifacts.
- **Auth Required:** Yes (`Authorization: Bearer <token>`)
- **Query Parameters:**
  - `session_id` (string, optional): Infinite Flight multiplayer session UUID. If omitted, OryxGate resolves the session containing `flight_id` from cached sessions/flights (`404` if not found).
- **Caching:** Minimum **60 seconds** TTL (`CACHE_TTL_ROUTE`).
- **Response (200 OK):**
```json
{
  "success": true,
  "data": {
    "flight_id": "348d1ba8-1e60-48ca-8278-42f019147de8",
    "session_id": "89573c7f-d398-4281-bcc0-3e9b7f6b8492",
    "count": 2,
    "points": [
      {
        "latitude": 25.5299,
        "longitude": -80.3370,
        "altitude": 18429.9,
        "track": 75.0,
        "ground_speed": 194.7,
        "date": "2021-01-06T16:20:27.3275657Z"
      }
    ]
  },
  "meta": {
    "timestamp": "2026-12-04T20:00:00Z",
    "request_id": "req_abc123",
    "cached": false,
    "cache_age_seconds": 0.0
  }
}
```

#### `GET /api/v1/flights/{flight_id}/flightplan`
Fetches the active filed flight plan and waypoints for a flight, filtering out Null Island `(0.0, 0.0)` coordinate artifacts.
- **Auth Required:** Yes (`Authorization: Bearer <token>`)
- **Query Parameters:**
  - `session_id` (string, optional): Infinite Flight multiplayer session UUID. If omitted, OryxGate resolves the session containing `flight_id` from cached sessions/flights (`404` if not found).
- **Caching:** Minimum **60 seconds** TTL (`CACHE_TTL_ROUTE`).
- **Response (200 OK):**
```json
{
  "success": true,
  "data": {
    "flight_id": "0b8cc273-d97d-4223-afac-907d09d8ca8b",
    "session_id": "89573c7f-d398-4281-bcc0-3e9b7f6b8492",
    "flight_plan_id": "4a57de08-a3b1-48ba-a081-adeff0a5b503",
    "flight_plan_type": 1,
    "last_update": "2021-01-06 15:35:04Z",
    "waypoints": ["AMAHE", "ZESTY", "RW12R"],
    "items": [
      {
        "name": "AMAHE",
        "type": 0,
        "identifier": null,
        "altitude": -1,
        "latitude": 26.9272,
        "longitude": -77.4714,
        "children": []
      }
    ]
  },
  "meta": {
    "timestamp": "2026-12-04T20:00:00Z",
    "request_id": "req_abc124",
    "cached": false,
    "cache_age_seconds": 0.0
  }
}
```

---

### 3.4. PIREPs & Crew Center

#### `POST /api/v1/pireps`
Submits an approved or pilot-filed PIREP to the Crew Center PHP API.
- **Auth Required:** Yes (Requires `write` scope)
- **Request Body:**
```json
{
  "pilot_id": 2,
  "flight_num": "1234",
  "departure": "EGLL",
  "arrival": "OTHH",
  "flight_time": "06:45",
  "date": "2026-11-04",
  "aircraft_id": 6,
  "fuel_used": 28500.0,
  "multiplier": "Event"
}
```
- **Validation Rules:**
  - `pilot_id`: integer `> 0`
  - `flight_num`: non-empty string
  - `departure`, `arrival`: 4-character ICAO airport code (normalized to uppercase, e.g. `EGLL`, `OTHH`)
  - `flight_time`: `HH:MM` duration string (e.g. `"06:45"`, minutes `00-59`)
  - `date`: `YYYY-MM-DD` date string
  - `aircraft_id`: integer `> 0`
  - `fuel_used`: number `>= 0`
  - `multiplier`: optional string
- **Response (200 OK):**
```json
{
  "success": true,
  "data": {
    "status": 0,
    "pirep_id": 14920,
    "message": "PIREP submitted successfully."
  },
  "meta": {
    "timestamp": "2026-11-04T15:30:00Z",
    "request_id": "req_01hxyz123"
  }
}
```
- **Error Responses:** `401 Unauthorized`, `403 Forbidden` (read-only token), `422 Unprocessable Content` (`VALIDATION_ERROR`), `502 Bad Gateway` / `504 Gateway Timeout` (Crew Center upstream error).

#### `GET /api/v1/aircraft/catalog`
Returns cached mapping of aircraft names and ICAO types to Crew Center database IDs (cached in memory for **300 seconds** / 5 minutes).
- **Auth Required:** Yes (`read` scope)
- **Response (200 OK):**
```json
{
  "success": true,
  "data": {
    "A359": 14,
    "A35K": 18,
    "B77W": 2,
    "B789": 7
  },
  "meta": {
    "cached": true,
    "cache_age_seconds": 12.4,
    "timestamp": "2026-12-09T17:00:00Z",
    "request_id": "req_01hxyz128"
  }
}
```
- **Error Responses:** `401 Unauthorized`, `502 Bad Gateway` / `504 Gateway Timeout` (Crew Center upstream error).

---

### 3.5. Pilots & Flight History

#### `GET /api/v1/pilots/{identifier}`
Resolves a VA pilot by internal `pilot_id`, `discord_id`, `if_user_id` (UUID), or `callsign`, and includes their current live flight/position if active.
- **Auth Required:** Yes (`read` scope)
- **Response (200 OK):**
```json
{
  "success": true,
  "data": {
    "pilot_id": 42,
    "callsign": "QRV101",
    "name": "Pilot Name",
    "if_user_id": "2d65f573-0ceb-4139-bf8c-4ae039367468",
    "discord_id": "123456789012345678",
    "is_flying": true,
    "current_flight": {
      "flight_id": "890d7973-c603-455b-bf92-49eeceb1e227",
      "registration": "A7-APA",
      "callsign": "QTR101",
      "stopped_at_tod": false,
      "telemetry": {
        "latitude": 25.2609,
        "longitude": 51.5651,
        "altitude": 38000,
        "ground_speed": 472.5,
        "heading": 135.0
      }
    }
  }
}
```
- **Error Responses:** `404 PILOT_NOT_FOUND`.

#### `GET /api/v1/pilots/{if_user_id}/flights`
Returns recent and active flights for an Infinite Flight user UUID (combining cached IF v2 `/users/{userId}/flights` history with live multiplayer takeoff state). Used by downstream 2-leg takeoff enforcers to verify whether a pilot took off within a given window.
- **Auth Required:** Yes (`read` scope)
- **Query Parameters:**
  - `since` (string, optional): ISO-8601 UTC timestamp to filter flights started/taken off at or after `since`.
  - `limit` (integer, optional, default `20`, max `100`): Maximum flights to return.
- **Response (200 OK):**
```json
{
  "success": true,
  "data": {
    "if_user_id": "2d65f573-0ceb-4139-bf8c-4ae039367468",
    "count": 1,
    "flights": [
      {
        "flight_id": "890d7973-c603-455b-bf92-49eeceb1e227",
        "session_id": "7e5dcd44-1fb7-42f0-bc5e-2c5f9b4c1d10",
        "callsign": "QTR101",
        "aircraft_id": "c1f1076b-df2b-4ba5-8968-3e4dfcf23d9b",
        "origin_icao": "OTHH",
        "destination_icao": "EGLL",
        "created_at": "2026-11-28T15:10:00Z",
        "is_active": true,
        "has_taken_off": true,
        "takeoff_at": "2026-11-28T15:24:30Z"
      }
    ]
  }
}
```

#### `POST /api/v1/pilots/identify`
Identifies and links a pilot record using Infinite Flight Community username, `if_user_id`, or `discord_id`.
- **Auth Required:** Yes (`write` scope)
- **Request Body:**
```json
{
  "ifc_username": "PilotAhmed",
  "if_user_id": null,
  "discord_id": "123456789012345678"
}
```
- **Response (200 OK):**
```json
{
  "success": true,
  "data": {
    "pilot_id": 42,
    "callsign": "QRV101",
    "if_user_id": "2d65f573-0ceb-4139-bf8c-4ae039367468",
    "ifc_username": "PilotAhmed",
    "matched_by": "ifc_username"
  }
}
```

---

### 3.6. Infinite Flight Admin OAuth Pool

#### `GET /api/v1/auth/if/login`
Initiates an OAuth 2.0 PKCE (`S256`) authorization flow with Infinite Flight Connect for an organization admin. Generates a cryptographic `state` and `code_verifier`, stages the pending flow non-destructively in memory (without overwriting any existing active token in `live_if_oauth_tokens`), and returns (or optionally redirects to) the authorization URL.
- **Auth Required:** Yes (`if_login` scope: an admin token, or a gateway token listed in `IF_LOGIN_API_TOKENS`)
- **Signing in again:** a finished login replaces that `pilot_id`'s tokens, sets `is_valid=true` and clears `invalid_reason`. The caller must check the person is an admin and pass their own `pilot_id`.
- **Query Parameters:**
  - `pilot_id` (int, required, `> 0`): Pilot ID of the organization admin being authorized.
  - `redirect_uri` (string, optional): Override callback URL. Defaults to the gateway's `/api/v1/auth/if/callback` URL.
  - `redirect` (bool, optional, default `false`): When `true`, responds with `307 Temporary Redirect` to `authorization_url` instead of JSON.
- **Response (200 OK):**
```json
{
  "success": true,
  "data": {
    "pilot_id": 10,
    "state": "random_urlsafe_state",
    "authorization_url": "https://api.infiniteflight.com/auth/v2/connect/authorize?client_id=...&response_type=code&..."
  },
  "meta": {
    "timestamp": "2026-11-28T19:00:00Z",
    "request_id": "req_12345"
  }
}
```
- **Error Responses:**
  - `401 Unauthorized` / `403 Forbidden`: Missing/invalid token or non-admin token.

---

#### `GET /api/v1/auth/if/callback`
OAuth 2.0 PKCE callback invoked by Infinite Flight Connect after admin consent. Validates and consumes the single-use `state` from the staged pending flows (rejecting unknown, replayed, or expired states older than 15 minutes), exchanges `code` + `code_verifier` at Infinite Flight Auth v2 `/connect/token`, and persists the resulting token into `live_if_oauth_tokens` with `is_valid=true`. Raw `access_token` and `refresh_token` are never returned.
- **Auth Required:** No (authenticated via single-use cryptographic `state`)
- **Query Parameters:**
  - `code` (string, required unless `error` is present): Authorization code from Infinite Flight Connect.
  - `state` (string, required unless `error` is present): CSRF/PKCE state parameter.
  - `error` (string, optional): OAuth error code returned by Infinite Flight Connect.
  - `error_description` (string, optional): Human-readable OAuth error description.
- **Response (200 OK):**
```json
{
  "success": true,
  "data": {
    "pilot_id": 10,
    "if_user_id": "uuid-10",
    "scope": "openid profile offline_access",
    "expires_at": "2026-11-28T20:00:00Z",
    "is_valid": true
  },
  "meta": {
    "timestamp": "2026-11-28T19:00:05Z",
    "request_id": "req_12346"
  }
}
```
- **Error Responses:**
  - `400 Bad Request`: OAuth error returned by provider, missing `code`/`state`, invalid/unknown `state`, or expired pending `state`.
  - `502 Bad Gateway`: Upstream `/connect/token` exchange failed or returned an invalid payload.
  - `503 Service Unavailable`: `IF_CLIENT_ID` is not configured.

#### `GET /api/v1/auth/if/history`
Calls OryxGate made to Infinite Flight with the admin tokens, grouped for a chart.
- **Auth Required:** Yes (`if_login` scope)
- **Query:** `range` = `30m` (default), `1h`, `12h`, `24h`, `7d`, `30d` or `365d`. Buckets are 1 min, 1 min, 10 min, 30 min, 3 h, 12 h and 7 days.
- **Storage:** counted per minute in memory and added to the MySQL table `if_api_request_minutes` (`minute DATETIME` primary key, UTC; `requests INT UNSIGNED`) every 20 seconds and on read. The table is created by hand. Rows older than 366 days are deleted.
- **Response (200 OK):** `data` holds `range`, `bucket_seconds`, `recorded_since` (first minute stored, or `null`) and `points` (`start`, `requests`, `peak` = calls in the busiest minute), oldest first; the last bucket is still filling.
- **Errors:** `400` unknown range; `503` the table cannot be read.

#### `GET /api/v1/auth/if/status`
Returns the health and validity status of all signed-in organization admin tokens in the IF v3 rotation pool without exposing raw tokens.
- **Auth Required:** Yes (`if_login` scope, as for `/auth/if/login`)
- **Use and cooldowns:** `requests_last_minute` counts calls sent to Infinite Flight with each admin's token in the last 60 seconds; `cooldown_until` is set while a rate-limited admin is skipped. Both are held in memory, so they assume one worker and start empty after a restart. `updated_at` is when the stored login last changed.
- **Response (200 OK):**
```json
{
  "success": true,
  "data": {
    "valid_admins": 3,
    "total_admins": 4,
    "effective_rpm_limit": 60,
    "requests_last_minute": 14,
    "admins": [
      {
        "pilot_id": 10,
        "if_user_id": "uuid-10",
        "is_valid": true,
        "invalid_reason": null,
        "is_pending": false,
        "expires_at": "2026-11-28T19:00:00Z",
        "is_expired": false,
        "scope": "openid profile offline_access",
        "updated_at": "2026-11-28T18:30:00Z",
        "cooldown_until": null,
        "requests_last_minute": 14
      }
    ]
  },
  "meta": {
    "timestamp": "2026-11-28T19:00:10Z",
    "request_id": "req_12347"
  }
}
```
- **Error Responses:**
  - `401 Unauthorized` / `403 Forbidden`: Missing/invalid token or a token without the `if_login` scope.

---

### 3.7. Discord Announcements

> Full cross-service architecture, MySQL schema, and Oryxie sync specification: [`docs/discord-announcements-sync.md`](./discord-announcements-sync.md).

#### `GET /api/v1/announcements`

Returns synced Discord announcements from the shared `discord_announcements` table. Results are cached for **300 seconds** (5 minutes).

- **Auth Required:** Yes (`read` scope).
- **Query Parameters:**
  - `feed` (string, optional, default `announcements`): `announcements` or `route_news`.
  - `limit` (integer, optional, default `25`): Minimum `1`, maximum `100`.
  - `pinned_only` (boolean, optional, default `false`): Return only pinned posts when `true`.

- **Response (200 OK):**

```json
{
  "success": true,
  "data": {
    "feed": "announcements",
    "posts": [
      {
        "id": "1304829103849102345",
        "feed": "announcements",
        "channelId": "789012",
        "guildId": "123456",
        "title": "Infinite Flight LIVE Operations & Fleet Expansion",
        "body": "As Qatari Virtual continues to grow...",
        "author": {
          "name": "Qatari Virtual Executive Team",
          "avatar": "https://cdn.discordapp.com/avatars/123/abc.png?size=128",
          "role": "Staff Announcement"
        },
        "images": [],
        "embeds": [],
        "reactions": [
          { "emoji": "🇶🇦", "count": 42 }
        ],
        "discordUrl": "https://discord.com/channels/123456/789012/1304829103849102345",
        "pinned": true,
        "publishedAt": "2026-10-28T14:00:00Z",
        "editedAt": null
      }
    ]
  },
  "meta": {
    "timestamp": "2026-12-09T09:00:00Z",
    "request_id": "req_01hxyz999",
    "cached": true,
    "cache_age_seconds": 12.4
  }
}
```

- **Error Responses:**
  - `401 Unauthorized`: Missing or invalid Bearer token.
  - `403 Forbidden`: Token does not have the required `read` scope.
  - `422 Unprocessable Content`: Invalid query parameters.
  - `503 Service Unavailable`: Database unavailable and no stale cached response is available.

The endpoint may serve stale cached results when the database is temporarily unavailable. If neither fresh data nor a cached response is available, it returns `503`.

---
