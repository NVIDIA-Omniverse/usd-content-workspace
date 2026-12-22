<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

% Legacy anchors kept for existing links to this page.
(connect-to-a-deployment)=
(verify-discovery-and-read-a-file-with-curl)=
# Test with curl

After a [Local Developer Deployment](dev-cluster.md), use Bash, curl, jq and cmp to verify **static Discovery**, the [Helm chart that serves a fixed service catalog](developer/configure-discovery.md), and read back a USD (Universal Scene Description) scene from **Storage**, the adapter you deployed. The test scene is a 30-byte `.usda` file, the plain-text USD format. You can run this check without [Kit](developer/kit-testing.md) or [Storage Navigator](full/navigator.md).

% Legacy anchor kept for existing links; the Full Deployment test is on its own page.
(full-deployment)=
For a shared cluster, use the [Full Deployment curl test](full/test-with-curl.md). For the isolated kind lab, use its [Storage and Metadata verification script](full/lab.md#verify-the-data).

**Prompt**

```text
Follow docs/getting_started/connect.md for the MicroK8s filesystem adapter.
Show me the catalog URL, the expected Storage endpoint and what the test
will read or write. Stop on a mismatch. Run the checks and report the
endpoint, file address, byte comparison and any failure. Keep credentials
and private curl configuration out of the report.
```

## Local Developer Deployment

Before you begin:

- Complete steps 1-8 of the [Local Developer Deployment](dev-cluster.md#deployment-steps), ending with a passing [strict catalog check](developer/deploy-the-stack.md#verify-the-connection).
- Keep the [MicroK8s connections](developer/deploy-the-stack.md#verify-the-connection) running on `127.0.0.1:18080` (static Discovery), `127.0.0.1:18011` (REST) and `127.0.0.1:15051` (gRPC). MicroK8s is the single-node Kubernetes distribution that the [Storage deployment](developer/deploy-storage.md) runs on.
- Have Bash, curl, jq, `cmp`, `mktemp` and `wc` on the workstation, as listed in [Requirements](developer/requirements.md).
- Use only the disposable filesystem [adapter](developer/get-started.md), the `local-filesystem-service` program that implements the Storage API over a directory. Each run creates a new 30-byte scene on its persistent volume and prints the address for an optional Kit check.

The block accepts the catalog only if it has exactly this one entry, in the static catalog format (`schema-version` `1`). The [catalog field table](developer/deploy-the-stack.md#verify-the-connection) is the full schema:

| Catalog field | Type | Required value | Meaning |
| --- | --- | --- | --- |
| `schema-version` | Integer | `1` | Selects the static catalog format. |
| `services[].id` | String | `storage-service-01` | Identifier of the one catalog entry. |
| `services[].type` | String | `storage` | Marks the entry as a Storage service. |
| `services[].name` | String | `Filesystem example` | Name of the adapter entry. |
| `services[].rest` | URL string | `http://127.0.0.1:18011/` | REST base URL; the test sends its file requests here. |
| `services[].grpc` | URL string | `http://127.0.0.1:15051/` | gRPC address; checked but not called by this test. |

It then calls the [fileobject `v1beta` REST API](../../storage/api/openapi/fileobject/v1beta/fileobject-api.yaml) at `/v1beta/fileobject/by-address/{resource_address}`. A [resource address](implement.md#map-files-to-your-backend) is the URL of a file location; here it starts with `file-storage://fileservice`, the adapter's default base URI, and is percent-encoded as one path segment. It uses these query parameters:

| Parameter | Operation | Type | Required | Value here and meaning |
| --- | --- | --- | --- | --- |
| `data_object_size` | `PUT` (write) | Integer, 0 to 9007199254740991 | Yes | `30`, the upload size in bytes. |
| `upload_preference` | `PUT` (write) | String: `body`, `redirect` or `multipart` | No | `body` sends the bytes in the request body. |
| `fail_if_exists` | `PUT` (write) | Boolean | No | `true` rejects the write with HTTP `409` if a file already exists at the address. |
| `download_preference` | `GET` (read) | String: `redirect` or `body` | No | `body` returns the bytes in the response instead of a redirect; omit it to let the server decide. |

```bash
# Run in a Bash terminal.
(
  set -euo pipefail
  # Accept only the expected adapter before sending any file data.
  storage=$(curl -q -fsS http://127.0.0.1:18080/api/v1/services |
    jq -ser 'select(length == 1) | .[0] |
      select(."schema-version" == 1 and (.services | length) == 1) |
      .services[0] | select(.id == "storage-service-01" and .type == "storage"
        and .name == "Filesystem example" and .grpc == "http://127.0.0.1:15051/"
        and .rest == "http://127.0.0.1:18011/") | .rest')
  echo "PASS Discovery: $storage"

  # Create a unique file so repeating the test cannot replace an existing scene.
  stage=$(mktemp)
  trap 'rm -f "$stage"' EXIT
  printf '#usda 1.0\n\ndef Cube "Demo" {}\n' > "$stage"
  test "$(wc -c < "$stage")" -eq 30
  address="file-storage://fileservice/$(basename "$stage").usda"
  encoded=$(jq -rn --arg uri "$address" '$uri|@uri')
  url="${storage%/}/v1beta/fileobject/by-address/$encoded"
  curl -q -fsS -X PUT "$url?data_object_size=30&upload_preference=body&fail_if_exists=true" \
    -H 'Content-Type: application/octet-stream' --data-binary "@$stage" -o /dev/null
  curl -q -fsS "$url?download_preference=body" | cmp - "$stage"
  echo "PASS Storage: 30 bytes match at $address"
)
```

The test passed when the block exits with status 0 and prints two lines like these; the file name comes from `mktemp` and differs on each run:

```text
PASS Discovery: http://127.0.0.1:18011/
PASS Storage: 30 bytes match at file-storage://fileservice/tmp.Ab12Cd34Ef.usda
```

### If the test fails

| Symptom | Cause | Recovery |
| --- | --- | --- |
| curl prints `curl: (7) Failed to connect to 127.0.0.1 port 18080` and no `PASS Discovery` line appears. | The static Discovery port forward on `127.0.0.1:18080` is not running. | Restart the [port forwards](developer/deploy-the-stack.md#forward-the-ports-with-kubectl) and repeat the test. |
| The block prints nothing and exits with status `4`, the jq status for no matching result. | The catalog does not have exactly the one entry in the catalog table under [Local Developer Deployment](#local-developer-deployment). | Recheck the [static catalog](developer/configure-discovery.md) values and the forwarded ports. |
| `PASS Discovery` appears, then curl prints `curl: (7) Failed to connect to 127.0.0.1 port 18011` or `curl: (22) The requested URL returned error:` with a status code. | The Storage pod, its volume or the Storage port forward is not ready. | Check the [Storage pod and volume](developer/deploy-storage.md), then repeat the test. |
| curl prints `curl: (22) The requested URL returned error: 409` on the upload. | A file already exists at the address and `fail_if_exists=true` refused to replace it. | Repeat the test; each run picks a new file name. |
| `cmp` prints `- /tmp/tmp.… differ: byte` followed by a position, or `cmp: EOF on -`. | The downloaded bytes are not the uploaded scene. | Keep the address, then check the [Storage pod and volume](developer/deploy-storage.md) before repeating the test. |

Save the address. You can [record the result and pause](developer/wrapping-up.md) or follow [Testing in Kit](developer/kit-testing.md) to open the scene.
