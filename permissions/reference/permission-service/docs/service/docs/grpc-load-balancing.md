(permission-service-grpc-load-balancing-grpc-traffic-routing)=
# gRPC Traffic Routing

This page explains how gRPC calls reach the Permission Service pods, both from inside the Kubernetes cluster and from outside it, and why the Helm chart creates two Kubernetes Services for the same pods.

A gRPC client opens one connection to the server and sends all of its calls over it. Because of this, the way a client connects decides which pods receive its calls.

Clients outside the cluster connect through the ingress proxy. The proxy picks a pod for every call, so their calls are spread across all pods, and the clients need no special setup.

Clients inside the cluster have no proxy that does this for them. If an in-cluster client connects to the regular Service at `permission-service.<namespace>.svc.cluster.local:3010`, Kubernetes picks a pod only once, when the connection opens, and all of the client's calls go to that one pod.

To spread its calls, an in-cluster client needs two things, and neither works without the other:

- **The headless Service, which the chart provides.** It does not forward or balance any traffic itself. It only lets clients find the address of every ready pod, at `permission-service-headless.<namespace>.svc.cluster.local`. Without it, a client can find only the regular Service's single address, so it cannot spread its calls, however it is set up.
- **Client-side load balancing, which each client turns on.** The client connects to every pod address and spreads its calls across them. Most gRPC clients do not do this by default. A client that is not set up for it sends all of its calls to one pod, even when it uses the headless Service.

The chart creates the headless Service by default (`service.headless.enabled: true`) so that clients can turn on client-side load balancing without changing the deployment. A client that does not use it, or is not set up for it yet, works exactly as it does with the regular Service.

The ingress is off by default (`httpProxy.enabled: false`). REST traffic is not affected by anything on this page, so REST clients can keep using the regular Service.

In the addresses on this page, `cluster.local` is the default cluster domain; use your cluster's domain if it is different. The Service names `permission-service` and `permission-service-headless` are the chart defaults and do not depend on the release name. If `service.nameOverride` is set, use `<service name>` and `<service name>-headless` instead, as described in {ref}`Configuration <permission-service-grpc-load-balancing-configuration>`.

(permission-service-grpc-load-balancing-the-two-kubernetes-services)=
## The Two Kubernetes Services

The chart creates two Services. Both select the same pods and expose the same ports: `3000` for REST and `3010` for gRPC.

The regular Service, `permission-service`, has one virtual IP address that stands for all of its pods, and its DNS name returns that address. When a client connects to this address, kube-proxy, the Kubernetes component that forwards Service traffic, picks one pod for the connection. The chart always creates this Service. The ingress routes, the chart's Helm test, and REST clients use it.

The headless Service, `permission-service-headless`, has no virtual IP address. Its DNS name returns the IP address of every ready pod instead. kube-proxy does not handle headless Services, so no traffic passes through this Service; it only publishes the pod addresses. This lets a client connect to each pod directly and decide itself where each call goes. The chart creates this Service when `service.headless.enabled` is `true`, which is the default, and it is meant for in-cluster gRPC clients that are set up for client-side load balancing.

Both Services send traffic only to **ready** pods. A pod is ready when its readiness probe (`GET /health` on the REST port) succeeds. The headless Service is explicitly set not to publish pods that are not ready.

(permission-service-grpc-load-balancing-why-a-regular-service-sends-all-calls-to-one-pod)=
## Why a Regular Service Sends All Calls to One Pod

A gRPC client opens one connection and sends all of its calls over it. gRPC runs on HTTP/2, which allows many calls on the same connection at the same time.

A regular Service picks a pod only when a connection is opened:

1. The client connects to the Service's virtual IP address.
2. kube-proxy picks one pod for this connection. By default, it picks a pod at random.
3. Every call on that connection goes to the same pod until the connection closes.

The diagram shows this incorrect setup: the client reaches only one pod, and the other pods stay idle.

```{image} images/grpc-routing-wrong-regular-service.png
:alt: Incorrect setup where an in-cluster gRPC client connects through the regular Service and all calls go to one pod
```

As a result:

- **The load is uneven.** If only a few client pods talk to the Permission Service, a few Permission Service pods do all the work while the others stay idle.
- **New pods stay idle.** When the deployment scales up, existing connections stay on the old pods. New pods get traffic only when a client opens a new connection.
- **Connections rarely change.** The Permission Service does not close gRPC connections after a set time, so a client usually reconnects only when a connection breaks or its pod goes away.

REST clients do not have this problem. HTTP/1.1 handles one request at a time per connection, so a busy client opens many connections, and connections are closed and reopened over time. Spreading connections is then good enough to spread the requests.

(permission-service-grpc-load-balancing-in-cluster-clients-use-the-headless-service)=
## In-Cluster Clients: Use the Headless Service

Inside the cluster, the client does the load balancing itself. The headless Service gives it the pod addresses, and the client's own load-balancing setup uses them:

1. The client looks up `permission-service-headless.<namespace>.svc.cluster.local`.
2. The DNS lookup returns the IP address of every ready pod.
3. The client opens a connection to each pod on port `3010`.
4. For each call, the client picks one of these connections.

The calls are spread across all pods, even though the client keeps its connections open.

```{image} images/grpc-routing-in-cluster.png
:alt: In-cluster gRPC client that looks up the headless Service and sends calls to every pod over its own connection
```

(permission-service-grpc-load-balancing-set-up-the-grpc-client)=
### Set Up the gRPC Client

Steps 3 and 4 are done by the client, not by the headless Service, so using the headless Service name is not enough. Most gRPC clients, when left at their defaults, connect to only one of the addresses that the lookup returns and send every call there, so the client is pinned to one pod again. The diagram shows this incorrect setup:

```{image} images/grpc-routing-wrong-default-client.png
:alt: Incorrect setup where a gRPC client with default settings receives every pod address but sends all calls to one pod
```

The client must be set up to connect to every address and to spread the calls. How to do this depends on the gRPC library.

(permission-service-grpc-load-balancing-rust-clients-tonic)=
#### Rust Clients (tonic)

A tonic channel that is created for one address opens a single connection. To open it, tonic looks up the name and connects to the first address that accepts the connection. All calls then go to that pod. When the connection breaks, tonic looks up the name again and reconnects, again to one pod. With the headless Service name, such a channel is pinned to one pod just like a channel to the regular Service.

tonic has no built-in balancing based on DNS. Instead, it offers a balanced channel that spreads calls across a list of endpoints. The application must fill this list and keep it up to date itself. A client that does this typically works as follows:

1. It looks up the headless Service name and adds one endpoint for each pod address. It can add more than one connection per pod.
2. It repeats the lookup on a timer, for example every 5 seconds. It adds endpoints for new pod addresses and removes the endpoints of addresses that are gone.
3. It sets the request authority to the Service name instead of the pod IP address, so TLS and proxies that route by host name keep working.

For each call, the balanced channel takes two random ready connections and uses the less busy one. tonic reports every connection as equally busy, so in practice each call goes to a random ready connection. Over many calls, each pod receives a similar share, but the calls do not strictly take turns.

Point such a client at the headless Service. When it is pointed at the regular Service instead, the lookup returns only the virtual IP address. All of its connections then go through kube-proxy and are spread at random, with the problems described in {ref}`Why More Connections Do Not Fix the Problem <permission-service-grpc-load-balancing-why-more-connections-do-not-fix-the-problem>`.

(permission-service-grpc-load-balancing-python-clients-grpcio)=
#### Python Clients (grpcio)

The Python `grpcio` library is built on the gRPC C core and supports balancing based on DNS. By default, it uses the `pick_first` policy: it connects to the first address that works and sends every call there. Turn on the `round_robin` policy with a channel option and use a `dns:///` target:

```python
import grpc

channel = grpc.aio.insecure_channel(
    "dns:///permission-service-headless.<namespace>.svc.cluster.local:3010",
    options=[("grpc.lb_policy_name", "round_robin")],
)
```

The same can be set with the `grpc.service_config` option and this service config:

```json
{
  "loadBalancingConfig": [ { "round_robin": {} } ]
}
```

With `round_robin`, the client opens one connection to each pod and sends each call to the next ready connection in turn. It looks up the name again when a connection to a pod is lost, but by default no more often than every 30 seconds (`grpc.dns_min_time_between_resolutions_ms`). It does not repeat the lookup on a timer, so a new pod is used only after a later lookup.

(permission-service-grpc-load-balancing-other-languages)=
#### Other Languages

Most other gRPC libraries, such as those for Go, Java, and C++, also use `pick_first` by default and accept a service config that turns on `round_robin`. Check your library's documentation for how to pass it.

(permission-service-grpc-load-balancing-when-pods-are-added-or-removed)=
### When Pods Are Added or Removed

- **A pod is removed.** Its connection closes when the pod stops, and the client stops sending calls to it. The client only uses connections that are ready.
- **A pod stops being ready but keeps running.** It disappears from DNS, but a client that is already connected to it can keep using that connection until it closes or until the client's next lookup removes it.
- **A pod is added.** The client starts using the new pod only after it looks up the name again. A client that repeats the lookup on a timer sees the new pod within one interval. A client that looks up the name only when a connection is lost may not see the new pod for a long time.

(permission-service-grpc-load-balancing-why-more-connections-do-not-fix-the-problem)=
## Why More Connections Do Not Fix the Problem

A common idea is to keep the regular Service and have each client open several connections to spread the traffic. The diagram shows a typical result: two of the three connections land on the same pod, and one pod gets none.

```{image} images/grpc-routing-wrong-more-connections.png
:alt: Incorrect setup where a gRPC client opens three connections through the regular Service and one pod stays idle
```

This does not work reliably:

- **Pods are picked at random.** kube-proxy picks a pod for each new connection on its own. Several connections from one client can land on the same pod, while other pods get none. Nothing evens this out later. The only round-robin mode in kube-proxy (`ipvs`) is deprecated, and it also spreads connections, not calls.
- **The client cannot see where its connections go.** The client only sees the Service's virtual IP address. It cannot tell that two of its connections reach the same pod, or that a pod has no connection, so it cannot correct the spread.
- **The spread does not follow scaling.** Each connection stays on its pod while it is open. After a scale-up, new pods get none of the existing connections. After a scale-down, the broken connections are reopened to random pods.
- **Calls can pile up on one connection.** Opening more connections does not by itself spread the calls between them. Unless the client decides which connection each call uses, one connection can carry most of the calls while another carries none, and the pods behind them are loaded just as unevenly. To prevent this, the client needs extra code: a connection pool that picks a connection for every call, for example in turn or by choosing the least busy one.
- **The load still follows connections.** Even when the client spreads its calls evenly across its connections, a pod that holds two of them gets twice as many calls as a pod that holds one.
- **gRPC does not open extra connections by itself.** A gRPC client keeps one connection per address, and the regular Service has only one address. To get more connections, the application must create several gRPC channels and rotate calls between them in its own code. In libraries built on the gRPC C core (C++, Python, Ruby, PHP, Objective-C), channels with the same settings share connections by default, so extra channels can end up on the same connection unless the client turns on the `grpc.use_local_subchannel_pool` setting.
- **It costs more and every client must build it.** Each client opens more connections than it needs, the total grows with every client, and each client team has to write and tune this logic.

The headless Service with client-side load balancing solves the problem directly: the client knows every pod address, connects to each pod, and spreads every call.

(permission-service-grpc-load-balancing-external-clients-use-the-ingress)=
## External Clients: Use the Ingress

When `httpProxy.enabled` is `true`, the chart creates two Contour `HTTPProxy` routes. REST requests to `<httpProxy.fqdn.host>.<httpProxy.fqdn.domain>` go to port `3000` of the regular Service. gRPC calls to `grpc.<httpProxy.fqdn.host>.<httpProxy.fqdn.domain>` go to port `3010` of the regular Service as HTTP/2 without TLS (`h2c`). When `httpProxy.tls.enabled` is `true`, TLS ends at the proxy, and traffic from the proxy to the pods is plain HTTP/2.

External gRPC clients do not need the headless Service or any client setting, because the proxy does the load balancing:

- **The proxy connects to the pods directly.** Contour reads the pod addresses behind the regular Service and passes them to Envoy. Envoy opens its own connections to the pods. It does not send traffic through the Service's virtual IP address, so kube-proxy does not pick the pod.
- **The proxy picks a pod for every call.** Envoy receives the client's calls and chooses a pod for each one. The default choice is round-robin across healthy pods. The chart does not change this default.
- **The proxy follows scaling.** When pods are added or removed, Contour updates Envoy's list of pods.

The diagram shows an external client that connects once to the ingress proxy, which picks a pod for every call.

```{image} images/grpc-routing-external.png
:alt: External gRPC client that connects once to the ingress proxy, which picks a pod for every call
```

If a connection-level load balancer, such as a typical cloud network load balancer, sits in front of Envoy, the client's own connection stays on one Envoy instance. This only affects how load is spread across the Envoy instances, not across the Permission Service pods.

```{note}
If you expose the regular Service outside the cluster directly, by setting `service.type` to `NodePort` or `LoadBalancer`, traffic does not go through Envoy. Each connection is then sent to one pod, as described in {ref}`Why a Regular Service Sends All Calls to One Pod <permission-service-grpc-load-balancing-why-a-regular-service-sends-all-calls-to-one-pod>`.
```

(permission-service-grpc-load-balancing-why-the-chart-keeps-two-services)=
## Why the Chart Keeps Two Services

One headless Service cannot replace the regular Service:

- **Other parts depend on the regular Service.** The ingress routes, the chart's Helm test, and REST clients use it.
- **A Service cannot be changed to headless in place.** Kubernetes does not allow changing the cluster IP of an existing Service. Turning the regular Service into a headless one would mean deleting and recreating it during an upgrade.
- **Existing clients keep working.** Clients that already use the regular Service's name are not affected when the headless Service is added.

A single regular Service would only be enough if something else spread the calls, for example:

- A service mesh that adds a proxy next to each client pod and spreads calls the same way the ingress proxy does.
- A server that closes connections after a maximum age, so clients reconnect from time to time and the connections spread out again. This spreads load only roughly, and the Permission Service does not do this.

(permission-service-grpc-load-balancing-configuration)=
## Configuration

| Setting | Helm value | Default | Description |
|---|---|---|---|
| Create the headless Service | `service.headless.enabled` | `true` | Creates `<service name>-headless` next to the regular Service. Set to `false` only if no in-cluster gRPC client uses it. |
| Service name | `service.nameOverride` | `""` | Name of the regular Service. When empty, the chart name `permission-service` is used. The headless Service adds `-headless` to this name. |
| Service type | `service.type` | `ClusterIP` | Type of the regular Service. The headless Service is always of type `ClusterIP` without a cluster IP. |
| Enable the ingress | `httpProxy.enabled` | `false` | Creates the REST and gRPC `HTTPProxy` routes for external clients. |
| Ingress host | `httpProxy.fqdn.host` | `permissions` | First part of the ingress host name. The gRPC route adds the `grpc.` prefix. |
| Ingress domain | `httpProxy.fqdn.domain` | `nodomain.none` | Domain part of the ingress host name. |
| Ingress TLS | `httpProxy.tls.enabled` | `false` | Ends TLS at the ingress proxy. |

The service always listens on port `3000` for REST and `3010` for gRPC. Keep `service.ports.http` and `service.ports.grpc` at these values.

(permission-service-grpc-load-balancing-configuring-grpc-routing-in-the-helm-chart)=
### Configuring gRPC Routing in the Helm Chart

The example keeps the headless Service for in-cluster clients and turns on the ingress for external clients:

```yaml
service:
  headless:
    enabled: true

httpProxy:
  enabled: true
  fqdn:
    host: "permissions"
    domain: "example.com"
  tls:
    enabled: true
```

With these values, external gRPC clients connect to `grpc.permissions.example.com`, and in-cluster gRPC clients connect to `permission-service-headless.<namespace>.svc.cluster.local:3010` with client-side load balancing set up as described in {ref}`Set Up the gRPC Client <permission-service-grpc-load-balancing-set-up-the-grpc-client>`.

Install or upgrade the release as described in {ref}`Permission Service Configuration <permission-service-deployment-permission-service-configuration>`.

(permission-service-grpc-load-balancing-references)=
## References

- [Kubernetes: Virtual IPs and Service Proxies](https://kubernetes.io/docs/reference/networking/virtual-ips/) — kube-proxy modes, random pod choice per connection, and the deprecated `ipvs` mode
- [Kubernetes: Headless Services](https://kubernetes.io/docs/concepts/services-networking/service/#headless-services) — Services without a cluster IP, which kube-proxy does not handle
- [Kubernetes: DNS for Services and Pods](https://kubernetes.io/docs/concepts/services-networking/dns-pod-service/) — DNS names and records for regular and headless Services
- [Kubernetes API: Service](https://kubernetes.io/docs/reference/kubernetes-api/service-resources/service-v1/) — `clusterIP` cannot be changed on update
- [Kubernetes blog: gRPC Load Balancing on Kubernetes without Tears](https://kubernetes.io/blog/2018/11/07/grpc-load-balancing-on-kubernetes-without-tears/) — why connection-level balancing does not work for gRPC
- [gRPC: Load Balancing](https://github.com/grpc/grpc/blob/master/doc/load-balancing.md) — per-call balancing, `pick_first` (default), and `round_robin`
- [gRPC: Name Resolution](https://github.com/grpc/grpc/blob/master/doc/naming.md) — the `dns:///` target format
- [gRPC: Service Config](https://github.com/grpc/grpc/blob/master/doc/service_config.md) — the `loadBalancingConfig` setting
- [gRPC: Custom Name Resolution](https://grpc.io/docs/guides/custom-name-resolution/) — DNS lookups at connection time compared with watch-based resolvers
- [gRPC: Server-side Connection Management (A9)](https://github.com/grpc/proposal/blob/master/A9-server-side-conn-mgt.md) — maximum connection age and connection-level load balancers
- [gRPC core: channel arguments](https://github.com/grpc/grpc/blob/master/include/grpc/impl/channel_arg_names.h) — `grpc.use_local_subchannel_pool`
- [gRPC core: global subchannel pool](https://github.com/grpc/grpc/blob/master/src/core/client_channel/global_subchannel_pool.h) — connections shared across channels
- [gRPC: Custom Load Balancing Policies](https://grpc.io/docs/guides/custom-load-balancing/) — `pick_first` by default and `round_robin` through the service config
- [gRPC core: pick_first policy](https://github.com/grpc/grpc/blob/master/src/core/load_balancing/pick_first/pick_first.cc) — a new DNS lookup is requested when a connection is lost
- [gRPC Python: `grpc` module](https://grpc.github.io/grpc/python/grpc.html) — channel `options` are gRPC core channel arguments
- [tonic: Channel](https://docs.rs/tonic/0.14.2/tonic/transport/struct.Channel.html) — `balance_list` and `balance_channel` balance across endpoints the application provides
- [tonic: Endpoint](https://docs.rs/tonic/0.14.2/tonic/transport/channel/struct.Endpoint.html) — `origin` sets the request authority when connecting to a pod address
- [tonic source: connection load](https://docs.rs/crate/tonic/0.14.2/source/src/transport/channel/service/connection.rs) — every connection reports the same load
- [tower: Power of Two Random Choices](https://docs.rs/tower/0.5.2/tower/balance/p2c/index.html) — the balancing algorithm behind the tonic balanced channel
- [Contour: Architecture](https://projectcontour.io/docs/main/architecture/) — how Contour passes Service endpoints to Envoy
- [Contour: Load Balancing Strategy](https://projectcontour.io/docs/main/config/request-routing/#load-balancing-strategy) — `RoundRobin` per request by default
- [Envoy: Connection Pooling](https://www.envoyproxy.io/docs/envoy/latest/intro/arch_overview/upstream/connection_pooling) — one HTTP/2 connection pool per pod

(permission-service-grpc-load-balancing-see-next)=
## See next

Continue with {ref}`Database Configuration <permission-service-database-configuration-database-configuration>` for storage backends, init file formats, and scope inference.
