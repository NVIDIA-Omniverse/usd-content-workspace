<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Build the Adapter Wheel

Build a wheel for the [Python filesystem example](../../../storage/api/filesystem_example/pyproject.toml) from the repository root. The generated Python bindings ship with this checkout. Use a clean copy so that `dist/` contains only the wheel you just built.

On this page, the **adapter** is that example: the `local-filesystem-service` program, which implements the Storage API (REST and gRPC) over a local directory. The later pages test it on one of three paths: the **MicroK8s path** (a single-node Kubernetes cluster), the **Docker-only test** or the **direct-process path** in [Optional: run directly on an isolated machine](#optional-run-directly-on-an-isolated-machine).

**Before you begin**

- Pass the [build tool checks](requirements.md#check-the-build-tools). This page needs Git, Bash and uv (the Python package and environment manager) with access to Python 3.12.
- Use a fresh checkout in which `storage/api/filesystem_example/dist/` does not exist yet.
- Run every block from the repository root.

**Prompt**

```text
Follow docs/getting_started/developer/get-started.md.
Build one wheel from this clone. Show the source revision, wheel path and
count. Stop before launching the service.
```

1. Record the source revision:

   ```bash
   # Run in a Bash terminal.
   git rev-parse HEAD
   ```

   Expect one 40-character commit ID. Keep it with the wheel and image IDs.

2. Build the wheel:

   ```bash
   # Run in a Bash terminal.
   (
     set -euo pipefail
     cd storage/api/filesystem_example
     # Package the adapter and generated bindings for the container.
     uv build --python 3.12 --wheel --out-dir dist
   )
   ```

   Expect exit status 0 and a final line that names the wheel, for the checked-in version `1.0.0b9`: `Successfully built dist/omniverse_filesystem_storage_service-1.0.0b9-py3-none-any.whl`.

3. Count the wheels in `dist/`:

   ```bash
   # Run in a Bash terminal.
   (
     set -euo pipefail
     shopt -s nullglob
     # The Dockerfile and the direct-process path both need exactly one wheel.
     wheels=(storage/api/filesystem_example/dist/*.whl)
     printf '%s\n' "${wheels[@]}"
     printf 'wheel count: %s\n' "${#wheels[@]}"
     [ "${#wheels[@]}" -eq 1 ]
   )
   ```

   Expect one path ending in `-py3-none-any.whl`, then `wheel count: 1`, and exit status 0.

| If this fails | Cause | Fix |
| --- | --- | --- |
| `uv` is not found, or Python 3.12 is unavailable | Build tools missing | Repeat the [build tool checks](requirements.md#check-the-build-tools). Do not continue with another Python version. |
| `uv build` exits non-zero | `uv build` prints the packaging error before it exits | Fix the reported problem in a fresh checkout and rebuild. Do not reuse a partly written `dist/`. |
| `wheel count:` is `0` or greater than `1` | No build, or stale wheels from an earlier build | Rebuild in a fresh checkout. The [Dockerfile](../../../storage/api/filesystem_example/Dockerfile) installs `dist/omniverse_filesystem_storage_service-*-py3-none-any.whl`, so a second wheel makes that selection ambiguous. |

Continue to [Containerize the Storage Adapter](containerize.md).

## Optional: run directly on an isolated machine

The adapter listens on all interfaces without authentication. Only run it directly on an isolated host with inbound traffic blocked on ports 18011 and 15051. Otherwise use the MicroK8s path and run the [file round trip](#write-and-read-a-file) after [forwarding the ports](deploy-the-stack.md).

**Before you begin**

- Complete [Build the Adapter Wheel](#build-the-adapter-wheel) with `wheel count: 1`.
- Check that nothing listens on ports 18011 and 15051, as in [Reserve client ports](requirements.md#reserve-client-ports). A second adapter can start on an occupied gRPC port without reporting an error, so check before you start.

1. Install the one wheel in a fresh, isolated environment. The block selects the wheel by its full path, never with a wildcard passed to the installer.

   ```bash
   # Run in a Bash terminal.
   (
     set -euo pipefail
     shopt -s nullglob
     cd storage/api/filesystem_example
     # Resolve the single built wheel; stop if it is missing or ambiguous.
     wheels=(dist/omniverse_filesystem_storage_service-*-py3-none-any.whl)
     [ "${#wheels[@]}" -eq 1 ] || { echo "expected exactly one wheel in dist/, found ${#wheels[@]}" >&2; exit 1; }
     uv venv --python 3.12 .venv
     uv pip install --python .venv/bin/python "${wheels[0]}"
   )
   ```

   Expect exit status 0. On `expected exactly one wheel in dist/`, repeat [Build the Adapter Wheel](#build-the-adapter-wheel) in a fresh checkout.

2. Start the adapter with a disposable data directory:

   ```bash
   # Run in a Bash terminal.
   (
     set -euo pipefail
     cd storage/api/filesystem_example
     # Keep test writes away from working assets.
     data_dir=$(mktemp -d)
     export REDIRECT_HOST=http://127.0.0.1 REDIRECT_PORT=18011
     .venv/bin/local-filesystem-service --http-port 18011 --grpc-port 15051 filesystem --static-dir "$data_dir"
   )
   ```

   Expect `gRPC Server launched on port 15051` and `Uvicorn running on http://0.0.0.0:18011 (Press CTRL+C to quit)` in the log. Leave the process running.

| Input | Type | Required value for this direct-process example |
| --- | --- | --- |
| `REDIRECT_HOST` | URL string | `http://127.0.0.1`, the client-accessible redirect host. The adapter default is `http://localhost`. |
| `REDIRECT_PORT` | Integer encoded as an environment string | `18011`, matching the REST listener. The adapter default is `8011`. |
| `--http-port` | Integer CLI argument | `18011`. The adapter default is `8011`. |
| `--grpc-port` | Integer CLI argument | `15051`; the container path instead maps client 15051 to pod/container 50051 (the adapter default). |
| `--static-dir` | Filesystem path | A new disposable directory from `mktemp -d`. |
| Resource URI | URI string | `file-storage://fileservice/hello.txt` for the file round trip. `file-storage://fileservice` is the adapter's default base URI. |

If the log shows `[Errno 98] error while attempting to bind on address ('0.0.0.0', 18011): address already in use`, the REST listener did not start, although the process keeps running. Stop it with Ctrl+C. Identify the owner of the port with the [port checks](requirements.md#reserve-client-ports). If you own that listener, stop it and start the adapter again; if you do not, choose other free ports and change every value in the table to match.

## Write and read a file

**Before you begin**, confirm the adapter that will receive the write. HTTP 200 alone does not identify the store.

| Path | Required check before the first write |
| --- | --- |
| MicroK8s path | The [strict catalog check](deploy-the-stack.md#verify-the-connection) prints `true` twice. |
| Docker-only test | The [image ID comparison](containerize.md#test-the-container-without-a-cluster) shows two identical IDs. |
| Direct-process path | Your process owns both listeners and the disposable directory. |

In a second terminal, check the adapter and then write five bytes to `file-storage://fileservice/hello.txt`. REST paths use a percent-encoded resource address.

1. List the adapter's capabilities. `GET /v1beta/capabilities/services` returns the Storage APIs the adapter implements, defined in the [capabilities OpenAPI specification](../../../storage/api/openapi/capabilities/v1beta/capabilities-api.yaml).

   ```bash
   # Run in a Bash terminal.
   curl -fsS http://127.0.0.1:18011/v1beta/capabilities/services
   ```

   Expect JSON whose `services` list includes `"service_name":"fileobject"` with `v1beta` among its `service_versions`.

2. Write five bytes and compare what reads back:

   ```bash
   # Run in a Bash terminal.
   (
     set -euo pipefail
     url='http://127.0.0.1:18011/v1beta/fileobject/by-address/file-storage%3A%2F%2Ffileservice%2Fhello.txt'
     curl -fsS -X PUT "$url?data_object_size=5&upload_preference=body" \
       -H 'Content-Type: application/octet-stream' --data-binary 'hello'
     # Compare actual bytes and discard only the temporary comparison file.
     expected=$(mktemp)
     trap 'rm -f "$expected"' EXIT
     printf 'hello' > "$expected"
     curl -fsS "$url" | cmp - "$expected"
     printf 'PASS five-byte file round trip\n'
   )
   ```

   Expect a JSON write result with `"data_object_size":5`, then `PASS five-byte file round trip` and exit status 0. A silent `cmp` verifies the exact five bytes.

The write uses these query parameters from the [FileObject v1beta OpenAPI specification](../../../storage/api/openapi/fileobject/v1beta/fileobject-api.yaml):

| Query parameter | Type | Required | Meaning |
| --- | --- | --- | --- |
| `data_object_size` | Integer (int64), 0 to 9007199254740991 | Yes | Size of the data object in bytes; `5` for `hello`. |
| `upload_preference` | String enum: `body`, `redirect`, `multipart` | No | How the service should accept the write. `body` sends the bytes in this request. |

On the direct-process path, stop the process with Ctrl+C before forwarding the same ports from MicroK8s.

| If you see | Cause | Fix |
| --- | --- | --- |
| `curl: (7) Failed to connect to 127.0.0.1 port 18011` | No REST listener on that port | Check the adapter log, or the port forward on the MicroK8s path. |
| `curl: (22) The requested URL returned error: 404` | Wrong path or resource address | Compare the URL with the [write step](#write-and-read-a-file), including the percent-encoding. |
| `differ: byte` from `cmp` | Different bytes came back | Recheck the selected endpoint and redirects before another write. |
