# OryxGate Tasks & Sprints Execution Plan

## 1. Execution Philosophy

This document decomposes the implementation of **OryxGate** into granular, testable, and bite-sized units of work. In strict accordance with **Spec-Driven Development (SDD)**:
- **No implementation code is written without prior tests.**
- Each task defines concrete **Dependencies** and measurable **Acceptance Criteria (AC)**.
- Work is organized into 7 focused sprints progressing from foundational plumbing to live production verification.

---

## 2. Dependency Graph

```mermaid
flowchart TD
    subgraph Sprint1 ["Sprint 1: Foundation & Gateway Auth"]
        T1_1["1.1 pyproject.toml & Tooling"] --> T1_2["1.2 Config & Settings"]
        T1_2 --> T1_3["1.3 Bearer Auth Middleware"]
        T1_3 --> T1_4["1.4 FastAPI App & Health Route"]
        T1_4 --> T1_5["1.5 Auth & Health E2E Tests"]
    end

    subgraph Sprint2 ["Sprint 2: Database & Multi-Admin OAuth Pool"]
        T1_5 --> T2_1["2.1 aiomysql Database Pool"]
        T2_1 --> T2_2["2.2 live_if_oauth_tokens Model & Validity"]
        T2_2 --> T2_3["2.3 TokenManager Pool & Rotation"]
        T2_3 --> T2_4["2.4 Token Manager Integration Tests"]
        T2_3 --> T2_5["2.5 Admin PKCE & Pool Status Routes"]
    end

    subgraph Sprint3 ["Sprint 3: Upstream Clients & Cache"]
        T1_5 --> T3_1["3.1 Async In-Memory TTL Cache"]
        T2_4 --> T3_2["3.2 IF v3 Client (429 Backoff)"]
        T3_1 --> T3_3["3.3 IF v2 Client (orjson)"]
        T1_2 --> T3_4["3.4 Crew Center PHP Client"]
        T3_2 & T3_3 & T3_4 --> T3_5["3.5 Upstream Mocked Test Suite"]
    end

    subgraph Sprint4 ["Sprint 4: Live Fleet Fusion Engine"]
        T3_5 --> T4_1["4.1 Fleet Domain Models"]
        T4_1 --> T4_2["4.2 Callsign & Token Normalizer"]
        T4_2 --> T4_3["4.3 Corridor Scorer & Null Island Filter"]
        T4_3 --> T4_4["4.4 Pass 1 Match (Reg & Callsign)"]
        T4_4 --> T4_5["4.5 Pass 2 Match (Pilot, Model, Corridor)"]
        T4_5 --> T4_6["4.6 Stopped/TOD Detection & Semaphore(2)"]
        T4_6 --> T4_7["4.7 Fusion Engine Unit Tests"]
    end

    subgraph Sprint5 ["Sprint 5: REST Fleet Endpoints"]
        T4_7 --> T5_1["5.1 GET /api/v1/fleet/live (15s Debounce)"]
        T5_1 --> T5_2["5.2 GET /api/v1/fleet/stopped"]
        T5_1 --> T5_3["5.3 GET /api/v1/fleet/aircraft/{id}"]
        T5_1 --> T5_7["5.7 GET /api/v1/fleet/events"]
        T3_2 --> T5_8["5.8 POST .../claim & .../release"]
        T3_3 --> T5_4["5.4 GET /flights/{id}/route & flightplan"]
        T3_1 --> T5_5["5.5 Cache Stats & Invalidate Routes"]
        T5_2 & T5_3 & T5_4 & T5_5 & T5_7 & T5_8 --> T5_6["5.6 Fleet REST E2E Tests"]
    end

    subgraph Sprint6 ["Sprint 6: Crew Center & Pilot Endpoints"]
        T3_4 --> T6_1["6.1 POST /api/v1/pireps"]
        T3_4 --> T6_2["6.2 GET /api/v1/aircraft/catalog"]
        T2_1 & T3_3 --> T6_3["6.3 Pilot Lookup, Flights & Identify"]
        T6_1 & T6_2 & T6_3 --> T6_4["6.4 PIREP & Pilot E2E Tests"]
    end

    subgraph Sprint7 ["Sprint 7: Live Verification & Cutover"]
        T5_6 & T6_4 --> T7_1["7.1 Live Audit CLI (verify_live.py)"]
        T7_1 --> T7_2["7.2 Snapshot Capture Tool (capture_snapshot.py)"]
        T5_6 & T6_4 --> T7_3["7.3 Dev Verification Web UI (OryxGate vs IF Live)"]
        T7_2 & T7_3 --> T7_4["7.4 Discord Bot Oryxie Cutover & Verification"]
    end
```

---

## 3. Sprint Breakdown & Task Details

### ✅ Sprint 1: Foundation, Settings, & Gateway Authentication
**Goal:** Create a runnable, container-ready FastAPI skeleton with environment validation, security middleware, and verified health endpoints.

#### `TASK-1.1`: Package Management & Tooling Configuration
- **Description:** Initialize `pyproject.toml` with dependencies (`fastapi`, `uvicorn`, `orjson`, `pydantic`, `pydantic-settings`, `aiohttp`, `aiomysql`, `pytest`, `pytest-asyncio`, `respx`, `ruff`, `mypy`). Set Python target $\ge 3.11$.
- **Dependencies:** None.
- **Acceptance Criteria (AC):**
  - `pyproject.toml` installs cleanly in a virtual environment.
  - `pytest`, `ruff check .`, and `mypy` execute without syntax or dependency errors.

#### `TASK-1.2`: Environment Configuration Schema (`app/config.py`)
- **Description:** Implement `Settings` using `pydantic-settings`. Define settings for `GATEWAY_API_TOKENS`, `ADMIN_API_TOKENS`, `IF_API_KEY`, `IF_ORGANIZATION_ID`, `CC_API_KEY`, `CC_API_BASE_URL`, `DB_HOST`, `DB_USER`, `DB_PASSWORD`, `DB_NAME`.
- **Dependencies:** `TASK-1.1`.
- **Acceptance Criteria (AC):**
  - Settings load correctly from `.env` or system environment.
  - Missing mandatory settings raise descriptive validation errors on startup.
  - Secret fields are masked in string representations.

#### `TASK-1.3`: Gateway Bearer Authentication Middleware (`app/core/security.py`)
- **Description:** Implement FastAPI dependency `get_current_token` and `require_admin`. Verify incoming `Authorization: Bearer <TOKEN>` against configured tokens using constant-time `secrets.compare_digest`.
- **Dependencies:** `TASK-1.2`.
- **Acceptance Criteria (AC):**
  - Valid token returns caller context with assigned scopes (`read`, `write`, `admin`).
  - Missing header returns `401 Unauthorized`.
  - Invalid token returns `401 Unauthorized` in $< 1\text{ms}$.
  - Non-admin token attempting admin-scoped dependency returns `403 Forbidden`.

#### `TASK-1.4`: FastAPI App Factory & Health Endpoint (`app/main.py`)
- **Description:** Initialize FastAPI application with default `ORJSONResponse`, global exception handlers, and wire up `GET /api/v1/health`.
- **Dependencies:** `TASK-1.3`.
- **Acceptance Criteria (AC):**
  - `GET /api/v1/health` responds with `200 OK`, `status: "healthy"`, and uptime without authentication.
  - Unhandled exceptions return standard JSON error envelopes instead of HTML tracebacks.

#### `TASK-1.5`: Sprint 1 Verification Test Suite (`tests/e2e/test_auth.py`, `test_health.py`)
- **Description:** Author E2E tests using `httpx.AsyncClient` asserting all auth edge cases and health response schemas.
- **Dependencies:** `TASK-1.4`.
- **Acceptance Criteria (AC):**
  - 100% test pass rate across valid, invalid, and missing token scenarios.

---

### 🏃 Sprint 2: Database Layer & Multi-Admin OAuth Pool (`TASK-2.1`–`2.4` ✅, `TASK-2.5` pending)
**Goal:** Connect to the shared MySQL database and implement self-healing multi-admin OAuth token management, validity tracking, and key rotation for Infinite Flight v3 (scaling throughput as `valid_admins * 20 req/min` for Pro users).

#### `TASK-2.1`: Asynchronous MySQL Connection Pool (`app/upstream/database.py`)
- **Description:** Implement `DatabaseManager` using `aiomysql.create_pool` with `DictCursor`. Include automatic pool reconnection on `OperationalError`.
- **Dependencies:** `TASK-1.2`.
- **Acceptance Criteria (AC):**
  - Acquires connections from pool, executes parameterized queries, and releases safely.
  - Stale or severed connections reconnect transparently on retry.

#### `TASK-2.2`: OAuth Token Model & Validity Tracking (`app/models/oauth.py`)
- **Description:** Implement `IFLiveTokensModel` matching the `live_if_oauth_tokens` schema without hardcoding `pilot_id = 1`. Support multiple signed-in org admins with validity tracking (`is_valid`, `invalid_reason`). Add `get_valid_tokens`, `list_all_tokens`, `mark_invalid`, and `mark_valid` alongside `get_by_pilot_id`, `save_token`, `update_token`, `delete_token`.
- **Dependencies:** `TASK-2.1`.
- **Acceptance Criteria (AC):**
  - Reads and writes multiple admin tokens with timezone-aware UTC timestamps.
  - Tracks whether each admin's sign-in is valid (`is_valid`) or invalidated (`invalid_reason`).

#### `TASK-2.3`: Multi-Admin OAuth Token Manager, Rotation & Auto-Refresh (`app/services/token_manager.py`)
- **Description:** Build `TokenManager` to manage the pool of signed-in org admin tokens (removing `pilot_id = 1` hardcoding). Rotate across valid tokens (round-robin), check `expires_at < utcnow() + 60s` per token, execute `grant_type=refresh_token` against IF Auth v2 (using `IF_CLIENT_ID`), persist refreshed tokens atomically, and mark revoked/invalid tokens (`invalid_grant`) as `is_valid=False` while failing over to the next valid admin.
- **Dependencies:** `TASK-2.2`.
- **Acceptance Criteria (AC):**
  - Unexpired token in the pool returns stored `access_token` immediately and rotates across valid admins.
  - Expiring token triggers refresh call and updates MySQL atomically.
  - Invalid refresh token for one admin marks that admin `is_valid=False` with reason and fails over to another valid admin; raises descriptive `IFLiveAuthError` only when no valid tokens remain.

#### `TASK-2.4`: Database & Token Manager Integration Tests (`tests/integration/test_token_manager.py`)
- **Description:** Mock IF Auth v2 `/connect/token` responses with `respx` and test multi-admin rotation, auto-refresh, expiration calculation, invalidation/failover, and database synchronization.
- **Dependencies:** `TASK-2.3`.
- **Acceptance Criteria (AC):**
  - Automated tests verify token lifecycle transitions (valid $\rightarrow$ near-expiry $\rightarrow$ refreshed, and revoked $\rightarrow$ marked invalid $\rightarrow$ failover to next admin).

#### `TASK-2.5` (Follow-Up MR): Admin PKCE Sign-In & Pool Status Endpoints (`app/api/v1/auth.py`)
- **Description:** Expose admin OAuth connect/callback endpoints (`GET /api/v1/auth/if/login`, `GET /api/v1/auth/if/callback`) for org admins to sign in with Infinite Flight Connect, plus `GET /api/v1/auth/if/status` to inspect which admin sessions are valid/invalid and current effective rate limit (`valid_admins * 20/min`).
- **Dependencies:** `TASK-2.3`, `TASK-1.3`.
- **Acceptance Criteria (AC):**
  - Org admins can complete PKCE OAuth flow and be added to the active rotation pool (`is_valid=True`).
  - Status endpoint reports per-admin validity without exposing raw tokens.

---

### 🏃 Sprint 3: Upstream Clients & In-Memory Caching Core
**Goal:** Build resilient async client wrappers for IF v2, IF v3, and Crew Center, shielded by an atomic in-memory TTL cache.

#### `TASK-3.1`: Async In-Memory Cache with Locking (`app/core/cache.py`)
- **Description:** Implement an async in-memory cache supporting key-level TTLs and `asyncio.Lock` to eliminate thundering herds on cache misses.
- **Dependencies:** `TASK-1.1`.
- **Acceptance Criteria (AC):**
  - Unexpired items return in $< 1\text{ms}$.
  - Expired items trigger fetcher under lock; concurrent callers await the same refreshed result.
  - Thread-safe stats tracking (hits, misses, hit ratio).

#### `TASK-3.2`: Infinite Flight PublicApi v3 Client with Rate-Limit Backoff (`app/upstream/if_v3_client.py`)
- **Description:** Implement unified `IFLiveClient` for IF PublicApi v3 (both Live Organization and Public Data endpoints, superseding deprecated v2). Wire with `TokenManager`, use `orjson.loads()` for high-throughput deserialization, validate `errorCode == 0`, and implement 429 backoff parsing `(\d+)\s*second` with exponential backoff and max 3 retries.
- **Dependencies:** `TASK-2.3`.
- **Acceptance Criteria (AC):**
  - Supports `list_organization_aircraft`, `get_aircraft_position`, `list_organization_schedules`, `get_sessions`, `get_flights`, `get_flight_route`, `get_flight_plan`, and `get_user_flights`.
  - 1,500+ flight JSON payload deserializes in $< 5\text{ms}$ via `orjson`.
  - 429 response pauses execution for parsed wait time and successfully retries.

#### `TASK-3.3`: ~~High-Throughput Infinite Flight v2 Client~~ *(Consolidated into `TASK-3.2`)*
- **Status:** Superseded by `TASK-3.2` following Infinite Flight's deprecation of Live API v2 (Guide 25.1.0); all public data endpoints (`/sessions`, `/sessions/{sessionId}/flights`, `/sessions/{sessionId}/flights/{flightId}/route`, etc.) are now served via PublicApi v3 in `IFLiveClient`.

#### `TASK-3.4`: Crew Center PHP API Client (`app/upstream/crew_center.py`)
- **Description:** Implement `CrewCenterAPIManager` with `submit_pirep` and `fetch_all_aircraft`.
- **Dependencies:** `TASK-1.2`.
- **Acceptance Criteria (AC):**
  - Formats POST payload correctly for PHP backend.
  - Maps ICAO/names to numeric aircraft IDs.

#### `TASK-3.5`: Upstream Clients Integration Tests (`tests/integration/test_upstream_clients.py`)
- **Description:** Comprehensive mock tests for all Sprint 3 upstream clients (`IFLiveClient`, `CrewCenterAPIManager`, `TokenManager`, `AsyncTTLCache`) asserting payload mapping, error mapping, stale-cache fallback, and retry loops.
- **Dependencies:** `TASK-3.1`, `TASK-3.2`, `TASK-3.4`.
- **Acceptance Criteria (AC):**
  - All upstream client mock tests pass with 100% assertions green.

---

### 🏃 Sprint 4: Live Fleet Fusion Engine Core
**Goal:** Migrate, harden, and benchmark the state fusion engine, TOD detection, and corridor scoring heuristics.

#### `TASK-4.1`: Fleet Domain Models (`app/models/fleet.py`)
- **Description:** Define Pydantic v2 schemas: `LiveAircraftState`, `LiveFleetSnapshot`, `AircraftTelemetry`, `ScheduleMetadata`, `PilotMetadata`.
- **Dependencies:** `TASK-1.1`.
- **Acceptance Criteria (AC):**
  - Fast serialization and strict typing for all consolidated fields.

#### `TASK-4.2`: Normalization & Callsign Tokenizer (`app/services/callsign_normalizer.py`)
- **Description:** Extract `clean_callsign_tokens`: strip suffixes (`HISTORIC`, `CARGO`, etc.), remove spaces/hyphens, expand IATA $\leftrightarrow$ ICAO (`QR` $\leftrightarrow$ `QTR`).
- **Dependencies:** `TASK-4.1`.
- **Acceptance Criteria (AC):**
  - Unit tests prove `"QR 843 HISTORIC"` yields `{"QR843", "QTR843"}`.

#### `TASK-4.3`: Great Circle & Corridor Scorer with Null Island Filter (`app/services/corridor_scorer.py`)
- **Description:** Implement Haversine NM distance, initial bearing, bearing difference, and route corridor excess scoring. Rejects coordinates where `abs(lat) < 0.001` and `abs(lon) < 0.001`.
- **Dependencies:** `TASK-4.1`.
- **Acceptance Criteria (AC):**
  - Null Island coordinates immediately return 0.0 score without skewing distance.
  - Aligned flights along route corridor receive $+200$ bonus; flights $>500\text{ NM}$ off receive $-250$ penalty.

#### `TASK-4.4`: Multi-Pass Association: Pass 1 (`app/services/fleet_fusion.py`)
- **Description:** Implement Pass 1: exact airframe registration matching and active schedule callsign token matching against v2 candidate flights.
- **Dependencies:** `TASK-4.2`.
- **Acceptance Criteria (AC):**
  - Claimed v2 flight IDs are uniquely assigned and never double-allocated.

#### `TASK-4.5`: Multi-Pass Association: Pass 2 (`app/services/fleet_fusion.py`)
- **Description:** Implement Pass 2: scoring unclaimed flights using Pilot User ID, aircraft model/livery match, airborne/ground match, and corridor score.
- **Dependencies:** `TASK-4.3`, `TASK-4.4`.
- **Acceptance Criteria (AC):**
  - Correctly associates flights when pilots use personal callsigns.

#### `TASK-4.6`: Stopped at TOD Detection & Throttling (`app/services/fleet_fusion.py`)
- **Description:** Detect aircraft airborne in v3 but absent in v2 multiplayer. Throttle breadcrumb queries (`/flight/{id}/route`) via `asyncio.Semaphore(2)`. Extract final coordinates, set `speed = 0.0`, `stopped_at_tod = True`, calculate elapsed time.
- **Dependencies:** `TASK-4.5`, `TASK-3.3`.
- **Acceptance Criteria (AC):**
  - Concurrent breadcrumb queries never exceed 2.
  - Final non-zero breadcrumb point accurately populates `latitude`, `longitude`, and `stopped_since`.

#### `TASK-4.7`: Fusion Engine Unit Test Suite (`tests/unit/test_fleet_fusion.py`)
- **Description:** Author comprehensive unit tests covering standard flights, TOD hold detection, non-standard callsigns, and Null Island rejection.
- **Dependencies:** `TASK-4.6`.
- **Acceptance Criteria (AC):**
  - 100% test pass rate across synthetic fleet scenarios.
  - Full fusion pass benchmarks under $20\text{ms}$ for 50 aircraft.

---

### 🏃 Sprint 5: REST Fleet Endpoints & Caching Guardrails
**Goal:** Expose clean, domain-specific endpoints with admin debounce protections.

#### `TASK-5.1`: Consolidated Live Fleet Endpoint (`GET /api/v1/fleet/live`)
- **Description:** Implement route handler. Check snapshot cache. If `force_refresh=true`, require `admin` scope and enforce global 15-second debounce window.
- **Dependencies:** `TASK-4.7`, `TASK-3.1`.
- **Acceptance Criteria (AC):**
  - Cached response served in $< 5\text{ms}$.
  - Non-admin passing `force_refresh=true` receives cached data without upstream bypass.
  - Rapid admin requests within 15s receive cached data with `meta.cached: true`.

#### `TASK-5.2`: Stopped Aircraft Endpoint (`GET /api/v1/fleet/stopped`)
- **Description:** Implement route returning only aircraft where `is_stopped == True` with human-readable duration strings.
- **Dependencies:** `TASK-5.1`.
- **Acceptance Criteria (AC):**
  - Filters parked and cruising aircraft out of payload.

#### `TASK-5.3`: Aircraft Detail Endpoint (`GET /api/v1/fleet/aircraft/{registration_or_id}`)
- **Description:** Implement single-aircraft lookup by case-insensitive registration or UUID.
- **Dependencies:** `TASK-5.1`.
- **Acceptance Criteria (AC):**
  - Matches `A7-APC` and `A7APC`.
  - Non-existent aircraft returns standard `404 Not Found` JSON envelope.

#### `TASK-5.4`: Flight Route & Flight Plan Endpoints (`GET /api/v1/flights/{flight_id}/route`, `/flightplan`)
- **Description:** Implement proxy routes to fetch and cache (TTL 60s) route breadcrumbs and active filed flight plans (waypoints) for a specific flight.
- **Dependencies:** `TASK-3.3`, `TASK-3.1`.
- **Acceptance Criteria (AC):**
  - Serves route breadcrumb points and flight plan waypoints from cache when queried repeatedly within 60s.

#### `TASK-5.5`: Cache Management Routes (`GET /api/v1/cache/stats`, `POST /api/v1/cache/invalidate`)
- **Description:** Implement metrics inspection and admin cache eviction.
- **Dependencies:** `TASK-3.1`, `TASK-1.3`.
- **Acceptance Criteria (AC):**
  - Stats display hits, misses, and hit ratio accurately.
  - Invalidate requires `admin` scope and forces next read to re-poll upstream.

#### `TASK-5.7`: Fleet Events Endpoint (`GET /api/v1/fleet/events`)
- **Description:** Implement route returning state-transition and ACARS events detected across fusion polling cycles (`TAKEOFF`, `LANDING`, `STOPPED_TOD`, `RESUMED`), with `since`, `event_type`, and `limit` filters.
- **Dependencies:** `TASK-5.1`.
- **Acceptance Criteria (AC):**
  - Returns newest-first events matching `since` and `event_type` filters.

#### `TASK-5.8`: Aircraft Claim & Release Endpoints (`POST /api/v1/fleet/aircraft/{registration_or_id}/claim`, `/release`)
- **Description:** Implement write-scoped routes to claim an organization aircraft / assign crew to an IF v3 schedule and release an active claim via the rotating admin token pool.
- **Dependencies:** `TASK-3.2`, `TASK-1.3`.
- **Acceptance Criteria (AC):**
  - Requires `write` scope; updates IF v3 schedule assignment and returns `404`/`409` on invalid or already-claimed aircraft.

#### `TASK-5.6`: Fleet REST API E2E Tests (`tests/e2e/test_fleet_api.py`)
- **Description:** Full endpoint test suite asserting status codes, envelopes, debounce behavior, fleet events, and claim/release flows.
- **Dependencies:** `TASK-5.1` through `TASK-5.8`.
- **Acceptance Criteria (AC):**
  - All E2E route tests pass cleanly.

---

### 🏃 Sprint 6: Crew Center & Pilot Verification Endpoints
**Goal:** Wrap legacy PHP API and database queries into standardized REST endpoints.

#### `TASK-6.1`: PIREP Submission Endpoint (`POST /api/v1/pireps`)
- **Description:** Implement route validating request body with Pydantic and delegating to `CrewCenterAPIManager`.
- **Dependencies:** `TASK-3.4`, `TASK-1.3`.
- **Acceptance Criteria (AC):**
  - Valid payload submits to Crew Center and returns `200 OK` with PIREP ID.
  - Invalid payload returns `422 Unprocessable Entity` with field error details.

#### `TASK-6.2`: Aircraft Catalog Endpoint (`GET /api/v1/aircraft/catalog`)
- **Description:** Implement route returning cached mapping of aircraft names to database IDs.
- **Dependencies:** `TASK-3.4`.
- **Acceptance Criteria (AC):**
  - Returns JSON dictionary mapping (e.g. `{"A359": 14}`).

#### `TASK-6.3`: Pilot Lookup, Flight History & Identification Routes (`GET /api/v1/pilots/{identifier}`, `GET /api/v1/pilots/{if_user_id}/flights`, `POST /api/v1/pilots/identify`)
- **Description:** Implement pilot retrieval by `pilot_id`, `discord_id`, `if_user_id`, or `callsign` (including active flight state), recent/active IF flight history with takeoff timestamps (`since`, `limit`), and multi-method pilot identification/linking (`write` scope).
- **Dependencies:** `TASK-2.1`, `TASK-3.3`.
- **Acceptance Criteria (AC):**
  - Correctly identifies active pilots, returns current flight telemetry or `404 PILOT_NOT_FOUND`, and filters IF flight history by `since` for takeoff verification.

#### `TASK-6.4`: PIREP & Pilot Routes E2E Tests (`tests/e2e/test_pireps_pilots.py`)
- **Description:** End-to-end tests mocking Crew Center and database queries.
- **Dependencies:** `TASK-6.1` through `TASK-6.3`.
- **Acceptance Criteria (AC):**
  - All E2E tests pass cleanly.

---

### 🏃 Sprint 7: Live Verification CLI & Downstream Bot Cutover
**Goal:** Build operational verification tools and connect the Oryxie Discord Bot.

#### `TASK-7.1`: Live Audit & Diff CLI Tool (`scripts/verify_live.py`)
- **Description:** Implement standalone CLI tool comparing raw v3, `live.infiniteflight.com`, and OryxGate consolidated state side-by-side.
- **Dependencies:** `TASK-5.1`.
- **Acceptance Criteria (AC):**
  - Prints terminal comparison table highlighting coordinate and speed deltas.

#### `TASK-7.2`: Telemetry Snapshot Capture Tool (`scripts/capture_snapshot.py`)
- **Description:** Implement capture utility to dump active session payloads into `tests/fixtures/real_world_snapshots/`.
- **Dependencies:** `TASK-3.2`, `TASK-3.3`.
- **Acceptance Criteria (AC):**
  - Dumps valid JSON fixtures usable for automated regression testing.

#### `TASK-7.3`: Developer Verification Web UI (`dev-ui/` or `GET /dev`)
- **Description:** Build a lightweight, dev-only single-page frontend (e.g., static HTML/JS or minimal Vite app) to visually verify OryxGate against `live.infiniteflight.com` and test every API action end-to-end.
- **Dependencies:** `TASK-5.6`, `TASK-6.4`, `TASK-2.5`.
- **Acceptance Criteria (AC):**
  - **Live Fleet & IF Live Diff View:** Displays `/api/v1/fleet/live`, `/stopped`, and `/events` alongside direct `https://live.infiniteflight.com/?flightId=<v2_flight_id>` deep-links, highlighting coordinate/speed deltas, Pass 1/Pass 2 match reasons, and TOD holds.
  - **Action & Endpoint Runner:** Interactive forms/buttons for all actions (`claim`, `release`, `POST /pireps`, `pilots/identify`, `pilots/{if_user_id}/flights`, `cache/invalidate`, `force_refresh`, `auth/if/status`) with bearer token input.
  - **Failure Diagnostics:** Shows exact HTTP status, latency, `request_id`, and upstream layer attribution (Gateway Auth vs. IF v3 Token Pool vs. IF v2 vs. Crew Center vs. MySQL) so issues can be pinpointed immediately.
  - **Safety Guardrail:** Disabled by default in production (enabled only via `APP_ENV=development` or a dedicated dev flag).

#### `TASK-7.4`: Oryxie Discord Bot Integration & Cutover
- **Description:** Update Oryxie Discord bot HTTP client to query OryxGate `/api/v1/fleet/*` instead of direct IF APIs.
- **Dependencies:** `TASK-5.6`, `TASK-7.1`, `TASK-7.3`.
- **Acceptance Criteria (AC):**
  - Discord `/fleet` and `/stopped` slash commands render instantaneously ($< 100\text{ms}$).
  - Upstream IF API 429 rate limits drop to zero.
