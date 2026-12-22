(storage-navigator-app-troubleshooting-troubleshooting)=
# Troubleshooting

Diagnosing Storage Navigator problems is mostly about identifying which of three layers is failing: runtime configuration, discovery, or authentication. Each fails independently and surfaces differently to the user. This page covers failure modes with a verifiable cause; unless noted otherwise, none of these require the deployed stack itself to be broken.

(storage-navigator-app-troubleshooting-configuration-file-problems)=
## Configuration File Problems

Storage Navigator fetches its runtime {ref}`configuration file <storage-navigator-app-configuration-configuration>` once when the page loads.

- **Missing file or network failure.** The application shows a configuration error and does not start, so it cannot silently re-enable a feature disabled by the deployment. Servers that answer a missing file with the application's `index.html` page, such as the Vite dev server and the chart's nginx, produce a "was not found" error. Check that `/config.json` is reachable. In local development, copy `config.example.json` to `public/config.json` if the latter does not exist. A valid empty object (`{}`) explicitly selects the built-in defaults.
- **Malformed file.** A `config.json` that is present but is not valid JSON, or fails schema validation (for example a `references` entry missing a required field, or an unsafe `url` scheme), surfaces as a configuration error listing every offending field, rather than being silently ignored. Check the rendered ConfigMap content against the {ref}`Configuration Settings <storage-navigator-app-configuration-configuration-settings>` table.
- **Non-2xx response.** Any HTTP failure fetching the file, including `404` or `500`, is surfaced as a configuration error. After correcting the deployment or connection, reload the page.
- **Downloads still use the Archive service after disabling it.** Verify that `config.features.archiveService` is the boolean `false`, the pods have restarted since the configuration changed (for example with `kubectl rollout restart`), and the browser tab has reloaded. Use `window.navigatorFeatures.list()` to check for a console override and `window.navigatorFeatures.reset()` to clear it. Downloads already handed to the browser continue independently.

(storage-navigator-app-troubleshooting-discovery-problems)=
## Discovery Problems

When Storage Navigator connects to a discovery URL, whether from {ref}`default discovery <storage-navigator-app-configuration-configuration>` or entered manually, it probes for a newer discovery document format first and falls back to an older stack-listing format if that probe fails for any reason (the endpoint not existing, a transport or authentication error, or a response that does not match the expected shape). This fallback is expected behavior for a discovery service that only implements the older format. It becomes a problem only if **neither** probe succeeds, which points at the discovery URL itself being wrong or unreachable rather than at Storage Navigator.

(storage-navigator-app-troubleshooting-authentication-problems)=
## Authentication Problems

- **Sign-in never starts, or the app behaves as if authentication is disabled.** The connected stack's discovery service returned no auth configuration, that is, a `404` from its auth-configuration endpoint. Confirm the stack's discovery deployment is actually configured for authentication, if it is expected to be.
- **Sign-in fails with a client-not-found error.** The identity provider configuration returned by discovery has no OAuth client registration named `navigator`, and no `default` client to fall back to either. See {ref}`Discovering the Auth Configuration <storage-navigator-app-authentication-discovering-the-auth-configuration>`.
- **Redirected back to sign-in repeatedly, or "login results are expired or invalid".** The callback's `state` does not match a sign-in started in the same browser tab. This happens when the callback was opened in a different tab, session storage was cleared, more than 10 minutes passed since sign-in started, the callback URL was reloaded or reused, or the link did not come from a sign-in started by Storage Navigator. Restart sign-in from the beginning of the flow.
- **Session drops after being idle.** The refresh token was rejected on the next proactive or reactive refresh attempt. This is expected once a refresh token is no longer valid; the application restarts the sign-in flow automatically. See {ref}`Token Refresh <storage-navigator-app-authentication-token-refresh>`.
- **The OpenID callback route itself fails to load.** Confirm the identity provider's client registration for Storage Navigator uses a redirect URI of the deployed origin plus `/openid`, matching exactly what the application requests during sign-in.

(storage-navigator-app-troubleshooting-see-next)=
## See next

This is the last page in the reading order. Return to {ref}`Overview <storage-navigator-app-index-omniverse-storage-navigator>` for the full table of contents.
