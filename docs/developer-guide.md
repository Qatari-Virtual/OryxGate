# OryxGate Developer Integration Guide

This guide is for downstream service developers (Discord bots, Live Radar backends, and dashboards) integrating with **OryxGate**.

> [!NOTE]
> **Currently Supported Scope:** Only **`GET /api/v1/health`**, **`GET /api/v1/fleet/live`**, and **`GET /api/v1/fleet/stopped`** are open for general service integration. Do **not** integrate against `/api/v1/fleet/events` or `POST` endpoints yet, as they are still undergoing testing.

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
