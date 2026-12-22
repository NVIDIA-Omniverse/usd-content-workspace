# Authentication — security assumptions

This document records deliberate design decisions about how the UI signs users in and calls the backend, so reviewers do not re-open settled questions. It covers the browser OpenID Connect flow, where tokens are stored, client-side logging, and how the access token reaches the backend services.

## Scope

- Producer: `src/providers/AuthProvider.tsx` (`AuthProvider`, the `UserManager` settings), `src/components/AuthRequired.tsx` (`AuthRequired`), and the API clients in `src/state/` (`metadata.ts`, `policies.ts`, `diagnostics.ts`, `users.ts`).
- Configuration: `auth.clientId`, `auth.authority`, `auth.redirectUri`, and `auth.scope` in `config/main.json`, validated by the `Config` schema in `src/context/ConfigContext.ts` and rendered from the chart's `openId` values by `helm/permission-ui/templates/configmap.yaml`.
- Upstream: the OpenID Connect identity provider, the Permission Service API (`endpoints.backend`), and the optional User Info Service (`endpoints.userService`).
- Libraries: [`oidc-client-ts`](https://github.com/authts/oidc-client-ts) 3.2.1 and [`react-oidc-context`](https://github.com/authts/react-oidc-context).

## Baseline posture

| Property           | Setting                                                                                   | Rationale                                                                       |
| ------------------ | ----------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------- |
| Client type        | Public OIDC client; no client secret                                                      | A browser application cannot keep a secret.                                     |
| Flow               | Authorization code with PKCE (`S256`), the `oidc-client-ts` default `response_type: code` | PKCE binds the authorization code to the browser session that started the flow. |
| Token storage      | `localStorage`, through `WebStorageStateStore`                                            | Keeps the session across tabs and page reloads.                                 |
| Silent renewal     | `signinSilent` first, then `signinRedirect` (`AuthRequired`)                              | Avoids an interactive redirect while the IdP session is still valid.            |
| Logout propagation | `BroadcastChannel("session")` removes the user in every open tab                          | A logout in one tab ends the session in all tabs that share the stored tokens.  |
| Backend calls      | `Authorization: Bearer <access_token>` on every request in `src/state/`                   | The backend services verify the token and make every authorization decision.    |
| Client logging     | `oidc-client-ts` logs at `Log.DEBUG` to the browser console                               | Kept for troubleshooting sign-in in deployed environments.                      |

## Trust boundaries

- **Trusted:** the identity provider configured as `auth.authority`, and the backend services that verify the access token.
- **Untrusted:** everything that runs in the browser, including this UI. Hiding a page or button in the UI is a usability feature, not access control.
- **Assumption:** the backend services verify the token's signature, audience, and issuer, and authorize each request themselves. If a backend accepted requests without verifying the token, the UI would provide no protection.
- **Assumption:** no attacker-controlled script runs in the page origin. If one does (XSS or a compromised dependency), it can read the tokens from `localStorage` and call the backend as the user.

## Threat model

- **Defends against:** interception or replay of the authorization code (PKCE), use of the UI without signing in (`AuthRequired` redirects to the IdP), and stale sessions in other tabs after logout.
- **Non-goals:** protecting tokens from script that already runs in the page origin, and enforcing permissions in the browser.

## Design and rationale

- **Decision: sign in as a public client with authorization code and PKCE.** `UserManager` is created in `AuthProvider` without a client secret; `oidc-client-ts` defaults to `response_type: code` and sends an `S256` code challenge. Reverting to the implicit flow would expose tokens in the redirect URL.
- **Decision: store tokens in `localStorage`.** `AuthProvider` passes `WebStorageStateStore({ store: window.localStorage })` as `userStore`, so the session survives reloads and is shared by every tab. Protection of the stored tokens relies on preventing script injection in the page origin (see [static-hosting.md](static-hosting.md) for the CSP). The summary comment on `AuthProvider` says tokens are stored in cookies; the code stores them in `localStorage`.
- **Decision: the backend is the only authorization point.** Every API client in `src/state/` sends the access token as a bearer token, and the UI makes no access decision of its own.
- **Decision: keep `oidc-client-ts` debug logging.** `AuthProvider` sets `Log.setLogger(console)` and `Log.setLevel(Log.DEBUG)` in every build so that sign-in problems can be diagnosed from the browser console of a deployed environment.

## Accepted trade-offs

- **Tokens readable by page script** (status: accepted). Script running in the page origin can read the tokens from `localStorage`. This is accepted in exchange for sessions that survive reloads and are shared across tabs; the mitigation is preventing script injection, not hiding the tokens. Move a re-raised finding to an XSS finding against the affected code.
- **Verbose client logging** (status: accepted). Debug output from `oidc-client-ts` is visible in the browser console of the signed-in user. It is accepted for troubleshooting; the console belongs to the same user who owns the session.

## Tests that lock this in

No regression test covers these decisions yet. The test helpers in `src/util/tests/auth.ts` mock the authenticated user for page tests but do not assert the flow, the storage, or the bearer header.

## See also

- [static-hosting.md](static-hosting.md)
- `src/providers/AuthProvider.tsx`, `src/components/AuthRequired.tsx`, `src/context/ConfigContext.ts`
- [OAuth 2.0 for Browser-Based Applications](https://datatracker.ietf.org/doc/html/draft-ietf-oauth-browser-based-apps)
- [RFC 7636: Proof Key for Code Exchange](https://www.rfc-editor.org/rfc/rfc7636)
