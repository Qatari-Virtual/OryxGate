# Integration Guide: Sign In With Qatari Virtual

How to let pilots sign in to your application through `https://auth.qatarivirtual.com`. Your application never sees or stores their password.

It is standard **OpenID Connect**, authorization code flow with PKCE, so you can use a library or the plain HTTP calls below. Full contract: [identity-service-spec.md](./identity-service-spec.md).

## 1. How it works

```mermaid
sequenceDiagram
    participant B as Browser
    participant A as Your app (backend)
    participant S as auth.qatarivirtual.com
    B->>A: Open a page, no session
    A->>B: Redirect to /oauth/authorize
    B->>S: Sign in (skipped if already signed in)
    S->>B: Redirect to your callback with ?code=
    B->>A: GET /callback?code=&state=
    A->>S: POST /oauth/token (code + verifier + secret)
    S->>A: id_token
    A->>B: Your own session cookie
```

## 2. Register your application

On the VPS, as `oryxgate`:

```bash
cd ~/oryxgate
[ -f auth-clients.json ] || cp auth-clients.example.json auth-clients.json
.venv/bin/python -m app.identity.clients myapp
```

It prints a secret and its SHA-256. Add an entry to `auth-clients.json`:

```json
{
  "client_id": "myapp",
  "name": "My App",
  "client_secret_sha256": "<the SHA-256 value>",
  "redirect_uris": ["https://myapp.qatarivirtual.com/auth/callback"],
  "post_logout_redirect_uris": ["https://myapp.qatarivirtual.com/"]
}
```

Then run `pm2 restart oryxgate`.

- `name` is shown on the sign-in page ("Continue to My App").
- Redirect URIs must match **exactly**: scheme, host, path and trailing slash.
- For local development add a second URI such as `http://localhost:3000/auth/callback`, preferably on a separate `myapp-dev` client.
- Replace every all-zero example hash, and delete entries you are not using.
- A browser-only app omits `client_secret_sha256`. Prefer a backend where you can.

The application's `.env`:

```bash
SSO_ISSUER=https://auth.qatarivirtual.com
SSO_CLIENT_ID=myapp
SSO_CLIENT_SECRET=<the secret>
SSO_REDIRECT_URI=https://myapp.qatarivirtual.com/auth/callback
```

## 3. Endpoints

Also published at `/.well-known/openid-configuration`.

| Purpose | Endpoint |
| :--- | :--- |
| Start sign-in | `GET /oauth/authorize` |
| Exchange code | `POST /oauth/token` (form encoded) |
| Public keys | `GET /oauth/jwks` |
| User info (optional) | `GET /oauth/userinfo` with `Authorization: Bearer <access_token>` |
| Sign out | `GET /logout` |

> [!IMPORTANT]
> Cloudflare rejects Python's default `urllib` User-Agent with `403`. This breaks `jwt.PyJWKClient` unless you pass `headers={"User-Agent": "myapp/1.0"}`, or fetch the keys with `httpx` as below.

## 4. The flow

### 4.1 Redirect to sign in

Create three random values and keep them **server-side** (or in a short-lived, signed, `HttpOnly` cookie):

| Value | Purpose |
| :--- | :--- |
| `state` | Proves the callback belongs to this browser |
| `nonce` | Proves the ID token belongs to this request |
| `code_verifier` | PKCE secret, 43 to 128 characters |

```text
GET https://auth.qatarivirtual.com/oauth/authorize
  ?response_type=code
  &client_id=myapp
  &redirect_uri=https://myapp.qatarivirtual.com/auth/callback
  &scope=openid profile email
  &state=<state>
  &nonce=<nonce>
  &code_challenge=<base64url(sha256(code_verifier)), no padding>
  &code_challenge_method=S256
```

Optional `prompt`:

- `prompt=none`: never show the form. A signed-out visitor comes back with `error=login_required`. Use it for "Signed in as …" on public pages.
- `prompt=login`: always ask for the password, for sensitive actions.

### 4.2 Handle the callback

1. If there is an `error` parameter, stop.
2. Check `state` equals the stored value, then discard it.
3. From your **backend**, within 60 seconds:

```text
POST https://auth.qatarivirtual.com/oauth/token
Content-Type: application/x-www-form-urlencoded

grant_type=authorization_code&code=<code>&redirect_uri=<same as before>
&code_verifier=<verifier>&client_id=myapp&client_secret=<secret>
```

A code works once.

### 4.3 Verify the ID token

Check the `RS256` signature against JWKS, `iss`, `aud` (your client ID), `exp` and `nonce`. Claims:

| Claim | Example | Notes |
| :--- | :--- | :--- |
| `sub` | `"1"` | `pilots.id` as a string. **Use this to identify the pilot** |
| `callsign` | `"QRV001"` | |
| `name` | `"Test Pilot"` | |
| `email` | `"pilot@example.test"` | |
| `discordid` | string or `null` | |
| `ifuserid` | string or `null` | |
| `auth_time` | Unix time | When the password was typed |

### 4.4 Create your own session

The ID token lives 15 minutes and is not a session. Create your normal session for `int(sub)`, ideally for about 8 hours. When it expires, redirect again: the pilot is not asked for a password while the central session (14 days) lasts.

**Roles and permissions are not in the token.** Read `permissions`, `staff_roles` and `awards_granted` as you do now, and check `pilots.status = 1`.

### 4.5 Sign out

End your own session, then redirect to:

```text
https://auth.qatarivirtual.com/logout
  ?id_token_hint=<the id_token>
  &post_logout_redirect_uri=https://myapp.qatarivirtual.com/
```

Without `id_token_hint` the pilot is asked to confirm. Other applications keep their own sessions until those expire.

## 5. Python example (FastAPI)

Needs `httpx` and `pyjwt[crypto]`.

```python
import base64
import hashlib
import secrets
from urllib.parse import urlencode

import httpx
import jwt

ISSUER = "https://auth.qatarivirtual.com"


def start_login(client_id: str, redirect_uri: str) -> tuple[str, dict[str, str]]:
    """Return the redirect URL and the values to keep until the callback."""
    keep = {
        "state": secrets.token_urlsafe(24),
        "nonce": secrets.token_urlsafe(24),
        "verifier": secrets.token_urlsafe(64),
    }
    digest = hashlib.sha256(keep["verifier"].encode()).digest()
    query = urlencode(
        {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "scope": "openid profile email",
            "state": keep["state"],
            "nonce": keep["nonce"],
            "code_challenge": base64.urlsafe_b64encode(digest).rstrip(b"=").decode(),
            "code_challenge_method": "S256",
        }
    )
    return f"{ISSUER}/oauth/authorize?{query}", keep


async def finish_login(
    http: httpx.AsyncClient,
    *,
    code: str,
    state: str,
    keep: dict[str, str],
    client_id: str,
    client_secret: str,
    redirect_uri: str,
) -> dict:
    """Exchange the code and return the verified ID token claims."""
    if not secrets.compare_digest(state.encode(), keep["state"].encode()):
        raise ValueError("state mismatch")
    response = await http.post(
        f"{ISSUER}/oauth/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
            "code_verifier": keep["verifier"],
            "client_id": client_id,
            "client_secret": client_secret,
        },
    )
    response.raise_for_status()
    id_token = response.json()["id_token"]

    keys = (await http.get(f"{ISSUER}/oauth/jwks")).raise_for_status().json()["keys"]
    kid = jwt.get_unverified_header(id_token)["kid"]
    key = jwt.PyJWK(next(k for k in keys if k["kid"] == kid)).key
    claims = jwt.decode(id_token, key, algorithms=["RS256"], audience=client_id, issuer=ISSUER)
    if claims.get("nonce") != keep["nonce"]:
        raise ValueError("nonce mismatch")
    return claims
```

Your `/auth/login` route calls `start_login`, stores `keep`, and redirects. Your `/auth/callback` route calls `finish_login`, then creates a session for `int(claims["sub"])`.

## 6. PHP example (Crew Center, Laravel)

Needs `composer require firebase/php-jwt`.

```php
<?php
use Firebase\JWT\JWK;
use Firebase\JWT\JWT;

const ISSUER = 'https://auth.qatarivirtual.com';

function b64url(string $bytes): string {
    return rtrim(strtr(base64_encode($bytes), '+/', '-_'), '=');
}

function startLogin(string $clientId, string $redirectUri): string {
    $_SESSION['sso'] = [
        'state'    => b64url(random_bytes(24)),
        'nonce'    => b64url(random_bytes(24)),
        'verifier' => b64url(random_bytes(64)),
    ];
    return ISSUER . '/oauth/authorize?' . http_build_query([
        'response_type'         => 'code',
        'client_id'             => $clientId,
        'redirect_uri'          => $redirectUri,
        'scope'                 => 'openid profile email',
        'state'                 => $_SESSION['sso']['state'],
        'nonce'                 => $_SESSION['sso']['nonce'],
        'code_challenge'        => b64url(hash('sha256', $_SESSION['sso']['verifier'], true)),
        'code_challenge_method' => 'S256',
    ]);
}

function finishLogin(string $clientId, string $secret, string $redirectUri): object {
    $keep = $_SESSION['sso'] ?? null;
    unset($_SESSION['sso']);
    if (!$keep || !hash_equals($keep['state'], (string) ($_GET['state'] ?? '')) || empty($_GET['code'])) {
        throw new RuntimeException('Sign-in failed');
    }

    $context = stream_context_create(['http' => [
        'method'  => 'POST',
        'header'  => 'Content-Type: application/x-www-form-urlencoded',
        'content' => http_build_query([
            'grant_type'    => 'authorization_code',
            'code'          => $_GET['code'],
            'redirect_uri'  => $redirectUri,
            'code_verifier' => $keep['verifier'],
            'client_id'     => $clientId,
            'client_secret' => $secret,
        ]),
    ]]);
    $tokens = json_decode((string) file_get_contents(ISSUER . '/oauth/token', false, $context), true);
    $jwks = json_decode((string) file_get_contents(ISSUER . '/oauth/jwks'), true);

    // Verifies the signature and expiry.
    $claims = JWT::decode($tokens['id_token'] ?? '', JWK::parseKeySet($jwks));
    if ($claims->iss !== ISSUER || $claims->aud !== $clientId || ($claims->nonce ?? '') !== $keep['nonce']) {
        throw new RuntimeException('Invalid ID token');
    }
    return $claims;
}
```

After it returns, regenerate the session ID, then log the pilot in with `(int) $claims->sub`.

## 7. Per application

| Application | Work |
| :--- | :--- |
| OryxOps | Add `/api/auth/sso/login` and `/api/auth/sso/callback`; after the callback issue the existing OryxOps JWT in a cookie or URL fragment, never the query string. |
| Oryxpace | Add `/auth/sso/redirect` and `/auth/sso/callback`; `Auth::guard('web')->login($pilot)` after the existing staff check. |
| Crew Center (Flare) | Add an `auth/sso` controller; call `Session::create('user', $pilotId)`, as `User::vanetLogin()` does. |

The redirect URIs in `auth-clients.example.json` are proposals. Match them to the routes each application actually adds.

## 8. Errors

| What you see | Cause |
| :--- | :--- |
| "This application is not registered" | Unknown `client_id`, or `redirect_uri` is not an exact match |
| Callback has `error=invalid_request` | Missing or wrong PKCE parameters |
| Callback has `error=invalid_scope` | `scope` lacks `openid` |
| Token `401 invalid_client` | Wrong secret, or `auth-clients.json` changed without a restart |
| Token `400 invalid_grant` | Code expired or reused, verifier or `redirect_uri` differs, or pilot inactive |
| `403` fetching keys | Default `urllib` User-Agent (section 3) |
| `429` on sign-in | Too many failed attempts; wait up to 15 minutes |

## 9. Checklist

- [ ] Client registered with a real secret hash and exact redirect URIs
- [ ] `state`, `nonce` and PKCE are checked
- [ ] Code exchange happens on the backend; the secret is never in frontend code
- [ ] ID token signature, `iss`, `aud`, `exp` are verified
- [ ] Session ID is regenerated after sign-in
- [ ] Tokens and codes are not logged
- [ ] `status = 1` and roles are checked by your app
- [ ] Sign out works
- [ ] The old login form stays until the new path has run cleanly
