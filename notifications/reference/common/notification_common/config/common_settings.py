# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import ipaddress
import json
import re
from typing import Annotated, Any, Iterable

from pydantic import Field, field_validator, model_validator
from pydantic_settings import NoDecode

from notification_common.config.notification_base_settings import (
    NotificationBaseSettings,
)
from notification_common.errors.errors import ServerError

# The form browsers send in the Origin header, which the CORS middleware
# compares as an exact string: http or https, a host, and a port only when it
# is not the scheme's default. See _is_serialized_origin for the host rules.
_ORIGIN_SHAPE = re.compile(
    r"(https?)://(\[[0-9a-f:.]+\]|[^:/?#\[\]@\s]+)(?::([1-9][0-9]{0,4}))?"
)
_DEFAULT_PORTS = {"http": 80, "https": 443}
_HOST_LABEL = re.compile(r"[a-z0-9_-]+")
# A last label like this makes a browser parse the whole host as IPv4.
_NUMERIC_LABEL = re.compile(r"[0-9]+|0x[0-9a-f]*")
# A header field name: an RFC 9110 token (section 5.1), one or more tchars.
_HEADER_NAME = re.compile(r"[!#$%&'*+\-.^_`|~0-9A-Za-z]+")


def _serialize_ipv6(address: ipaddress.IPv6Address) -> str:
    """
    Serialize an IPv6 address the way the WHATWG URL standard does.

    ``address.compressed`` is not used because Python 3.13 and later print an
    IPv4-mapped address in dotted form, which browsers never send.
    """
    value = int(address)
    pieces = [format(value >> (16 * (7 - n)) & 0xFFFF, "x") for n in range(8)]

    # Find the first longest run of two or more zero pieces; it becomes "::".
    run_start, run_length = None, 1
    index = 0
    while index < len(pieces):
        length = 0
        while index + length < len(pieces) and pieces[index + length] == "0":
            length += 1
        if length > run_length:
            run_start, run_length = index, length
        index += max(length, 1)

    if run_start is None:
        return ":".join(pieces)
    run_end = run_start + run_length
    return ":".join(pieces[:run_start]) + "::" + ":".join(pieces[run_end:])


def _is_serialized_origin(origin: str) -> bool:
    """
    Return whether a lower-cased origin is in the exact form a browser sends.

    The host must be a bracketed IPv6 address or a dotted IPv4 address in
    the canonical form browsers serialize, or dot-separated labels of ASCII
    letters, digits, hyphens, and underscores (so IDNs must be given in
    punycode) whose last label is not numeric, since a browser would parse
    that host as IPv4. User info, wildcards, trailing dots, paths, queries,
    fragments, out-of-range ports, and the scheme's default port are all
    refused, because none of them can ever equal a browser's Origin header.
    """
    match = _ORIGIN_SHAPE.fullmatch(origin)
    if not match:
        return False
    scheme, host, port = match.groups()
    if port is not None and (int(port) > 65535 or int(port) == _DEFAULT_PORTS[scheme]):
        return False
    labels = host.split(".")
    try:
        if host.startswith("["):
            inner = host[1:-1]
            return _serialize_ipv6(ipaddress.IPv6Address(inner)) == inner
        if _NUMERIC_LABEL.fullmatch(labels[-1]):
            return str(ipaddress.IPv4Address(host)) == host
    except ValueError:
        return False
    return all(_HOST_LABEL.fullmatch(label) for label in labels)


# Origins that must never be combined with credentialed CORS: "*" admits every
# site, and "null" is what sandboxed iframes and file:// pages send.
_REFUSED_ORIGINS = ("*", "null")


def validate_cors_origins(origins: Iterable[str]) -> list[str]:
    """
    Return the CORS origins trimmed, lower-cased, and without blank entries.

    :raises ServerError: if ``origins`` is a single string rather than a
        list, if an origin is "*" or "null", which credentialed CORS must
        never admit, or if it is not written the way browsers serialize the
        Origin header (see _is_serialized_origin), so it could never match.
    """
    if isinstance(origins, str):
        raise ServerError(
            "cors_allow_origins must be a list of origins, not a single "
            f"string: {origins!r}"
        )
    cleaned = [origin.strip().lower() for origin in origins if origin.strip()]
    for origin in cleaned:
        if origin in _REFUSED_ORIGINS:
            raise ServerError(
                f"cors_allow_origins must not contain '{origin}': the REST "
                "server allows credentials on CORS requests, and that origin "
                "would let pages you do not control make credentialed calls. "
                "List the exact browser origins "
                "(OMNI_EVENTS_CORS_ALLOW_ORIGINS), or leave it empty to "
                "disable CORS."
            )
        if not _is_serialized_origin(origin):
            raise ServerError(
                f"cors_allow_origins entry '{origin}' is not written the way "
                "browsers send an Origin header: use http(s)://host[:port] "
                "with an "
                "ASCII host (punycode for IDNs), no default port (:80 for "
                "http, :443 for https), and no path or trailing slash, for "
                "example https://app.example.com."
            )
    return cleaned


class CommonSettings(NotificationBaseSettings):
    """
    Settings for the App.
    NOTE: all environment variables will be prefixed
          with "OMNI_EVENTS_"
    """

    rabbitmq_uri: str = "amqp://127.0.0.1:5672"
    rabbitmq_channel_pool_size: int = 100
    rabbitmq_channel_pool_min_size: int = 75
    # NON-DURABLE pool packing target and per-consumer prefetch.
    # rabbitmq_channel_client_limit is the pool's packing *target*, not a hard
    # per-channel bound: on an overflow-enabled pool a checkout arriving once
    # every channel is open and full is admitted onto the least-loaded open
    # channel, so client_limit sets the soft packing threshold
    # (pool_size * client_limit = 100 * 8 = 800 streams/pod) rather than a
    # ceiling. The non-durable pool deliberately carries NO per-pool
    # ChannelPoolConfig override — a consuming service's stream memory cap
    # couples to these process-wide globals, so handing the pool its own config
    # object would break that coupling. rabbitmq_channel_prefetch_count is the
    # dominant broker-memory lever: at 15 a saturated stream costs ~32 kB of
    # broker memory versus ~883 kB at 500. AMQP basic.qos carries the prefetch
    # count as an unsigned 16-bit field, so a value outside 0..65535 would fail
    # every channel the pool opens; 0 means unlimited.
    rabbitmq_channel_prefetch_count: int = Field(default=15, ge=0, le=65535)
    rabbitmq_channel_wait_ms: int = 500
    rabbitmq_channel_client_limit: int = 8
    # Two-tier admission: governs the NON-DURABLE pool's overflow band,
    # where a checkout that arrives once every channel is open and full is
    # admitted past rabbitmq_channel_client_limit onto the least-loaded open
    # channel instead of being refused. The durable pool ignores this flag by
    # construction (DurableChannelPoolConfig.overflow_enabled is hard-off), and
    # there is deliberately no rabbitmq_durable_channel_overflow_enabled twin.
    # Defaults True: the two-tier acceptance test has to hold at today's
    # shipped defaults, and the service's hard refusal moves to the memory-safe
    # stream cap, so a default-off pool would keep refusing at the pool bound
    # while the capacity guard still admits.
    rabbitmq_channel_overflow_enabled: bool = True
    # Durable / DLQ-browse channel pool. DurableChannelPoolConfig in
    # rabbitmq/channel_pool_config.py reads these settings.
    # min_size 0 leaves the pool empty until a durable checkout needs it.
    rabbitmq_durable_channel_pool_size: int = 100
    rabbitmq_durable_channel_pool_min_size: int = 0
    # Bounded to 0..65535 like the non-durable prefetch above: AMQP basic.qos
    # carries it as an unsigned 16-bit field, and 0 means unlimited.
    rabbitmq_durable_channel_prefetch_count: int = Field(default=500, ge=0, le=65535)
    rabbitmq_durable_channel_wait_ms: int = 500
    rabbitmq_durable_channel_client_limit: int = 1
    redis_uri: str | None = None
    log_level: str = "INFO"
    # Log line format (env OMNI_EVENTS_STRUCTURED_LOGGING). False (the default)
    # writes each log record to stdout as a line of text; True writes it as
    # one JSON object per line instead (see logging_config.configure_logging).
    # Both the service and the autoscaler read it, so a deployment must set it
    # on both.
    structured_logging: bool = False
    grpc_health_checking_enabled: bool = True
    grpc_reflection_enabled: bool = True
    grpc_capabilities_enabled: bool = True
    # Keepalive ping interval (default 30 s). gRPC raises a value below 1 to a
    # 1 ms ping instead of refusing it, and grpcio passes the option as a C
    # int, so above 2147483647 the server cannot be created; 2147483647 itself
    # means never ping.
    grpc_keepalive_time_ms: int = Field(default=30000, ge=1, le=2_147_483_647)
    # Keepalive ping-ack timeout (default 10 s). gRPC runs a value below 0 as
    # 0, and a 0 timeout closes every connection whose ping is not answered at
    # once. The same C-int ceiling applies; 2147483647 means never time out.
    grpc_keepalive_timeout_ms: int = Field(default=10000, ge=1, le=2_147_483_647)
    grpc_keepalive_permit_without_calls: bool = True  # Allow pings w/o calls
    rest_port: int = 8000
    # Browser origins the REST server's CORS middleware admits, each answered
    # with Access-Control-Allow-Credentials: true. Empty (the default) adds no
    # CORS middleware at all, so no cross-origin browser request is granted.
    # The environment variable takes a comma-separated list or a JSON array.
    # Each entry is checked by validate_cors_origins when the settings load:
    # "*" and "null" are refused, because combined with credentials they let
    # pages the operator does not control make credentialed calls, and so is
    # anything that is not a bare scheme://host[:port] origin.
    cors_allow_origins: Annotated[list[str], NoDecode] = Field(default_factory=list)

    @field_validator("cors_allow_origins", mode="before")
    @classmethod
    def _parse_cors_allow_origins(cls, value: Any) -> Any:
        """Accept a comma-separated string or a JSON array from the env."""
        if not isinstance(value, str):
            return value
        text = value.strip()
        if text.startswith("["):
            return json.loads(text)
        return text.split(",")

    @field_validator("cors_allow_origins")
    @classmethod
    def _validate_cors_allow_origins(cls, value: list[str]) -> list[str]:
        """Trim, normalize, and refuse unsafe or malformed origins."""
        return validate_cors_origins(value)

    # Endpoint-settle delay for shutdown. On SIGTERM the process first keeps
    # serving normally -- readiness stays SERVING and the capacity guard still
    # admits new streams -- for shutdown_settle_delay_seconds, which buys the
    # routers and endpoint controllers time to converge on the pod's removal
    # before any request is refused. Only then does the drain below begin. The
    # default is 0 (the settle is skipped entirely) because the right value is a
    # routing-propagation property of the cluster, not of the library, and
    # because a non-zero library default would stack on top of a chart that
    # still renders its own preStop sleep and push the total past the
    # termination-grace-period guard. Like the drain settings, this is expected
    # to be templated per deployment via helm. It must be finite: an infinite
    # delay never ends, so SIGTERM never reaches the drain and the pod waits for
    # the kubelet's SIGKILL.
    shutdown_settle_delay_seconds: float = Field(default=0.0, ge=0, allow_inf_nan=False)

    # Graceful-drain window for shutdown, so that in-flight streams can finish
    # before the process exits. On SIGTERM the connector enters a distinct
    # "draining" state and waits up to shutdown_drain_window_seconds for the
    # non-durable pool's in-flight checkouts to reach zero, re-reading the
    # count every shutdown_drain_poll_interval_seconds. The code defaults are
    # safe/non-zero; the deployed window is sized to the proxy streaming-timeout
    # envelope via helm. The poll interval is constrained strictly positive
    # (gt=0): a non-positive interval turns the drain loop into a tight
    # busy-loop for the whole window, so it is rejected at settings-load time.
    # Both must also be finite: an infinite window's deadline never elapses, so
    # a stream still in flight holds shutdown until the kubelet's SIGKILL, and
    # an infinite poll interval re-reads the count only once, at the end of the
    # window.
    shutdown_drain_window_seconds: float = Field(
        default=30.0, ge=0, allow_inf_nan=False
    )
    shutdown_drain_poll_interval_seconds: float = Field(
        default=0.5, gt=0, allow_inf_nan=False
    )

    permissions_endpoint: str | None = None
    permissions_enabled: bool = False
    permissions_ttl_seconds: int = 600

    # observability settings
    #
    # `telemetry_enabled` is the legacy master switch that gates every signal
    # together. `metrics_enabled` and `tracing_enabled` allow the metrics and
    # tracing signals to be enabled independently; when either is left unset
    # (None) it falls back to `telemetry_enabled` (see the validator below), so
    # deployments that only set OMNI_EVENTS_TELEMETRY_ENABLED keep their existing
    # behavior. `telemetry_enabled` is deprecated: it remains the fallback for
    # unset signal flags, so set `tracing_enabled` and `metrics_enabled`
    # instead; it will be removed in a later release. Traces and metrics are
    # exported over OTLP to the endpoints below. Logs are never exported over
    # OTLP: they go to stdout only (see `structured_logging` and
    # logging_config.configure_logging), and with tracing on, each line the
    # service logs carries the active trace and span ids (the autoscaler's
    # lines never do). The former `otlp_logs_endpoint` setting is gone; a
    # leftover OMNI_EVENTS_OTLP_LOGS_ENDPOINT is ignored.
    telemetry_enabled: bool = False
    metrics_enabled: bool | None = None
    tracing_enabled: bool | None = None
    otlp_tracing_endpoint: str = "localhost:4317"
    otlp_metrics_endpoint: str = "localhost:4317"

    # Telemetry service name (env OMNI_EVENTS_SERVICE_NAME). When set, it
    # replaces the project name as the `service.name` the process reports: the
    # OpenTelemetry resource attribute and the `service.name` key of JSON log
    # lines. Surrounding whitespace is stripped, and an empty or whitespace-only
    # value counts as unset, which keeps the project name. It is telemetry
    # only: it is read solely by metadata.telemetry_service_name(), so
    # permission actions keep the project name (existing permission policies
    # are keyed on it), and so do the instrumentation scopes. There is no
    # separate instrumentation-scope setting.
    service_name: str | None = None

    # Head-sampling ratio for new traces (env OMNI_EVENTS_TRACE_SAMPLING_RATIO),
    # from 0 to 1. When set, traces are sampled by
    # ParentBased(TraceIdRatioBased(ratio)), so a request that carries a
    # sampling decision follows it. Unset keeps the SDK default sampler, which
    # honors OTEL_TRACES_SAMPLER. An empty or whitespace-only value counts as
    # unset; a value outside 0..1, or nan or inf, is refused when the settings
    # load, which stops startup. It is read only when tracing is on.
    trace_sampling_ratio: float | None = Field(default=None, ge=0, le=1)

    # API access logs (env OMNI_EVENTS_ACCESS_LOG_ENABLED). False (the default)
    # produces no access records. True makes the gRPC server and the REST app
    # write one or more access records for every business call that the
    # operation filter keeps (see access_log_include_operations below) to
    # stdout, each as one JSON line {"type": "access", "access": {...}},
    # whatever the log level and the log format (see
    # notification_common.access_log). It also
    # turns uvicorn's own text access log off; while this is false, that line
    # is unchanged.
    access_log_enabled: bool = False

    # Request headers copied onto every access record of a call (env
    # OMNI_EVENTS_ACCESS_LOG_HEADERS): a JSON object that maps a record field
    # name to a request header name, for example
    # {"ip": "x-forwarded-for", "ua": "user-agent"}. Empty (the default) copies
    # no header. An empty or whitespace-only value counts as {}; any other
    # value that is not a JSON object of strings is refused when the settings
    # load, which stops startup, in the autoscaler too. It is read once, by
    # access_log.headers.effective_header_map, which drops the entries for the
    # reserved fields and the credential headers with a startup warning. A
    # header value longer than access_log.headers.ACCESS_LOG_MAX_HEADER_FIELD_LENGTH
    # (1024) characters as written omits its field from the record.
    access_log_headers: Annotated[dict[str, str], NoDecode] = Field(
        default_factory=dict
    )

    @field_validator("access_log_headers", mode="before")
    @classmethod
    def _parse_access_log_headers(cls, value: Any) -> Any:
        """Parse the header map from JSON; blank counts as an empty map."""
        if not isinstance(value, str):
            return value
        if not value.strip():
            return {}
        try:
            return json.loads(value)
        except json.JSONDecodeError as exc:
            raise ValueError(
                f"OMNI_EVENTS_ACCESS_LOG_HEADERS is not valid JSON: {exc.msg}"
            ) from exc

    # The access-log operation filter (env OMNI_EVENTS_ACCESS_LOG_INCLUDE_OPERATIONS
    # and OMNI_EVENTS_ACCESS_LOG_EXCLUDE_OPERATIONS): each a comma-separated list
    # of reported operation names, for example "publish_event,batch_publish".
    # JSON is not accepted. Entries are stripped and de-duplicated, keeping the
    # first occurrence's order, and blank entries are dropped, so an empty value
    # means []. With the include list set, only the calls of the operations it
    # names are logged; with the exclude list set, every call except theirs is.
    # Matching is exact and case-sensitive, and a call with no operation (one
    # that matched no business endpoint) is always logged. Both empty (the
    # default) logs every call. A call is kept or dropped as a whole, every one
    # of its records together. Both lists are read on every call, by
    # access_log.operation_filter.keeps.
    #
    # Loading the settings checks neither list, so both set, or a name the
    # service does not publish, never fails the load: the autoscaler loads these
    # settings too, and the lists matter only while access logs are on. Those
    # checks are access_log.check_operation_filter's, which start_servers runs
    # at startup while OMNI_EVENTS_ACCESS_LOG_ENABLED is on, refusing to start.
    access_log_include_operations: Annotated[list[str], NoDecode] = Field(
        default_factory=list
    )
    access_log_exclude_operations: Annotated[list[str], NoDecode] = Field(
        default_factory=list
    )

    @field_validator(
        "access_log_include_operations", "access_log_exclude_operations", mode="before"
    )
    @classmethod
    def _split_operations(cls, value: Any) -> Any:
        """Split a comma-separated string from the env; JSON is not parsed."""
        if not isinstance(value, str):
            return value
        return value.split(",")

    @field_validator("access_log_include_operations", "access_log_exclude_operations")
    @classmethod
    def _normalize_operations(cls, value: list[str]) -> list[str]:
        """Strip the names, drop blank ones and remove duplicates, in order."""
        names: list[str] = []
        for entry in value:
            name = entry.strip()
            if name and name not in names:
                names.append(name)
        return names

    # Request headers forwarded onto Omniverse-bound calls (env
    # OMNI_EVENTS_FORWARD_HEADERS): a comma-separated list of header names, for
    # example "x-request-id,x-forwarded-for". JSON is not accepted. Entries are
    # stripped, lower-cased and de-duplicated, keeping the first occurrence's
    # order, and blank entries are dropped, so an empty value means []. Empty
    # (the default) installs no capture layer and forwards no header. An entry
    # that is not a valid header name (an RFC 9110 token) is refused when the
    # settings load, which stops startup, in the autoscaler too. The never-
    # forwarded names are kept here and dropped, with a startup warning, by
    # header_forwarding.forward_header_names, its only reader: a warning
    # raised while the settings load would go to stderr, because logging is
    # not configured yet.
    forward_headers: Annotated[list[str], NoDecode] = Field(default_factory=list)

    @field_validator("forward_headers", mode="before")
    @classmethod
    def _parse_forward_headers(cls, value: Any) -> Any:
        """Split a comma-separated string from the env; JSON is not parsed."""
        if not isinstance(value, str):
            return value
        return value.split(",")

    @field_validator("forward_headers")
    @classmethod
    def _validate_forward_headers(cls, value: list[str]) -> list[str]:
        """Normalize the header names and refuse any that is not a token."""
        names: list[str] = []
        for entry in value:
            name = entry.strip()
            if not name:
                continue
            if not _HEADER_NAME.fullmatch(name):
                raise ValueError(
                    f"OMNI_EVENTS_FORWARD_HEADERS entry {name!r} is not a valid "
                    "header name: list header names separated by commas"
                )
            name = name.lower()
            if name not in names:
                names.append(name)
        return names

    @field_validator("service_name", mode="before")
    @classmethod
    def _blank_service_name_is_unset(cls, value: Any) -> Any:
        """Strip the name, and treat an empty result as unset."""
        if not isinstance(value, str):
            return value
        return value.strip() or None

    @field_validator("trace_sampling_ratio", mode="before")
    @classmethod
    def _blank_sampling_ratio_is_unset(cls, value: Any) -> Any:
        """Treat an empty or whitespace-only ratio as unset."""
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @model_validator(mode="after")
    def _default_signal_flags_to_telemetry(self) -> "CommonSettings":
        """Fall back to the legacy master switch for any unset signal flag."""
        if self.metrics_enabled is None:
            self.metrics_enabled = self.telemetry_enabled
        if self.tracing_enabled is None:
            self.tracing_enabled = self.telemetry_enabled
        return self

    # routing key encoding (see notification_common.rabbitmq.routing).
    # RabbitMQ caps routing/binding keys at 255 bytes. The encoding budget
    # is split between event_type and resource_id:
    #   - event_type is capped at routing_max_event_type_parts; longer
    #     event_types raise BadRequestError up front with a clear message.
    #   - resource_id is capped at routing_max_prefix_depth total hashed
    #     segments. Deep paths are restructured into (depth-2) head
    #     segments + 1 folded "middle" hash + 1 separate "last" hash, so
    #     resource paths can be any depth without exceeding the cap. The
    #     last-segment-separate slot is what lets LAZY (".*") filter
    #     bindings line up with the publisher's last hash at any depth.
    # With the default settings these two limits together fit comfortably
    # within 255 bytes regardless of the actual path depth, so publishers
    # using valid event_types will not see runtime "routing key too long"
    # errors. Hash lengths are capped at 32 because hash_string slices an
    # MD5 hex digest (32 chars); higher values would silently degrade.
    routing_hash_length: int = Field(default=5, ge=1, le=32)
    routing_event_type_hash_length: int = Field(default=5, ge=1, le=32)
    # ge=2 because the head/middle/last encoding needs at least the
    # middle and last slots (head can be empty at the minimum).
    routing_max_prefix_depth: int = Field(default=37, ge=2)
    routing_max_event_type_parts: int = Field(default=5, ge=1)

    # only used in tests:
    # Gets set to "tests" by Dockerfile when building for test
    app_env: str = "production"


common_settings = CommonSettings()
