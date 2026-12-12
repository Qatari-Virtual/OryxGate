# RFC: Central Sign-In (SSO) for Qatari Virtual

**Status:** Approved. Phase 1 is implemented ([identity-service-spec.md](./identity-service-spec.md)); phases 2 to 5 are open. All applications run on `.com`; `.xyz` only forwards there.

## 1. Problem

Crew Center (CC), OryxOps and Oryxpace each check `pilots.email` and `pilots.password` themselves and keep their own session. A pilot signs in once per app, and the rules differ:

| App | Current login | Session | `status = 1` required | Accepts MD5 / plaintext |
| :--- | :--- | :--- | :--- | :--- |
| Crew Center (Flare, PHP) | `password_verify` | PHP session | Yes | No |
| OryxOps (FastAPI + React) | bcrypt | HS256 JWT in `localStorage` | **No** | Yes |
| Oryxpace (Laravel) | bcrypt | Web session or HS256 JWT, staff only | Yes | Yes |
| Landing page | None | None | n/a | n/a |

## 2. Decision

Build the identity provider **in the OryxGate repository**, as its own module (`app/identity/`), served by the **gateway process** on `auth.qatarivirtual.com` only. It implements the OpenID Connect authorization code flow with PKCE and serves a small server-rendered login page.

- **Why this repository:** it already has FastAPI, the MySQL pool, pilot lookups and a test setup.
- **Why one process:** the VPS is small. The trade-off: a crash or restart affects both, and the public login page shares memory with the Infinite Flight admin tokens. It can be split out later without changing clients.
- **Why OIDC and not a shared cookie:** a cookie on `.qatarivirtual.com` never reaches a `.qatarivirtual.xyz` app, and every app would have to trust the same secret. With OIDC, only the identity service sees passwords.
- **Rejected:** Keycloak, Authentik and similar. They expect to own the user store, while CC must keep owning the `pilots` table.

`AGENTS.md` describes OryxGate as a stateless gateway. Sign-in is stateful, so `AGENTS.md` and `architecture.md` must record this exception.

## 3. How it works

1. A pilot opens an app with no local session. The app redirects to `/oauth/authorize`.
2. If the identity service has no session, it shows the login page. Otherwise it redirects straight back with a one-time code.
3. The app exchanges the code at `/oauth/token` for a signed ID token and creates its own session.

So the pilot types the password once. Opening a second app is a quick redirect with no form. Public pages can use `prompt=none` to check for a session without ever showing the form.

## 4. Scope of the service

**Endpoints:** `/.well-known/openid-configuration`, `/oauth/jwks`, `/oauth/authorize`, `/oauth/token`, `/oauth/userinfo`, `/login`, `/logout`.

**New tables** (`pilots` keeps its schema): `auth_sessions`, `auth_codes`. Applications are registered in `auth-clients.json`.

**Claims:** `sub` (= `pilots.id`), `callsign`, `name`, `email`, `discordid`, `ifuserid`.

**Roles stay in each app.** The service answers who the pilot is. Each app keeps reading `permissions`, `staff_roles` and `awards_granted` as it does now.

**Unchanged:** service-to-service Bearer tokens (`GATEWAY_API_TOKENS`). Registration, applications and password changes stay in CC.

## 5. Security requirements

- Only `status = 1` pilots can sign in.
- Rate limit failed logins per IP address and per email; one generic error message.
- RS256 signing, so apps verify tokens with the public key and hold no shared signing secret.
- Exact-match redirect URIs per client, single-use codes (60 s), PKCE required.
- Session cookie: `HttpOnly`, `Secure`, `SameSite=Lax`, host-only. CSRF token on the login form.
- **Weak password hashing:** existing rows use bcrypt cost 4 (confirmed on at least one), which is cheap to crack if the table leaks. The service upgrades each hash to cost 12 when that pilot signs in (`$2y$` prefix, so CC can still verify).
- MD5 and plaintext values are rejected, as CC rejects them. The migration reports how many such rows exist.

## 6. Logout

Central logout ends the identity session. Each app also needs to drop its own session, through OIDC back-channel logout (phase 5). Until then, app sessions last until they expire, so keep them short (for example 8 hours).

## 7. Phases

Each phase follows docs, then tests, then code. Old login forms stay as a fallback until the app's SSO has run cleanly.

| Phase | Work | Repository |
| :--- | :--- | :--- |
| 1 | Full spec, tests, identity service and login page | OryxGate |
| 2 | OryxOps: callback, replace login form (first client) | OryxOps |
| 3 | Oryxpace: callback, keep the staff-only check | Oryxpace |
| 4 | Crew Center: callback that creates the PHP session, as `vanetLogin()` does | Flare |
| 5 | Central logout across apps; remove old password forms | All |
| Later | Landing page "Signed in as" header; "Sign in with Discord" | Landing, OryxGate |

## 8. Open questions

1. Is the local `Flare/flare-beta` copy the code deployed at `crew.qatarivirtual.com`? Needed for phase 4.
2. What is Oryxpace's production hostname? Needed to register its redirect URI.
