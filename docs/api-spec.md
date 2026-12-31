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
        "is_parked": false,
        "v3_state": "InFlight",
        "position_updated_at": "2026-11-04T15:29:40Z",
        "nearest_airport_icao": null,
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
Returns recent state-transition and ACARS events detected across fusion polling cycles (`TAKEOFF`, `LANDING`, `STOPPED`, `STOPPED_TOD`, `RESUMED`).
- **Auth Required:** Yes (`read` scope)
- **Traffic-Gated Background Refresh:** Polling `/fleet/events` also keeps the 180-second background snapshot warmer active so state transitions continue to be detected even if no other fleet endpoints are queried.
- **Query Parameters:**
  - `since` (string, optional): ISO-8601 UTC timestamp; returns events strictly after this timestamp.
  - `event_type` (string, optional): Filter by `TAKEOFF`, `LANDING`, `STOPPED`, `STOPPED_TOD`, or `RESUMED`.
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
  "destination_icao": "EGLL",
  "flight_type": 1,
  "briefing": null
}
```
  *(Note: `schedule_id`, `callsign`, `origin_icao`, and `destination_icao` are optional when claiming an existing open schedule or creating an ad-hoc assignment. `flight_type` (integer, default `1`, Infinite Flight `PersistentFlightType` — the VA uses `1` passenger and `3` cargo) and `briefing` (string, optional, up to 4000 characters) are optional, backward-compatible additions forwarded to Infinite Flight when an ad-hoc schedule is created; existing callers are unaffected.)*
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
- With `MONITOR_ENABLED`, this starts (or restarts) the takeoff timer of the schedule (section 3.8), unless the aircraft is hangared, in maintenance, or has an earlier flight to fly first. The claim succeeds even if the timer cannot be stored; the worker then starts it.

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
- Reorders of one aircraft run one at a time. Claim, takeover, schedule create, schedule update, schedule delete, and the claim and release of a monitor (also the automatic one) take the same per-aircraft lock; update and delete re-read the leg inside it, so a leg claimed in between is refused instead of changed.

#### `POST /api/v1/fleet/aircraft/{registration_or_id}/schedules`
Creates one or more schedules on an aircraft (`live:schedules.write` via the rotating admin token pool), decoupled from `claim`. Used by OryxOps cargo dispatch at Depart time and by the staff schedule planner.
- **Auth Required:** Yes (`write` scope)
- **Path Parameters:**
  - `registration_or_id`: Registration (e.g. `A7-APA` or `A7APA`) or aircraft UUID.
- **Request Body (single leg, flat form):**
```json
{
  "callsign": "QTR8102",
  "origin_icao": "OTHH",
  "destination_icao": "EBLG",
  "flight_type": 3,
  "is_timeless": true,
  "briefing": "QRV CARGO DISPATCH\nMANIFEST #12\n...",
  "crew": [
    { "pilot_if_user_id": "<captain-if-uuid>", "role": 0 },
    { "pilot_if_user_id": "<fo-if-uuid>", "role": 1 }
  ],
  "move_to_top": true
}
```
- **Request Body (several legs, for the planner):** replace the flat fields with an ordered `legs` array of the same objects; `legs` and the flat fields are mutually exclusive (`422` when both or neither are supplied). Every field of a leg is optional except `callsign`, `origin_icao`, and `destination_icao`.
- **Leg fields:**
  - `callsign` (string, 1-32 characters), `origin_icao` / `destination_icao` (string, 1-8 alphanumeric characters).
  - `flight_type` (integer, default `1`): Infinite Flight `PersistentFlightType`; the VA uses `1` (passenger/commercial) and `3` (cargo).
  - `is_timeless` (boolean, default `true`): with `false`, `scheduled_departure_utc` and `scheduled_arrival_utc` are both required and arrival must be strictly after departure; a leg that stays timeless must not carry them (`422` otherwise).
  - `briefing` (string, optional, up to 4000 characters).
  - `crew` (optional, at most 3 entries, no repeated pilots): `{ "pilot_if_user_id": "<uuid>", "role": 0|1 }` where `0` = Captain and `1` = First Officer. With no `crew` the leg is left open for pilots to claim.
  - `move_to_top` (boolean, default `false`): with `true` the new leg is moved directly below the aircraft's assigned block (see the reorder endpoint) so it is flown next; with `false` it stays at the end of the queue (Infinite Flight appends new schedules at the end).
- **Behaviour (one batch under the per-aircraft lock):**
  1. Creates every leg in request order on Infinite Flight (`POST /live/aircraft/{aircraftId}/schedules`), stopping at the first create failure; earlier legs are kept.
  2. When any leg has `move_to_top: true`, a single reorder call moves those legs, in request order, directly below the aircraft's assigned block (see the reorder endpoint), so several of them keep their order. This happens before crew assignment, because the reorder refuses crewed legs.
  3. Assigns each leg's `crew` entries with their explicit `role`, in request order.
  4. **Rollback safety:** a leg that was created but could not be completed (its reorder or crew assignment failed, or an earlier leg's failure stopped the batch before it) is deleted again (`DELETE /live/schedules/{scheduleId}`), so no orphan schedule remains. Legs that reached their requested state are kept. If the rollback delete itself is refused, the orphan is logged. In the flat form the error is raised as-is; in the `legs` form the failed legs are reported with `status: "failed"` (the leg whose step failed carries the error, later rolled-back legs say `Rolled back: an earlier leg failed.`).
  5. Drops the `upstream:v3:schedules` and `fleet:live:snapshot` caches.
- **Times:** a leg that stays timeless must not carry `scheduled_departure_utc` / `scheduled_arrival_utc` (`422`), and a timed leg (`is_timeless: false`) requires both, with arrival strictly after departure.
- **Retries can duplicate legs:** the gateway does not blindly retry create calls, but if the reply is lost after Infinite Flight created a leg (timeout), the leg exists without the gateway knowing. Retrying the same request then creates a second leg. Callers that retry after a timeout should read the aircraft's schedules first and delete any unwanted duplicate via `DELETE /api/v1/fleet/schedules/{schedule_id}`.
- **Response (200 OK, flat form):**
```json
{
  "success": true,
  "data": {
    "aircraft_id": "c1f1076b-df2b-4ba5-8968-3e4dfcf23d9b",
    "registration": "A7-APA",
    "schedule_id": "7df12345-0000-0000-0000-000000000042",
    "flight_type": 3,
    "is_timeless": true,
    "scheduled_departure_utc": null,
    "scheduled_arrival_utc": null,
    "crew": [
      { "pilot_if_user_id": "<captain-if-uuid>", "role": 0 },
      { "pilot_if_user_id": "<fo-if-uuid>", "role": 1 }
    ],
    "moved": true
  }
}
```
  - `moved` is `false` when `move_to_top` was not requested or the leg was already in place (e.g. the aircraft had an empty queue).
- **Response (200 OK, `legs` form):** `data` is `{ aircraft_id, registration, created_count, failed_count, legs: [...] }` with one entry per processed leg, in order:
```json
{
  "success": true,
  "data": {
    "aircraft_id": "c1f1076b-df2b-4ba5-8968-3e4dfcf23d9b",
    "registration": "A7-APA",
    "created_count": 2,
    "failed_count": 1,
    "legs": [
      {
        "index": 0,
        "status": "created",
        "schedule_id": "7df12345-0000-0000-0000-000000000042",
        "callsign": "QTR8102",
        "flight_type": 1,
        "is_timeless": true,
        "scheduled_departure_utc": null,
        "scheduled_arrival_utc": null,
        "crew": [],
        "moved": false,
        "detail": null
      },
      {
        "index": 1,
        "status": "failed",
        "schedule_id": null,
        "callsign": "QTR8103",
        "flight_type": 1,
        "is_timeless": true,
        "scheduled_departure_utc": null,
        "scheduled_arrival_utc": null,
        "crew": [],
        "moved": false,
        "detail": "Infinite Flight v3 client error (HTTP 400)"
      }
    ]
  }
}
```
  - Legs after a failed creation are not attempted and not reported. Earlier created legs are kept and completed. Legs rolled back by a later failure are reported as `failed` with `schedule_id: null`.
- **Error Responses:** `401` unauthenticated, `403` missing `write` scope, `404` unknown aircraft, `422` validation (missing callsign/airports, both or neither body form, timed leg without both times, arrival not after departure, more than 3 crew, invalid role, repeated pilots), `502` Infinite Flight rejected a step (after rollback). In the flat form a reorder refusal surfaces as its documented `404`/`409`/`502`.
- **Infinite Flight limits (from the v3 reference):** up to 3 crew per schedule; callsign 1-32 characters; ICAO 1-8 alphanumeric (stored uppercase); briefing up to 4000 characters. **No queue-length limit per aircraft is documented** in the Live API v3 reference (verified 2026-12-30); the organization schedules feed is paginated at up to 100 per page.

#### `PUT /api/v1/fleet/schedules/{schedule_id}`
Changes the times, callsign or airports of an open leg (Infinite Flight `PUT /live/schedules/{scheduleId}`, same body as create).
- **Auth Required:** Yes (`write` scope)
- **Path Parameters:**
  - `schedule_id`: Schedule UUID.
- **Request Body:** same shape as a create leg without `crew` and `move_to_top`; `callsign`, `origin_icao`, and `destination_icao` are required. `flight_type`, `is_timeless`, and `briefing` keep the leg's current values when omitted. Times are validated against the **merged** values: a leg that stays timeless must not carry times (`422`), and a timed leg needs both times — the one missing from the request is inherited from the leg — with arrival strictly after departure (`422` otherwise):
```json
{
  "callsign": "QTR8102",
  "origin_icao": "OTHH",
  "destination_icao": "EBLG",
  "flight_type": 3,
  "is_timeless": false,
  "scheduled_departure_utc": "2026-12-31T18:30:00Z",
  "scheduled_arrival_utc": "2026-12-31T23:45:00Z",
  "briefing": "Updated dispatch briefing."
}
```
- **Behaviour:**
  1. Reads the organization's open schedules from Infinite Flight (not the cache) to find the leg's aircraft, then takes that aircraft's lock — the same one claim, takeover, reorder and create use — and re-reads the leg inside it, so a leg claimed in between is refused instead of overwritten. Unknown, cancelled or arrived schedule IDs are `404`.
  2. Refuses (`409`) legs that have crew assigned or are in flight (`InFlight`, `Diverted`, `TaxiingToRunway`, `TaxiingToParking`), like delete; crew changes go through claim/takeover/release instead.
  3. Sends `PUT /live/schedules/{scheduleId}` with the leg's stored `flightPlan` (parsed from the JSON string on the read) included again, so Infinite Flight does not wipe the plan on an update that does not mention it, and drops the `upstream:v3:schedules` and `fleet:live:snapshot` caches.
  4. Sending `is_timeless: true` converts a timed leg to timeless; `is_timeless: false` with both times (or one inherited) converts it back.
- **Response (200 OK):** `data` is `{ schedule_id, aircraft_id, callsign, origin_icao, destination_icao, flight_type, is_timeless, scheduled_departure_utc, scheduled_arrival_utc, status }`, with `null` times for timeless legs.
- **Error Responses:** `401`, `403` missing `write` scope, `404` unknown schedule, `409` crewed or in-flight leg, `422` validation (including times on a leg that stays timeless), `502` upstream refusal.

#### `DELETE /api/v1/fleet/schedules/{schedule_id}`
Deletes a schedule from Infinite Flight (`DELETE /live/schedules/{scheduleId}`). Lets OryxOps roll back an IF schedule when a local database commit fails after creation, or clean up an aborted pre-takeoff schedule.
- **Auth Required:** Yes (`write` scope); `force=true` additionally requires the `admin` scope
- **Path Parameters:**
  - `schedule_id`: Schedule UUID.
- **Query Parameters:**
  - `force` (boolean, optional, default `false`): when `true`, delete even a crewed or in-flight leg. Requires `admin` scope; a `write`-only caller passing `force=true` gets `403`.
- **Behaviour:**
  1. Reads the organization's open schedules from Infinite Flight (not the cache) to find the leg's aircraft, then takes that aircraft's lock — the same one claim, takeover, reorder and create use — and re-reads the leg inside it, so a leg claimed in between is refused instead of deleted. Unknown IDs are `404`.
  2. Refuses (`409`) to delete a leg that has crew assigned or is in flight (`InFlight`, `Diverted`, `TaxiingToRunway`, `TaxiingToParking`) unless `force=true`. The rollback inside schedule creation is not affected (it does not go through this endpoint).
  3. Deletes the schedule, then drops the `upstream:v3:schedules` and `fleet:live:snapshot` caches.
- **Response (200 OK):**
```json
{
  "success": true,
  "data": {
    "schedule_id": "7df12345-0000-0000-0000-000000000042",
    "aircraft_id": "c1f1076b-df2b-4ba5-8968-3e4dfcf23d9b",
    "deleted": true
  }
}
```
- **Error Responses:** `401`, `403` missing scope (or `force` without `admin`), `404` unknown schedule, `409` crewed or in-flight leg without `force`, `502` upstream refusal.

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

- With `MONITOR_ENABLED`, the open monitor of the schedule becomes `unassigned` when no crew is left.

#### `POST /api/v1/fleet/aircraft/{registration_or_id}/takeover`
Hands a flight that is stopped in the air to another pilot: removes the current crew from the schedule in progress and assigns the new pilot.
- **Auth Required:** Yes (`write` scope)
- **Request Body:** `{ "pilot_if_user_id": "<IF user UUID>" }`
- **Response (200 OK):** `data` is `{ aircraft_id, registration, schedule_id, assigned_pilot_if_user_id, status: "TAKEN_OVER" }`.
- **Error Responses:**
  - `404 NOT_FOUND`: unknown aircraft.
  - `409 CONFLICT`: the aircraft is not stopped in the air (resumed or landed); it has no schedule in flight; or the flight was already taken over (the schedule has crew and the last pilot is not among them).
- If assigning the new pilot fails, the removed crew is put back.
- With `MONITOR_ENABLED`, the stopped flight's monitor becomes `claimed`.
- How long a flight must have been stopped is the caller's policy (OryxOps requires 6 hours).

#### `POST /api/v1/fleet/refresh`
Drops the cached live data (fleet snapshot, schedules, live flights, positions, flight tracks), so the next read asks Infinite Flight again. The roster, sessions and tracks of parked aircraft stay cached.
- **Auth Required:** Yes (`write` scope)
- **Response (200 OK):** `data` is `{ refreshed, retry_after_seconds }`.
- Shared by all callers and limited to once every 30 seconds; inside that window `refreshed` is `false` and nothing is dropped.

#### `GET /api/v1/fleet/schedules`
Returns all organization schedules from the cached IF v3 schedules feed (`upstream:v3:schedules`, 60s TTL), enriched with resolved airframe `registration`, `status`, `is_assigned`, `crew`, `sequence`, and schedule timestamps (`is_timeless`, `scheduled_departure_utc`, `scheduled_arrival_utc`, `actual_departure_utc`, `actual_arrival_utc`, `updated_at`), sorted by `(aircraft_id, sequence)`.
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
        "sequence": 1,
        "is_timeless": true,
        "scheduled_departure_utc": null,
        "scheduled_arrival_utc": null,
        "actual_departure_utc": null,
        "actual_arrival_utc": null,
        "updated_at": "2026-12-09T11:55:00Z"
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
        "is_timeless": false,
        "scheduled_departure_utc": "2026-12-31T18:30:00Z",
        "scheduled_arrival_utc": "2026-12-31T23:45:00Z",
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
  - `is_timeless` / `scheduled_departure_utc` / `scheduled_arrival_utc` pass the Infinite Flight values through. Infinite Flight reports `0001-01-01T00:00:00Z` for the times of a timeless leg; those are returned as `null`. When the upstream record carries no `isTimeless`, the gateway reports `is_timeless: true` when both times are absent.

#### `GET /api/v1/fleet/aircraft/{registration_or_id}/schedules`
Returns all schedules for a single organization aircraft, backed by the cached IF v3 schedules feed (`upstream:v3:schedules`, 60s TTL) and roster (`upstream:v3:roster`, 300s TTL).
- **Auth Required:** Yes (`read` scope)
- **Path Parameters:**
  - `registration_or_id`: Registration (e.g. `A7-APA` or `A7APA`) or aircraft UUID.
- **Query Parameters:**
  - `unassigned_only` (boolean, optional, default `false`): When `true`, return only unassigned schedules (`is_assigned == false`).
  - `include_inactive` (boolean, optional, default `false`): When `true`, include inactive schedules (`Cancelled`, `Arrived`, `Completed`).
- **Response (200 OK):** Same envelope as `GET /api/v1/fleet/schedules`, including `is_timeless` and the scheduled times (`null` for timeless legs).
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

#### Live Fleet PIREPs (GATE-14)

One place for Oryxie's Live Fleet PIREP rules, so no caller has to implement them or ask the pilot to pick anything.

**Rules** (applied by the gateway, never taken from the caller):

| What | Rule |
| :--- | :--- |
| Flights | Flight log (#108) entries with status `Completed` that landed in the last 72 hours |
| Pilots | Everyone in `pilot_flight_times` (in control) or `crew`, so a flight started by one pilot and landed by another has both. At most two: the two longest in control. Pilot 1 was in control first |
| Time | `flight_time_minutes` rounded half up to whole minutes; two pilots get half each, the odd minute to Pilot 1 |
| Multiplier | Per pilot: `200000` with `activeLifts > 0` in the organization, else `150000` (also when the lookup fails) |
| PIREP | `aircraft_id` 11, `fuel_used` 0, `flight_num` = registration, date = arrival (else departure), UTC |
| Already filed | A pending or accepted PIREP of that pilot with the same departure and arrival, under the registration (or `FLEET` with aircraft 11), dated the flight date or the day after. Each PIREP counts for one flight only |
| Similar | Same pilot, route and date under another flight number: a warning, not a block |

A pilot without an active VA account (`not_linked`) keeps their share: it is not moved to the other pilot.

##### `GET /api/v1/pireps/fleet/flights?if_user_id=`

Read token. The completed flights this Infinite Flight user was a pilot of, newest first. Flight log data rules apply as for `/fleet/flights`: in memory only.

```json
{
  "success": true,
  "data": {
    "complete": true,
    "lift_check_ok": true,
    "flights": [{
      "aircraft_id": "uuid", "flight_id": "uuid", "registration": "A7-BAA",
      "departure": "OTHH", "arrival": "EGLL", "date": "2026-12-30",
      "departed_at": "2026-12-30T06:42:00Z", "arrived_at": "2026-12-30T11:51:00Z",
      "total_time": "05:09", "blocker": null,
      "pilots": [{
        "if_user_id": "uuid", "pilot_id": 7, "callsign": "QRV007", "name": "A Pilot",
        "control_seconds": 10800, "flight_time": "02:35", "multiplier": "200000",
        "has_active_lift": true, "status": "ready", "similar_pirep": false
      }]
    }]
  }
}
```

`status` is `ready`, `filed` or `not_linked`. `blocker` is `no_route` or `no_flight_time` when the flight cannot be filed. `complete` is `false` when an aircraft's log could not be read.

##### `POST /api/v1/pireps/fleet`

Write token. Body: `{"if_user_id": "uuid", "aircraft_id": "uuid", "flight_id": "uuid"}`. The flight is read again, and one PIREP is submitted for every pilot who is `ready`. Calls for one flight run one at a time (one gateway worker).

`data.results` holds one entry per pilot: `pilot_id`, `callsign`, `status` (`filed`, `already_filed`, `not_linked`, `failed`), `flight_time`, `multiplier`, `message`. A failure for one pilot does not stop the other; calling again files only what is missing.

Errors: `403` the user is not a pilot of the flight; `404` unknown aircraft, or no such completed flight in the last 72 hours; `422` the flight has a `blocker`.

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
        "takeoff_at": "2026-11-28T15:24:30Z",
        "fuel_used_kg": 486.2,
        "landing_stats": [
          {
            "timestamp": "2026-11-28T18:05:12Z",
            "max_g_force": 1.18,
            "ground_speed_mps": 61.7,
            "indicated_airspeed_kts": 119.5,
            "latitude": -35.811,
            "longitude": 148.645,
            "centerline_distance_m": 3.4,
            "vertical_speed_mps": -3.0,
            "distance_from_1kft_marker_m": 120.5,
            "ground_roll_distance_m": 920.3,
            "time_since_last_landing_s": 3600.0
          }
        ]
      }
    ]
  }
}
```
  - `fuel_used_kg` and `landing_stats[]` pass the Infinite Flight v3 `/users/{userId}/flights` values through (added upstream 2026-06-01): `fuel_used_kg` is `null` for legacy flights, `landing_stats` is `[]` when unavailable. `vertical_speed_mps` is metres per second; callers convert to feet per minute via `× 196.850394` on display. Served from the 30s `upstream:v3:user_flights:{if_user_id}` cache; raw IF telemetry is never persisted to the database.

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

### 3.8. Monitors & Alerts

Takeoff timers, stopped flights and route alerts, kept by the monitor worker. The rules are in [fleet-fusion-engine.md section 6](./fleet-fusion-engine.md#6-architectural-boundary-observer-and-monitor-owner). All responses use the standard envelope with `meta.timestamp` and `meta.request_id`, and nothing here is cached.

**Monitor object** (all times are UTC):

| Field | Type | Notes |
| :--- | :--- | :--- |
| `schedule_id` | string | Infinite Flight schedule UUID; one monitor per schedule |
| `monitor_type` | `takeoff` \| `stopped` | |
| `aircraft_id`, `registration` | string | |
| `lifecycle` | `monitoring` \| `warned` \| `claimed` \| `unassigned` \| `resolved` | |
| `timer_started_at` | datetime | Start of the takeoff timer, or when the aircraft stopped |
| `parked_icao` | string? | Takeoff timers only |
| `limit_hours` | integer? | Takeoff timers only; the deadline is `timer_started_at + limit_hours` |
| `warning_sent_at`, `warning_attempts` | datetime?, integer | Recorded with `/ack` |
| `claim_user_id` | string? | Infinite Flight user who holds the flight. It stays after an automatic release, so the pilot can be told |
| `alert_channel_id`, `alert_message_id` | string? | Discord IDs, recorded with `/ack` |
| `snapshot` | object? | `callsign`, `origin_icao`, `destination_icao`, `crew_user_ids` when the monitor started |
| `updated_at` | datetime | |

#### `GET /api/v1/monitors`
Lists monitors, last changed first.
- **Auth Required:** Yes (`read` scope)
- **Query Parameters:**
  - `monitor_type` (optional): `takeoff` or `stopped`.
  - `lifecycle` (optional): one of the five values.
  - `registration_or_id` (optional): `A7-APC`, `A7APC` or aircraft UUID.
  - `needs_notification` (boolean, optional): `true` lists what Discord was not told yet: stopped flights in `monitoring` without `alert_message_id`, and takeoff timers in `monitoring` that end within `MONITOR_WARNING_HOURS`. `false` lists the rest.
  - `limit` (integer, optional, default `100`, 1 to 500).
- **Response (200 OK):**
```json
{
  "success": true,
  "data": {
    "count": 1,
    "monitors": [
      {
        "schedule_id": "7df12345-0000-0000-0000-000000000001",
        "monitor_type": "takeoff",
        "aircraft_id": "c1f1076b-df2b-4ba5-8968-3e4dfcf23d9b",
        "registration": "A7-APA",
        "lifecycle": "monitoring",
        "timer_started_at": "2026-12-30T08:00:00Z",
        "parked_icao": "OTHH",
        "limit_hours": 6,
        "warning_sent_at": null,
        "warning_attempts": 0,
        "claim_user_id": "2d65f573-0ceb-4139-bf8c-4ae039367468",
        "alert_channel_id": null,
        "alert_message_id": null,
        "snapshot": {
          "callsign": "QTR101",
          "origin_icao": "OTHH",
          "destination_icao": "EGLL",
          "crew_user_ids": ["2d65f573-0ceb-4139-bf8c-4ae039367468"]
        },
        "updated_at": "2026-12-30T08:00:00Z"
      }
    ]
  },
  "meta": { "timestamp": "2026-12-30T09:00:00Z", "request_id": "req_01hxyz999" }
}
```

#### `GET /api/v1/monitors/{schedule_id}`
One monitor, open or closed. `data` is the monitor object.
- **Auth Required:** Yes (`read` scope)
- **Error Responses:** `404` no monitor for this schedule.

#### `POST /api/v1/monitors/{schedule_id}/ack`
Records what was sent to Discord. Only the fields in the body change. `data` is the monitor object.
- **Auth Required:** Yes (`write` scope)
- **Request Body:**
```json
{
  "warning_sent_at": "2026-12-30T12:00:00Z",
  "warning_attempts": 1,
  "alert_channel_id": "1304829103849102345",
  "alert_message_id": "1304829103849102999"
}
```
- A takeoff timer becomes `warned` when `warning_sent_at` is within its last `MONITOR_WARNING_HOURS`. An earlier reminder is stored and the later one is still due.
- **Error Responses:** `404` no monitor for this schedule; `422` empty body or invalid value.

#### `POST /api/v1/monitors/{schedule_id}/claim`
Gives a stopped flight to a pilot: claims the monitor, then swaps the crew in Infinite Flight. Of two requests at the same time only one succeeds. `data` is the monitor object with `lifecycle: "claimed"`.
- **Auth Required:** Yes (`write` scope)
- **Request Body:** `{ "pilot_if_user_id": "<IF user UUID>" }`
- **Error Responses:**
  - `404`: no monitor for this schedule.
  - `409`: not a stopped flight, already claimed or resolved; or the aircraft is not stopped on this schedule any more (resumed or landed).
  - `429`, `502`, `503`: Infinite Flight failed. After any error past the first check, the monitor returns to what it was and removed crew is put back.

#### `POST /api/v1/monitors/{schedule_id}/release`
Takes all crew off the schedule in Infinite Flight and sets the monitor to `unassigned`. `data` is the monitor object.
- **Auth Required:** Yes (`write` scope)
- **Request Body:** `{ "reason": "force_release" }` (`reason` is optional and only logged)
- A schedule that has no crew any more only changes the monitor.
- A takeoff timer is not released once its flight has departed. A stopped flight can be.
- **Error Responses:** `404` no monitor for this schedule; `409` the monitor is already `unassigned` or `resolved`, the schedule is no longer open, or the flight of a takeoff timer has departed; `429`, `502`, `503` Infinite Flight failed and the monitor is unchanged.

#### `GET /api/v1/alerts`
Status and route availability of every aircraft, by registration.
- **Auth Required:** Yes (`read` scope)
- **Query Parameters:** `needs_route_alert` (boolean, optional): `true` lists aircraft that ran out of routes and were not announced yet, `false` the rest.
- **Response (200 OK):**
```json
{
  "success": true,
  "data": {
    "count": 1,
    "alerts": [
      {
        "aircraft_id": "c1f1076b-df2b-4ba5-8968-3e4dfcf23d9b",
        "registration": "A7-APA",
        "status_text": "PARKED AT OTHH",
        "has_active_routes": false,
        "route_alert_sent": false,
        "updated_at": "2026-12-30T08:00:00Z"
      }
    ]
  },
  "meta": { "timestamp": "2026-12-30T09:00:00Z", "request_id": "req_01hxyz999" }
}
```

#### `POST /api/v1/alerts/{aircraft_id}/ack`
Marks the route alert as sent. No body. `data` is the alert object. If the aircraft has routes again meanwhile, nothing changes.
- **Auth Required:** Yes (`write` scope)
- **Error Responses:** `404` unknown aircraft.

**All of section 3.8:** `401` missing or invalid token, `403` missing scope, `503` the database is unavailable or the tables do not exist yet.

**Environment variables:** `MONITOR_ENABLED`, `MONITOR_INTERVAL_SECONDS`, `MONITOR_HUB_HOURS`, `MONITOR_OUTSTATION_HOURS`, `MONITOR_WARNING_HOURS`, `MONITOR_HUB_ICAOS`, `MONITOR_PARTNER_HUBS`. See [configuration-spec.md](./configuration-spec.md#monitor-worker).
