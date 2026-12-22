# Deploy Storage Navigator

> **Applies to:** Storage Navigator web UI (`storage-navigator` chart/image) · **Released:** `storage-navigator` chart and image 1.0.4 (Developer Guide 1.3.0) · **This repo's snapshot:** UI 1.0.6 in [`package.json`](../../../examples/navigator-ui/package.json). Check the [changelog](../../../examples/navigator-ui/CHANGELOG.md) for source changes. · **Sources:** the [source skill package](../NOTICE.md); [`examples/navigator-ui/`](../../../examples/navigator-ui/README.md) chart and `src/services/`

For the [source chart](../../../docs/getting_started/full/navigator.md), set `config.defaultDiscovery` to the external base URL. [Navigator 1.0.6](../../../examples/navigator-ui/CHANGELOG.md) requires a valid `config.json`. For local development copy `config.example.json` to `public/config.json`. Use `config.features.usdSearch` to hide search and suppress requests when [USD Search](../../../docs/getting_started/full/usd-search.md) is absent. Move cutoff settings to `config.usdSearch.cutoffThreshold`. Set `config.features.archiveService: false` to force browser downloads. Check the About dialog for service versions supplied by Discovery.

**Search compatibility.** [Navigator](../../../examples/navigator-ui/src/hooks/useServiceApi.ts) expects `usdsearch` at `v3`. The [Search 1.5.1 gateway](https://github.com/NVIDIA-Omniverse/usd-search/blob/566e4f075eb35960a42a4d1c5a8a5a4b4eddb5c2/helm/usdsearch/README.md#L2214-L2225) advertises `usdsearch.search_hybrid` at `v1`. Verify the [known asset](../../../docs/getting_started/full/usd-search.md#verify-a-known-asset) at the gateway. Report Navigator search separately and leave its controls disabled when incompatible. Changing the advertised version alone cannot establish compatibility.

Navigator is a client application of Discovery and the Storage REST API. It defines no service API of its own. Component map: [components-navigator.md](components-navigator.md).

## Storage Navigator UI

Storage Navigator probes `/api/v2/services` and falls back to `/api/v1/services` if the probe fails. For a v2 catalog, the [API registry](../../../examples/navigator-ui/src/hooks/useServiceApi.ts) requires `filefolder` v1alpha to add a connection. For the filesystem example, set `versions.v1alpha.path` to `/v1alpha` for `filefolder`, `fileobject`, `versioning` and `capabilities`. Navigator appends the resource and operation. See the [static catalog example](deploy-local-process-reference-services.md#static-catalog).

For a protected deployment, a 401 initiates the [OpenID Connect flow](../../../examples/navigator-ui/src/services/auth.ts) using `auth-config` and the `/openid` callback. For the workstation path, see [Build Storage Navigator locally](../../../docs/getting_started/local.md#build-storage-navigator-locally).

The snapshot source adds two Discovery-driven behaviors that the released 1.0.4 import did not have; confirm on your deployment whether its image has them ([component map](components-navigator.md#released-104-versus-this-snapshot)):

- **Metadata:** it uses the Storage `metadata` endpoint at `v1beta` when Discovery v2 advertises it, and `v1alpha` otherwise.
- **ZIP download:** when the feature is enabled and Discovery advertises an `archive` endpoint (`v1alpha`) on the same site as the Navigator origin, downloads go through that archive service as one ZIP. Otherwise Navigator uses the browser File System Access flow (Chromium-based browsers). This repository ships no archive service.

### Test Storage Navigator on kind

For an anonymous, read-only test, follow [Test Storage Navigator on kind](../../../docs/getting_started/full/lab.md#test-storage-navigator-on-kind). Use the [browser lab installer](../../../docs/getting_started/full/lab/navigator.sh) after creating the disposable kind cluster. The separate `clients.sh` check uses placeholder domains and proves asset delivery only.

- Keep the browser URL, Navigator’s `config.defaultDiscovery` and Storage’s `discovery.omniverse.nvidia.com/external-rest-endpoint` aligned with the local `kubectl port-forward` address and port.
- Route `/api/` to Auto Discovery’s external port 8081 and Storage REST paths to port 8012. Preserve percent-encoded object addresses. Cluster DNS names belong on the proxy side. Use the [lab NGINX example](../../../docs/getting_started/full/lab/navigator-nginx.conf) for this snapshot only.
- Verify the browser’s actual `/config.json`, `/api/v2/services`, `/v1alpha/capabilities/top-level-addresses` and folder requests. A successful v1beta curl check alone does not establish Navigator compatibility. For S3, configure the bucket, region and credentials on Storage. Enter the Discovery base URL in Navigator.
- Browse a nested folder, reload it and compare a file saved with the native browser picker. Report version enumeration, file transfer and sign-in separately. If version listing returns 412, inspect the endpoint’s versioning setting before changing any bucket permissions.

> **VM note:** If the port forward runs in a VM and the browser runs on another machine, use the guide’s SSH tunnel on the browser machine. Keep the same loopback port at both ends.

### Prerequisites

- Storage Service and Discovery running, with ingress and TLS ([deploy-production-stack.md](deploy-production-stack.md)). Navigator is a browser app; every URL in the external catalog must be reachable from users' browsers.
- An OIDC client registration that allows the redirect URI `https://navigator.<domain>/openid`. Navigator looks up the client named `navigator` in `auth-config`, then `default` (the operator chart copies `default` to `navigator` when no `navigator` registration exists; [deploy-discovery.md](deploy-discovery.md#authentication-bootstrap)).
- Backend CORS for the Navigator origin when objects are read or written through redirect URLs ([deploy-production-stack-storage-service.md](deploy-production-stack-storage-service.md#backend-permissions)), and Storage `httpProxy.corsPolicy` that admits the Navigator origin (the Storage default admits any subdomain of its `fqdn.domain`).
- Optional permission panel: the UI includes `@omniverse/storage-permission-ui` only if that package was installed and built at build time; otherwise a stub keeps the build working and the panel is absent. Released 1.0.4 declared version `0.0.24` from an `@omniverse` npm registry; the snapshot installs it from [`permissions/reference/storage-permission-ui`](../../../permissions/reference/storage-permission-ui/README.md) (build its library with `npm run build:lib` first; see the UI README). Whether a given released image includes it is not recorded in this snapshot. The panel needs a Permission Service ([deploy-permissions-and-auth.md](deploy-permissions-and-auth.md)).
- Optional archive service (snapshot behavior): it must be advertised through Discovery and served on the same site as Navigator (same scheme and same registrable domain, approximated as the last two DNS labels), because its download relies on a `SameSite=Strict` cookie. A cross-site archive service is ignored with a console warning.

### Values

Snapshot chart: [`helm/storage-navigator/values.yaml`](../../../examples/navigator-ui/helm/storage-navigator/values.yaml).

```yaml
image:
  repository: nvcr.io/nvidia/omniverse/storage-navigator
  tag: "1.0.4"
  pullSecrets:
    - name: ngcpull-secret
config:
  defaultDiscovery: "https://<domain>"   # auto-connect; hides "Add Connection"
  csp: ""                                # Content-Security-Policy; setting it also adds HSTS (max-age=3600)
  references: []                         # links shown next to the app menu: {label, url, icon}
service:
  port: 8080
httpProxy:
  enabled: true
  fqdn: { host: navigator, domain: "<domain>" }
  tls: { enabled: true, secretName: usd-content-workspace-cert }
```

`config.defaultDiscovery` accepts a hostname or full URL; a bare hostname gets `https://`. When it is empty, users add connections manually. Set `config.csp` for production; a policy that allows `connect-src` to Discovery, Storage, the IdP, and the backend redirect hosts is required, or the app breaks. With an archive service, also allow it in `connect-src` (the prepare call). The download itself is a form `POST` into a hidden iframe, so a policy that restricts `form-action` or `frame-src` must admit the archive host; test with a real download, because this snapshot documents no CSP for it. The default nginx route timeout is `response: 10s`, `idle: 3s`.

### Runtime configuration

The chart renders a ConfigMap with `nginx.conf` and `config.json`, mounted at `/usr/local/nginx/conf/nginx.conf` and `/var/www/html/config.json`. The app reads `config.json` on boot ([`appConfigService.ts`](../../../examples/navigator-ui/src/services/appConfigService.ts)):

| Field | Default | Set by the chart |
| --- | --- | --- |
| `defaultDiscovery` | `""` | yes (`config.defaultDiscovery`) |
| `references` | `[]` (http(s) or root-relative URLs only) | yes (`config.references`) |
| `requestTimeout` | 30000 ms (max 300000) | no |
| `batchSize` | 25 (max 500) | no |
| `features.archiveService` | true | yes (`config.features.archiveService`) |
| `features.usdSearch` | true | yes (`config.features.usdSearch`) |

A missing or malformed `config.json` stops startup. For local development, create `public/config.json` from `config.example.json` before building. To change `requestTimeout` or `batchSize` with the snapshot chart you must override the mounted file (for example with your own ConfigMap in `volumes`/`volumeMounts`); the chart does not template them.

### Install

```bash
helm upgrade --install storage-navigator <chart> -n <ns> -f navigator-values.yaml -f ingress-values.yaml
kubectl -n <ns> rollout status deployment/storage-navigator
```

Add `navigator.<domain>` to the certificate ([deploy-production-stack-ingress-and-tls.md](deploy-production-stack-ingress-and-tls.md#certificates)).

### Validate

```bash
curl -fsS https://navigator.<domain>/ | grep -i '<title>'      # the Navigator shell, not an IdP page
curl -fsS https://navigator.<domain>/config.json | jq .
```

The liveness/readiness probes hit `/health`; the chart's `nginx.conf` has no `/health` location, so `try_files` returns `index.html` with 200. A passing probe only proves nginx serves files. Then sign in as a real user, browse the tree, upload a file, and confirm the Discovery route Navigator used (browser console logs the v2 fallback reason if it fell back to v1). If you deploy an archive service, download a folder and confirm you get one ZIP; a console warning that the archive service "is on a different origin than the app" means it failed the same-site check and Navigator fell back to the File System Access flow. Edit a tag on a file to exercise whichever metadata API version Discovery selected.

### Security notes

- The SPA holds the user's tokens in the browser; serve it only over TLS and set `config.csp`.
- The ServiceAccount has `automount: false`; keep it.
- `securityContext` and `podSecurityContext` are empty by default. The snapshot `Dockerfile` ends with `USER nvs` (`ARG SERVE_USER`, the user the default simple-nginx image provides, as simple-nginx does); the runtime user of the released 1.0.4 image is not recorded here. Test `runAsNonRoot: true` and `readOnlyRootFilesystem: true` before enabling them. If you build with another `SERVE_IMAGE`, set `SERVE_USER` to a non-root user that exists in it.
- Archive downloads (snapshot): the prepare call carries the bearer token, but the download `POST` carries only the `SameSite=Strict` cookie that the prepare response sets. Navigator's same-site check (last two DNS labels) only decides whether to try the archive path; it is not a security control. Cookie scope, lifetime, and per-item authorization belong to the archive service, which this repository does not define.
