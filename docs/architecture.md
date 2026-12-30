# OryxGate System Architecture

## 1. Executive Summary

**OryxGate** is an asynchronous API Gateway, state fusion engine, and caching microservice. It sits between external aviation APIs (Infinite Flight Live v2 & v3, Crew Center PHP API, MySQL database) and consumer applications (the Oryxie Discord Bot, future Live Radar WebApps, and operations dashboards).

Its primary responsibilities are:
1. **State Fusion:** Merging fragmented data from Infinite Flight v2 (multiplayer positions) and v3 (organization roster, schedules) into a single, canonical fleet representation.
2. **Rate Limit Shielding & Caching:** Serving downstream clients in `< 5ms` from in-memory cache while strictly adhering to upstream polling limits.
3. **Unified Access & Security:** Enforcing token-based authentication across all downstream requests and managing upstream OAuth2 tokens securely.

---

## 2. High-Level Architecture Topology

```mermaid
flowchart TD
    subgraph Upstream ["Upstream External & Core Services"]
        IF_V3["Infinite Flight API v3<br/>(OAuth, Org Fleet, Schedules, Positions)"]
        IF_V2["Infinite Flight API v2<br/>(Sessions, Flights, Breadcrumbs, Stats)"]
        CC_API["Crew Center API<br/>(PHP Backend: PIREPs, Aircraft Roster)"]
        MYSQL[("MySQL Database<br/>(Pilots, Pireps, Auth Tokens)")]
    end

    subgraph OryxGate ["OryxGate API Gateway (FastAPI)"]
        AuthMiddleware["Token Auth Middleware<br/>(Bearer API Tokens)"]
        
        subgraph Services ["Core Services & Fusion"]
            FusionEngine["Live Fleet Fusion Engine<br/>(State Consolidation & TOD Heuristics)"]
            TokenManager["OAuth Token Manager<br/>(PKCE Exchange & Auto-Refresh)"]
            PirepService["PIREP & Roster Service"]
            DatabaseService["Database Manager<br/>(aiomysql pool)"]
        end

        subgraph Caching ["Caching Layer"]
            MemCache[("In-Memory TTL Cache<br/>(Atomic async locks)")]
            RedisCache[("Redis (Optional Scale-Out)")]
        end

        subgraph Interfaces ["API Delivery Interfaces"]
            RestAPI["REST API (/api/v1/...)"]
        end

        AuthMiddleware --> RestAPI
        RestAPI --> Services

        Services <--> MemCache
        MemCache -.-> RedisCache
    end

    subgraph Consumers ["Downstream Consumer Stack"]
        Bot["Discord Bot (Oryxie)<br/>(Cogs, Slash Commands, Embeds)"]
        WebApp["Web App (Live Radar / Ops)<br/>(Real-time Map, Pilot Rosters)"]
        Scripts["Internal Cron / Automation Tools"]
    end

    %% Upstream connections
    IF_V3 <--> Services
    IF_V2 <--> Services
    CC_API <--> Services
    MYSQL <--> DatabaseService

    %% Downstream connections
    Consumers --> AuthMiddleware
```

---

## 3. Core Subsystems

### A. Authentication & Security Middleware
- **Service-to-Service REST Requests:** Every incoming REST request from server-side clients (e.g. Oryxie Bot, WebApp backend, automated cron jobs) must include an `Authorization: Bearer <GATEWAY_API_TOKEN>` header, validated using constant-time comparison (`secrets.compare_digest`).
- **Configurable Access Tokens:** Support distinct consumer identities (e.g., `ORYXIE_BOT_TOKEN`, `WEBAPP_TOKEN`, `ADMIN_TOKEN`) with scope controls (`read`, `write`, `admin`).
- **Web App Architecture:** The browser frontend queries its own application backend (or reverse proxy), which communicates server-to-server with OryxGate using its dedicated gateway token. Gateway tokens are never distributed to client browsers.

### B. Live Fleet State Fusion Engine
The heart of OryxGate. Infinite Flight does not expose a single fleet endpoint; instead:
- **v3 Roster & Positions:** Provides aircraft registration, priority, rank, persistent ground/air state, and assigned schedules. However, position coordinates can lag and "stopped" states are frequently misreported as active cruise.
- **v2 Live Multiplayer:** Provides true real-time multiplayer telemetry (lat, lon, ground speed, track, altitude, session) and breadcrumb trails. It has no awareness of organization rosters.
- **High-Throughput JSON Parsing:** Uses `orjson` to parse v2 multiplayer payloads (1,500+ flights) in `< 3ms` instead of ~40ms with standard Python `json`.
- **Null Island Filtering:** Explicitly filters out all coordinates within $\pm 0.001^\circ$ of `(0.0, 0.0)` during flight plan parsing and corridor scoring to eliminate corrupted telemetry artifacts.
- **The Fusion Engine:** Matches v2 active flights to v3 organization airframes using a multi-pass heuristic (callsign token extraction, airline IATA/ICAO translation, crew pilot user ID, and route corridor projection).
- **Incident Detection:** Identifies aircraft stopped in the air (e.g., AP+ holding at Top of Descent / TOD or paused) and calculates stopped duration and last known pilot.
- **Stateless Observer Boundary:** The fusion engine only observes. Takeoff timers and stopped flights are stored by the monitor worker (section 6).

### C. Caching Layer & Rate Limit Shielding
Infinite Flight enforces strict polling minimums. OryxGate guarantees compliance by enforcing in-memory TTLs:

| Upstream Resource | Minimum Upstream Rule | OryxGate Cache TTL | Stored Data |
| :--- | :--- | :--- | :--- |
| **Sessions** | 10 minutes | **600 seconds** (10m) | Active multiplayer server session IDs |
| **Multiplayer Flights** | $\ge 15$ seconds | **20 seconds** | All active flights across sessions |
| **Flight Route Breadcrumbs**| $\ge 15$ seconds | **60 seconds** | Historical breadcrumb points for a flight |
| **Aircraft Roster** | 5 minutes | **300 seconds** (5m) | Complete organization airframe inventory |
| **Aircraft Positions (v3)**| 30 seconds | **30 seconds** | Persistence telemetry and last pilot info |
| **Organization Schedules** | Recommended 60s | **60 seconds** | Open and booked schedules list |
| **Organization Members** | Recommended 15m | **900 seconds** (15m)| Roster members for pilot matching |

- **Locking & Thundering Herd Prevention:** If expired, an `asyncio.Lock` ensures that only **one single upstream refetch** occurs, while other incoming requests await the fresh snapshot.
- **`AsyncTTLCache` Interface (`app/core/cache.py`):**
  - Uses monotonic clock (`time.monotonic`) for key-level TTL expiration.
  - `get_or_fetch(key, fetcher, *, ttl=None, force_refresh=False, allow_stale_on_error=True)` returns a `CacheLookupResult` (`value`, `status: "hit" | "miss" | "stale"`, `age_seconds`, `ttl_remaining`), using per-key single-flight coalescing so concurrent misses invoke `fetcher` once (sharing both refreshed results and failure/stale-fallback outcomes across waiters).
  - Supports `get`, `set`, `invalidate`, `invalidate_prefix`, `clear`, `prune_expired`, and thread-safe `stats()` (`hits`, `misses`, `stale_hits`, `hit_ratio`, `active_keys`, `total_keys`).
- **`force_refresh` Guardrails:** Forced cache bypass via `force_refresh=true` is only honored for tokens with `admin` scope and is protected by a global **15-second debounce** window. Non-admin calls or requests within the debounce window receive the cached snapshot.
- **Breadcrumb Batch Throttling:** When multiple aircraft are detected as stopped at the same time, queries to `v2 /flight/{id}/route` are bounded by an `asyncio.Semaphore(2)` to prevent sudden bursts and 429 throttling.

### D. Upstream Client Abstractions & Centralized OAuth Management
- **`IFLiveClient` (PublicApi v3):** Unified high-level client for both Live Organization endpoints and Public Data endpoints (sessions, flights, flight route breadcrumbs, flight plans, user flights — superseding the deprecated Live API v2). Handles Bearer auth via `TokenManager`, `errorCode` envelope validation, fast `orjson` deserialization, and automatic 429 rate-limit backoff (reading `Retry-After` / regex seconds).
- **Multi-Admin OAuth Token Pool & Key Rotation (`live_if_oauth_tokens`):**
  Infinite Flight v3 enforces per-user rate limits (5 req/min standard, **20 req/min per Pro user**). Rather than relying on a single hardcoded `pilot_id = 1` account, OryxGate allows multiple Organization Admins (all Pro users) to sign in and rotates requests across their valid tokens, scaling effective throughput to `signed_in_valid_admins × 20 req/min`.
  - Each signed-in admin token carries organization scopes (`openid profile offline_access live:organizations.read live:aircraft.read live:schedules.read live:schedules.write`).
  - OryxGate's `TokenManager` monitors all valid tokens in `live_if_oauth_tokens` (`is_valid = 1`). Whenever a selected token has `expires_at < utcnow() + 60s`, it automatically invokes the OAuth2 `refresh_token` flow against Infinite Flight Auth v2 and updates MySQL. If an admin's refresh token is revoked or invalid (`invalid_grant`), that admin is marked `is_valid = 0` with `invalid_reason` and `TokenManager` automatically fails over to the next valid admin in the pool.
  - Downstream consumers (Discord bot, WebApp) never deal with IF OAuth tokens—they simply call OryxGate using their standard Gateway Bearer token.
- **`InfiniteFlightAPIManager` (v2):** Async wrapper for public v2 endpoints with auto-reconnecting HTTP sessions and fast `orjson` deserialization.
- **`CrewCenterAPIManager`:** Submits PIREPs and resolves aircraft models to database IDs.
- **`DatabaseManager`:** Manages an `aiomysql` connection pool with automatic retry on operational disconnections.

---

## 4. Reliability & Fault Tolerance

1. **Stale Cache Serving (Graceful Degradation):**
   If Infinite Flight v2 or v3 returns `500 Internal Server Error`, `504 Gateway Timeout`, or network disconnects, OryxGate will log a warning and return the most recent cached snapshot with `cache_status: "stale"` rather than failing downstream requests.
2. **Self-Healing Sessions:**
   Both HTTP client sessions and MySQL connection pools include automated reconnection and retry loops to survive transient network drops.
3. **Structured Error Logging:**
   All unhandled exceptions are caught by global FastAPI exception handlers and mapped to standard error JSON payloads with trace IDs.

---

## 5. Sign-In Service (same process, own hostname)

`app/identity/` is an OpenID Connect provider for Qatari Virtual applications. The gateway process mounts it for `auth.qatarivirtual.com` only, to save resources on the small VPS.

It is one of **two stateful exceptions** to the gateway's stateless boundary (the other is section 6): it stores sessions and authorization codes and upgrades weak `pilots.password` hashes. Gateway code does not handle pilot passwords, and the sign-in code does not read Infinite Flight credentials. See [identity-service-spec.md](./identity-service-spec.md).

---

## 6. Monitor Worker (same process)

`app/services/monitor_worker.py` is one background task, started and stopped by `lifespan()`. It relies on the gateway running a **single worker process**. It is off unless `MONITOR_ENABLED=true`, because its tables are created by hand (`deploy/sql/monitors.sql`).

Every `MONITOR_INTERVAL_SECONDS` (at least 60) it:

1. reads all open schedules and the live snapshot, sharing both with the cache;
2. closes monitors whose flight departed, resumed, landed or was cancelled;
3. starts takeoff timers and stopped flights that are missing;
4. takes the crew off flights whose takeoff timer ran out;
5. updates the status and route availability of each aircraft.

An upstream or database error ends the cycle, or only the flight it concerns, and the next cycle tries again. The rules are in [fleet-fusion-engine.md](./fleet-fusion-engine.md#6-architectural-boundary-observer-and-monitor-owner), the endpoints in [api-spec.md](./api-spec.md#38-monitors--alerts).
