Observability
=============

The chart configures logging, metrics, and tracing for Storage Service. Metrics can be exposed for Prometheus to scrape or pushed to an OpenTelemetry Protocol (OTLP) collector. Traces are pushed to an OTLP collector. OTLP uses gRPC transport.

Metrics
-------

Choose one metric delivery mode:

* Set ``service.metrics.enabled`` to ``true`` to expose a Prometheus endpoint on ``service.metrics.port``.
* Set ``observability.metrics.enabled`` to ``true`` to push metrics to the configured OTLP collector. OTLP metrics take precedence when both settings are enabled, so the Prometheus endpoint is not used as the metrics exporter.

The chart exposes the Prometheus port through both Service resources only when ``service.metrics.enabled`` is ``true``. Configure the associated Service annotations, such as Prometheus scrape annotations, with ``service.annotations`` or ``podAnnotations``.

``service.metrics.enabled``
  :Required: no
  :Type: boolean
  :Default: ``false``

  Enables Prometheus exposition. Ignored as an exporter when OTLP metrics are enabled.

``service.metrics.port``
  :Required: no
  :Type: integer
  :Default: ``8013``

  Port for the Prometheus metrics endpoint.

``config.metrics.prefix``
  :Required: no
  :Type: string
  :Default: ``storage``

  Prefix for metric names. Set to an empty string to emit unprefixed names.

``observability.metrics.enabled``
  :Required: no
  :Type: boolean
  :Default: ``false``

  Enables OTLP metric export.

``observability.metrics.endpoint.grpc``
  :Required: when ``observability.metrics.enabled`` is set to ``true``
  :Type: string

  gRPC endpoint of the OTLP-compatible collector.

``observability.metrics.exportIntervalMs``
  :Required: no
  :Type: integer
  :Default: ``15000``

  Interval, in milliseconds, between OTLP metric exports.

Prometheus scraping configuration
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

Enable the Prometheus exporter and add scrape annotations to the pod. Prometheus scrapes the ``/metrics`` path on the configured metrics port. Do not enable ``observability.metrics`` in this configuration because OTLP metrics take precedence over the Prometheus exporter.

.. code-block:: yaml

  service:
    metrics:
      enabled: true
      port: 8013
  podAnnotations:
    prometheus.io/scrape: "true"
    prometheus.io/path: "/metrics"
    prometheus.io/port: "8013"

For example, the following configuration pushes metrics to an in-cluster collector:

.. code-block:: yaml

  observability:
    metrics:
      enabled: true
      endpoint:
        grpc: "http://otel-collector.observability.svc.cluster.local:4317"
      exportIntervalMs: 15000

Tracing
-------

Enable tracing to export spans to an OTLP-compatible collector. The collector endpoint is required when tracing is enabled. To use probabilistic sampling, configure ``samplingRatio`` as a string from ``0`` to ``1``. When it is set, the chart configures parent-based trace ID ratio sampling; ``1`` exports all root traces and ``0`` exports none. Parent sampling decisions are preserved. Request spans continue the trace of the W3C ``traceparent`` request header, and calls to the permission service and the notification service carry the trace context.

``observability.tracing.enabled``
  :Required: no
  :Type: boolean
  :Default: ``false``

  Enables OTLP trace export.

``observability.tracing.endpoint.grpc``
  :Required: when ``observability.tracing.enabled`` is set to ``true``
  :Type: string

  gRPC endpoint of the OTLP-compatible collector.

``observability.tracing.samplingRatio``
  :Required: no
  :Type: string

  Optional sampling ratio from ``0`` to ``1``.

``config.additionalHeaders.tracingHeaderNames``
  :Required: no
  :Type: array of strings
  :Default: ``[x-request-id]``

  Request headers to propagate to the storage backends for distributed tracing. This list is independent of ``observability.headers.forward``, which selects the headers forwarded to the permission service. Set a header in both lists to propagate it to every downstream.

.. code-block:: yaml

  observability:
    tracing:
      enabled: true
      endpoint:
        grpc: "http://otel-collector.observability.svc.cluster.local:4317"
      samplingRatio: "0.5"

Header forwarding
-----------------

``observability.headers.forward``
  :Required: no
  :Type: array of strings
  :Default: ``[]``

  Headers of the incoming request to copy onto the permission queries made on its behalf. Names are case-insensitive, and every value of a repeated header is forwarded. Storage Service does not authenticate these values, so unless a trusted proxy sets or strips them the permission service must treat them as caller-controlled input.

  Storage Service refuses to start when the list names a header it sets itself or one the transports treat specially; the error names the offending header.

  This list is independent of ``config.additionalHeaders.tracingHeaderNames``, which propagates headers to the storage backends. Set a header in both lists to propagate it to every downstream.

.. code-block:: yaml

  observability:
    headers:
      forward:
        - "user-id"
        - "username"
        - "username-source-claim"
        - "x-forwarded-for"
        - "x-request-id"

Logging
-------

Enable structured logging to emit one JSON object per log line, which is suitable for log aggregation systems. The ``config.logging`` settings control log filtering and Rust backtraces for the main service container and the Postgres metadata bootstrap container.

``observability.logging.structured.enabled``
  :Required: no
  :Type: boolean
  :Default: ``false``

  Emits application and access logs as JSON instead of human-readable text.

``config.logging.level``
  :Required: no
  :Type: string
  :Default: ``info``

  Log level for Storage Service components. Supported values are ``trace``, ``debug``, ``info``, ``warn``, and ``error``.

``config.logging.backtrace``
  :Required: no
  :Type: string
  :Default: ``0``

  Rust backtrace verbosity. The chart passes this value to the ``RUST_BACKTRACE`` environment variable. Supported values are:

  * ``0`` disables backtraces.
  * ``1`` enables a shortened backtrace that omits internal Rust frames.
  * ``full`` enables a complete backtrace, including internal Rust frames.

``config.logging.extraTargets``
  :Required: no
  :Type: string

  Comma-separated module filters, for example ``hyper=debug,tokio=trace``.

.. code-block:: yaml

  observability:
    logging:
      structured:
        enabled: true
  config:
    logging:
      level: info
      extraTargets: "hyper=warn"

Access logging
--------------

Enable access logging for incoming REST and gRPC requests.

The ``observability.logging.structured.enabled`` setting selects the format for both application and access logs. Set it to ``true`` for JSON output or leave it disabled for human-readable text.

``observability.logging.access.enabled``
  :Required: no
  :Type: boolean
  :Default: ``false``

  Enables access logging.

``observability.logging.access.headers``
  :Required: no
  :Type: object mapping strings to strings
  :Default: ``{}``

  Request headers to include in access logs. Each key names a logged property, and its value names the request header to capture. Header names are case-insensitive. Missing headers are omitted.

  The ``Authorization``, ``Proxy-Authorization``, and ``Cookie`` headers are not allowed.

  Keys must not be ``transport``, ``endpoint``, ``operation``, ``request``, or ``response``, which are reserved properties directly under ``$.access``.

  This setting captures headers for logging independently of ``observability.headers.forward`` and ``config.additionalHeaders.tracingHeaderNames``, which control header propagation to downstream services.

``observability.logging.access.operations.include``
  :Required: no
  :Type: array of strings
  :Default: ``[]``

  Operation names to log. When set, only these operations are logged, and all other operations are dropped. Requests that match no operation are always logged. Must be empty when ``observability.logging.access.operations.exclude`` is set. Operation names are listed in :ref:`access-log-operations`.

``observability.logging.access.operations.exclude``
  :Required: no
  :Type: array of strings
  :Default: ``[]``

  Operation names that are never logged. Must be empty when ``observability.logging.access.operations.include`` is set. Operation names are listed in :ref:`access-log-operations`.

For example, enable JSON access logs and capture the request ID and client address:

.. code-block:: yaml

  observability:
    logging:
      structured:
        enabled: true
      access:
        enabled: true
        headers:
          request_id: x-request-id
          client_ip: x-forwarded-for

For example, log every operation except folder listings:

.. code-block:: yaml

  observability:
    logging:
      access:
        enabled: true
        operations:
          exclude:
            - file_folder.list
            - file_folder.list_stat

.. _access-log-operations:

Access log operations
^^^^^^^^^^^^^^^^^^^^^

The operation filter accepts the following operation names:

- ``capabilities.list_routes``
- ``capabilities.list_services``
- ``capabilities.list_top_level_addresses``
- ``discovery.list_services``
- ``file_folder.create_folder``
- ``file_folder.delete_folder``
- ``file_folder.get_folder_mode``
- ``file_folder.list``
- ``file_folder.list_stat``
- ``file_object.abort_multipart_upload``
- ``file_object.complete_multipart_upload``
- ``file_object.complete_redirect_upload``
- ``file_object.copy``
- ``file_object.delete``
- ``file_object.enumerate``
- ``file_object.fetch_write_type_info``
- ``file_object.get_native_metadata_support``
- ``file_object.get_optimistic_locking_support``
- ``file_object.is_read_only``
- ``file_object.move``
- ``file_object.read``
- ``file_object.read_from_address``
- ``file_object.stat``
- ``file_object.upload_part``
- ``file_object.write``
- ``metadata.delete_metadata``
- ``metadata.delete_metadata_batch``
- ``metadata.get_metadata``
- ``metadata.get_metadata_batch``
- ``metadata.query_metadata``
- ``metadata.update_metadata``
- ``metadata.update_metadata_batch``
- ``versioning.enumerate_versions``
- ``versioning.is_versioned``

Access log format
^^^^^^^^^^^^^^^^^

The following JSON illustrates the message shape, with all optional fields shown together and header properties from the configuration example above.

.. code-block:: json

  {
    "type": "access",
    "access": {
      "transport": "REST",
      "endpoint": "GET /v1beta/fileobject/by-address/{resource_address}",
      "operation": "file_object.read_from_address",
      "request": {
        "params": {
          "resource": "https://storage.example.com/example-bucket/example.txt",
          "resource_address": "https://storage.example.com/example-bucket/example.txt"
        },
        "index": 0
      },
      "response": {
        "status": 200,
        "detail": {
          "resource_info": {
            "resource_identity": "https://storage.example.com/example-bucket/example.txt?version-id=example-version",
            "metadata": {
              "data_object_size": 32,
              "last_modified_timestamp": "2026-10-21T12:00:00.000000000Z"
            }
          }
        },
        "index": 0,
        "final": true
      },
      "request_id": "example-request",
      "client_ip": "192.0.2.1"
    }
  }

.. list-table:: Access log parameters
   :header-rows: 1
   :widths: 35 65

   * - Parameter path
     - Description
   * - ``$.type``
     - Message type, always ``access``.
   * - ``$.access.transport``
     - Request transport: ``REST`` or ``GRPC``.
   * - ``$.access.endpoint``
     - For REST, follows ``<METHOD> <ROUTE>`` using the matched route template, for example ``GET /v1beta/fileobject/by-address/{resource_address}``. When routing metadata is unavailable, follows ``<METHOD> <PATH>``, for example ``GET /unmatched/path``. For gRPC, follows ``/<PACKAGE>.<SERVICE>/<METHOD>``, for example ``/nvidia.omniverse.storage.fileobject.v1beta.FileObjectService/ReadFromAddress``.
   * - ``$.access.operation``
     - Optional. Human-readable operation name in the form ``<SERVICE>.<OPERATION>``, where both parts are in snake_case, for example ``file_object.read_from_address``.
   * - ``$.access.request.params``
     - Optional when request metadata is unavailable. Request parameters, whose shape depends on the operation.
   * - ``$.access.request.params.resource``
     - Optional. The request's routing value as a string, such as a resource address, resource identity, or folder address. Empty when the routing value is missing from the request. Omitted for operations that are not routed by resource, such as ``ListTopLevelAddresses``.
   * - ``$.access.request.index``
     - Optional. Zero-based request index within a batch.
   * - ``$.access.response.status``
     - Numeric HTTP status code for REST or gRPC status code for gRPC.
   * - ``$.access.response.detail``
     - Optional. Captured response details, whose shape depends on the operation.
   * - ``$.access.response.index``
     - Optional. Zero-based response index for a streaming operation.
   * - ``$.access.response.final``
     - Optional. Set to ``true`` for the final record of a streaming operation.
   * - ``$.access.*``
     - Optional. Additional properties populated from request headers through ``observability.logging.access.headers``. Each configuration key names a property, and its value identifies the source header. For example, ``request_id: x-request-id`` populates ``$.access.request_id`` from the ``x-request-id`` header.

Batch requests
^^^^^^^^^^^^^^

This behavior covers the following Metadata APIs over REST and gRPC in v1alpha, v1beta, and v1beta2:

* ``GetMetadataBatch``.
* ``UpdateMetadataBatch``.
* ``DeleteMetadataBatch``.

Batch requests with valid, non-empty payloads produce an access log entry for each batch entry. Each access log entry's status code matches the transport status when the corresponding response entry is sent.

``$.access.request.index`` contains the zero-based position of the corresponding entry in the submitted request batch: ``0`` for the first entry, ``1`` for the second, and so on.

Streaming gRPC responses
^^^^^^^^^^^^^^^^^^^^^^^^

This behavior covers the following gRPC APIs in v1alpha, v1beta, and v1beta2:

* Filefolder: ``List`` and ``ListStat``.
* Fileobject: ``Enumerate``.
* Versioning: ``EnumerateVersions``.
* Metadata: ``QueryMetadata`` (v1alpha and v1beta).

For operations logged as response streams, each response message has an access log entry whose ``$.access.response.index`` is its zero-based position in the stream: ``0`` for the first response, ``1`` for the second, and so on.

A separate final access log entry marks stream completion. Its ``$.access.response.index`` is the next index after the response messages, and ``$.access.response.final`` is ``true``. Earlier entries omit ``$.access.response.final``. For example, a stream with two response messages has entries indexed ``0`` and ``1``, followed by a final entry indexed ``2``. A stream with no response messages has a final entry indexed ``0``.
