# Event Consumer Service

The Event Consumer Service is the receiving side of Omniverse notifications.
It delivers the events that the Event Aggregation Service publishes to RabbitMQ
to subscribed clients, over a gRPC API and an optional REST API with
server-sent event (SSE) streams. Clients consume from durable queues, which
persist across disconnects and buffer events while no one reads, or from
non-durable queues, which last for one stream plus a short reconnect window.
Its source is published in the `NVIDIA-Omniverse/usd-content-workspace`
repository, under `notifications/reference/event-consumer-service`.

## Documentation

The operator guide covers installing, configuring, running and upgrading the
service in your own Kubernetes cluster with its Helm chart:

- [Overview](docs/service/docs/index.md): what the service is, what it serves
  and what it depends on.
- [Deployment](docs/service/docs/deployment.md): install, check, expose and
  uninstall.
- [Authentication and permissions](docs/service/docs/authentication.md): who
  may call, and what they may read.
- [Configuration](docs/service/docs/configuration.md): chart settings and their
  defaults.
- [Broker](docs/service/docs/broker.md): RabbitMQ requirements, credentials,
  policies and sizing.
- [Dead-letter queue](docs/service/docs/dead-letter-queue.md): inspect, replay
  and discard undelivered messages.
- [Capacity](docs/service/docs/capacity.md): stream limits, autoscaling and
  fleet sizing.
- [Monitoring](docs/service/docs/monitoring.md): health checks, logs, metrics
  and traces.
- [Access records](docs/service/docs/access-logs.md): a record of each API call,
  and choosing which calls to record.
- [Operations](docs/service/docs/operations.md): configuration changes,
  rollouts, upgrades and rollbacks.
- [Troubleshooting](docs/service/docs/troubleshooting.md): symptoms, causes
  and fixes.

The operator guide is also published as a versioned site at https://docs.omniverse.nvidia.com/ovstorage/event-consumer-service/1.13.0/index.html.

## Building a client

Client developers should read the Notifications API guide, published at
https://docs.omniverse.nvidia.com/ovstorage/notification-api/1.0.0-beta.4/index.html.
It covers getting started, consuming and publishing events, permissions, and
the API reference for both notification services. Its source pages are in
`notification_protos/docs/docs/` in this repository, and under `docs/` in the
published folder.

## Building and developing

To build and run the service from source, see [BUILDING.md](BUILDING.md). For
contributions, see [CONTRIBUTING.md](CONTRIBUTING.md).

## Reimplementing

To build a protocol-compatible implementation from the published contract,
follow `AGENTS.md`, the reimplementor guide at the root of the published folder,
and check your implementation against the conformance suite in
[conformance_tests/](conformance_tests/).

## License

This project is licensed under the Apache License, Version 2.0. See the
[LICENSE](LICENSE) file for the full license text.
