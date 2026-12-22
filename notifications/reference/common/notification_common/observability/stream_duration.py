# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
The shared shape of the stream-lifetime histograms.

A long-lived call -- a client-, server- or bidirectional-streaming gRPC call,
or a server-sent-event (``text/event-stream``) REST response -- lives for
minutes or hours, so its lifetime does not belong in a request-latency
histogram. The request histograms keep request-scale buckets that top out at
10 s, which matches the 10 s ingress timeout that consuming services put on
their ordinary routes; a stream lifetime recorded there would land in the
overflow bucket. Stream lifetimes are therefore recorded, exclusively, in
dedicated histograms built by ``create_stream_duration_histogram``.

This module is the single place the stream unit and bucket boundaries are
written. Both transports call it: the gRPC server metrics interceptor for
``rpc.server.stream.duration`` and the REST tracing middleware for
``http.server.stream.duration``. A service can use it for its own
stream-lifetime histograms too.

The unit is seconds (``s``), the unit current OpenTelemetry semantic
conventions use for RPC and HTTP durations. The boundaries separate:

- 0.1 and 1: streams refused or failed at open (authentication, a capacity
  shed, a queue that does not exist);
- 5 to 60: short-lived and reconnecting streams, including streams that an
  ingress idle timeout of 40 s ends, which land in (30, 60];
- 120 to 600: streams lasting minutes;
- 1800 to 7200: half an hour to two hours;
- 14400: the 240-minute ingress cap that consuming services put on their
  stream routes, so streams the proxy ends pile up at this edge;
- 28800 and 86400: in-cluster clients that bypass the ingress. A lifetime of
  more than 24 h lands in the overflow bucket.

The boundaries travel with the instrument as an
``explicit_bucket_boundaries_advisory`` rather than as an SDK ``View``. A View
selects whole instruments, never individual measurements, and it exists only
in the meter providers that the library itself builds, so a test provider or a
provider a service builds would silently fall back to the SDK default buckets.
The advisory works with any SDK meter provider and is carried through the
global proxy meter. A service that installs its own View with explicit bucket
boundaries for one of these instruments overrides the advisory.
"""

from typing import Final

from opentelemetry.metrics import Histogram, Meter

STREAM_DURATION_BUCKETS_S: Final = (
    0.1,
    1,
    5,
    15,
    30,
    60,
    120,
    300,
    600,
    1800,
    3600,
    7200,
    14400,
    28800,
    86400,
)
"""The stream-lifetime bucket boundaries, in seconds (15 boundaries, 16
buckets). See the module docstring for what each range separates."""


def create_stream_duration_histogram(
    meter: Meter, name: str, description: str
) -> Histogram:
    """
    Create a histogram that records stream lifetimes in seconds.

    The histogram has the unit ``s`` and carries ``STREAM_DURATION_BUCKETS_S``
    as its bucket-boundary advisory, so any SDK meter provider aggregates it
    into lifetime-scale buckets without extra configuration. A View that the
    service installs with its own explicit boundaries takes precedence.

    :param meter: The meter to create the histogram on
    :param name: The instrument name, for example ``rpc.server.stream.duration``
    :param description: The instrument description
    :return: The stream-lifetime histogram
    """
    return meter.create_histogram(
        name,
        unit="s",
        description=description,
        explicit_bucket_boundaries_advisory=STREAM_DURATION_BUCKETS_S,
    )
