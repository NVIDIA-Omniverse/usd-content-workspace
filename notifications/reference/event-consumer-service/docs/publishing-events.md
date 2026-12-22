# Publishing Events

This guide covers how to publish events to the Notifications Service using both the REST API and gRPC API.

## Overview

The Event Aggregation Service accepts events from publishers and routes them to consumers through RabbitMQ. Publishers can send individual events or batch multiple events for better performance.

## Event Structure

Every event consists of the following fields:

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `event_type` | string | Yes | A unique identifier for the type of event (e.g., "storage.file.created") |
| `message` | JSON object | Yes | The event payload - structure is defined by you. It must not be empty: `{}` is refused with `400 Bad Request` on REST and `INVALID_ARGUMENT` on gRPC |
| `occurred_at` | timestamp | Yes | When the event occurred (ISO 8601 format) |
| `resource` | object | No, except for the four storage types | Resource identifier for filtering. Required, with a non-empty `resource_id`, when `event_type` is `omni.storage.created`, `omni.storage.deleted`, `omni.storage.dir_created` or `omni.storage.dir_deleted`; see [Resource](#resource) |

### Event Type

The `event_type` is a string that identifies what kind of event this is. **You define your own event types**: the Notifications Service keeps no list of known types and does not interpret them, except that the four storage types (`omni.storage.created`, `omni.storage.deleted`, `omni.storage.dir_created` and `omni.storage.dir_deleted`) require a [resource](#resource). It does check how a type is spelled: an event type must be 1 to 256 characters, each an ASCII letter, digit, `.`, `_` or `-`, so the whole value matches `^[a-zA-Z0-9._-]+$`. A space, `/`, `:`, `@` or any non-ASCII character is not allowed. Use at most 5 dot-separated parts (`a.b.c.d.e`): an event whose type has more is not published. An event whose type breaks this rule, or is empty, is refused with `422 Unprocessable Entity` on REST and `INVALID_ARGUMENT` on gRPC, and nothing is published; in a batch, one such event refuses the whole batch.

**Recommended conventions**:
- Use dot notation: `service.entity.action` (e.g., "storage.file.created")
- Be consistent across your organization
- Document your event types
- Use lowercase
- Be specific enough to allow filtering but not so specific that you have too many types

Examples:
```
storage.file.created
storage.file.deleted
storage.directory.created
project.workflow.completed
user.permission.updated
thumbnail.generated
```

### Message

The `message` field contains the actual event payload as a JSON object. **The structure is entirely up to you** - define it based on what information consumers need.

**Important**: The Notifications Service does not validate or know anything about your message structure, beyond refusing an empty message (`{}`) and one over the size limit below. It's a contract between your publishers and consumers.

**Size limit**: A message may be at most 65536 bytes (64 KiB) when encoded as JSON. The size is measured as Python's `json.dumps` encodes the message with its defaults: `", "` and `": "` separators, every non-ASCII character escaped as `\uXXXX` (six bytes; a character outside the Basic Multilingual Plane becomes a twelve-byte surrogate pair), plus JSON's usual escapes for quotes, backslashes, and control characters. On gRPC the message is first converted from a `Struct`, so every number is a double (`1` is measured as `1.0`). Leave headroom rather than sizing a message to the exact byte. A larger message is refused; see [When a Request Breaks a Limit](#when-a-request-breaks-a-limit).

**Best practices**:
- Document your message schema for each event type
- Include enough information for consumers to process the event
- Keep messages well under the size limit (avoid embedding large binary data)
- Use consistent field naming across event types
- Include identifiers that allow consumers to fetch more data if needed

Example message schemas:

```json
// storage.file.created
{
  "file_name": "document.pdf",
  "file_size": 1024576,
  "mime_type": "application/pdf",
  "uploaded_by": "user@example.com",
  "checksum": "sha256:abc123..."
}

// project.workflow.completed
{
  "workflow_id": "wf-12345",
  "workflow_name": "Rendering Pipeline",
  "status": "success",
  "duration_seconds": 3600,
  "output_location": "/renders/output.mp4"
}
```

### Occurred At

An ISO 8601 timestamp indicating when the event occurred. Always use UTC.

Format: `YYYY-MM-DDTHH:MM:SSZ`

Example: `2024-10-16T14:30:00Z`

On REST, `occurred_at` may be at most 64 characters. On gRPC it is a `Timestamp`, and an unset one is refused, as is any time within the first second of the Unix epoch (a `seconds` value of 0). See [When a Request Breaks a Limit](#when-a-request-breaks-a-limit).

### Resource

The `resource` field contains a hierarchical identifier (like a file path) that consumers can use for filtering. It is optional, except on an event whose `event_type` is one of the four storage types (`omni.storage.created`, `omni.storage.deleted`, `omni.storage.dir_created`, `omni.storage.dir_deleted`), which requires a `resource` with a non-empty `resource_id`.

```json
{
  "resource_id": "/folder/subfolder/file.txt"
}
```

Resource IDs should be:
- Path-like (slash-separated)
- Hierarchical (broader to more specific)
- Consistent across your event types

Examples:
```
/projects/projectA/file.txt
/users/12345
/workspaces/ws-001/render/output.mp4
```

If you omit the resource field, it's equivalent to including a resource that has `resource_id=""`. For the four storage types, either form is refused with `400 Bad Request` on REST and `INVALID_ARGUMENT` on gRPC, and nothing is published; in a batch, one such event refuses the whole batch.

A `resource_id` may be at most 2048 characters (Unicode code points); a longer one is refused. See [When a Request Breaks a Limit](#when-a-request-breaks-a-limit).

### When a Request Breaks a Limit

A request that breaks a limit on its events (the `event_type`, `message`, `occurred_at` and `resource_id` limits described above) or the 1000-event limit on a [batch](#batch-publishing-multiple-events) is refused before anything is published:

- REST answers `422 Unprocessable Entity` with a validation error whose `loc` names the field.
- gRPC answers `INVALID_ARGUMENT` with a message that names the field and the rule, for example `events[1].message must be at most 65536 bytes ...` or `events[1].event_type must match ^[a-zA-Z0-9._-]+$`.

One such event refuses its whole batch, so none of the batch's events is published. Fix or drop the event and resend the batch. An empty batch is refused too: `400 Bad Request` on REST and `INVALID_ARGUMENT` on gRPC.

Each request as a whole is also bounded in size: 4 MiB by default on both transports, though a deployment can configure a different REST limit. A larger REST body is refused with `413 Content Too Large` before it is authenticated or parsed. The response body names the limit in bytes:

```json
{"detail": "Request body exceeds the maximum of 4194304 bytes accepted by this service."}
```

The service closes the connection after a `413`. A client that keeps sending past twice the limit, or that has not finished sending its body within 2 seconds, may see the connection reset instead of the `413`. The `413` carries no CORS headers, so a browser reports it as a network error rather than as a `413`. A larger gRPC request is refused by the transport with `RESOURCE_EXHAUSTED`, and the error names no field. In every case nothing is published, and resending the same request fails the same way: split it into smaller batches or shrink its events instead.

## Publishing a Single Event

### REST API

**Endpoint**: `POST /api/v1beta/events`

**Example**:

```bash
curl -X POST https://your-aggregation-service.example.com/api/v1beta/events \
  -H "Authorization: Bearer YOUR_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "event": {
      "event_type": "storage.file.created",
      "message": {
        "file_name": "document.pdf",
        "file_size": 1024576,
        "mime_type": "application/pdf",
        "uploaded_by": "user@example.com"
      },
      "occurred_at": "2024-10-16T14:30:00Z",
      "resource": {
        "resource_id": "/uploads/documents/document.pdf"
      }
    }
  }'
```

**Response (Success)**:

```json
{
  "result": {
    "event": {
      "event_type": "storage.file.created",
      "message": {
        "file_name": "document.pdf",
        "file_size": 1024576,
        "mime_type": "application/pdf",
        "uploaded_by": "user@example.com"
      },
      "occurred_at": "2024-10-16T14:30:00Z",
      "resource": {
        "resource_id": "/uploads/documents/document.pdf"
      }
    },
    "success": true
  }
}
```

**Response (Failure)**:

```json
{
  "result": {
    "event": { /* event details */ },
    "success": false,
    "failure_reason": "Failed to publish event: the connection to the broker failed"
  }
}
```

### gRPC API

**RPC**: `PublishEvent`

**Python Example**:

```python
import grpc
from google.protobuf.timestamp_pb2 import Timestamp
from google.protobuf.struct_pb2 import Struct
from datetime import datetime
from nvidia.omniverse.notifications.publisher.v1beta import event_publisher_pb2
from nvidia.omniverse.notifications.publisher.v1beta import event_publisher_pb2_grpc

# Setup channel and stub
channel = grpc.secure_channel(
    'your-aggregation-service.example.com:50051',
    grpc.ssl_channel_credentials()
)
stub = event_publisher_pb2_grpc.EventPublishingServiceStub(channel)

# Create message
message = Struct()
message.update({
    'file_name': 'document.pdf',
    'file_size': 1024576,
    'mime_type': 'application/pdf',
    'uploaded_by': 'user@example.com'
})

# Create timestamp
timestamp = Timestamp()
timestamp.FromDatetime(datetime(2024, 10, 16, 14, 30, 0))

# Create event
event = event_publisher_pb2.Event(
    event_type='storage.file.created',
    message=message,
    occurred_at=timestamp,
    resource=event_publisher_pb2.EventResource(
        resource_id='/uploads/documents/document.pdf'
    )
)

# Publish
request = event_publisher_pb2.PublishEventRequest(event=event)
metadata = [('authorization', f'Bearer {YOUR_TOKEN}')]

try:
    response = stub.PublishEvent(request, metadata=metadata)
    if response.result.success:
        print("Event published successfully")
    else:
        print(f"Failed: {response.result.failure_reason}")
except grpc.RpcError as e:
    print(f"RPC failed: {e.code()}: {e.details()}")
```

**Go Example**:

```go
package main

import (
    "context"
    "time"
    
    "google.golang.org/grpc"
    "google.golang.org/grpc/credentials"
    "google.golang.org/protobuf/types/known/structpb"
    "google.golang.org/protobuf/types/known/timestamppb"
    
    pb "nvidia/omniverse/notifications/publisher/v1beta"
)

func main() {
    // Setup connection
    creds := credentials.NewTLS(&tls.Config{})
    conn, err := grpc.Dial(
        "your-aggregation-service.example.com:50051",
        grpc.WithTransportCredentials(creds),
    )
    if err != nil {
        panic(err)
    }
    defer conn.Close()
    
    client := pb.NewEventPublishingServiceClient(conn)
    
    // Create message
    message, _ := structpb.NewStruct(map[string]interface{}{
        "file_name":   "document.pdf",
        "file_size":   1024576,
        "mime_type":   "application/pdf",
        "uploaded_by": "user@example.com",
    })
    
    // Create event
    event := &pb.Event{
        EventType:  "storage.file.created",
        Message:    message,
        OccurredAt: timestamppb.New(time.Now()),
        Resource: &pb.EventResource{
            ResourceId: "/uploads/documents/document.pdf",
        },
    }
    
    // Publish
    ctx := context.Background()
    // Add auth metadata
    ctx = metadata.AppendToOutgoingContext(ctx, "authorization", "Bearer "+YOUR_TOKEN)
    
    resp, err := client.PublishEvent(ctx, &pb.PublishEventRequest{
        Event: event,
    })
    
    if err != nil {
        panic(err)
    }
    
    if resp.Result.Success {
        println("Event published successfully")
    } else {
        println("Failed:", resp.Result.FailureReason)
    }
}
```

## Batch Publishing Multiple Events

When you need to publish multiple events, use batch publishing for better performance.

A batch that breaks a [limit](#when-a-request-breaks-a-limit) is refused as a whole before any of its events is published. Where the deployment enforces publish permissions, a batch that contains an event type you are not permitted to publish is refused as a whole too, with `403 Forbidden` on REST and `PERMISSION_DENIED` on gRPC, and nothing is published. A batch with an event whose `message` is empty (`{}`), or with a storage-type event (`omni.storage.created`, `omni.storage.deleted`, `omni.storage.dir_created`, `omni.storage.dir_deleted`) that has no `resource` or an empty `resource_id`, is refused as a whole too, with `400 Bad Request` on REST and `INVALID_ARGUMENT` on gRPC, and nothing is published; see [Resource](#resource). Once a batch passes these checks, its events are published one after another, not in parallel. Each event succeeds or fails on its own: a failed event does not stop the rest from being published. The response carries one result per event, in the order of the request's events, and the request itself succeeds (`200 OK` on REST, `OK` on gRPC) even when some or all events failed to publish, so check every result.

A batch carries 1 to 1000 events, and the request is also bounded by its 4 MiB default size limit, so for events averaging more than about 4 KiB the size limit is reached before the 1000-event limit. Split a larger set of events into several batches. See [When a Request Breaks a Limit](#when-a-request-breaks-a-limit) for how a batch over either limit is refused.

### REST API

**Endpoint**: `POST /api/v1beta/events/batch`

**Example**:

```bash
curl -X POST https://your-aggregation-service.example.com/api/v1beta/events/batch \
  -H "Authorization: Bearer YOUR_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "events": [
      {
        "event_type": "storage.file.created",
        "message": {
          "file_name": "document1.pdf"
        },
        "occurred_at": "2024-10-16T14:30:00Z",
        "resource": {
          "resource_id": "/uploads/document1.pdf"
        }
      },
      {
        "event_type": "storage.file.created",
        "message": {
          "file_name": "document2.pdf"
        },
        "occurred_at": "2024-10-16T14:30:01Z",
        "resource": {
          "resource_id": "/uploads/document2.pdf"
        }
      },
      {
        "event_type": "storage.file.created",
        "message": {
          "file_name": "document3.pdf"
        },
        "occurred_at": "2024-10-16T14:30:02Z",
        "resource": {
          "resource_id": "/uploads/document3.pdf"
        }
      }
    ]
  }'
```

**Response**:

```json
{
  "results": [
    {
      "event": { /* event 1 */ },
      "success": true
    },
    {
      "event": { /* event 2 */ },
      "success": true
    },
    {
      "event": { /* event 3 */ },
      "success": false,
      "failure_reason": "Failed to publish event: the broker did not accept the event"
    }
  ]
}
```

**Important**: Always check the `results` array - some events may succeed while others fail.

### gRPC API

**RPC**: `BatchPublishEvents`

**Python Example**:

```python
import grpc
from google.protobuf.timestamp_pb2 import Timestamp
from google.protobuf.struct_pb2 import Struct
from nvidia.omniverse.notifications.publisher.v1beta import event_publisher_pb2
from nvidia.omniverse.notifications.publisher.v1beta import event_publisher_pb2_grpc

# Setup channel and stub
channel = grpc.secure_channel(
    'your-aggregation-service.example.com:50051',
    grpc.ssl_channel_credentials()
)
stub = event_publisher_pb2_grpc.EventPublishingServiceStub(channel)

# Create multiple events
events = []
for i in range(3):
    message = Struct()
    message.update({
        'file_name': f'document{i+1}.pdf'
    })
    
    timestamp = Timestamp()
    timestamp.GetCurrentTime()
    
    event = event_publisher_pb2.Event(
        event_type='storage.file.created',
        message=message,
        occurred_at=timestamp,
        resource=event_publisher_pb2.EventResource(
            resource_id=f'/uploads/document{i+1}.pdf'
        )
    )
    events.append(event)

# Batch publish
request = event_publisher_pb2.BatchPublishEventsRequest()
for event in events:
    request.events.append(event)
metadata = [('authorization', f'Bearer {YOUR_TOKEN}')]

try:
    response = stub.BatchPublishEvents(request, metadata=metadata)
    
    # Check each result
    for idx, result in enumerate(response.results):
        if result.success:
            print(f"Event {idx+1} published successfully")
        else:
            print(f"Event {idx+1} failed: {result.failure_reason}")
            
except grpc.RpcError as e:
    print(f"RPC failed: {e.code()}: {e.details()}")
```

## Error Handling

### Common Error Codes

| HTTP Status / gRPC Code | Meaning | Action |
|------------------------|---------|--------|
| 401 / UNAUTHENTICATED | Authentication failed | Check your token is valid and not expired |
| 403 / PERMISSION_DENIED | Not authorized to publish this event type | Check permissions configuration |
| 400 / INVALID_ARGUMENT | An empty batch, an empty `message` (`{}`) on any event, or, on an event whose `event_type` is one of the four storage types (`omni.storage.created`, `omni.storage.deleted`, `omni.storage.dir_created`, `omni.storage.dir_deleted`), no `resource` or an empty `resource_id`. One such event refuses its whole batch, and nothing is published | Send at least one event; fix or drop the event, then resend |
| 422 / INVALID_ARGUMENT | An event breaks a limit or does not match the schema; the error names the field | Fix or drop the event, then resend. See [When a Request Breaks a Limit](#when-a-request-breaks-a-limit) |
| 413 / RESOURCE_EXHAUSTED | The request is too large | Don't resend it unchanged: split it into smaller batches or shrink its events. See [When a Request Breaks a Limit](#when-a-request-breaks-a-limit) |
| 500 / INTERNAL | Server error | Check service health, contact support |

### Events That Were Not Published

A request can succeed (`200 OK` on REST, `OK` on gRPC) while some or all of its events were not published. Each such event has `success: false` and a `failure_reason`. This happens when the service cannot hand the event to its message broker. While the service is shutting down, or when it cannot reach the broker at all, every event in the request fails; other failures affect only some events. The `failure_reason` takes one of these forms:

- `Failed to publish event: <detail>`
- `Failed to get channel for batch publish: <detail>`
- `Service is shutting down`

The text is meant for your logs. Its wording can change, so don't match on it: branch on `success` alone. Most of these failures are temporary, so retry the failed events with backoff, and resend only the events that failed, not the ones that succeeded. An event that still fails after a few attempts is unlikely to succeed later: log it rather than retrying it forever. A failed event may in rare cases have been published anyway, so a retry can deliver it twice; consumers should [process events idempotently](consuming-events.md#3-process-events-idempotently).

A request that is refused as a whole, such as an invalid event or a missing permission, gets an error status instead (see the table above), and none of its events is published.

### Retry Logic

Implement retry logic with exponential backoff for transient failures: `UNAVAILABLE` when the service cannot be reached, and a result with `success: false`. A retry after `UNAVAILABLE` or `success: false` can publish an event twice if the first attempt got through, so consumers should [process events idempotently](consuming-events.md#3-process-events-idempotently). Don't retry a request that breaks a limit, `RESOURCE_EXHAUSTED` included: resending it unchanged fails the same way.

```python
import time
from typing import Callable

import grpc

def publish_with_retry(
    publish_func: Callable,
    max_retries: int = 3,
    initial_delay: float = 1.0
) -> bool:
    """
    Retry publishing with exponential backoff.
    """
    delay = initial_delay
    
    for attempt in range(max_retries):
        try:
            response = publish_func()
            
            if response.result.success:
                return True
            # Not published (for example, the service is shutting down): retry.
            print(f"Publish failed: {response.result.failure_reason}")

        except grpc.RpcError as e:
            if e.code() != grpc.StatusCode.UNAVAILABLE:
                # Don't retry for other errors
                print(f"Non-retriable error: {e.code()}")
                return False
            print("Service unreachable")

        if attempt < max_retries - 1:
            print(f"Retrying in {delay}s...")
            time.sleep(delay)
            delay *= 2  # Exponential backoff

    print("Max retries exceeded")
    return False

# Usage
def publish():
    return stub.PublishEvent(request, metadata=metadata)

success = publish_with_retry(publish)
```

## Best Practices

### 1. Choose Appropriate Event Granularity

**Too granular**:
```python
# Publishing separate events for every field change
publish_event("user.email.changed", {...})
publish_event("user.name.changed", {...})
publish_event("user.phone.changed", {...})
```

**Better**:
```python
# Single event for the update with changed fields in message
publish_event("user.updated", {
    "user_id": "123",
    "changed_fields": ["email", "name", "phone"],
    "new_values": {...}
})
```

### 2. Include Timestamps Accurately

Use the actual time the event occurred, not when you're publishing it:

```python
# Good
occurred_at = user_created_timestamp

# Bad
occurred_at = datetime.utcnow()  # Time of publishing, not event occurrence
```

### 3. Use Resource IDs Consistently

Establish conventions for resource IDs across your organization:

```python
# Good - consistent path structure
"/users/{user_id}"
"/projects/{project_id}/files/{file_id}"
"/workspaces/{workspace_id}"

# Bad - inconsistent
"user-123"
"project_456/file789"
"/workspace:ws-001"
```

### 4. Batch When Possible

If publishing multiple events at once, use batch publishing:

```python
# Good - batch publish
events = [create_event(file) for file in uploaded_files]
batch_publish(events)

# Bad - individual publishes in a loop
for file in uploaded_files:
    publish_event(create_event(file))  # Slower
```

### 5. Handle Partial Batch Failures

When batch publishing, some events may succeed while others fail:

```python
response = stub.BatchPublishEvents(request, metadata=metadata)

failed_events = [
    result.event for result in response.results 
    if not result.success
]

if failed_events:
    log_failed_events(failed_events)
    # Retry only the failed events, after a backoff delay; the others
    # were published and must not be sent again.
    retry_publish(failed_events)
```

### 6. Keep Messages Reasonably Sized

Don't embed large payloads in events; a message over the [size limit](#message) is refused:

```python
# Bad - embedding large binary data
publish_event("image.processed", {
    "image_data": base64_encode(large_image)  # Don't do this!
})

# Good - reference the data
publish_event("image.processed", {
    "image_url": "https://storage.example.com/images/123.jpg",
    "thumbnail_url": "https://storage.example.com/thumbs/123.jpg",
    "size_bytes": 1024576
})
```

### 7. Document Your Events

Maintain documentation of your event types and message schemas:

```python
"""
Event Type: storage.file.created

Description: Published when a new file is uploaded to storage

Message Schema:
{
    "file_name": str,           # Name of the file
    "file_size": int,           # Size in bytes
    "mime_type": str,           # MIME type of the file
    "uploaded_by": str,         # Email of uploader
    "checksum": str,            # SHA-256 checksum (optional)
    "metadata": dict            # Additional metadata (optional)
}

Resource ID Format: /path/to/file
Example: /uploads/2024/10/document.pdf
"""
```

## Performance Considerations

- **Batch publishing**: Use for multiple events (faster than individual publishes)
- **Connection pooling**: Reuse gRPC channels/connections instead of creating new ones for each publish
- **Async publishing**: If your language/framework supports it, publish asynchronously
- **Message size**: Keep messages small; a message over the [65536-byte size limit](#message) is refused

## Next Steps

- Learn how to [Consume Events](consuming-events.md)
- Understand [Permissions & Authorization](permissions.md) for publishing
- Review the [API Reference](api-reference.md) for complete API details

