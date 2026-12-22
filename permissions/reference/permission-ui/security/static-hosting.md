# Static hosting — security assumptions

This document records deliberate design decisions about how the UI is served and exposed, so reviewers do not re-open settled questions. It covers the nginx container, the runtime configuration file, external ingress, and the browser security headers.

## Scope

- Producer: `Dockerfile` (final stage on `simple-nginx`), and the Helm chart under `helm/permission-ui/`: `templates/configmap.yaml` (`main.json` and `nginx.conf`), `templates/deployment.yaml`, `templates/httpproxy.yaml`, and `values.yaml` (`config.csp`, `httpProxy`).
- Consumers: browsers loading the UI, and `src/providers/ConfigProvider.tsx`, which fetches `/config/main.json` and validates it with the `Config` schema in `src/context/ConfigContext.ts`.
- Upstream: Contour, which renders the `HTTPProxy`, and cert-manager when `httpProxy.tls.certManager.enabled` is set.

## Baseline posture

| Property              | Setting                                                                          | Rationale                                                                                 |
| --------------------- | -------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------- |
| Server code           | None; nginx serves static files with `try_files $uri /index.html`                | No server-side logic means no server-side attack surface beyond nginx itself.             |
| Runtime configuration | `config/main.json` from a ConfigMap, mounted read-only                           | Holds only public values (client ID, IdP authority, redirect URI, endpoints); no secrets. |
| Ingress               | Optional Contour `HTTPProxy` (`httpProxy.enabled`), REST only, no auth extension | The static assets must load before sign-in; the backend verifies every API call.          |
| TLS                   | `httpProxy.tls.enabled`, off by default                                          | Certificates and hostnames are deployment-specific.                                       |
| CSP                   | `config.csp`, empty by default; sent only when set                               | The policy depends on the deployment's IdP and backend origins.                           |
| HSTS                  | `Strict-Transport-Security: max-age=3600`, sent only when `config.csp` is set    | Enabled together with the CSP by operators who harden the deployment.                     |

## Trust boundaries

- **Trusted:** the operator who sets the Helm values, and the ConfigMap that delivers `main.json`.
- **Untrusted:** every client of the ingress; all served content is public.
- **Assumption:** the runtime configuration never contains a secret. Anyone who can load the UI can read `main.json`.
- **Assumption:** operators who expose the UI publicly set `config.csp` for their IdP and backend origins and enable TLS. Without a CSP, the browser applies no script-source restriction, which weakens the protection of the tokens described in [authentication.md](authentication.md).

## Threat model

- **Defends against:** tampering with the configuration from inside the container (the ConfigMap is mounted read-only), and exposure of secrets through the static content (none are served).
- **Non-goals:** access control on the static assets, which are public by design, and choosing a CSP that fits every deployment.

## Design and rationale

- **Decision: no edge authentication on the HTTP proxy.** `templates/httpproxy.yaml` renders no `authorization` block. The bundle and `main.json` must be served to signed-out browsers so that the UI can start the OpenID Connect flow, and every data request is authorized by the backend using the user's token.
- **Decision: runtime configuration is public.** The `Config` schema accepts only the client ID, authority, redirect URI, scope, and endpoint URLs. Adding a secret to it would publish the secret to every visitor.
- **Decision: the operator sets the CSP and HSTS.** `config.csp` defaults to empty because a correct policy must list the IdP and backend origins of each deployment. When it is set, `nginx.conf` adds both `Content-Security-Policy` and `Strict-Transport-Security`.

## Accepted trade-offs

- **No CSP by default** (status: accepted). A default deployment sends no `Content-Security-Policy` and no `Strict-Transport-Security` header. Operators set `config.csp` per deployment. A re-raised finding belongs in the deployment's values, not in the chart default.
- **Public static assets** (status: accepted). The bundle and `main.json` are reachable without signing in; they contain no secret and grant no data access.

## Tests that lock this in

No regression test covers these decisions yet. Rendering the chart with `helm template helm/permission-ui` shows the `nginx.conf` headers and the `HTTPProxy` without an `authorization` block.

## See also

- [authentication.md](authentication.md)
- `Dockerfile`, `helm/permission-ui/templates/configmap.yaml`, `helm/permission-ui/templates/httpproxy.yaml`, `helm/permission-ui/values.yaml`
- [Contour HTTPProxy API reference](https://projectcontour.io/docs/1.33/config/api/)
- [MDN: Content-Security-Policy](https://developer.mozilla.org/en-US/docs/Web/HTTP/Headers/Content-Security-Policy)
