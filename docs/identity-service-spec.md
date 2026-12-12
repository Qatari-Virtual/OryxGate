# Identity Service Specification (`app/identity/`)

Central sign-in for Qatari Virtual applications. Design background: [auth-sso-rfc.md](./auth-sso-rfc.md). Connecting an application: [sso-client-integration.md](./sso-client-integration.md).

## 1. Boundaries

| Item | Value |
| :--- | :--- |
| Code | `app/identity/`, in the OryxGate repository |
| Process | The gateway's (PM2 `oryxgate`, `127.0.0.1:8003`, **1 worker**) |
| Public URL | `https://auth.qatarivirtual.com` |
| Database | The Crew Center MySQL database |

`app.main` mounts the identity app under a Starlette `Host` route for the hostname in `AUTH_ISSUER`:

- That hostname serves only the sign-in endpoints; gateway routes such as `/api/v1` and `/docs` return `404` there.
- All other hostnames (including loopback) serve only the gateway, unchanged.
- If `AUTH_ISSUER` is unset, or the settings, key or client file are invalid, the gateway logs a warning and starts without sign-in.
- Nginx must pass the `Host` header through.

The identity app keeps its own settings and never reads the gateway's tokens, but it shares the process: a crash or restart affects both. `app.identity.main:create_identity_app` can still be run on its own (`uvicorn --factory`) if it is ever split out.

## 2. Configuration

Read from the same `.env` file as the gateway.

| Variable | Required | Default | Meaning |
| :--- | :--- | :--- | :--- |
| `DB_HOST`, `DB_PORT`, `DB_USER`, `DB_PASSWORD`, `DB_NAME` | Yes | port `3306` | Same as the gateway |
| `AUTH_ISSUER` | Yes | | Public base URL, no trailing slash. Must be `https` except for `localhost` / `127.0.0.1` |
| `AUTH_SIGNING_KEY_PATH` | Yes | | RSA private key (PEM), kept outside the repository |
| `AUTH_CLIENTS_FILE` | No | `auth-clients.json` | Registered applications |
| `AUTH_SESSION_TTL_SECONDS` | No | `1209600` (14 days) | Central session lifetime |
| `AUTH_CODE_TTL_SECONDS` | No | `60` | Authorization code lifetime |
| `AUTH_TOKEN_TTL_SECONDS` | No | `900` | ID and access token lifetime |
| `AUTH_BCRYPT_ROUNDS` | No | `12` (min `10`) | Target cost for password hashes |
| `AUTH_MAX_FAILURES_PER_EMAIL` | No | `5` | Failed logins per 15 minutes |
| `AUTH_MAX_FAILURES_PER_IP` | No | `20` | Failed logins per 15 minutes |

### 2.1 Client registry

```json
{
  "clients": [
    {
      "client_id": "oryxops",
      "name": "OryxOps",
      "client_secret_sha256": "<sha256 hex of the secret>",
      "redirect_uris": ["https://live.qatarivirtual.com/auth/callback"],
      "post_logout_redirect_uris": ["https://live.qatarivirtual.com/"]
    }
  ]
}
```

- `client_secret_sha256` omitted or `null` marks a public client (browser only). PKCE applies to all clients.
- Redirect URIs match exactly. No wildcards. `client_id` values are unique.
- An unreadable or invalid file stops the service at startup.

## 3. Pilot authentication

1. Look up pilots with `email = <trimmed email> AND status = 1`. Email comparison follows the database collation (case-insensitive).
2. Accept bcrypt hashes only (`$2a$`, `$2b$`, `$2y$`). MD5 and plaintext values are rejected, as Crew Center rejects them.
3. Only the first 72 bytes of the password are used, matching PHP `password_verify`.
4. The password is used exactly as typed (no trimming).
5. Every failure returns the same message: `Incorrect email or password.` Unknown emails still run one bcrypt check.
6. bcrypt runs in a worker thread.

### 3.1 Weak hash upgrade

Some stored hashes use bcrypt **cost 4**, which is cheap to crack if the table leaks. After a successful login, if the stored cost is below `AUTH_BCRYPT_ROUNDS`, the service rehashes the password and writes it back:

```sql
UPDATE pilots SET password = %s WHERE id = %s AND password = %s
```

- The new hash uses the `$2y$` prefix, which Crew Center (PHP), OryxOps and Oryxpace verify.
- The `password = <old hash>` condition avoids overwriting a concurrent password change.
- A failed write is logged and does not fail the login.

This only upgrades pilots who sign in through this service. `python -m app.identity.migrate` reports how many active pilots still have a weak or non-bcrypt value.

## 4. Sessions

- Cookie `__Host-qv_sso` (`qv_sso` on an `http` localhost issuer): `HttpOnly`, `SameSite=Lax`, `Path=/`, `Secure` on https.
- The database stores only the SHA-256 of the cookie value.
- A session is valid while it is unexpired, the pilot has `status = 1`, and the stored password fingerprint (SHA-256 of the current hash) is unchanged. A password change or deactivation therefore ends central sessions.
- A new session ID is issued on every login.

## 5. Endpoints

All responses send `Cache-Control: no-store` (except discovery and JWKS), `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`, `X-Frame-Options: DENY` and a `Content-Security-Policy` that blocks scripts and framing. FastAPI `/docs` is disabled.

| Method and path | Behaviour |
| :--- | :--- |
| `GET /` | `303` to `/login` |
| `GET /health` | `200 {"status":"ok"}`, or `503` when the database is unreachable |
| `GET /.well-known/openid-configuration` | OIDC discovery document |
| `GET /oauth/jwks` | Public signing key |
| `GET /oauth/authorize` | Section 5.1 |
| `GET /login` | Login form, or "Signed in as …" when a session exists |
| `POST /login` | Form fields `email`, `password`, `csrf_token`, `next` |
| `POST /oauth/token` | Section 5.2 |
| `GET /oauth/userinfo` | Bearer access token. `200` claims, `401` otherwise |
| `GET /logout`, `POST /logout` | Section 5.3 |

### 5.1 Authorize

Query: `response_type=code`, `client_id`, `redirect_uri`, `scope` (must contain `openid`), `state`, `nonce` (optional), `code_challenge`, `code_challenge_method=S256`, `prompt` (optional: `none` or `login`).

- Unknown `client_id` or unregistered `redirect_uri`: `400` HTML page, **no redirect**.
- Other invalid requests: redirect to `redirect_uri` with `error` and `state` (`unsupported_response_type`, `invalid_scope`, `invalid_request`).
- Valid session and `prompt` is not `login`: redirect with `code` and `state`.
- Otherwise, `prompt=none`: redirect with `error=login_required`.
- Otherwise: `303` to `/login?next=<this authorize URL>`. `prompt=login` is removed from `next` so it does not loop.

`next` is honoured only when it starts with `/oauth/authorize?`. Anything else is ignored (no open redirect).

### 5.2 Token

Form body: `grant_type=authorization_code`, `code`, `redirect_uri`, `code_verifier`, `client_id`. Confidential clients authenticate with HTTP Basic or `client_secret` in the body.

| Case | Response |
| :--- | :--- |
| Success | `200 {"access_token","id_token","token_type":"Bearer","expires_in","scope"}` |
| Bad client or secret | `401 {"error":"invalid_client"}` |
| Other grant type | `400 {"error":"unsupported_grant_type"}` |
| Unknown, used, expired code; wrong client, redirect URI or verifier; pilot no longer active | `400 {"error":"invalid_grant"}` |

A code is consumed atomically on first presentation.

**ID token** (RS256): `iss`, `sub` (= `pilots.id` as string), `aud` (= `client_id`), `iat`, `exp`, `auth_time`, `nonce` (if sent), plus `callsign`, `name`, `email`, `discordid`, `ifuserid`.

**Access token** (RS256, `typ: at+jwt`): `aud` = `<issuer>/oauth/userinfo`. It is for `userinfo` only.

Roles and permissions are not issued. Each application reads them itself.

There are no refresh tokens: an application creates its own session, and repeats the redirect when that expires.

### 5.3 Logout

Query or form: `id_token_hint`, `post_logout_redirect_uri`, `client_id`, `state`.

- `GET` with a valid `id_token_hint` for the signed-in pilot, or `POST` with a valid `csrf_token`: end the session.
- `GET` without a valid hint: show a confirmation form (a third-party page cannot sign a pilot out).
- After logout, redirect to `post_logout_redirect_uri` only if it is registered for the client; otherwise show a "Signed out" page.

Application sessions are not ended yet (RFC phase 5).

### 5.4 Page design

Pages follow the QRVLIVE sign-in look: a white card on a burgundy gradient, the Qatari Virtual logo, and a pill-shaped primary button. They use no JavaScript and no web fonts. The logo is the only external resource (`https://i.imgur.com/LR6wanO.png`), so the Content-Security-Policy allows images from that one URL.

## 6. Abuse protection

- CSRF: the login and logout forms use a double-submit token (cookie and hidden field). A mismatch returns `400` and a fresh form.
- Failed logins are counted per email and per client IP over 15 minutes, in memory. Over the limit: `429` with `Retry-After`, without checking the password. A successful login clears the email counter. A restart clears all counters.
- The client IP comes from Uvicorn `--proxy-headers`, which trusts Nginx on `127.0.0.1`.
- Passwords, codes, tokens and session IDs are never logged.

## 7. Database

Created by `python -m app.identity.migrate` (safe to run repeatedly). `pilots` keeps its schema.

- `auth_sessions(session_hash CHAR(64) PK, pilot_id INT, password_fingerprint CHAR(64), auth_time DATETIME, expires_at DATETIME)`
- `auth_codes(code_hash CHAR(64) PK, client_id, pilot_id, redirect_uri, code_challenge, nonce, scope, auth_time, expires_at, used_at)`

Client registration lives in the JSON file rather than an `auth_clients` table. Expired rows are removed during login.

The database user needs `SELECT, UPDATE(password)` on `pilots`, full DML on the two `auth_` tables, and `CREATE` for the migration.

## 8. Commands

| Command | Purpose |
| :--- | :--- |
| `python -m app.identity.keys <path>` | Create the signing key if missing (mode `600`) |
| `python -m app.identity.migrate` | Create tables, report weak password rows |
| `python -m app.identity.clients <client_id>` | Print a new client secret and its SHA-256 |
