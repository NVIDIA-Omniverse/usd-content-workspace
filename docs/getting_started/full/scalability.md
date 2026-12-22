<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Scalability

Measure a repeatable workload before changing replica counts. Use a private test environment with a fixed dataset, a recorded image revision and [working telemetry](observability.md). Agree on acceptable latency and errors before the test.

| Term | Meaning on this page |
| --- | --- |
| HPA | Kubernetes HorizontalPodAutoscaler. When one is enabled for a Deployment, it sets the replica count and supersedes the chart's `replicaCount`. |
| Stage with referenced layers | A USD (Universal Scene Description) file that references other USD files, so one open reads several objects from Storage. |
| Thumbnail worker | The `thumbnail-task-worker` Deployment of the [Thumbnail Service](thumbnails.md). It converts images to previews. |
| p95 latency | The latency that 95% of requests complete within. |
| Storage | The [Storage Service](storage.md), which serves file reads, writes and listings for the test clients. |
| Metrics API | The Kubernetes resource metrics API that `kubectl top` reads. A metrics provider, such as metrics-server, serves it; without one, `kubectl top` prints `Metrics API not available`. |

## Establish a baseline

Check the current deployment from the selected test context.

```bash
# Run in a Bash terminal.
kubectl -n storage-apis get deployments,hpa
kubectl -n storage-apis top pods
```

Expect ready replicas and CPU and memory readings. For `Metrics API not available`, use your monitoring collector or arrange for a metrics provider before drawing sizing conclusions.

1. List the same folder from each test client. Record the item count and duration.
2. Open a stage with referenced layers for the first time in this run. Record the cold open time.
3. Open the same stage again from the same client. Record the warm open time.
4. Upload a representative large file. Record the upload duration.
5. Download that file. Record the download duration.
6. Compare the downloaded bytes with the original, for example with `cmp`. Expect no output and exit status 0.
7. Save independent files concurrently. Record the number of clients and the successful requests per second.

Keep the dataset and concurrency fixed between runs. Record p95 latency in milliseconds, error counts and maximum CPU and memory per pod. The baseline is complete when each of the seven steps has a recorded value.

| Symptom during the baseline | Fix |
| --- | --- |
| A step returns `401` or `403`. | The test identity is wrong or lacks a grant. Repeat the [two-identity check](integration-tests.md#compare-two-identities) before measuring. |
| Step 6 `cmp` exits with status 1 and prints `<original> <downloaded> differ: byte <n>, line <n>`. | Stop. Check the file version and backend before measuring further. |
| Step 7 saves fail under load. | Record the failing status codes as errors. Lower the concurrency only if the agreed targets allow it, and keep it fixed afterward. |

## Choose one change

Start only with a completed baseline from [Establish a baseline](#establish-a-baseline) and agreed latency and error targets.

| Observation | Investigate first | Retest |
| --- | --- | --- |
| Slow opens with low backend latency | CPU saturation, memory pressure and per-pod request limits | Compare cold and warm opens with the same references. |
| Backend throttling | Provider quotas and Storage concurrency | Compare throttled responses at the same request rate. |
| Preview backlog | Worker memory per conversion and queue bindings | Compare upload-to-preview delay. |
| Late notifications | Broker capacity and unacknowledged deliveries | Compare publish and receive timestamps. |

Use the [service sizing guide](../../../skills/usd-content-workspace-expert/references/operate-scalability.md) for the chosen service. Check whether an HPA owns its replica count in the `kubectl get deployments,hpa` output:

- If an HPA targets the Deployment, change the chart's autoscaling minimum and maximum, for example `thumbnailWorker.autoscaling.*`. The chart does not render `replicaCount` while autoscaling is enabled.
- If no HPA targets it, change `replicaCount`.

The thumbnail worker keys show the pattern. Other charts use their own prefixes; check each chart's `values.yaml`.

| Thumbnail chart value | Type | Default | Meaning |
| --- | --- | --- | --- |
| `thumbnailWorker.autoscaling.enabled` | Boolean | `true` | Renders an HPA for the worker Deployment. While `true`, the Deployment has no `replicas` field. |
| `thumbnailWorker.autoscaling.minReplicas` | Integer | `2` | Lowest replica count the HPA sets. |
| `thumbnailWorker.autoscaling.maxReplicas` | Integer | `20` | Highest replica count the HPA sets. |
| `thumbnailWorker.autoscaling.targetCPUUtilizationPercentage` | Integer | `70` | Average CPU use of the `thumbnail-worker` container, as a percentage of its request, that the HPA aims for. |
| `thumbnailWorker.replicaCount` | Integer | `2` | Fixed replica count. Used only when `thumbnailWorker.autoscaling.enabled` is `false`. |

Source: the [thumbnail chart values](../../../thumbnails/reference/thumbnail-service/helm/thumbnail-service/values.yaml).

Configure [policy cache invalidation](permissions.md#recover-from-a-failure) before scaling the Permission Service.

Change one value through the owning Helm release and preserve the other overlays. Repeat the measurements in [Establish a baseline](#establish-a-baseline). Accept a change only if the agreed targets and [integration tests](integration-tests.md) still pass. If error rates increase or stored bytes differ, restore the prior values and investigate before adding load.
