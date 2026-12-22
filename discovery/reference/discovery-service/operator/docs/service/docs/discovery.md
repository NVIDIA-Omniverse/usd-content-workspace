(auto-discovery-service-discovery-discovery-and-reconciliation)=
# Discovery and Reconciliation

Kubernetes discovery is the default operating mode. The service watches the selected namespace, but it queries only Services whose configured discovery annotation is exactly `"true"`. Without that annotation, a target is ignored and never appears in either catalog. When static endpoints are configured, Kubernetes discovery is disabled and those endpoints become the complete discovery source.

(auto-discovery-service-discovery-kubernetes-flow)=
## Kubernetes Discovery Flow

Each reconciliation follows this observable sequence:

1. A Kubernetes Service or HTTPProxy watch event, or the periodic timer, requests reconciliation.
2. A 500 millisecond debounce window combines a burst of changes into one pass.
3. The service lists Services and, when available, Contour HTTPProxy resources in the selected namespace.
4. Services without the discovery-enabled annotation are discarded.
5. For each opted-in Service, the gRPC and REST ports are resolved and the Capabilities API is queried. When a gRPC port is found, `CapabilitiesService.ListServices` is called, following `next_page_token` until all pages are collected; a query that fails on any page, repeats a page token, or exceeds 100 pages is treated as a failed query. When there is no gRPC port, `GET /v1beta/services` is called on the REST port instead; a response other than HTTP 200 with a JSON object body is treated as a failed query.
6. REST and gRPC addresses are resolved independently for the internal and external views.
7. Complete replacement snapshots are built and published only when their contents change.

The Capabilities contract is described in the Omniverse Discovery Capabilities API documentation. This service prefers the gRPC `ListServices` method and falls back to the REST Capabilities API v1beta (`GET /v1beta/services`) only for a Service that has no gRPC port. Each catalog entry's `capability_source` records which one was used: `grpc` or `openapi`.

(auto-discovery-service-discovery-port-selection)=
### Port Selection

| Port | Resolution order |
|---|---|
| gRPC | The gRPC port annotation, then a Service port named `grpc`. |
| REST | The REST port annotation, then a Service port named `http` or `rest`. |

An annotation whose value is not a valid port number is ignored with a warning, and the named Service port is used instead. An invalid gRPC-port annotation never falls back to REST: without a port named `grpc`, the target is skipped. In port-forward mode the selected Service port is translated to the Pod's `targetPort`, by number or by container port name.

(auto-discovery-service-discovery-failure-behavior)=
## Failure Behavior

A failed capability query does not immediately remove a previously discovered target. The service retains the target's last known internal and external entries for that reconciliation pass. A new target that has never completed a successful query has no previous entry and is omitted.

If the Contour HTTPProxy custom resource is unavailable, HTTPProxy listing becomes an empty result and Kubernetes discovery continues. Internal addresses and explicit external endpoint annotations remain usable.

A target is skipped, with a warning, when it has neither a gRPC nor a REST port, or when its gRPC-port annotation is invalid and no Service port is named `grpc`, even if it has a REST port. No implicit port is assumed.

(auto-discovery-service-discovery-static-mode)=
## Static Endpoint Mode

Static mode is off by default. Setting one or more `STATIC_ENDPOINTS` values, or equivalent repeated command-line options, disables all Kubernetes access. Each entry has one of these forms:

```text
NAME=GRPC_URL
NAME=GRPC_URL#REST_URL
NAME=#REST_URL
```

When a gRPC URL is given, capability data comes from `ListServices` and the gRPC URL becomes the advertised gRPC base URL. The optional REST URL becomes the advertised REST base URL. A REST-only entry (`NAME=#REST_URL`) is queried through `GET /v1beta/services` instead: its URL must be plain `http://`, any path in it is kept as the prefix for `/v1beta/services`, and it is also published as the REST base URL. Static entries are published to both internal and external catalog views and are refreshed at the normal reconciliation interval.

(auto-discovery-service-discovery-configuration)=
## Configuration

| Setting | Helm value | Default | Description |
|---|---|---|---|
| Discovery opt-in key | `config.annotations.discoveryEnabled` | `discovery.omniverse.nvidia.com/enabled` | Annotation that must have value `"true"`. |
| gRPC port key | `config.annotations.grpcPort` | `discovery.omniverse.nvidia.com/grpc-port` | Annotation that overrides target gRPC port selection. |
| REST port key | `config.annotations.restPort` | `discovery.omniverse.nvidia.com/rest-port` | Annotation that overrides target REST port selection. |
| Visibility key | `config.annotations.visibility` | `discovery.omniverse.nvidia.com/visibility` | Annotation selecting `internal`, `external`, or `both`. |
| Reconciliation interval | `config.reconcileInterval` | `30` | Periodic refresh interval in seconds. |
| Static targets | `extraVars.STATIC_ENDPOINTS` | Unset | Comma-separated static endpoint entries; enables static mode. |
| Port-forward mode | `extraVars.USE_KUBE_PORTFORWARD` | Unset (`false`) | Queries a selected target Pod through the Kubernetes API instead of cluster DNS. |

(auto-discovery-service-discovery-configuring-discovery-in-the-helm-chart)=
### Configuring Discovery in the Helm Chart

Kubernetes mode with customized annotation names:

```yaml
config:
  kubeNamespace: workloads
  reconcileInterval: 20
  annotations:
    discoveryEnabled: example.com/discovery-enabled
    grpcPort: example.com/discovery-grpc-port
    restPort: example.com/discovery-rest-port
    basePath: example.com/discovery-base-path
    visibility: example.com/discovery-visibility
    externalRestEndpoint: example.com/external-rest
    externalGrpcEndpoint: example.com/external-grpc
```

Static mode for two targets:

```yaml
extraVars:
  STATIC_ENDPOINTS: >-
    storage=http://storage:50051#http://storage:8080,
    permissions=http://permissions:50051#http://permissions:8080
config:
  reconcileInterval: 30
```

Install or update the release as described in {ref}`Deployment and Configuration <auto-discovery-service-deployment-deployment-and-configuration>`.

(auto-discovery-service-discovery-target-service-opt-in)=
## Target Service Opt-In

The following Kubernetes Service opts in, identifies its gRPC port, and publishes it to both catalog views:

```yaml
apiVersion: v1
kind: Service
metadata:
  name: storage
  annotations:
    discovery.omniverse.nvidia.com/enabled: "true"
    discovery.omniverse.nvidia.com/grpc-port: "50051"
    discovery.omniverse.nvidia.com/visibility: both
spec:
  ports:
    - name: grpc
      port: 50051
    - name: http
      port: 8080
```

A Service without a gRPC port is queried through the REST Capabilities API instead. This one identifies its REST port by annotation, because its port name is neither `http` nor `rest`:

```yaml
apiVersion: v1
kind: Service
metadata:
  name: catalog
  annotations:
    discovery.omniverse.nvidia.com/enabled: "true"
    discovery.omniverse.nvidia.com/rest-port: "8080"
spec:
  ports:
    - name: web
      port: 8080
```

(auto-discovery-service-discovery-references)=
## References

- [Kubernetes Service API](https://kubernetes.io/docs/reference/kubernetes-api/core/service-v1/)
- [Kubernetes DNS for Services and Pods](https://kubernetes.io/docs/concepts/services-networking/dns-pod-service/)

(auto-discovery-service-discovery-see-next)=
## See next

- {ref}`Endpoint Resolution <auto-discovery-service-endpoint-resolution-endpoint-resolution>`
