# OryxGate Deployment & Downstream Integration Guide

This document defines the standard VPS deployment layout for **OryxGate** and the integration rules for all downstream services (Discord bots, Live Radar backends, and operations dashboards).

---

## 1. VPS Deployment Standard (PM2 + Nginx + MySQL)

### Host Layout & Port Allocation
- **VPS User:** `oryxgate`
- **Directory:** `/home/oryxgate/oryxgate` (`~/oryxgate`)
- **Public Domain:** `https://oryxgate.qatarivirtual.com` (via Nginx)
- **Bind Address:** `127.0.0.1:8003` (localhost-only, behind Nginx reverse proxy)
- **Process Manager:** PM2 using [`ecosystem.config.js`](../ecosystem.config.js)
- **Database:** Local MySQL at `127.0.0.1:3306`

> [!IMPORTANT]
> **Single-Worker Invariant:** Always run OryxGate with **1 Uvicorn worker**. Its in-memory TTL cache, 15-second global `force_refresh` debounce, and `asyncio.Semaphore(2)` breadcrumb throttling live in process memory. Running multiple workers splits cache state and risks Infinite Flight `429` rate-limit violations.

### Setup & Start Commands
```bash
cd ~/oryxgate
python3 -m venv .venv
source .venv/bin/activate
pip install -e .

# Ensure .env is configured (see docs/configuration-spec.md)
# On the same VPS as MySQL, use:
#   DB_HOST=127.0.0.1
#   DB_PORT=3306

pm2 start ecosystem.config.js
pm2 save
```

### Weekly Livery Sync
`ecosystem.config.js` defines `oryxgate-livery-sync`, which PM2 runs every Monday at 03:00 server time and then leaves stopped. PM2 also runs it once whenever it is started, so each deploy syncs too.

```bash
.venv/bin/python -m scripts.sync_liveries --dry-run   # list what would be added
.venv/bin/python -m scripts.sync_liveries             # add it
pm2 logs oryxgate-livery-sync
```

The database user needs `INSERT` on the `aircraft` table.

### Autostart After VPS Reboot (systemd)
`pm2 save` only writes the process list to `~/.pm2/dump.pm2`. Something must run `pm2 resurrect` at boot, otherwise the PM2 daemon stays down and `pm2 list` is empty after a reboot. This is a one-time setup per VPS:

```bash
# As the oryxgate user: start the app and save a NON-empty process list
pm2 start ecosystem.config.js
pm2 save

# Print the systemd install command, then run the printed line (needs sudo/root)
pm2 startup systemd
#   sudo env PATH=$PATH:<node bin dir> pm2 startup systemd -u oryxgate --hp /home/oryxgate
```

Verify:
```bash
systemctl status pm2-oryxgate --no-pager   # Loaded: enabled
sudo reboot
pm2 list                                    # oryxgate should be online after boot
```

> [!WARNING]
> - Run `pm2 startup` / `pm2 save` as the `oryxgate` user, never as root. Root has its own separate `~/.pm2`.
> - Never `pm2 save` while the list is empty (e.g. between `pm2 delete` and `pm2 start`); the next boot would restore nothing.
> - If node is installed via nvm, its bin directory must appear in the unit's `Environment=PATH=` line (use the exact line printed by `pm2 startup`). Otherwise the service fails with `node: No such file or directory`.
> - The CI deploy workflow (`.github/workflows/deploy.yml`) already runs `pm2 save` after `pm2 start`, so the saved list stays current across deploys.
> - Troubleshooting: `journalctl -u pm2-oryxgate -b --no-pager`.

### Checking Port Availability
Before deploying or changing ports on the VPS, verify the target port is free:
```bash
ss -tulnp | grep -E ':80[0-9]{2}'
```

### Nginx Reverse Proxy Example
For external HTTPS traffic (leave `127.0.0.1:8003` unexposed to the public internet):
```nginx
server {
    listen 80;
    server_name oryxgate.qatarivirtual.com;

    location / {
        proxy_pass http://127.0.0.1:8003;
        proxy_http_version 1.1;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection 'upgrade';
        proxy_set_header Host $host;
        proxy_cache_bypass $http_upgrade;
    }
}
```
*(Wrap with Certbot / Cloudflare TLS for HTTPS in production.)*

---

## 2. Integration Rules for Downstream Services

All internal and external services consuming Infinite Flight / VA fleet state **must** follow these rules:

1. **Single Gateway Rule:** Do not poll Infinite Flight v2/v3 APIs directly for live fleet, route breadcrumbs, or TOD-hold detection. Route requests through OryxGate (`/api/v1/...`) so upstream rate limits and mandatory TTLs are enforced centrally.
2. **Base URL by Location:**
   - **Co-located on the same VPS** (e.g., `qrvlive-backend` on `:8002`, Oryxie Discord bot):
     Use **`http://127.0.0.1:8003/api/v1`** over loopback (no TLS overhead, sub-millisecond latency).
   - **External services / remote hosts:**
     Use **`https://oryxgate.qatarivirtual.com/api/v1`** through Nginx.
3. **Token Scoping & Secret Safety:**
   - Pass `Authorization: Bearer <GATEWAY_API_TOKEN>` on all requests.
   - Standard consumers (bots, radar backends, dashboards) must only use tokens from `GATEWAY_API_TOKENS`.
   - Reserve `ADMIN_API_TOKENS` (which unlock `force_refresh=true`) strictly for trusted staff/admin tooling.
   - **Never** embed gateway Bearer tokens in client-side browser JavaScript; proxy through your backend (e.g. `qrvlive-backend`) instead.
4. **Respect the Stateless Observer Boundary:**
   - OryxGate computes live fleet fusion and identifies stopped airframes (`TOD / AP+ Hold`), but does **not** manage Discord DM notification waves, escalation timers, or claim state transitions. Those remain in the Discord bot.

---

## 3. Service-by-Service Integration Plan

| Service | Location | OryxGate Base URL | Auth Scope | Integration Notes |
| :--- | :--- | :--- | :--- | :--- |
| **Oryxie Discord Bot** | Same VPS | `http://127.0.0.1:8003/api/v1` | `GATEWAY_API_TOKENS` | Poll OryxGate for live/stopped fleet instead of IF v2/v3; keep DM notification & claim orchestration in the bot. |
| **QRVLive Backend (`qrvlive-backend`)** | Same VPS (`:8002`) | `http://127.0.0.1:8003/api/v1` | `GATEWAY_API_TOKENS` | Fetch fused live fleet / telemetry server-side and serve to the Live Radar frontend without exposing gateway tokens. |
| **Ops Dashboards / Admin Tools** | External / VPS | `https://oryxgate.qatarivirtual.com/api/v1` or `http://127.0.0.1:8003/api/v1` | `GATEWAY_API_TOKENS` (or `ADMIN_API_TOKENS` for staff) | Handle the standard JSON envelope (`success`, `data`, `error.code`, `meta.request_id`) per [`api-spec.md`](./api-spec.md). |

### Quick Integration Checklist for New Services
- [ ] Configure `ORYXGATE_BASE_URL` (`http://127.0.0.1:8003/api/v1` if on the same VPS).
- [ ] Configure `ORYXGATE_API_TOKEN` from `GATEWAY_API_TOKENS`.
- [ ] Send `Authorization: Bearer <token>` on every request.
- [ ] Parse `success`, `data`, `error`, and `meta.request_id` for logging and retries.
- [ ] Remove any redundant direct Infinite Flight v2/v3 polling loops from the consumer.

---

## 4. Sign-In Service (`auth.qatarivirtual.com`)

Served by the same `oryxgate` process, selected by hostname. Spec: [identity-service-spec.md](./identity-service-spec.md).

| Item | Value |
| :--- | :--- |
| PM2 name | `oryxgate` (shared) |
| Bind | `127.0.0.1:8003` (shared) |
| Nginx | [`deploy/nginx/auth.qatarivirtual.com.conf`](../deploy/nginx/auth.qatarivirtual.com.conf) |

### First-time setup
1. Point DNS for `auth.qatarivirtual.com` at the VPS.
2. As a database administrator, run [`deploy/sql/identity.sql`](../deploy/sql/identity.sql) by hand in the application's database. Then make sure the application's user (no `CREATE` needed) has these rights:
   ```sql
   GRANT SELECT, UPDATE (password) ON <db>.pilots TO '<user>'@'localhost';
   GRANT SELECT, INSERT, UPDATE, DELETE ON <db>.auth_sessions TO '<user>'@'localhost';
   GRANT SELECT, INSERT, UPDATE, DELETE ON <db>.auth_codes TO '<user>'@'localhost';
   ```
3. Add to `~/oryxgate/.env`:
   ```bash
   AUTH_ISSUER=https://auth.qatarivirtual.com
   AUTH_SIGNING_KEY_PATH=/home/oryxgate/.oryxgate-auth/signing_key.pem
   ```
4. Create `~/oryxgate/auth-clients.json` ([how](./sso-client-integration.md#1-register-the-application)).
5. Install the Nginx config and certificate (commands are at the top of the file).
6. Run the **Deploy OryxGate** workflow. It creates the signing key, restarts `oryxgate` and checks the sign-in health endpoint.

Before the first deploy, back up the `pilots` table: the service rewrites weak password hashes as pilots sign in.

### Automatic deployment
When `AUTH_ISSUER` is set, `deploy.yml` creates the signing key before restarting. It never changes the database. A sign-in setup problem only raises a warning there, and the gateway still starts. The final health check then fails the workflow if sign-in did not come up.

### Operations
- Logs: `pm2 logs oryxgate`.
- Keep `signing_key.pem` and `auth-clients.json` out of Git. Replacing the key invalidates issued tokens, not central sessions.
- After editing `auth-clients.json` or `.env`: `pm2 restart oryxgate`.
