# Upstream Integrations & Data Contracts

OryxGate acts as a secure intermediary and abstraction layer over four upstream systems. This document outlines the protocols, authentication mechanisms, and data contracts for each upstream service.

---

## 1. Infinite Flight Live API v3 & Auth v2

### Overview
- **Auth URL:** `https://api.infiniteflight.com/auth/v2`
- **Base API URL:** `https://api.infiniteflight.com/public/v3`
- **Protocol:** HTTPS, JSON
- **Authentication:** OAuth 2.0 PKCE Authorization Code Grant + Refresh Token rotation.

### Token Flow
```mermaid
sequenceDiagram
    participant User as Pilot / Admin
    participant Gateway as OryxGate
    participant IFAuth as IF Connect (Auth v2)
    participant DB as MySQL Tokens

    User->>Gateway: Initiates Connect Flow
    Gateway->>Gateway: Generate code_verifier & code_challenge (S256)
    Gateway-->>User: Redirect to IF Connect (/connect/authorize)
    User->>IFAuth: Grants Permissions
    IFAuth-->>Gateway: Callback with ?code=...&state=...
    Gateway->>IFAuth: POST /connect/token (code + code_verifier)
    IFAuth-->>Gateway: { access_token, refresh_token, expires_in }
    Gateway->>DB: Save encrypted token row
```

### Multi-Admin OAuth Token Pool & Rotation (`live_if_oauth_tokens`)
Infinite Flight v3 enforces per-user rate limits (5 req/min standard, **20 req/min per Pro user**). Rather than relying on a single hardcoded `pilot_id = 1` account, OryxGate maintains a pool of signed-in **Organization Admin** accounts (all Pro users) in `live_if_oauth_tokens`, scaling effective v3 capacity to `signed_in_valid_admins × 20 req/min`.

- **Pool Loading & Rotation:** OryxGate loads all active, valid admin tokens via `IFLiveTokensModel.get_valid_tokens()` and rotates across them (round-robin) on each `IFLiveClient` request, without hardcoding `pilot_id = 1`.
- **Validity Tracking (`is_valid` / `invalid_reason`):** Each row tracks whether the admin's sign-in session is currently valid (`is_valid = True`) or has been invalidated (`is_valid = False` with `invalid_reason`, e.g. `invalid_grant`).
- **Auto-Refresh & Failover Protocol:** Before issuing a request, `TokenManager` selects the next valid admin in rotation and checks expiration:
  - If `expires_at < utcnow() + 60s`, `TokenManager` automatically calls `/connect/token` with `grant_type=refresh_token` (and configured `IF_CLIENT_ID`).
  - On success, it saves the updated access token, refresh token, and new expiration date back into `live_if_oauth_tokens`.
  - If the refresh token is revoked or invalid (`invalid_grant` / 401), `TokenManager` marks that admin's row `is_valid = False` with the failure reason, logs an alert that re-authorization is needed for that admin, and **automatically fails over to the next valid admin** in the pool. Only if **zero** valid tokens remain does it raise `IFLiveAuthError`.
- **Decoupled Downstream:** Downstream consumers (Discord bot, WebApp) never touch IF OAuth tokens or need individual pilot OAuth sessions; they interact exclusively through OryxGate's API.
- **Server-to-Server (`client_credentials`) Token for Public Data Endpoints:** When `IF_CLIENT_ID` and `IF_CLIENT_SECRET` are configured, `ServerTokenProvider` requests an S2S token from `/connect/token` (`grant_type=client_credentials`, no `scope` parameter) and caches it in memory (refreshing 60s before `expires_in` expiry). `IFLiveClient` routes Public Data endpoints (`/sessions`, `/sessions/{id}/flights`, `/route`, `/flightplan`, `/users/{id}/flights`) through this S2S token so they do not consume the 20 req/min quota of the rotating org-admin `TokenManager` pool (falling back to `TokenManager` if `IF_CLIENT_SECRET` is not configured). If `/connect/token` rejects `client_credentials` (e.g., `HTTP 400 unauthorized_client` while awaiting Infinite Flight S2S approval), `ServerTokenProvider` enters a 300-second cooldown to avoid spamming the auth endpoint, and `IFLiveClient` logs a warning and automatically falls back to the `TokenManager` pilot/admin OAuth pool. Org-scoped endpoints (`/live/organizations/*`, `/live/aircraft/*`) always use the org-admin `TokenManager` pool.

#### `IFLiveTokensModel` Specification (`app/models/oauth.py`)
Provides persistence and retrieval operations on the `live_if_oauth_tokens` MySQL table:

- **Methods:**
  - `get_by_pilot_id(pilot_id: int) -> dict[str, Any] | None`: Retrieves token row by pilot ID. Returned dictionary timestamps (`expires_at`, `created_at`, `updated_at`) are guaranteed to be timezone-aware UTC `datetime` objects.
  - `get_valid_tokens() -> list[dict[str, Any]]`: Retrieves all non-pending token rows where `is_valid = 1`, ordered deterministically (e.g., `pilot_id ASC`) for round-robin rotation.
  - `list_all_tokens() -> list[dict[str, Any]]`: Retrieves all token rows (for admin pool status inspection).
  - `get_by_if_user_id(if_user_id: str) -> dict[str, Any] | None`: Retrieves token row by Infinite Flight user UUID.
  - `get_pending_by_state(state: str) -> dict[str, Any] | None`: Retrieves pending PKCE authorization row matching `pending:<state>:%` literally (escaping SQL `LIKE` metacharacters and verifying the stored state matches `state` exactly).
  - `save_token(pilot_id: int, access_token: str, refresh_token: str, expires_at: datetime | str | int | float, scope: str, if_user_id: str | None = None) -> int`: Upserts token record using `INSERT ... ON DUPLICATE KEY UPDATE`, resetting `is_valid = 1` and `invalid_reason = NULL`. Accepts timezone-aware `datetime`, naive `datetime` (assumed UTC), ISO 8601 string, or unix timestamp, normalizing and persisting in UTC.
  - `update_token(pilot_id: int, access_token: str, refresh_token: str, expires_at: datetime | str | int | float, scope: str) -> int`: Updates access token, refresh token, UTC expiration date, and scope for a given `pilot_id` (and ensures `is_valid = 1`, `invalid_reason = NULL`).
  - `mark_invalid(pilot_id: int, reason: str) -> int`: Marks a signed-in admin's token as invalid (`is_valid = 0`, `invalid_reason = reason`) so it is skipped during rotation until re-authorized.
  - `mark_valid(pilot_id: int) -> int`: Marks a token as valid (`is_valid = 1`, `invalid_reason = NULL`).
  - `update_if_user_id(pilot_id: int, if_user_id: str) -> int`: Updates the Infinite Flight user UUID for a given `pilot_id`.
  - `set_pending(pilot_id: int, state: str, verifier: str) -> int`: Inserts or updates a pending PKCE state record formatted as `pending:<state>:<verifier>`.
  - `delete_token(pilot_id: int) -> int`: Deletes the token row for a given `pilot_id`.
- **Domain Schema (`OAuthTokenRecord`):**
  Pydantic model representing a token record with fields `pilot_id`, `access_token`, `refresh_token`, `expires_at` (timezone-aware UTC), `scope`, `if_user_id`, `is_valid` (bool, default `True`), `invalid_reason` (`str | None`), `created_at`, and `updated_at`. Includes `is_expired(buffer_seconds=60)` and `is_pending` helper properties.

#### `TokenManager` Specification (`app/services/token_manager.py`)
Manages the lifecycle, rotation, validity tracking, and automatic refresh of the signed-in org admin token pool for Infinite Flight v3:

- **Constructor:** `TokenManager(token_model: IFLiveTokensModel, *, client_id: str | None = None, client_secret: str | None = None, auth_base_url: str = "https://api.infiniteflight.com/auth/v2", refresh_buffer_seconds: int = 60, http_client: httpx.AsyncClient | None = None, request_timeout: float = 15.0)`
- **Public Methods:**
  - `get_next_token() -> TokenLease`: Selects the next valid, non-pending admin token via round-robin rotation, refreshes if expiring within 60s, marks invalid & fails over to the next valid admin on `invalid_grant`/401, and returns `TokenLease(pilot_id, access_token)` (or raises `IFLiveAuthError` if no valid tokens remain).
  - `get_access_token(pilot_id: int | None = None) -> str`: If `pilot_id` is provided, returns/refreshes that specific admin's token; if `None`, delegates to `get_next_token().access_token`.
  - `mark_token_invalid(pilot_id: int, reason: str) -> None`: Marks a token invalid in MySQL (e.g., when `IFLiveClient` receives an unrecoverable 401).
  - `get_pool_status() -> list[dict[str, Any]]`: Returns sanitized per-admin validity status (`pilot_id`, `if_user_id`, `is_valid`, `invalid_reason`, `expires_at`, `is_pending`) without exposing raw tokens.
- **Error Handling (`IFLiveAuthError`):**
  Defined in `app/core/exceptions.py` (and re-exported by `app/services/token_manager.py`). Raised with a descriptive message (and optional `error_code`, `status_code`, `pilot_id`) when no valid admin tokens are available or a targeted `pilot_id` refresh fails. Raw token values are never logged or included in exception messages.


### Rate Limit Handling (429) & `IFLiveClient` (`app/upstream/if_v3_client.py`)
Infinite Flight v3 returns a `429` status when throttled. The response body contains a wait interval string (e.g. `"Please retry after 5 seconds"`).
- OryxGate parses the required wait duration from the `Retry-After` header or response body using regex `(\d+)\s*second` (falling back to exponential backoff `base_backoff * 2^attempt` + jitter).
- When multiple valid admin tokens exist in `TokenManager`, `IFLiveClient` marks the rate-limited `pilot_id` on cooldown and **immediately fails over to the next available admin token without sleeping**. It only sleeps and retries when all valid admin tokens in the pool are on cooldown (up to 3 times before raising `IFLiveRateLimitError`).
- On `401 Unauthorized`, `IFLiveClient` marks the leased admin token invalid via `TokenManager.mark_token_invalid(pilot_id, reason)` and fails over to the next valid admin token in the pool.
- **Response Envelope & Serialization:** PublicApi v3 responses use `{ "errorCode": 0, "result": ... }`. `IFLiveClient` deserializes payloads with `orjson.loads` (`< 5ms` for 1,500+ flight payloads) and raises `IFLiveAPIError` if `errorCode != 0`.
- **Live Organization Endpoints (User Token + Org Scopes):**
  - `GET /live/organizations/{organization_id}/aircraft` (`list_organization_aircraft`, scope `live:aircraft.read`)
  - `GET /live/organizations/{organization_id}/members` (`list_organization_members`, scope `live:members.read`)
  - `GET /live/aircraft/{aircraft_id}/position` (`get_aircraft_position`, scope `live:aircraft.read`)
  - `GET /live/aircraft/{aircraft_id}/flights` (`get_aircraft_flights`, scope `live:aircraft.read`, optional `page` / `pageSize`; in-memory cache only, see "Flight Log Data Rules")
  - `GET /live/organizations/{organization_id}/schedules` (`list_organization_schedules`, scope `live:schedules.read`, paginated `Page` of `Schedule`, auto-paginates when `page` is omitted)
  - `GET /live/aircraft/{aircraft_id}/schedules` (schedules for one aircraft; not wrapped by `IFLiveClient` — the organization feed covers it)
  - `POST /live/aircraft/{aircraft_id}/schedules` (`create_aircraft_schedule`, scope `live:schedules.write`; body per `ScheduleRequest` below — `callsign`, `flightType`, `originIcao`, `destinationIcao`, `isTimeless`, optional `briefing`, and `scheduledDepartureUtc`/`scheduledArrivalUtc` when the leg is timed. Appends to the end of the aircraft's list. Returns the created `Schedule`. Not retried on ambiguous network failures.)
  - `PUT /live/schedules/{schedule_id}` (`update_aircraft_schedule`, scope `live:schedules.write`; same body as create. The schedule's stored `flightPlan` — parsed from the JSON string on the read — is sent again so Infinite Flight keeps it. Returns the updated `Schedule`. Not retried on ambiguous network failures.)
  - `DELETE /live/schedules/{schedule_id}` (`delete_aircraft_schedule`, scope `live:schedules.write`; no body, result is a boolean. Not retried on ambiguous network failures.)
  - `PUT /live/aircraft/{aircraft_id}/schedules/reorder` (`reorder_aircraft_schedule`, scope `live:schedules.write`; only `Scheduled` or `InFlight` statuses can move)
  - `PUT /live/schedules/{schedule_id}/crew/{user_id}` (`assign_schedule_crew`, scope `live:schedules.write`; body `{"role": 0|1}`; at most 3 crew per schedule — HTTP `400` `errorCode: 10` beyond that)
  - `DELETE /live/schedules/{schedule_id}/crew/{user_id}` (`remove_schedule_crew`, scope `live:schedules.write`)
  - `GET /live/aircraft/{aircraft_id}/flights` (`get_aircraft_flights`, scope `live:aircraft.read`, paginated `Page` of `AircraftFlight`; returns the page dict `{items, page, pageSize, totalCount, totalPages}`)
- **Flight Log Data Rules (GATE-12):** Infinite Flight's [usage and data rules](https://infiniteflight.com/guide/developer-reference/api-rules/usage-and-data-rules) forbid storing or accumulating flight history. Flight log responses live only in the in-memory `AsyncTTLCache` (latest response per `(aircraft, page, pageSize)` key, single-flighted across callers) with TTL `CACHE_TTL_FLIGHT_LOG` clamped to **300–3540 seconds**, and are never written to a database, file, or log, and never fetched by a background task.
- **Public Data Endpoints (User Token or Server-to-Server, No Scope Required):**
  - `GET /sessions` (`get_sessions`)
  - `GET /sessions/{session_id}/flights` (`get_flights`)
  - `GET /sessions/{session_id}/flights/{flight_id}/route` (`get_flight_route`)
  - `GET /sessions/{session_id}/flights/{flight_id}/flightplan` (`get_flight_plan`)
  - `GET /users/{user_id}/flights` (`get_user_flights`): `UserFlight` records include `fuelUsedKg` (float?, null for legacy flights) and `landingStats[]` (added upstream 2026-06-01) with `timestamp`, `maxGForce`, `groundSpeed` (m/s), `indicatedAirspeed` (kts), `latitude`, `longitude`, `centerlineDistance` (m), `verticalSpeed` (m/s), `distanceFrom1kftMarker` (m), `groundRollDistance` (m), and `timeSinceLastLanding` (s). Passed through on `GET /api/v1/pilots/{if_user_id}/flights`.
- **Error Hierarchy (`app/core/exceptions.py`):** `IFLiveAPIError` (base structured upstream error) and `IFLiveRateLimitError(IFLiveAPIError)`.

#### PublicApi v3 Payload Contracts & Enums
Per the official Infinite Flight Live API v3 reference (`https://infiniteflight.com/llms/live-api-v3.txt`):
- **`Aircraft` (`GET /live/organizations/{organizationId}/aircraft`):**
  - `id` (uuid): Persistent organization aircraft ID (use as `{aircraftId}` in `/live/aircraft/{aircraftId}/position` and schedule endpoints).
  - `aircraftId` (uuid): Infinite Flight aircraft or livery content identifier (matches `FlightEntry.liveryId` in multiplayer).
  - `registration` (string), `status` (`0 Active, 1 Deleted`), `visibility` (`PersistentAircraftVisibility`: `0 Unknown, 1 Visible, 2 Hangared`), `isFleetActiveSlot` (bool).
  - *Note:* Roster objects contain **no** live position, `isOnGround`, `state`, or pilot fields.
- **`AircraftPosition` (`GET /live/aircraft/{aircraftId}/position`):**
  - `id` (uuid), `state` (`AircraftPersistenceState`: `0 Unknown, 1 OnGround, 2 InFlight, 3 Cancelled, 4 Stopped, 5 Maintenance`), `isOnGround` (bool), `latitude`, `longitude`, `altitude`, `heading`, `speed`, `verticalSpeed`, `lastPilotId` (uuid?), `lastPilotUsername` (string?), `updatedAt` (UTC ISO 8601).
  - *Caching & Throttling:* Per-aircraft position calls are cached for `>= 30s` (`CACHE_TTL_POSITIONS`), bounded by `asyncio.Semaphore(4)`, skipped for hangared aircraft (see [fleet-fusion-engine.md](fleet-fusion-engine.md) section 5b; `visibility == 2`), and degrade gracefully to `None` on individual upstream failures.
- **`OrganizationMember` (`GET /live/organizations/{organizationId}/members`):**
  - `userId` (uuid), `username` (string?), `role` (`0 Member, 1 Admin, 2 Owner`), `joinedAt` (UTC ISO 8601), `activeLifts` (number). Cached for `>= 300s` (`CACHE_TTL_ROSTER`) and used to populate `known_org_member_ids` in `LiveFleetService`.
- **`Schedule` (`GET /live/organizations/{organizationId}/schedules`):**
  - Returns a `Page` (`result.items`, `totalPages`) of open schedules (not `Cancelled` and not `Arrived`), sorted by aircraft then `sequence`.
  - `status` (`ScheduledFlightStatus`: `0 Unknown, 1 Scheduled, 2 Boarding, 3 Boarded, 4 TaxiingToRunway, 6 InFlight, 7 Diverted, 8 Delayed, 9 Cancelled, 10 TaxiingToParking, 11 Arrived` — there is no value 5), `callsign`, `aircraftId` (persistent org aircraft ID), `flightType` (`PersistentFlightType`: `1 Commercial, 3 Cargo`, ...), `originIcao`, `destinationIcao`, `isTimeless` (bool), `scheduledDepartureUtc` / `scheduledArrivalUtc` (`0001-01-01T00:00:00Z` when `isTimeless` is `true`), `briefing` (string?), `crew` (`ScheduleCrewMember[]` with `userId`, `username`, `role` `0 Captain, 1 FirstOfficer`).
  - `ScheduleRequest` (create/update body): `callsign` 1-32 characters, `flightType` valid enum, `originIcao` / `destinationIcao` 1-8 alphanumeric (stored uppercase), `isTimeless` (default `false` upstream; OryxGate always sends it explicitly, defaulting to `true` at the gateway), `scheduledDepartureUtc` / `scheduledArrivalUtc` required unless timeless (arrival must be after departure), `briefing` up to 4000 characters, `flightPlan` up to 16000 characters. Up to 3 crew per schedule; no per-aircraft queue-length limit is documented in the v3 reference.
  - `list_organization_schedules()` returns the pages it has when a later page fails. `strict=True` raises instead; the monitor worker uses it, because a missing schedule means there that the flight is over.
- **`AircraftFlight` (`GET /live/aircraft/{aircraftId}/flights`):**
  - Returns a `Page` (`result.items`, `page`, `pageSize`, `totalCount`, `totalPages`) of the aircraft's flight log, newest first — the same log the app shows for the aircraft.
  - `id` (uuid): flight log entry ID (the Live flight ID for most flights); `aircraftId` (persistent org aircraft ID); `organizationId`; `callsign` (the registration flown at the time of the flight); `originIcao` / `destinationIcao` (nullable; destination is the nearest airport at the last update); `actualDepartureUtc` / `actualArrivalUtc` (nullable UTC ISO 8601; arrival is null while the flight is active); `status` (`AircraftFlightStatus`: `0 Active, 1 Completed, 2 Cancelled` — also used when the aircraft crashed); `flightTimeMinutes` (double); `airframeTimeMinutes` (double, total airframe time at the last update).
  - `crew` (`AircraftFlightCrewMember[]` with `userId`, `username`): each pilot who flew the leg, in the order they joined.
  - `pilotFlightTimes` (`PilotFlightTime[]` with `userId`, `username`, `flightTimeSeconds`, `startSeconds`, `endSeconds` nullable): one entry per period a pilot was in control, in time order. A pilot who flies, leaves, and returns has several entries; sum `flightTimeSeconds` per `userId` for the pilot's total on the leg.
  - *Caching & data rules:* on demand only; cached in memory per `(aircraft, page, pageSize)` with TTL clamped to 300–3540 seconds; never stored, accumulated, or logged (see "Flight Log Data Rules" above).
- **`UserFlight` (`GET /users/{userId}/flights`):** logbook of a user: `created`, `callsign`, `totalTime` (minutes), `originAirport`, `destinationAirport`. It has no takeoff time, and `aircraftId` is the aircraft type.
- **`FlightEntry` (`GET /sessions/{sessionId}/flights`):**
  - `flightId`, `userId`, `aircraftId` (aircraft type UUID), `liveryId` (livery/aircraft content UUID), `username`, `virtualOrganization`, `callsign`, `latitude`, `longitude`, `altitude`, `speed`, `verticalSpeed`, `track`, `heading`, `lastReport`, `pilotState`, `isConnected`. (Does not include `sessionName` or `isOnGround`.)

---

## 2. Infinite Flight Live API v2 (Deprecated — Superseded by PublicApi v3)

> [!NOTE]
> Per Infinite Flight Developer Reference Guide `25.1.0`, Live API v2 (`?apikey=...`) is **deprecated** and new v2 API keys are no longer issued. All public data endpoints are now served through **PublicApi v3** (`https://api.infiniteflight.com/public/v3`) via `IFLiveClient` using OAuth2 Bearer tokens:
> - `v2 /sessions` $\rightarrow$ `v3 /sessions`
> - `v2 /flights/{sessionId}` $\rightarrow$ `v3 /sessions/{sessionId}/flights`
> - `v2 /flight/{flightId}/route` $\rightarrow$ `v3 /sessions/{sessionId}/flights/{flightId}/route`
> - `v2 /sessions/{sessionId}/flights/{flightId}/flightplan` $\rightarrow$ `v3 /sessions/{sessionId}/flights/{flightId}/flightplan`
> - `v2 /users/{userId}/flights` $\rightarrow$ `v3 /users/{userId}/flights`

---

## 3. Crew Center (CC) PHP API

### Overview
- **Base URL:** Configured via `CC_API_BASE_URL`
- **Protocol:** HTTPS
- **Authentication:** Query parameter `?apikey=<CC_API_KEY>`

### Endpoints
#### `POST /pireps`
Submits a pilot report for verification and hour logging.
- **Form Data Fields:**
  - `pilotid` (integer): Pilot database ID.
  - `flightnum` (string): Flight number without airline prefix (e.g. `"1234"`).
  - `departure` (string): 4-letter ICAO code.
  - `arrival` (string): 4-letter ICAO code.
  - `flighttime` (string): Duration formatted as `HH:MM`.
  - `date` (string): `YYYY-MM-DD`.
  - `aircraft` (integer): Internal aircraft ID.
  - `fuel` (float): Fuel consumed in kg/lbs.
  - `multi` (string, optional): Event multiplier name.

#### `GET /aircraft`
Returns the active aircraft catalog for the virtual airline, mapping human-readable names and ICAO types to numeric database IDs.

#### `CrewCenterAPIManager` Specification (`app/upstream/crew_center.py`)
- **Constructor:** `CrewCenterAPIManager(base_url: str, api_key: str | SecretStr, *, http_client: httpx.AsyncClient | None = None, request_timeout: float = 15.0)`
- **Methods:**
  - `submit_pirep(*, pilot_id: int, flight_num: str, departure: str, arrival: str, flight_time: str, date: str, aircraft_id: int, fuel_used: float, multiplier: str | None = None) -> dict[str, Any]`: Sends form-encoded `POST /pireps?apikey=<CC_API_KEY>` and returns `{"status": int, "pirep_id": int | None, "message": str}`.
  - `fetch_all_aircraft() -> dict[str, int]`: Sends `GET /aircraft?apikey=<CC_API_KEY>` and normalizes ICAO codes and aircraft names to numeric database IDs.
- **Error Handling (`CrewCenterAPIError`):** Defined in `app/core/exceptions.py` (and re-exported by `app/upstream/crew_center.py`). Raised on HTTP timeouts (`504`), network errors (`502`), non-2xx HTTP statuses, invalid JSON, or PHP error envelopes (`success: false`, non-zero `status`, or non-empty `error`), without ever exposing `CC_API_KEY` in logs or exception messages.

---

## 4. MySQL Database (`aiomysql`)

### Overview
OryxGate communicates directly with the shared MySQL database for pilot verification, token persistence, and analytics. Connection pooling and query execution are managed by `DatabaseManager` in `app/upstream/database.py`.

### Connection Management & Specification (`DatabaseManager`)
- **Connection Pool:** Uses `aiomysql.create_pool` with `minsize=1`, `maxsize=10`, `autocommit=True`, and `charset="utf8mb4"`.
- **Cursor Type:** `aiomysql.DictCursor` by default, ensuring all query rows return as `dict[str, Any]` mappings.
- **Configuration:** Reads credentials from `Settings` (`DB_HOST`, `DB_PORT`, `DB_USER`, `DB_PASSWORD`, `DB_NAME`).
- **Lifecycle Methods:**
  - `connect() -> None`: Initializes the connection pool if not already established. Thread-safe/async-safe with `asyncio.Lock`.
  - `close() -> None`: Gracefully drains and closes the connection pool via `pool.close()` and `await pool.wait_closed()`.
- **Query Execution API:**
  - `acquire() -> AsyncIterator[aiomysql.Connection]`: Context manager acquiring a connection from the pool and releasing it safely in a `finally` block.
  - `fetch_one(query: str, params: tuple | list | dict | None = None) -> dict[str, Any] | None`: Acquires a connection, executes the parameterized read query using `DictCursor`, and returns a single dictionary or `None`. Retries once transparently on `OperationalError`.
  - `fetch_all(query: str, params: tuple | list | dict | None = None) -> list[dict[str, Any]]`: Acquires a connection, executes the parameterized read query using `DictCursor`, and returns a list of dictionaries. Retries once transparently on `OperationalError`.
  - `execute(query: str, params: tuple | list | dict | None = None) -> int`: Acquires a connection, executes a mutation statement (INSERT, UPDATE, DELETE), and returns `cursor.rowcount`. If an `OperationalError` occurs, the pool is re-established for future queries, but the statement itself is **never silently retried** to avoid duplicate write side-effects under `autocommit=True`; the error is surfaced to the caller.
  - `ping() -> bool`: Executes `SELECT 1` to verify database reachability and liveness; returns `True` if successful, `False` on failure.
- **Self-Healing Reconnection Strategy & Stampede Protection:**
  - **Connection Staleness Filtering (`is_disconnect_error`):** Pool teardown and rebuild are restricted strictly to actual network connection severing and server-gone error codes (`2002`, `2003`, `2005`, `2006`, `2013`, `2055`). Server-side contention and concurrency `OperationalError` codes (e.g. `1213` Deadlock, `1205` Lock wait timeout, `1040` Too many connections) **never** trigger pool teardown or rebuilding, and are propagated directly to the caller.
  - **Pool Generation Marker:** The manager tracks a monotonic `_pool_generation` counter. Callers capturing an `OperationalError` pass their observed `failed_generation` to `_reconnect()`. If `_pool_generation > failed_generation` upon acquiring `_lock`, the rebuild is bypassed as a no-op because another concurrent caller has already renewed the pool.
  - **Read-Path Transparent Retry:** When executing read queries (`fetch_one`, `fetch_all`, `ping`), disconnect `OperationalError` codes trigger `_reconnect(failed_generation)` and transparently retry the query up to 1 time.
  - **Write-Path Safety:** For disconnect errors during `execute()`, `_reconnect(failed_generation)` is triggered to ensure subsequent operations acquire a healthy pool, but surfaces the underlying `OperationalError` without re-executing the statement to prevent duplicate mutation.
  - **Non-Operational Failures:** Syntax, constraint, or table errors (`ProgrammingError`, `IntegrityError`) are never retried and bubble up immediately.

### Fleet Livery Sync (`app/services/livery_sync.py`)
Apps name an airframe's type by matching its livery ID to `aircraft.ifliveryid`. The weekly sync adds the rows that are missing for liveries the organization fleet flies.

- **Sources:** organization aircraft (`aircraftId` is the livery ID; `status` 1 = deleted, skipped) and `GET /aircraft/liveries` (`id`, `aircraftID`, `aircraftName`, `liveryName`), read with the server token.
- **Insert only:** existing rows are never updated or deleted. IDs compare case-insensitively, and each insert repeats the check, so a second run adds nothing.
- **Template row:** `icao`, `rankreq`, `awardreq` and `codeshare` are copied from an existing row of the same aircraft model (`ifaircraftid`, else the same `name` ignoring a `ceo` suffix), preferring a Qatar livery, then the lowest `id`. Rows whose `icao` is `XXXX` or empty do not count.
- **New rows are inactive:** `status = 0`, `notes = ''`. Staff enable them in Crew Center.
- **Skipped and reported:** a livery Infinite Flight does not list, or a model with no template row.
- **Failures:** an upstream or database error stops the run. Rows already inserted stay; the next run adds the rest.

### Key Table Schemas

#### Table: `pilots`
| Column | Type | Description |
| :--- | :--- | :--- |
| `id` | `int (PK)` | Internal pilot ID |
| `callsign` | `varchar(120)`| VA callsign (e.g. `QRV101`) |
| `name` | `text` | Full name |
| `ifc` | `text` | Infinite Flight Community profile link |
| `ifuserid` | `varchar(36)` | IF public UUID |
| `discordid`| `varchar(30)` | Discord snowflake ID |
| `transhours`| `int` | Historical transfer hours in seconds |
| `status` | `int` | 1 = Active, 0 = Inactive |

#### Table: `live_if_oauth_tokens`
Stores the OAuth 2.0 PKCE tokens for signed-in Organization Admins used to communicate with Infinite Flight v3. All valid admin rows (`is_valid = 1`) participate in round-robin key rotation.

| Column | Type | Description |
| :--- | :--- | :--- |
| `pilot_id` | `int (PK)` | Internal pilot database ID of the signed-in org admin |
| `access_token` | `text` | Current IF v3 Bearer access token (or `pending:<state>:<verifier>`) |
| `refresh_token`| `text` | OAuth2 offline refresh token |
| `expires_at` | `datetime` | UTC expiration timestamp of the access token |
| `scope` | `text` | Authorized scopes string |
| `if_user_id` | `varchar(36)` | Infinite Flight user UUID |
| `is_valid` | `tinyint(1)` | `1` = Valid/Active in rotation pool, `0` = Invalid/Revoked (needs re-auth) |
| `invalid_reason` | `varchar(255)` | Nullable error reason when `is_valid = 0` (e.g. `invalid_grant`) |
| `created_at` | `datetime` | Token creation timestamp |
| `updated_at` | `datetime` | Last token refresh / update timestamp |

#### Table: `if_schedule_monitor_state`
Takeoff timers and stopped flights, one row per schedule. Only OryxGate writes it. Created by hand from `deploy/sql/monitors.sql`; the application never runs DDL. All times are UTC.

| Column | Type | Description |
| :--- | :--- | :--- |
| `schedule_id` | `varchar(64) (PK)` | Infinite Flight schedule UUID |
| `monitor_type` | `varchar(16)` | `takeoff` or `stopped` |
| `aircraft_id` | `varchar(64)` | Organization aircraft UUID |
| `registration` | `varchar(32)` | Airframe registration |
| `lifecycle` | `varchar(16)` | `monitoring`, `warned`, `claimed`, `unassigned` or `resolved` |
| `timer_started_at` | `datetime` | Start of the timer, or when the aircraft stopped |
| `parked_icao` | `varchar(8)` | Nullable, takeoff only |
| `limit_hours` | `int` | Nullable, takeoff only |
| `warning_sent_at` | `datetime` | Nullable |
| `warning_attempts` | `int` | Default 0 |
| `claim_user_id` | `varchar(64)` | Nullable, Infinite Flight user UUID |
| `alert_channel_id`, `alert_message_id` | `varchar(32)` | Nullable, Discord IDs |
| `snapshot_json` | `text` | Nullable; callsign, route and crew when the monitor started |
| `updated_at` | `datetime` | Set by OryxGate |

Index: `(monitor_type, lifecycle)`.

#### Table: `if_aircraft_alerts`
Status and route availability, one row per aircraft. Only OryxGate writes it.

| Column | Type | Description |
| :--- | :--- | :--- |
| `aircraft_id` | `varchar(64) (PK)` | Organization aircraft UUID |
| `registration` | `varchar(32)` | Airframe registration |
| `status_text` | `varchar(128)` | e.g. `PARKED AT OTHH` |
| `has_active_routes` | `tinyint(1)` | Whether an open schedule is left |
| `route_alert_sent` | `tinyint(1)` | Whether running out of routes was announced |
| `updated_at` | `datetime` | Set by OryxGate |

#### Table: `pireps`
| Column | Type | Description |
| :--- | :--- | :--- |
| `id` | `int (PK)` | PIREP ID |
| `flightnum`| `text` | Callsign / flight number |
| `departure`| `varchar(4)` | Departure ICAO |
| `arrival` | `varchar(4)` | Arrival ICAO |
| `flighttime`| `int` | Flight duration in seconds |
| `pilotid` | `int (FK)` | Pilot ID |
| `status` | `int` | 0 = Pending, 1 = Accepted, 2 = Rejected |
| `date` | `date` | Flight completion date |
| `fuelused` | `int` | Fuel used |
