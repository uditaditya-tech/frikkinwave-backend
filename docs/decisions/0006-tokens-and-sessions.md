# 0006. Short access tokens and rotating refresh tokens, in cookies

Date: 2026-12-30. Status: accepted.

**Decision:**
- Auth signs a 15-minute access token (JWT, ES256). Everyone else verifies it with Auth's cached public key.
- A session lasts 30 days from sign-in and is not extended. Its refresh token is replaced on every use.
- Both tokens are in `HttpOnly` cookies, so scripts cannot read them.
- The token says who the user is, never what they may do. See decision 0005.

**Reused refresh tokens:** an old token should never appear again, so seeing one suggests theft, and the session ends. The token replaced last is tolerated for 30 seconds, because two tabs can refresh together. In that case only an access token is returned.

**CSRF:** cookies are sent automatically, so another site could trigger a write. Each write must also carry a header copied from the readable `csrf_token` cookie. The access token contains that value's hash, so any service can check it without a shared secret or a call to Auth.

**Costs:**
- A banned or signed-out user can keep access for up to 15 minutes.
- If the reply to a refresh is lost and the browser retries after 30 seconds, the user must sign in again.
- The web app and API must share a parent domain.

**Fake users:** load tests need tokens for generated accounts. A command inside the Auth image will create them. It has no endpoint, so it cannot be reached from the internet.

**Rejected:** tokens in browser storage (any injected script can steal them), and looking up the session on every request (Auth would become a bottleneck and a single point of failure).
