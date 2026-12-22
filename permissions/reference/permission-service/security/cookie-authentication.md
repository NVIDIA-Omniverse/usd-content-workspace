# Cookie authentication — security assumptions

This document records the deliberate design decisions behind reading the inbound access token from configured
cookies (Helm `openId.cookies.enabled` / `openId.cookies.names`, environment `ENABLE_ACCESS_TOKEN_COOKIES` /
`ACCESS_TOKEN_COOKIES`), so reviewers do not re-open settled questions. It covers three attack surfaces:
cross-site request forgery (CSRF) against an API that a browser now authenticates implicitly, ambiguity between
the `Authorization` header and cookies (downgrade or confusion between two credentials), and hostile or malformed
`Cookie` headers.

## Scope

- **Producer:** `crates/permission-auth/src/access_token.rs` — `extract_access_token`, `parse_bearer`, `to_visible_ascii`, `find_cookie`, `cookie_pairs`, and `unquote`. Configuration is `AuthCookieConfig` in `crates/permission-auth/src/config.rs`,
  validated by `parse_cookie_name` and by `AuthConfig::load`.
- **Consumers:** the REST authentication layer (`crates/permission-service/src/http/middlewares/auth.rs`) and the gRPC `PermissionService` interceptor (`crates/permission-service/src/grpc/interceptors/auth.rs`). Both pass `AuthCookieConfig::enabled_names`, so a disabled configuration never reads
  cookies. `crates/permission-auth` is also consumed by other services, which inherit the same disabled default.
- **Upstream dependencies:** the application that issues the cookie (it owns the `Domain`, `Path`, `Secure`,
  `HttpOnly`, and `SameSite` attributes); the browser's CORS enforcement; the Contour `HTTPProxy` CORS policy
  rendered from `httpProxy.corsPolicy` (`helm/permission-service/templates/http-proxy.yaml`); and the Helm chart
  that renders the two environment variables (`ENABLE_ACCESS_TOKEN_COOKIES` and `ACCESS_TOKEN_COOKIES` in
  `helm/permission-service/templates/deployment.yaml`).

## Baseline posture

| Property | Setting | Rationale |
|----------|---------|-----------|
| Default | Disabled (`openId.cookies.enabled: false`) | Existing deployments keep accepting tokens only from the `Authorization` header; cookie names are ignored while disabled. |
| Default cookie name | `access-token` in the chart (`openId.cookies.names`); none in the service (`ACCESS_TOKEN_COOKIES`) | Enabling cookies in the chart works with the conventional name; operators sharing a domain with other applications should pick a name only the trusted issuer sets. |
| Enabled without names | Chart render fails; service exits at startup | An operator who asks for cookie authentication must not get a deployment that silently ignores cookies. |
| Precedence | A present `Authorization` header always decides | A rejected, malformed, or non-`Bearer` header is never retried with a cookie. |
| Cookie selection | First configured name, in configured order, with a non-empty value; first occurrence of a duplicated name | Deterministic and independent of the order cookies appear across names. |
| Name matching | Exact and case-sensitive; names must be RFC 9110 `token`s | Rejects separators, controls, whitespace, and non-ASCII at startup. |
| Verification | Same `verify_user_token` path as bearer tokens | Same signature, `exp`/`nbf`, `aud`, `iss`, required-claims, `maxTokenLength` checks, and the same valid and negative caches. |
| Logging | Cookie values never logged | The access log never copies `Cookie` (`crates/permission-service/src/access_log.rs`); the auth layer logs only error kinds. |
| Ingress CORS default | `httpProxy.corsPolicy.allowCredentials: false` (`helm/permission-service/values.yaml`) | Cross-origin credentialed browser requests are not allowed until an operator opts in. |

## Trust boundaries

- **Untrusted:** every `Authorization` header, `Cookie` header, and cookie value until the token has been verified.
  Cookie parsing only selects a candidate string; it never grants identity on its own.
- **Trusted:** the configured cookie names (operator input, validated at startup) and the identity provider that
  signs or introspects the token.
- **Deployment assumption — the cookie issuer:** the application that sets the cookie is trusted to set
  `Secure`, `HttpOnly`, and an appropriate `SameSite` attribute and to scope `Domain`/`Path` to trusted hosts. If
  a mutually distrusting application can set cookies for the same host or a parent domain, it can inject a cookie
  with a configured name (see the duplicate-name trade-off below). RFC 6265 section 8.6 warns against relying on
  cookie integrity across mutually distrusting services on the same host.
- **Deployment assumption — CORS:** cross-origin browser callers rely on the ingress CORS policy. If an operator
  sets `allowCredentials: true` together with a broad `allowOrigin`, any listed origin can make authenticated
  cross-origin calls with the user's cookies; the origin list is the trust boundary in that configuration.

## Threat model

- **Attackers considered:** a malicious website visited by a signed-in user (CSRF); a client that sends both a
  header and a cookie to exploit precedence differences; a client sending oversized, malformed, non-ASCII, or
  repeated `Cookie` headers; an operator misconfiguration (typo in a name, enabled without names).
- **Goals:** cookies never weaken the header path; a cross-site page cannot change state through the user's
  cookie under the chart defaults; malformed input fails closed; misconfiguration fails at render time or startup.
- **Non-goals:** issuing, refreshing, or protecting the cookie itself; anti-CSRF tokens or `Origin` checks inside
  the service; defending against an attacker who controls a host that can set cookies for the service's domain.

## Design and rationale

- **Decision: opt-in with an explicit switch.** `AuthCookieConfig::enabled_names` returns no names unless
  `enabled` is true (`crates/permission-auth/src/config.rs`). Turning on implicit browser credentials changes
  the CSRF posture of the API, so it must be a visible, deliberate setting rather than a side effect of listing a
  name.
- **Decision: the header always wins, and failures do not fall through.** `extract_access_token` consults cookies
  only when the `Authorization` header is absent (`crates/permission-auth/src/access_token.rs`). If a
  rejected header could be retried with a cookie, a caller (or an injected cookie) could turn an explicit
  credential failure into a success under a different identity, and logs would disagree with what the client sent.
- **Decision: a non-visible-ASCII `Authorization` header is invalid, not absent.** `parse_bearer` maps it to
  `InvalidAuthorizationHeader` (`crates/permission-auth/src/access_token.rs`), so a header with unexpected
  bytes cannot be used to trigger the cookie fallback.
- **Decision: CSRF is mitigated by the API shape plus the browser's CORS preflight.** Every state-changing REST
  endpoint uses `PUT` or `DELETE` (`crates/permission-service/src/http/policies.rs`,
  `crates/permission-service/src/http/metadata.rs`), and the only `POST` endpoints (authorization and diagnostics
  evaluation) are read-only and accept only JSON bodies through axum's `Json` extractor, which rejects requests
  without a JSON `Content-Type`. `PUT`, `DELETE`, and JSON `POST` are not CORS "simple requests", so browsers send a
  preflight, and with the chart default `allowCredentials: false` a credentialed cross-origin request is not
  allowed. Cross-site `GET` requests carry the cookie but cannot change state, and the browser does not expose the
  response to the attacking page without `Access-Control-Allow-Credentials: true` and an explicit origin.
- **Decision: every `Cookie` field is read.** HTTP/2 (and therefore gRPC) may split the `Cookie` header into
  several fields (RFC 9113 section 8.2.3), so `find_cookie` iterates all of them and skips fields that are not
  visible ASCII instead of failing the request.
- **Decision: strict cookie-name validation at startup.** `parse_cookie_name` accepts only RFC 9110 `tchar`s
  (`crates/permission-auth/src/config.rs`), and the chart rejects names with a comma before they can be split
  into two names by the comma-delimited environment variable.
- **Decision: no new verification path.** The selected value is passed to `verify_user_token`, so the length cap
  (`crates/permission-auth/src/lib.rs`), keyed-hash caching, negative caching, and required claims apply
  unchanged (see `security/token-caching.md` and `security/required-claims.md`).

## Accepted trade-offs

- **Duplicate cookie names: the first non-empty occurrence wins (accepted).** RFC 6265 section 4.2.2 says servers
  should not rely on the order of same-named cookies. A host able to set a cookie with a configured name (cookie
  tossing) can place its own value first. The value must still be a token that the identity provider issued and
  that passes every audience, issuer, and claim check, so the worst case is a request authenticated as the
  attacker's own identity, not an escalation. Rejecting requests with duplicates would break legitimate browsers
  that hold stale same-named cookies on different paths. Protection against cookie injection belongs to the cookie
  issuer (`__Host-` prefix, `Secure`, host-only cookies); re-raise only if a configured name is shared with an
  untrusted issuer.
- **No in-service CSRF token or `Origin` allow-list (accepted).** The analysis above relies on browser CORS
  enforcement and the ingress policy. An operator who enables `allowCredentials: true` must list explicit trusted
  origins; a finding about CSRF under a wildcard origin with credentials is a deployment misconfiguration, not a
  service defect.
- **gRPC reads the `cookie` metadata too (accepted).** It keeps the REST and gRPC APIs equivalent. Browsers cannot
  call the native gRPC port, so this adds no browser-driven CSRF surface.

## Tests that lock this in

- `crates/permission-auth/src/access_token.rs`: `bearer_header_is_preferred_over_cookie`,
  `cookie_is_used_when_authorization_header_is_absent`, `configured_cookie_name_order_is_respected`,
  `every_cookie_header_field_is_read`, `first_occurrence_of_duplicate_cookie_is_used`,
  `empty_cookie_values_are_skipped`, `unrelated_and_differently_cased_cookies_are_ignored`,
  `unreadable_cookie_header_is_skipped`, `non_bearer_authorization_header_is_rejected_even_with_valid_cookie`,
  `unreadable_authorization_header_is_rejected_even_with_valid_cookie`,
  `cookies_are_ignored_without_configured_names`.
- `crates/permission-auth/src/config.rs`: `cookie_name_rejects_separators_controls_and_non_ascii`,
  `cookie_name_rejects_empty_value`, `load_requires_cookie_names_when_access_token_cookies_are_enabled`,
  `access_token_cookies_are_disabled_and_empty_by_default`,
  `enabled_names_are_returned_only_when_cookies_are_enabled`.
- `crates/permission-service/src/grpc/interceptors/auth.rs`: `bearer_metadata_is_preferred_over_cookie`,
  `every_cookie_metadata_entry_is_read`, `non_bearer_authorization_is_rejected_even_with_cookie`,
  `unreadable_authorization_is_rejected_even_with_cookie`.
- `crates/permission-service/src/tests.rs`: `test_authentication_with_cookie`,
  `test_authentication_cookie_ignored_when_disabled`, `test_authentication_invalid_bearer_not_retried_with_cookie`,
  `test_authentication_invalid_cookie_token`.

## See also

- `docs/service/docs/authentication.md` — operator documentation of `openId.cookies`.
- [security/token-caching.md](token-caching.md), [security/required-claims.md](required-claims.md),
  [security/jwt-audience.md](jwt-audience.md).
- [RFC 6265](https://datatracker.ietf.org/doc/html/rfc6265) — cookie grammar (section 4.1.1), `Cookie` header
  (section 4.2), and cookie integrity weaknesses (section 8.6).
- [RFC 9110, section 5.6.2](https://www.rfc-editor.org/rfc/rfc9110.html#section-5.6.2) — `token` characters.
- [RFC 9113, section 8.2.3](https://www.rfc-editor.org/rfc/rfc9113.html#section-8.2.3) — split `Cookie` fields in
  HTTP/2.
- [axum 0.8.7 `Json` extractor](https://docs.rs/axum/0.8.7/axum/struct.Json.html) — rejection of requests without
  a JSON `Content-Type`.
- [MDN: Cross-Origin Resource Sharing](https://developer.mozilla.org/en-US/docs/Web/HTTP/Guides/CORS) — simple
  versus preflighted requests and credentialed requests.
