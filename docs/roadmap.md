# OryxGate Implementation Roadmap

This document outlines the phased delivery roadmap for **OryxGate**. In accordance with Spec-Driven Development, each phase requires comprehensive test suites before implementation code is finalized.

---

## Milestone Overview

```mermaid
flowchart LR
    P1["Phase 1:<br/>Scaffolding & Auth"] --> P2["Phase 2:<br/>Upstream & Cache"]
    P2 --> P3["Phase 3:<br/>Fleet Fusion Engine"]
    P3 --> P4["Phase 4:<br/>REST Fleet Endpoints"]
    P4 --> P5["Phase 5:<br/>Crew Center & DB"]
    P5 --> P6["Phase 6:<br/>Downstream Integration"]
```

---

## Phase 1: Scaffolding, Configuration, & Token Auth

**Objective:** Establish the FastAPI application skeleton, environment management, and token authentication middleware.

- [x] Create `pyproject.toml` and lock dependencies (`fastapi`, `uvicorn`, `orjson`, `pydantic-settings`, `aiohttp`, `aiomysql`, `pytest`, `pytest-asyncio`, `respx`).
- [x] Configure `app/config.py` using `pydantic-settings` for all environment variables (TASK-1.2).
- [x] Implement Bearer authentication and security dependencies in `app/core/security.py` (TASK-1.3).
- [x] Implement `GET /api/v1/health` and FastAPI application setup (TASK-1.4).
- [x] Author E2E test suite for auth & health routes (`tests/e2e/test_auth.py`, `tests/e2e/test_health.py`, TASK-1.5).

---

## Phase 2: Database, OAuth Pool, Upstream Clients & Caching

**Objective:** Connect to the shared MySQL database, manage the rotating multi-admin Infinite Flight v3 OAuth pool, and build resilient async clients for IF v2, IF v3, and Crew Center shielded by an in-memory TTL cache.

- [x] Implement `app/upstream/database.py` (`DatabaseManager` async MySQL pool with automatic reconnection).
- [x] Implement `app/models/oauth.py` (`IFLiveTokensModel` with multi-admin validity tracking) and `app/services/token_manager.py` (rotation, auto-refresh, failover).
- [x] Author database and `TokenManager` unit/integration tests (`tests/integration/test_database.py`, `tests/integration/test_token_manager.py`).
- [ ] Implement `app/api/v1/auth.py` (admin PKCE login/callback and `GET /api/v1/auth/if/status`, `TASK-2.5`).
- [ ] Write integration test fixtures mocking IF v2, IF v3, and Crew Center responses using `respx` / `aioresponses`.
- [ ] Test 429 rate-limit backoff handling and retry behavior.
- [ ] Implement `app/core/cache.py` (generic async in-memory TTL cache with locking to prevent thundering herd).
- [ ] Implement `app/upstream/if_v3_client.py` (unified PublicApi v3 client wired to `TokenManager` for Live Organizations & Public Data with `orjson` parsing; supersedes deprecated v2 client).
- [ ] Implement `app/upstream/crew_center.py` (Crew Center PHP API client).

---

## Phase 3: Live Fleet Fusion Engine

**Objective:** Migrate and harden the state fusion engine, TOD holding detection, and corridor scoring heuristics.

- [ ] Author unit tests in `tests/unit/test_fleet_fusion.py`:
  - Tokenization tests for callsign cleanup and airline code translation.
  - Multi-pass flight matching under varied callsigns, registrations, and pilot IDs.
  - Null Island `(0.0, 0.0)` coordinate filtering ($\pm 0.001^\circ$).
  - Stopped in air / AP+ hold detection using breadcrumb points throttled via `asyncio.Semaphore(2)`.
  - Route corridor scoring based on origin/destination Great Circle paths.
- [ ] Implement `app/services/fleet_fusion.py` and `app/models/fleet.py` with typed Pydantic models.
- [ ] Benchmark fusion execution to ensure `< 20ms` processing overhead.

---

## Phase 4: Core REST Fleet Endpoints

**Objective:** Expose clean, domain-specific endpoints for downstream consumers.

- [ ] Author tests in `tests/e2e/test_fleet_api.py`.
- [ ] Implement `GET /api/v1/fleet/live` (with `force_refresh` admin guardrail and 15s debounce).
- [ ] Implement `GET /api/v1/fleet/stopped` (stateless telemetry view of stopped airframes).
- [ ] Implement `GET /api/v1/fleet/aircraft/{registration_or_id}`.
- [ ] Implement `GET /api/v1/fleet/events` (state-transition & ACARS events: `TAKEOFF`, `LANDING`, `STOPPED_TOD`, `RESUMED`).
- [ ] Implement `POST /api/v1/fleet/aircraft/{registration_or_id}/claim` and `POST /api/v1/fleet/aircraft/{registration_or_id}/release`.
- [ ] Implement `GET /api/v1/flights/{flight_id}/route` and `GET /api/v1/flights/{flight_id}/flightplan`.
- [ ] Implement `GET /api/v1/cache/stats` and `POST /api/v1/cache/invalidate`.

---

## Phase 5: Crew Center & Pilot Endpoints

**Objective:** Centralize PIREP submission, aircraft catalog resolution, pilot identification, and flight history.

- [ ] Author unit and integration tests for Crew Center submission and pilot/MySQL queries.
- [ ] Implement `POST /api/v1/pireps`.
- [ ] Implement `GET /api/v1/aircraft/catalog`.
- [ ] Implement `GET /api/v1/pilots/{identifier}`, `GET /api/v1/pilots/{if_user_id}/flights`, and `POST /api/v1/pilots/identify`.

---

## Phase 6: Live Verification Tooling & Downstream Integration

**Objective:** Verify OryxGate end-to-end against `live.infiniteflight.com` and connect the Oryxie Discord Bot and WebApp backend.

- [ ] Build the CLI audit & snapshot tools (`scripts/verify_live.py`, `scripts/capture_snapshot.py`).
- [ ] Build the dev-only Verification Web UI (`TASK-7.3`) to inspect live fleet diffs against `live.infiniteflight.com` and test all API actions/diagnostics interactively.
- [ ] Switch Oryxie Discord bot from direct `IFLiveManager` to querying OryxGate REST endpoints.
- [ ] Validate Discord bot latency reduction and zero rate-limit errors.
- [ ] Provide OpenAPI JSON / Swagger schema to the WebApp frontend team for polling `/api/v1/fleet/live`.
