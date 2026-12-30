# Live Fleet State Fusion Engine Specification

## 1. Overview & Problem Statement

Infinite Flight does not offer a single API providing the real-time operational status of a Virtual Airline's fleet. Instead, data is split across two fundamentally disconnected APIs:

```mermaid
flowchart TD
    subgraph IF_APIs ["Infinite Flight Upstream APIs"]
        v3["v3 Live Organization API<br/>• Persistent airframes & registrations<br/>• Organization schedules & crew bookings<br/>• Positions (lagging / inaccurate stopped states)"]
        v2["v2 Live Multiplayer API<br/>• Live active sessions & flights<br/>• Ground speed, heading, altitude<br/>• Route breadcrumbs (lat/lon history)"]
    end

    subgraph Fusion ["OryxGate Fusion Engine"]
        Normalize["Tokenization & Normalization<br/>(Callsign & Airline ICAO/IATA)"]
        Pass1["Pass 1: Exact Registration & Callsign Match"]
        Pass2["Pass 2: Pilot User ID & Corridor Heuristic Match"]
        StoppedHeuristic["Stopped / AP+ TOD Detection Heuristic"]
        Consolidate["Consolidated LiveAircraftState Snapshot"]
        
        Normalize --> Pass1
        Pass1 --> Pass2
        Pass2 --> StoppedHeuristic
        StoppedHeuristic --> Consolidate
    end

    v3 --> Fusion
    v2 --> Fusion
```

### The Upstream Flaws That Require Fusion
1. **Misreported Stopped State in v3:**
   When a flight is paused or reaches Top of Descent (TOD) and holds on AP+, the v3 persistence API typically continues reporting `state: 2 (IN_FLIGHT)` and retains its last high cruising speed.
2. **Missing Organization Context in v2:**
   The v2 API reports raw multiplayer flights across servers, but has zero knowledge of which flight belongs to which VA airframe or booking.
3. **Pilot Behavior Variations:**
   Pilots often fly VA aircraft using different callsigns (e.g. flying an airframe registered `A7-BCB` with flight callsign `QR843` or an IFC display callsign).

---

## 2. Callsign Normalization & Tokenization

To robustly match flights across systems, callsigns and registrations are parsed into normalized token sets using `clean_callsign_tokens()`:

### Step 1: Strip Suffixes
The following suffixes are stripped:
`HISTORIC`, `CARGO`, `CHARTER`, `VIP`, `FERRY`, `TRAINING`, `TEST`, `OPERATED`, `BY`.

### Step 2: Remove Hyphens & Whitespace
- `A7-BCB` $\rightarrow$ `A7BCB`
- `QR 843` $\rightarrow$ `QR843`
- `QR 843 HISTORIC` $\rightarrow$ `QR843`

### Step 3: Airline Code Expansion (IATA $\leftrightarrow$ ICAO)
Airline designators are bidirectional:
- `QR` $\leftrightarrow$ `QTR`
- `BA` $\leftrightarrow$ `BAW`
- `EK` $\leftrightarrow$ `UAE`
- `EY` $\leftrightarrow$ `ETD`
- `LH` $\leftrightarrow$ `DLH`
- `AF` $\leftrightarrow$ `AFR`

*Example:* A schedule with callsign `QR843` generates tokens `{"QR843", "QTR843"}`. A multiplayer flight with `QTR843` will cleanly match.

---

## 3. Multi-Pass Flight Association Algorithm

The engine associates active v2/v3 `FlightEntry` flights with v3 organization aircraft using a deterministic multi-pass algorithm. Each flight can only be claimed once (`claimed_v2_flight_ids`).

### Pass 0: Direct Persistent Aircraft ID Match (`FlightEntry.flightId == Aircraft.id`)
Per the IF Live API v3 specification, when a pilot flies an organization aircraft in multiplayer, `FlightEntry.flightId` equals the persistent `Aircraft.id`.
- Any visible (non-hangared) organization aircraft whose `id` matches a candidate's `flightId` claims that flight immediately.
- Candidate flights whose `flightId` matches *any* organization `Aircraft.id` are reserved and cannot be claimed by a different aircraft in Pass 1 or Pass 2.

### Pass 1: Direct Registration & Schedule Callsign Matches
For each organization airframe:
1. **Airframe Registration Match:**
   Extract registration tokens (e.g. `A7-APC` $\rightarrow$ `{"A7APC"}`).
   If a v2 candidate's callsign matches, and the pilot matches the airframe's crew or known organization members, claim the flight.
2. **Schedule Callsign Match:**
   If the aircraft has active scheduled flights, extract schedule callsign tokens.
   If candidate callsign matches, and candidate pilot is assigned crew (or a known org member), claim the flight.

### Pass 2: Pilot User ID & Heuristic Scoring
For pilots flying without a matching callsign (e.g. personal callsign):
Each unclaimed v2 flight associated with a known organization pilot is scored against all candidate airframes:

| Heuristic Factor | Condition | Score Delta |
| :--- | :--- | :--- |
| **Base Pilot Match** | Pilot ID matches aircraft assigned crew or `AircraftPosition.lastPilotId` | $+20$ |
| **Aircraft Model Match** | `FlightEntry.liveryId` matches `Aircraft.aircraftId` (or `liveryId`) | $+150$ |
| **Aircraft Model Mismatch**| `FlightEntry.liveryId` contradicts `Aircraft.aircraftId` (or `liveryId`) | $-150$ |
| **Airborne Phase Match** | Both candidate flight and `AircraftPosition` are airborne | $+100$ |
| **Ground Phase Contradiction**| Cruising candidate flight matched to parked ground airframe | $-150$ |
| **Schedule In-Flight** | Open schedule `status` is `InFlight` (`6` in `ScheduledFlightStatus`, or string `"IN_FLIGHT"`) | $+100$ |
| **Schedule Callsign Token**| Callsign token intersection with any schedule | $+200$ |
| **Route Corridor Alignment**| Position within 8% excess of great-circle distance (origin $\rightarrow$ dest) | $+200$ |
| **Route Corridor Reasonable**| Position within 15% excess of great-circle distance | $+100$ |
| **Route Corridor Severe** | Position $> 500\text{ NM}$ off scheduled corridor | $-250$ |
| **Heading Alignment** | Heading within $45^\circ$ of destination bearing while enroute | $+100$ |

The airframe with the highest score $> 0$ wins the flight. Hangared aircraft (`visibility == 2`) are excluded from Pass 1 and Pass 2. Aircraft explicitly marked `Stopped` (`AircraftPersistenceState.Stopped == 4`) are excluded from Pass 2 because resuming a persistent stopped airframe in multiplayer always uses `FlightEntry.flightId == Aircraft.id` (Pass 0), preventing a pilot's unrelated personal/other-VA flight from masking a stopped airframe.

> **Ground Multiplayer State (Persistent Aircraft):** Persistent organization aircraft remain visible in the Infinite Flight v2 multiplayer world on the ground (`ON_GROUND`, `ground_speed == 0`, `flight_id == aircraft_id`) even after the previous pilot parks and disconnects. Therefore, `is_in_multiplayer == True` with `ON_GROUND` and a populated `pilot` metadata **may represent the previous pilot who parked the airframe**, not an active pilot claiming the next flight. Downstream consumers and `/claim` must not treat `ON_GROUND` with a previous `pilot` as an active flight or active claim—only `IN_FLIGHT` / `STOPPED` states or an assigned schedule crew (`schedule.crew`) indicate an active claim.

> **Primary `active_schedule` Selection & Crew Status:** When an airframe has multiple non-inactive schedules (`status` not in `Cancelled`/`Arrived`/`Completed`), `active_schedule` prefers schedules in order: (1) active-status (`InFlight`, `Boarding`, etc.) over `Scheduled`, (2) assigned to the matched pilot (`pilot.user_id`), (3) having any assigned crew (`crew` / `pilotId`) over unassigned schedules, and (4) lowest `sequence` order as tie-breaker. `ScheduleMetadata` exposes `status`, `is_assigned`, `crew`, `sequence`, `is_timeless`, `scheduled_departure_utc`, `actual_departure_utc`, `actual_arrival_utc`, and `updated_at` so consumers can distinguish unassigned schedules from crewed bookings and avoid unassigning legs that have already departed. To inspect all upcoming schedules sorted by `(aircraft_id, sequence)`, consumers use `GET /api/v1/fleet/schedules` or `GET /api/v1/fleet/aircraft/{registration_or_id}/schedules`.

> **Ground / Persistence Visibility Metadata:** `LiveAircraftState` surfaces `is_hangared` (from IF v3 `visibility == 2`), `v3_state` (`Unknown`, `OnGround`, `InFlight`, `Cancelled`, `Stopped`, `Maintenance`), `is_parked` (`state == ON_GROUND` and not hangared, maintenance, or stopped), `position_updated_at` (from IF v3 `AircraftPosition.updatedAt`), and `nearest_airport_icao` (computed from ground telemetry within 25 NM when airport coordinates are supplied; `null` when airborne or invalid). The coordinates come from `app/assets/airports.csv` (large and medium airports from OurAirports), read once per process by `app/services/airports.py`. They also give the corridor scorer the endpoints of a schedule that has none. A hangared aircraft has no v3 position, so its `nearest_airport_icao` is `null`; use `next_departure_icao`.

> **Stopped State & Event Emission:** Whenever an aircraft is seen in multiplayer with valid `(session_id, flight_id)`, OryxGate remembers that last reference in memory so `detect_stopped_aircraft()` can still fetch final route breadcrumbs even when the IF v3 roster omits `flightId`/`sessionId`. If a persistent aircraft matched in Pass 0 sits in multiplayer with `speed == 0` while IF v3 reports `state == 4 (Stopped)`, it is surfaced as `STOPPED` (`v3_state = "Stopped"`, `is_parked = False`). Transitioning into `STOPPED` emits `STOPPED_TOD` when breadcrumbs confirm TOD, or `STOPPED` when breadcrumbs are unavailable—stopped transitions are never silently dropped.

---

## 4. Null Island `(0.0, 0.0)` Coordinate Filtering

Infinite Flight simulator APIs occasionally report corrupt coordinates at `(0.0, 0.0)` ("Null Island") when GPS sync is lost, during initial session handshakes, or in uninitialized flight plan waypoints.
- **Rule:** Any coordinate pair where `abs(lat) < 0.001` and `abs(lon) < 0.001` must be immediately rejected during:
  - Active telemetry ingestion
  - Flight plan route extraction
  - Great circle distance and route corridor scoring
- If a flight's current position is Null Island, the engine falls back to the previous valid position or flags the position as invalid rather than calculating distances against the Gulf of Guinea.

---

## 5. Stopped Aircraft & AP+ TOD Detection Heuristic

When an aircraft is **not hangared** (`visibility != 2`) and is either explicitly marked `Stopped` (`AircraftPersistenceState.Stopped == 4`) or airborne according to v3 `AircraftPosition` persistence (`state == 2 / IN_FLIGHT` or `isOnGround == False`), but **no active multiplayer flight is found in v2**:

```mermaid
flowchart TD
    AirborneCheck{"Airborne in v3 persistence?"}
    InMultiplayer{"Found active in v2 multiplayer?"}
    AirborneCheck -- Yes --> InMultiplayer
    InMultiplayer -- Yes --> ActiveLive["Status: IN_FLIGHT (Active Live)"]
    InMultiplayer -- No --> StoppedCheck["Resolve Flight ID and Session ID"]
    
    StoppedCheck --> Semaphore["Throttle via asyncio.Semaphore(2)"]
    Semaphore --> GetBreadcrumbs["Query v2 /flight/{id}/route"]
    GetBreadcrumbs --> HasBreadcrumbs{"Valid Breadcrumbs returned?"}
    HasBreadcrumbs -- "Yes, last point under 5 min old" --> OnApPlus["Status: IN_FLIGHT (on AP+, not in multiplayer)"]
    HasBreadcrumbs -- "Yes, older" --> UseTOD["Set Lat/Lon/Alt/Speed from final breadcrumb point<br/>stopped_at_tod = True<br/>stopped_since = breadcrumb.date"]
    HasBreadcrumbs -- No --> UseV3["Set Lat/Lon from v3 position<br/>speed = 0.0, vs = 0.0<br/>stopped_since = v3.updated_at"]
```

### Finding the track
v3 organization aircraft records usually carry no flight or session ID. A persistent aircraft flies under `FlightEntry.flightId == Aircraft.id`, so the aircraft ID is used as the flight ID when the record has none. The route endpoint returns the track of a flight that has left multiplayer for any open session ID; the Expert session is used when the record names none.

### Still flying on AP+
Infinite Flight keeps adding points to the track while AP+ flies an aircraft whose pilot has left. A final point less than **5 minutes** old therefore means the aircraft is still flying: it is reported `IN_FLIGHT` (`is_actively_flying = true`, `is_in_multiplayer = false`) with that point's position, speed and heading. Once the points stop, the last one is when and where the aircraft stopped.

The v3 `updatedAt` is **not** when the aircraft stopped (for AP+ it is about when the pilot left). It is only used when no track can be read, with `stopped_at_tod = false`.

### Breadcrumb Batch Throttling (`asyncio.Semaphore(2)`)
If multiple aircraft pause or reach TOD simultaneously (e.g. after a group flight), querying all their breadcrumb routes concurrently risks exceeding Infinite Flight's strict public rate limits.
- **Concurrency Limit:** All breadcrumb calls during stopped aircraft evaluation must execute through an `asyncio.Semaphore(2)`.
- **Cache TTL:** Breadcrumb route points are cached for **60 seconds**, ensuring repeated monitoring cycles do not refetch unchanged trails.

### Why Breadcrumbs Matter for TOD Holding
When a pilot leaves Infinite Flight or AP+ holds at Top of Descent, the multiplayer connection drops. The last point recorded in the route breadcrumb is **where and when the aircraft stopped**.
- OryxGate pulls the final non-zero breadcrumb point.
- Stores `stopped_at_tod = True`.
- Calculates `stopped_duration = utcnow() - stopped_since`.
- Exposes `stopped_display_time` (e.g. `"1.5h ago"`).

---

## 5b. Hangared Aircraft

Infinite Flight moves an aircraft to the virtual hangar (`visibility == 2`) after it has been parked for some hours. No v3 position is requested for it. Every aircraft in the snapshot has `is_hangared`; `state` and `is_on_ground` do not change.

A parked aircraft without a position gets `telemetry` from, in this order:

1. **Its track** (hangared only): the last point of the persistent aircraft's own track (flight ID = aircraft ID), if it is at a standstill. Read with `asyncio.Semaphore(2)` and cached for **1 hour**, failures included, because a hangared aircraft's track does not change.
2. **The last position seen** while it was on the ground, kept in the in-memory cache for up to 30 days.

A hangared aircraft also gets `next_departure_icao`: the departure airport of its first open schedule (lowest `sequence`). Clients use it when there is no `telemetry`, and show the aircraft as in the virtual hangar when both are missing.

Infinite Flight live data is **never stored** outside the cache: a restart forgets the remembered positions.

---

## 6. Architectural Boundary: Stateless Observer vs. Stateful Incident Manager

It is vital to draw a clean boundary between OryxGate and the Oryxie Discord bot:

| Responsibility | Handled By (Phases 1–4) | Future / Long-Term |
| :--- | :--- | :--- |
| **Telemetry Fusion & TOD Detection** | **OryxGate** | OryxGate |
| **Duration & Stopped Timestamp Calculation** | **OryxGate** | OryxGate |
| **Incident Escalation Timers & DM Waves** | **Oryxie Discord Bot** | Oryxie Discord Bot |
| **`stopped_flights` MySQL Claim State Machine** | **Oryxie Discord Bot** | OryxGate (Phase 6/7) |
| **Live Radar Map Visual Rendering** | **WebApp Frontend** | WebApp Frontend |

**Design Rule:** For Phases 1–4, OryxGate is a **Stateless Observer**. It answers *"What is the exact physical state of the fleet right now?"* without maintaining stateful notification wave timers or claiming workflows. This ensures OryxGate remains ultra-fast, robust, and cleanly decoupled.
