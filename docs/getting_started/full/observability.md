<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Observability

Correlate a client operation with service logs and backend activity. Use this check to distinguish an access denial from a failed storage request.

## Before you begin

Use the [private test kubeconfig](requirements.md#select-a-test-cluster) and a working [Storage access test](integration-tests.md#compare-two-identities). You need permission to read pod logs in `storage-apis`. Keep raw logs private. They can contain addresses, principal IDs and signed URLs.

## Follow a request

Record the start time in the cluster terminal.

```bash
# Run in a Bash terminal.
start=$(date -u +%Y-%m-%dT%H:%M:%SZ)
kubectl -n storage-apis get pods -l app.kubernetes.io/instance=storage-service
```

Expect ready pods. Run [the access check](integration-tests.md#compare-two-identities) from the client. Then collect logs from every matching replica in the cluster terminal.

```bash
# Run in a Bash terminal.
(
  set -e
  umask 077
  log=$(mktemp "${VALUES:?Set the private values directory}/storage-log.XXXXXXXX")
  kubectl -n storage-apis logs -l app.kubernetes.io/instance=storage-service \
    -c storage-service --prefix --since-time="${start:?Record the start time}" --tail=-1 > "$log"
  test -s "$log"
  printf 'Inspect privately: %s\n' "$log"
)
```

Match the timestamp and test resource to the write and read. Compare request IDs where the ingress forwards them. Look for a separate policy decision for the rejected write. If the log is empty, check the label selector, clock offset and log level. For `Forbidden`, request read access to `pods/log`.

## Configure metrics

Review [Storage observability settings](../../../storage/reference/storage-service/docs/helm/observability.rst) before applying changes through the existing release. Keep every [active overlay](notifications.md#connect-storage).

| Field | Type | Required | Meaning |
| --- | --- | --- | --- |
| `service.metrics.enabled` | Boolean | For Prometheus | `true` exposes metrics when OTLP export is off. |
| `service.metrics.port` | Integer | For scraping | Internal port reachable from the scraper. |
| `observability.metrics.enabled` | Boolean | For OTLP | `true` selects the configured collector and takes precedence over Prometheus. |

Repeat the same operation. Require a new sample or trace in the chosen collector. For `connection refused`, verify collector DNS, port and protocol. If events are enabled, compare publish and delivery rates, queue depth and dead-letter counts with the [notification operations guide](../../../skills/usd-content-workspace-expert/references/operate-notifications.md). Check the [monitoring reference](../../../skills/usd-content-workspace-expert/references/operate-monitoring.md) for service-specific metrics.
