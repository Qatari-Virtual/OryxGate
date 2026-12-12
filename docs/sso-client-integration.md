# Connecting an Application to Central Sign-In

Contract details: [identity-service-spec.md](./identity-service-spec.md). Any standard OpenID Connect library works (Authlib for Python, Laravel Socialite, `league/oauth2-client` for PHP).

## 1. Register the application

On the VPS:

```bash
cd ~/oryxgate
[ -f auth-clients.json ] || cp auth-clients.example.json auth-clients.json
.venv/bin/python -m app.identity.clients oryxops
```

Put the SHA-256 value and the application's real redirect URI in `auth-clients.json`, put the secret in the application's `.env`, then `pm2 restart oryxgate`. **Replace every example hash and remove applications you are not connecting yet.**

## 2. Settings the application needs

| Setting | Value |
| :--- | :--- |
| Issuer / discovery | `https://auth.qatarivirtual.com/.well-known/openid-configuration` |
| Flow | Authorization code with PKCE (`S256`) |
| Scope | `openid profile email` |
| Client authentication | `client_secret_basic` or `client_secret_post` |

## 3. What the application does

1. **No local session:** generate `state`, `nonce` and a PKCE verifier, keep them server-side or in a short-lived `HttpOnly` cookie, and redirect to the authorize endpoint.
2. **Callback:** check `state`, exchange the code from the backend, verify the ID token (`RS256` against JWKS, `iss`, `aud`, `exp`, `nonce`).
3. **Create the application's own session** for `pilot_id = int(sub)`. Keep it short (about 8 hours); the redirect renews it without a form.
4. **Keep authorisation local:** read roles, permissions and `status` as before.
5. **Sign out:** end the local session, then redirect to `/logout?id_token_hint=…&post_logout_redirect_uri=…`.

For a public page that only wants to show "signed in as", add `prompt=none` and treat `error=login_required` as anonymous.

Keep the old login form until the new path has run cleanly.

## 4. Per application

| Application | Work |
| :--- | :--- |
| OryxOps | Add `/api/auth/sso/login` and `/api/auth/sso/callback` to the backend; after the callback issue the existing OryxOps JWT, handed to the frontend in the URL fragment or a cookie, never the query string. Require `status = 1`. |
| Oryxpace | Add `/auth/sso/redirect` and `/auth/sso/callback`; `Auth::guard('web')->login($pilot)` after the existing staff check. |
| Crew Center (Flare) | Add an `auth/sso` controller; after verifying the token call `Session::create('user', $pilotId)`, as `User::vanetLogin()` does. |

The redirect URIs in `auth-clients.example.json` are proposals. Make them match the routes each application actually adds.
