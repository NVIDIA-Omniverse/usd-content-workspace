# Event Aggregation Service

The Event Aggregation Service is the publishing side of Omniverse notifications.
Other services, such as the Storage Service, send it events over gRPC or REST,
and it publishes them to a RabbitMQ broker. The Event Consumer Service reads
them from the same broker and delivers them to subscribed clients.

```text
publishers ──► Event Aggregation Service ──► RabbitMQ ──► Event Consumer Service ──► clients
```

## Documentation

- [Operator guide](docs/service/docs/index.md): install with the Helm chart,
  configure, monitor, upgrade and troubleshoot the service. It is also
  published as a versioned site:
  <https://docs.omniverse.nvidia.com/ovstorage/event-aggregation-service/1.8.0/index.html>.
- [Notifications API guide](https://docs.omniverse.nvidia.com/ovstorage/notification-api/1.0.0-beta.4/index.html):
  how client developers publish and consume events, the limits and error codes
  they see, and permissions.
- [`openapi.yaml`](openapi.yaml): the REST API specification. A running
  service also serves it at `/docs` and `/redoc`.
- The publisher Protocol Buffer definitions are published once for both
  notification services, under `notifications/api` in the
  `NVIDIA-Omniverse/usd-content-workspace` repository.
- [`CHANGELOG.md`](CHANGELOG.md): release notes.

## Building and reimplementing

This service is published source-available in the
`NVIDIA-Omniverse/usd-content-workspace` repository, under
`notifications/reference/event-aggregation-service`. That folder carries the
reference implementation together with:

- `BUILDING.md`, the guide to building and running the service from source.
- `openapi.yaml`, `conformance_tests/`, and `AGENTS.md`, a guide to building a
  protocol-compatible implementation from the contract.

## License

This project is licensed under the Apache License, Version 2.0. See the
[LICENSE](LICENSE) file for the full license text.

## Contributing

This project is currently not accepting contributions.
