(storage-navigator-app-configuration-configuration)=
# Configuration

Storage Navigator reads a single runtime configuration file, `config.json`, once when the page loads. The chart renders this file from Helm values into a ConfigMap and mounts it into the container's static content root; this file supplies the deployment defaults. A valid empty object (`{}`) uses built-in defaults: no default discovery, no reference links, a 30-second request timeout, a batch size of 25, and Archive service and USD Search integrations enabled. A missing file, network failure, invalid JSON, or invalid configuration blocks startup with a configuration error. This prevents a failed load from silently re-enabling features disabled by the deployment.

For local development, copy `config.example.json` to the ignored `public/config.json` before starting the app. Keep an existing configuration file if one is already present. Other static hosts must also serve a valid `/config.json`.

(storage-navigator-app-configuration-configuration-settings)=
## Configuration Settings

| Setting | Helm value (`config.*`) | Default | Description |
|---|---|---|---|
| Default discovery URL | `defaultDiscovery` | `""` (unset) | When set, Storage Navigator auto-connects to this discovery URL on load, hides the manual "Add Connection" UI, and surfaces every storage service the discovery endpoint advertises as a top-level node in the path tree. When unset, the app falls back to the manual "Add Connection" UX, letting the user enter a discovery URL themselves. |
| Reference links | `references` | `[]` | A list of external links shown to end users in a dropdown next to the application menu. Each entry has a `label`, a `url` opened in a new tab, and an optional `icon` (a Tabler icon name, without the `ti-` prefix). An entry with an omitted or unrecognized icon is shown without a glyph. |
| Archive service | `features.archiveService` | `true` | When `false`, Navigator skips Archive service discovery and preparation requests and uses the existing browser download flow. When `true`, the Archive service must also be advertised by discovery and satisfy the existing cookie-origin requirements. |
| USD Search | `features.usdSearch` | `true` | When `false`, Navigator hides search controls, skips USD Search discovery and search requests, and keeps folder browsing active even when search criteria are present. When `true`, discovery must also advertise a supported USD Search API. |
| Search cutoff | `usdSearch.cutoffThreshold` | `1.6` with an image; `1.1432` for text-only searches | Optional nonnegative number overriding the minimum raw vector score for all vector queries. Higher values reject weaker matches. Filter-only searches do not use a cutoff. |
| Content-Security-Policy | `csp` | `""` (unset) | When set, the nginx server emits this value as the page's `Content-Security-Policy` response header, along with an HSTS header. When unset, neither header is emitted. |

```{note}
The runtime configuration schema also defines a request timeout (`requestTimeout`, default 30000 milliseconds) and a batch size for parallel batch operations like delete and copy/paste (`batchSize`, default 25). The chart does not currently expose Helm values for these two settings. Deployments that need non-default values must supply their own `config.json` rendering outside this chart's ConfigMap.
```

### Feature flags

Flags apply to every user and storage connection within a Navigator deployment. Set them under `features` in `config.json`:

```json
{
  "features": {
    "archiveService": false,
    "usdSearch": false
  }
}
```

The supported flags are `archiveService` and `usdSearch`, both defaulting to `true`. Omitting `features` or an individual flag keeps the corresponding integration enabled. Values must be JSON booleans, not strings such as `"false"`. The Helm chart rejects unknown flag names at install or upgrade time, so a misspelled flag cannot silently leave a feature enabled. The application itself ignores unknown flag names and logs a warning in the browser console, so an older image keeps starting when paired with configuration from a newer chart. An enabled flag still requires the corresponding backend service to be available. Flags control the UI and its requests; backend authorization continues to control access.

When the Archive service is disabled or unavailable, downloads use the browser's File System Access API and ask the user to choose a destination folder. This fallback requires a browser that supports that API.

When USD Search is disabled, text, filter, folder-scope, and image search controls are hidden. Existing search criteria in the URL or navigation state are preserved but ignored until search is enabled again.

Deployment configuration is kept for the lifetime of the page. Existing browser tabs need a reload after a deployment changes flags; configuration is not stored in local storage or refreshed in the background.

### Console overrides

After the app has loaded, local and deployed builds expose `window.navigatorFeatures` in the browser's developer console:

```javascript
console.table(window.navigatorFeatures.list()); // Configured, override, and effective values
window.navigatorFeatures.set("archiveService", false); // Disable immediately in this tab
window.navigatorFeatures.set("archiveService", true); // Enable immediately in this tab
window.navigatorFeatures.reset("archiveService"); // Restore this flag's deployment value
window.navigatorFeatures.set("usdSearch", false); // Hide search and return to folder browsing
window.navigatorFeatures.reset("usdSearch"); // Restore the deployment's search setting
window.navigatorFeatures.reset(); // Clear all overrides
```

Overrides take precedence over `config.json` and update the running app immediately. Disabling the Archive service stops new preparation requests, cancels pending preparations, and prevents late preparation responses or old notification retry links from starting archive downloads. Download actions from already-open menus use the browser fallback. Downloads already handed to the browser continue independently.

Disabling USD Search immediately hides its controls and returns to the folder listing. New searches and automatic pagination stop; an in-flight request may finish. Enabling search again restores the controls and uses any existing search criteria.

Overrides affect only the current tab, are never persisted, and disappear on reload. They do not modify deployment configuration or affect other users. The console accepts only known flag names and boolean values. Enabling a flag does not provide a missing backend service or change backend permissions.

### Custom search cutoff

Add an optional `usdSearch` section to `config.json` to override the cutoff:

```json
{
  "usdSearch": {
    "cutoffThreshold": 1.6
  }
}
```

Omit `usdSearch` or `cutoffThreshold` to keep the built-in defaults. The value must be a JSON number, not a quoted string. Reload the page after changing the file.

The cutoff applies to vector matches before search rankings are combined. Keyword matches can still appear below the cutoff when text is supplied alongside an image.

### Configuring `config.json` in the Helm Chart

```yaml
config:
  csp: "default-src 'self'"
  defaultDiscovery: "https://discovery.example.com"
  features:
    archiveService: false
    usdSearch: false
  usdSearch:
    cutoffThreshold: 1.6
  references:
    - label: "Documentation"
      url: "https://docs.example.com"
      icon: "book"
    - label: "Support"
      url: "https://support.example.com"
      icon: "lifebuoy"
```

navigator-values.yaml

The rendered `config.json` is mounted at the container's static content root and fetched by the application once per session. The chart does not roll existing pods automatically when only these values change. An upgrade that changes `config.*` updates the ConfigMap, but running pods keep serving the previously mounted file until they restart. Trigger a rollout explicitly (for example `kubectl rollout restart`) after an upgrade that changes only configuration values. See {ref}`Installing the Chart <storage-navigator-app-deployment-installing-the-chart>` for the install and upgrade commands.

(storage-navigator-app-configuration-see-next)=
## See next

- {ref}`Features <storage-navigator-app-features-features>`. The folder tree, content views, uploads, tags, and versioning driven by the connected storage stack.
