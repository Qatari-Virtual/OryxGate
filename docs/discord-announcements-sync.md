# Discord Announcements Sync & Delivery Specification

## 1. Overview & Motivation

Currently, `QatariVirtualLanding` (`qatarivirtual.com`) renders sample announcements in demo mode and expects `DISCORD_BOT_TOKEN`, `DISCORD_CHANNEL_ID`, and `DISCORD_GUILD_ID` inside Cloudflare Pages environment variables so its edge functions (`functions/api/announcements.js` and `functions/api/route-news.js`) can query the Discord REST API directly.

Putting a Discord Bot Token inside Cloudflare Pages and polling Discord from edge functions has several drawbacks:
- **Secret exposure surface:** A privileged `DISCORD_BOT_TOKEN` lives outside the bot's own runtime.
- **Rate-limit coupling:** Traffic spikes or cache misses hit Discord's REST API directly.
- **No persistence:** Deleted/historical state or cross-service reuse (e.g., OryxOps, mobile/web apps) requires re-fetching Discord every time.

This specification defines a clean, 3-repository architecture that keeps Discord credentials strictly inside **Oryxie**, uses **MySQL** as the durable store, exposes a cached read endpoint in **OryxGate**, and caches at the **Cloudflare Pages** edge for **1 hour**.

---

## 2. System Architecture & Data Flow

```mermaid
flowchart LR
    Discord["Discord Guild<br/>#announcements / #route-news"]
    Oryxie["Oryxie Bot (VPS)<br/>Hourly Sync Task"]
    MySQL[("MySQL Database<br/>discord_announcements")]
    OryxGate["OryxGate (VPS :8003)<br/>GET /api/v1/announcements"]
    CF["Cloudflare Pages Functions<br/>qatarivirtual.com/api/announcements<br/>Cache: s-maxage=3600 (1h)"]
    Browser["Website Visitors<br/>/announcements & /route-news"]

    Discord -->|"Hourly channel.history()"| Oryxie
    Oryxie -->|"Upsert new/edited + Delete removed"| MySQL
    MySQL -->|"aiomysql query"| OryxGate
    OryxGate -->|"Bearer token + 60s-300s TTL cache"| CF
    CF -->|"1-hour Edge Cache"| Browser
```

### Repository Responsibilities

| Repository | Role | Schedule / Caching |
| :--- | :--- | :--- |
| **`Qatari-Virtual/Oryxie`** | Polls configured Discord announcement channels, normalizes messages, and reconciles them against MySQL (`UPSERT` new/edited, `DELETE` removed). | Runs **every 1 hour** (`tasks.loop(hours=1)`) + on startup. |
| **`Qatari-Virtual/OryxGate`** | Exposes `GET /api/v1/announcements` backed by MySQL `discord_announcements` with in-memory TTL caching and standard envelope/auth. | In-memory TTL cache: **300s** (5 min). |
| **`Qatari-Virtual/QatariVirtualLanding`** | Updates Cloudflare Pages Functions (`/api/announcements`, `/api/route-news`) to fetch from OryxGate instead of Discord API directly. | Cloudflare Edge Cache: **`s-maxage=3600`** (1 hour), `stale-while-revalidate=300`. |

---

## 3. Design Review & Key Engineering Safeguards

1. **Why OryxGate (not OryxOps) for the Read API:**
   - OryxGate is already the organization's public-facing API Gateway (`https://oryxgate.qatarivirtual.com/api/v1`) with `aiomysql` pooling, `ORJSONResponse`, in-memory TTL caching, and `GATEWAY_API_TOKENS` Bearer auth.
   - OryxOps is an internal operations dashboard; keeping public-website data feeds in OryxGate preserves clean service boundaries.
2. **Discord CDN Signed URL Expiry (~24h):**
   - Discord attachment URLs (`cdn.discordapp.com/attachments/...`) include `ex` and `hm` signature parameters that expire after ~24 hours.
   - Because Oryxie runs its sync **every 1 hour** and updates existing rows with fresh `images_json` and `embeds_json` from Discord, attachment URLs are continuously refreshed well before expiration.
3. **Safe Deletion Without Pruning Old History:**
   - If Oryxie only fetches the latest `N = 50` messages and deletes everything in MySQL not in those 50, older announcements beyond #50 would be wiped.
   - **Rule:** When syncing the latest `N` messages, determine `oldest_fetched_id` (or `oldest_published_at`). Only delete MySQL rows for that `feed` where `message_id >= oldest_fetched_id` AND `message_id NOT IN fetched_ids` (using snowflake integer comparison, or fetch full history if channel count is small).
4. **Multi-Feed Support (`announcements` & `route_news`):**
   - `QatariVirtualLanding` already has both `functions/api/announcements.js` and `functions/api/route-news.js`.
   - Including a `feed` column (`'announcements'` | `'route_news'`) allows both pages to share the exact same table, sync loop, and OryxGate endpoint (`?feed=announcements` / `?feed=route_news`).
5. **No Bot Token in Cloudflare:**
   - Cloudflare Pages only needs `ORYXGATE_BASE_URL` and a read-only `ORYXGATE_API_TOKEN` (from `GATEWAY_API_TOKENS`), never `DISCORD_BOT_TOKEN`.

---

## 4. Database Schema (`MySQL`)

Table: `discord_announcements` (in the shared `OryxGate` / `Oryxie` MySQL database).

```sql
CREATE TABLE IF NOT EXISTS discord_announcements (
    message_id      VARCHAR(32)  NOT NULL,
    feed            VARCHAR(32)  NOT NULL DEFAULT 'announcements',
    channel_id      VARCHAR(32)  NOT NULL,
    guild_id        VARCHAR(32)  NOT NULL,
    title           VARCHAR(255) NOT NULL,
    body            MEDIUMTEXT   NOT NULL,
    author_name     VARCHAR(128) NOT NULL,
    author_avatar   VARCHAR(512) NULL,
    author_role     VARCHAR(64)  NOT NULL DEFAULT 'Staff Announcement',
    images_json     JSON         NOT NULL,
    embeds_json     JSON         NOT NULL,
    reactions_json  JSON         NOT NULL,
    discord_url     VARCHAR(512) NOT NULL,
    pinned          TINYINT(1)   NOT NULL DEFAULT 0,
    published_at    DATETIME(6)  NOT NULL,
    edited_at       DATETIME(6)  NULL,
    synced_at       DATETIME(6)  NOT NULL,
    PRIMARY KEY (message_id),
    INDEX idx_announcements_feed_sort (feed, pinned DESC, published_at DESC)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
```

### Column Notes
- `message_id`: Discord snowflake ID as string (preserves 64-bit precision across JS/JSON/Python).
- `feed`: Logical feed key (`announcements`, `route_news`).
- `images_json`: JSON array of image URLs extracted from message attachments and embed images.
- `embeds_json`: JSON array of normalized embed objects (`{title, description, url, color, image, thumbnail, fields}`).
- `reactions_json`: JSON array of `{emoji, count}` objects (emoji is Unicode char or custom CDN PNG URL).

---

## 5. Oryxie Sync Specification (`Qatari-Virtual/Oryxie`)

### Configuration
Add optional environment variables to Oryxie:
- `ANNOUNCEMENTS_CHANNEL_ID`: Discord channel ID for `#announcements`.
- `ROUTE_NEWS_CHANNEL_ID`: *(optional)* Discord channel ID for `#route-news`.
- `ANNOUNCEMENTS_SYNC_LIMIT`: Number of recent messages to fetch per sync (default `50`, max `100`).

### Hourly Sync Algorithm
1. **Schedule:** `discord.ext.tasks.loop(hours=1)` started in `cog_load` (runs immediately once bot is `wait_until_ready()`, then every 1 hour).
2. **Fetch:** For each configured `(feed, channel_id)`:
   - Fetch up to `ANNOUNCEMENTS_SYNC_LIMIT` messages via `channel.history(limit=limit)`.
   - Filter to messages where `msg.type in (MessageType.default, MessageType.reply)` and the message has non-empty `content`, `embeds`, or `attachments`.
3. **Transform:**
   - Strip `@everyone`, `@here`, role mentions `<@&...>`, user mentions `<@!id>` -> `@Pilot`, custom emoji tags, and format Discord timestamps `<t:unix:...>` to UTC strings.
   - Derive `title` from the first markdown heading (`# ...`), bold header (`**...**`), or short first line (`<= 100` chars), falling back to `embeds[0].title` or `"Qatari Virtual Announcement"`.
   - Extract `images`, `embeds`, `reactions`, `author` (`global_name` or `name`, avatar URL or `/images/Logo2.png`), `pinned`, `published_at`, `edited_at`, and `discord_url` (`https://discord.com/channels/{guild_id}/{channel_id}/{msg.id}`).
4. **Reconcile with MySQL:**
   - **Upsert:** `INSERT INTO discord_announcements (...) VALUES (...) ON DUPLICATE KEY UPDATE ...` for all fetched valid messages (refreshes edits, pin state, reaction counts, and Discord CDN attachment URLs).
   - **Delete:** Delete rows for `feed` where `CAST(message_id AS UNSIGNED) >= oldest_fetched_snowflake` AND `message_id NOT IN fetched_ids` (so messages deleted on Discord are removed from the DB without wiping older history beyond the fetch window).
5. **Error Handling:** Log and swallow transient Discord/MySQL errors per channel so one failed sync does not crash the background loop.

*(Optional future enhancement: add `on_message` / `on_message_edit` / `on_message_delete` listeners for instant updates while keeping the hourly sync as the authoritative reconciliation sweep.)*

---

## 6. OryxGate API Contract (`Qatari-Virtual/OryxGate`)

### Endpoint: `GET /api/v1/announcements`
Returns synced Discord announcements from MySQL, cached in memory for **300 seconds**.

- **Auth Required:** Yes (`Authorization: Bearer <GATEWAY_API_TOKEN>`, `read` scope).
- **Query Parameters:**
  - `feed` (string, optional, default `"announcements"`): Feed identifier (`"announcements"` or `"route_news"`).
  - `limit` (int, optional, default `25`, min `1`, max `100`): Maximum number of posts to return.
  - `pinned_only` (bool, optional, default `false`): If `true`, return only pinned announcements.
- **Ordering:** Pinned posts first (`pinned DESC`), then newest first (`published_at DESC`).
- **Response (`200 OK`):**
```json
{
  "success": true,
  "data": {
    "feed": "announcements",
    "posts": [
      {
        "id": "1304829103849102345",
        "title": "Infinite Flight LIVE Operations & Fleet Expansion",
        "body": "As Qatari Virtual continues to grow...",
        "author": {
          "name": "Qatari Virtual Executive Team",
          "avatar": "https://cdn.discordapp.com/avatars/123/abc.png?size=128",
          "role": "Staff Announcement"
        },
        "timestamp": "2026-10-28T14:00:00Z",
        "editedTimestamp": null,
        "images": [],
        "embeds": [],
        "reactions": [
          { "emoji": "🇶🇦", "count": 42 }
        ],
        "discordUrl": "https://discord.com/channels/123456/789012/1304829103849102345",
        "pinned": true
      }
    ],
    "total": 1
  },
  "meta": {
    "cached": true,
    "cache_age_seconds": 12.4,
    "timestamp": "2026-12-09T09:00:00Z",
    "request_id": "req_01hxyz999"
  }
}
```
- **Error Responses:**
  - `401 Unauthorized`: Missing or invalid Bearer token.
  - `422 Unprocessable Content`: Invalid `feed`, `limit` out of bounds (`1..100`), or invalid boolean.
  - `503 Service Unavailable`: Database unavailable and no cached data available. (If stale cache exists, serve stale cache with `cached: true` per OryxGate resilience rules.)

---

## 7. Website Integration (`Qatari-Virtual/QatariVirtualLanding`)

### Cloudflare Pages Environment Variables
- `ORYXGATE_BASE_URL`: e.g. `https://oryxgate.qatarivirtual.com`
- `ORYXGATE_API_TOKEN`: Read-only `GATEWAY_API_TOKEN` (stored as a Cloudflare Pages secret; never exposed to browser JS).
- *(Deprecates `DISCORD_BOT_TOKEN`, `DISCORD_CHANNEL_ID`, `DISCORD_ROUTE_NEWS_CHANNEL_ID`, `DISCORD_GUILD_ID` from Cloudflare Pages.)*

### Pages Functions (`functions/api/announcements.js` & `functions/api/route-news.js`)
1. Call `GET ${ORYXGATE_BASE_URL}/api/v1/announcements?feed=announcements&limit=25` (or `feed=route_news`) with `Authorization: Bearer ${ORYXGATE_API_TOKEN}`.
2. Map the OryxGate response (`json.data.posts`) into the existing frontend contract:
   ```json
   {
     "configured": true,
     "posts": [...],
     "fetchedAt": "2026-12-09T09:00:00Z"
   }
   ```
3. Set response header:
   ```http
   Cache-Control: public, s-maxage=3600, stale-while-revalidate=300
   ```
   so Cloudflare's edge caches the payload for **1 hour** across all visitors.
4. Keep `src/pages/announcements.astro` and `src/pages/blog.astro` showing the fallback demo banner **only** when `configured === false` (i.e. when `ORYXGATE_BASE_URL` / `ORYXGATE_API_TOKEN` are not set).
