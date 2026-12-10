# Discord Announcements Sync & Delivery Specification

## 1. Overview & Motivation

Currently, `QatariVirtualLanding` (`qatarivirtual.com`) renders sample announcements in demo mode and expects `DISCORD_BOT_TOKEN`, `DISCORD_CHANNEL_ID`, and `DISCORD_GUILD_ID` inside Cloudflare Pages environment variables so its edge functions (`functions/api/announcements.js` and `functions/api/route-news.js`) can query the Discord REST API directly.

Putting a Discord Bot Token inside Cloudflare Pages and polling Discord from edge functions has several drawbacks:
- **Secret exposure surface:** A privileged `DISCORD_BOT_TOKEN` lives outside the bot's own runtime.
- **Rate-limit coupling:** Traffic spikes or cache misses hit Discord's REST API directly.
- **No persistence & expiring media:** Deleted/historical state requires re-fetching Discord, and Discord CDN attachment URLs (`cdn.discordapp.com/attachments/...`) expire after ~24 hours.

This specification defines a clean, 3-repository architecture that:
1. Keeps Discord and R2 write credentials strictly inside **Oryxie**.
2. Persists announcements in **MySQL** and mirrors images to **Cloudflare R2** so media never expires.
3. Exposes a **public, CORS-enabled, cached** read endpoint in **OryxGate** (`GET /api/v1/announcements`).
4. Lets **`QatariVirtualLanding`** call OryxGate directly from the browser—eliminating Cloudflare Pages Functions and all Cloudflare Pages secrets.

---

## 2. System Architecture & Data Flow

```mermaid
flowchart LR
    Discord["Discord Guild<br/>#announcements / #route-news"]
    Oryxie["Oryxie Bot (VPS)<br/>Hourly Sync Task"]
    R2["Cloudflare R2<br/>Public Media Bucket"]
    MySQL[("MySQL Database<br/>discord_announcements")]
    OryxGate["OryxGate (VPS :8003)<br/>Public GET /api/v1/announcements<br/>CORS + 300s Cache"]
    Browser["Website Visitors<br/>qatarivirtual.com<br/>/announcements & /route-news"]

    Discord -->|"Hourly channel.history()"| Oryxie
    Oryxie -->|"Upload images (immutable)"| R2
    Oryxie -->|"Upsert new/edited + Delete removed"| MySQL
    MySQL -->|"aiomysql query"| OryxGate
    OryxGate -->|"Direct fetch (no auth, CORS)"| Browser
    R2 -->|"Direct image load (CDN)"| Browser
```

### Repository Responsibilities

| Repository | Role | Schedule / Caching |
| :--- | :--- | :--- |
| **`Qatari-Virtual/Oryxie`** | Polls configured Discord announcement channels, mirrors attachment/embed/avatar images to **Cloudflare R2**, normalizes messages, and reconciles them against MySQL (`UPSERT` new/edited, `DELETE` removed). | Runs **every 1 hour** (`tasks.loop(hours=1)`) + on startup. |
| **`Qatari-Virtual/OryxGate`** | Exposes **public** `GET /api/v1/announcements` backed by MySQL `discord_announcements` with CORS, in-memory TTL caching, and `Cache-Control` headers. | In-memory TTL cache: **300s** (5 min). Edge/browser `Cache-Control`: **`max-age=300, s-maxage=3600`**. |
| **`Qatari-Virtual/QatariVirtualLanding`** | Calls OryxGate directly from `/announcements` and `/route-news` frontend JS and renders R2 image URLs. Removes `functions/api/announcements.js` and `functions/api/route-news.js`. | Browser / Cloudflare CDN edge cache via OryxGate headers. |

---

## 3. Design Review & Key Engineering Safeguards

1. **Public Endpoint Without Cloudflare Pages Functions:**
   - Announcements and route news are already public website content.
   - Because `GET /api/v1/announcements` reads from MySQL (never Discord) and is backed by OryxGate's 300s in-memory cache with strict query validation (`feed` allowlist, `limit` `1..100`), exposing it publicly without a Bearer token is safe and removes all proxy/secret overhead in Cloudflare Pages.
   - **CORS Required:** OryxGate must enable `CORSMiddleware` for `QatariVirtualLanding` origins (e.g., `https://qatarivirtual.com`, `https://www.qatarivirtual.com`, `*.pages.dev`, and `http://localhost:4321` for local dev).
2. **Permanent Media via Cloudflare R2 (No 24h Discord CDN Expiry):**
   - Discord attachment URLs (`cdn.discordapp.com/attachments/...`) include `ex` and `hm` signature parameters that expire after ~24 hours.
   - Instead of serving ephemeral Discord URLs or proxying them on every request, **Oryxie** downloads valid image attachments, embed images/thumbnails, and author avatars during sync and uploads them to **Cloudflare R2** with `Cache-Control: public, max-age=31536000, immutable`.
   - Oryxie stores the permanent public R2 URLs (e.g. `https://media.qatarivirtual.com/announcements/...`) directly in MySQL. Even announcements older than the 50-message sync window retain working images indefinitely.
3. **Deduplicated R2 Uploads:**
   - Discord URLs rotate `?ex=...&hm=...` query parameters, so asset keys must be derived from the **canonical URL path** (excluding query string) or Discord attachment/avatar ID—never the full signed URL.
   - Before downloading/uploading an image, Oryxie checks if the object key already exists in R2 (or matches an already-synced R2 URL in MySQL) so unchanged images are not re-uploaded every hour.
4. **Safe Deletion Without Pruning Old History:**
   - If Oryxie only fetches the latest `N = 50` messages and deletes everything in MySQL not in those 50, older announcements beyond #50 would be wiped.
   - **Rule:** When syncing the latest `N` messages, determine `oldest_fetched_id`. Only delete MySQL rows for that `feed` where `CAST(message_id AS UNSIGNED) >= oldest_fetched_id` AND `message_id NOT IN fetched_ids`. When a row is deleted from MySQL, also delete its `announcements/{feed}/{message_id}/` objects from R2 (best-effort).
5. **Multi-Feed Support (`announcements` & `route_news`):**
   - Including a `feed` column (`'announcements'` | `'route_news'`) allows both pages to share the same table, sync loop, R2 bucket prefix, and OryxGate endpoint (`?feed=announcements` / `?feed=route_news`).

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
- `author_avatar`: Permanent R2 URL (or `/images/Logo2.png` fallback).
- `images_json`: JSON array of permanent R2 image URLs extracted from message attachments and embed images.
- `embeds_json`: JSON array of normalized embed objects (`{title, description, url, color, image, thumbnail, fields}`) with `image` and `thumbnail` rewritten to R2 URLs.
- `reactions_json`: JSON array of `{emoji, count}` objects (emoji is Unicode char or custom CDN PNG URL).

---

## 5. Oryxie Sync & R2 Media Pipeline (`Qatari-Virtual/Oryxie`)

### Configuration
Add environment variables to Oryxie:
- `ANNOUNCEMENTS_CHANNEL_ID`: Discord channel ID for `#announcements`.
- `ROUTE_NEWS_CHANNEL_ID`: *(optional)* Discord channel ID for `#route-news`.
- `ANNOUNCEMENTS_SYNC_LIMIT`: Number of recent messages to fetch per sync (default `50`, max `100`).
- **Cloudflare R2 Settings:**
  - `R2_ACCOUNT_ID`: Cloudflare account ID (for S3 endpoint `https://{R2_ACCOUNT_ID}.r2.cloudflarestorage.com`).
  - `R2_ACCESS_KEY_ID`: R2 API token access key ID (with Object Read & Write on the media bucket).
  - `R2_SECRET_ACCESS_KEY`: R2 API token secret key.
  - `R2_BUCKET_NAME`: R2 bucket name (e.g. `qatarivirtual-media`).
  - `R2_PUBLIC_BASE_URL`: Public custom domain or `r2.dev` base URL (e.g. `https://media.qatarivirtual.com`).

### R2 Key Layout & Upload Rules
- **Message Attachments / Embed Images:**
  `announcements/{feed}/{message_id}/{sha256(canonical_url_path)[:16]}.{ext}`
- **Author Avatars:**
  `announcements/avatars/{author_id}/{avatar_hash}.{ext}`
- **Validation & Safety:**
  - Only download from `cdn.discordapp.com` or `media.discordapp.net`.
  - Enforce allowed `Content-Type` (`image/png`, `image/jpeg`, `image/webp`, `image/gif`) and max file size (e.g. `15 MB`).
  - Upload with `CacheControl="public, max-age=31536000, immutable"`.
  - Skip upload if `head_object` confirms the key already exists in R2.
  - If an image fails to download/upload transiently, log a warning and fall back to the Discord URL for that cycle (retried on the next hourly sync).

### Hourly Sync Algorithm
1. **Schedule:** `discord.ext.tasks.loop(hours=1)` started in `cog_load` (runs immediately once bot is `wait_until_ready()`, then every 1 hour).
2. **Fetch:** For each configured `(feed, channel_id)`:
   - Fetch up to `ANNOUNCEMENTS_SYNC_LIMIT` messages via `channel.history(limit=limit)`.
   - Filter to messages where `msg.type in (MessageType.default, MessageType.reply)` and the message has non-empty `content`, `embeds`, or `attachments`.
3. **Mirror Media to R2:**
   - Download & upload attachment images, embed `image`/`thumbnail`, and `author_avatar` to R2 (skipping keys already present in R2).
   - Replace Discord URLs with `{R2_PUBLIC_BASE_URL}/{key}`.
4. **Transform:**
   - Strip `@everyone`, `@here`, role mentions `<@&...>`, user mentions `<@!id>` -> `@Pilot`, custom emoji tags, and format Discord timestamps `<t:unix:...>` to UTC strings.
   - Derive `title` from the first markdown heading (`# ...`), bold header (`**...**`), or short first line (`<= 100` chars), falling back to `embeds[0].title` or `"Qatari Virtual Announcement"`.
   - Extract `images`, `embeds`, `reactions`, `author`, `pinned`, `published_at`, `edited_at`, and `discord_url` (`https://discord.com/channels/{guild_id}/{channel_id}/{msg.id}`).
5. **Reconcile with MySQL & R2:**
   - **Upsert:** `INSERT INTO discord_announcements (...) VALUES (...) ON DUPLICATE KEY UPDATE ...` for all fetched valid messages (refreshes edits, pin state, reaction counts, and R2 URLs).
   - **Delete:** Delete rows for `feed` where `CAST(message_id AS UNSIGNED) >= oldest_fetched_snowflake` AND `message_id NOT IN fetched_ids`, and remove their `announcements/{feed}/{message_id}/` objects from R2.
6. **Error Handling:** Log and swallow transient Discord/R2/MySQL errors per channel so one failed sync does not crash the background loop.

---

## 6. OryxGate API Contract (`Qatari-Virtual/OryxGate`)

### CORS Configuration (`app/main.py` & `app/config.py`)
- Add `CORS_ALLOWED_ORIGINS` setting (defaulting to `["https://qatarivirtual.com", "https://www.qatarivirtual.com"]`, configurable for `http://localhost:4321` and `*.pages.dev` preview URLs).
- Attach FastAPI `CORSMiddleware` allowing `GET` and `OPTIONS` for public consumption.

### Endpoint: `GET /api/v1/announcements`
Returns synced Discord announcements from MySQL, cached in memory for **300 seconds**.

- **Auth Required:** **No** (public endpoint, matching `GET /api/v1/health`).
- **Response Headers:**
  - `Cache-Control: public, max-age=300, s-maxage=3600, stale-while-revalidate=300`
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
          "avatar": "https://media.qatarivirtual.com/announcements/avatars/123/abc.png",
          "role": "Staff Announcement"
        },
        "timestamp": "2026-10-28T14:00:00Z",
        "editedTimestamp": null,
        "images": [
          "https://media.qatarivirtual.com/announcements/announcements/1304829103849102345/a1b2c3d4e5f60718.png"
        ],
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
  - `422 Unprocessable Content`: Invalid `feed`, `limit` out of bounds (`1..100`), or invalid boolean.
  - `503 Service Unavailable`: Database unavailable and no cached data available. (If stale cache exists, serve stale cache with `cached: true` per OryxGate resilience rules.)

---

## 7. Website Integration (`Qatari-Virtual/QatariVirtualLanding`)

### Direct-to-OryxGate Frontend Fetch (No Cloudflare Functions)
- **Remove Cloudflare Pages Functions:** Delete `functions/api/announcements.js` and `functions/api/route-news.js` (along with `DISCORD_BOT_TOKEN`, `DISCORD_CHANNEL_ID`, `DISCORD_ROUTE_NEWS_CHANNEL_ID`, `DISCORD_GUILD_ID`, and any `ORYXGATE_API_TOKEN` environment variables).
- **Frontend Pages (`src/pages/announcements.astro` & `src/pages/blog.astro`):**
  1. Fetch directly from `https://oryxgate.qatarivirtual.com/api/v1/announcements?feed=announcements&limit=25` (or `feed=route_news`).
  2. Read `json.data.posts` directly into the existing post renderer (all image URLs already point to Cloudflare R2).
  3. Fall back to the demo/unavailable state only if the OryxGate request fails or returns `success !== true`.
