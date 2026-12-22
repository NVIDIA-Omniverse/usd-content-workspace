<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Build an Executable

Build one Rust executable that runs **Discovery**, **Storage** and **Metadata** for a small team of developers and their agents working on one workstation. Clients use a single Discovery URL to find the APIs. File versions and metadata stay on local disk between restarts.

This is a project you create from the contracts and [Storage Core](../../storage/reference/storage-core/) in your clone. Start with the setup prompt, then use the four numbered prompts in order in the same conversation. Ask your agent to show the commands and run the checks. Repeat each check yourself before moving on.

![One local executable serves Discovery, Storage and Metadata on loopback and keeps file versions and metadata on disk.](../images/local-executable.svg)

| Term | Meaning on this page |
| --- | --- |
| Host | The single executable you build here. It is not the build host or Docker host of the container guides. |
| Discovery URL | The host's base URL, for example `http://127.0.0.1:18480`. Clients append a catalog path such as `/api/v2/services`. |
| Managed folder | A directory the host manages through the Storage API, not a folder you edit directly. The host keeps file content, versions and their manifest inside it. |
| Resource identity | The opaque `resource_identity` the Storage API returns for one version of a file. Each completed unconditional write creates a new version with its own identity. |
| Metadata APIs | `nvidia.omniverse.storage.metadata.v1alpha` (Storage-namespaced) and `nvidia.omniverse.metadata.v1beta` (top level) are two contracts over one metadata backend. The [Metadata API](metadata.md) page covers v1beta. |
| grpcurl | A command-line gRPC client. Step 3 uses it to call Metadata. |
| uv | The [uv](https://docs.astral.sh/uv/) Python package and project manager. The conformance suite runs with it. |

## Before you begin

Use a fresh development clone and a terminal at its root. Keep the unauthenticated host on `127.0.0.1`. For users on different machines, follow [Full Deployment](deploy.md) to configure identity, TLS and access policies.

| Input | What you need |
| --- | --- |
| Build environment | Git, rustup with Rust and Cargo, C/C++ compiler and linker, pkg-config, OpenSSL development headers and protoc. |
| Local state | A new writable state directory outside the checkout. Start with an empty managed folder inside it for disposable files. Retain the directory, database and connection IDs for restarts. |
| Listeners | Unused loopback ports for HTTP and gRPC. Check both listeners and Kubernetes host-port reservations as described in [Reserve client ports](developer/requirements.md#reserve-client-ports) using your chosen ports. |
| Checks | Bash, curl, jq, grpcurl, cmp and uv for the conformance suite. For the browser check, use npm and the Node.js version in [Navigator’s .nvmrc](../../examples/navigator-ui/.nvmrc). |

**Prompt**

```text
Check this clone against the prerequisites in docs/getting_started/local.md.
Show the revision, tools, versions, free ports and proposed empty state
directory. Explain how to fix missing requirements. Make no changes yet.
```

**Expected result.** You can identify the checkout, two free ports and a safe location for new data. If a folder contains working assets, select a new empty one. Resolve missing dependencies before building.

The agent gives you these shell variables as you go. Keep them in one terminal.

| Variable | Type | Set in | Meaning |
| --- | --- | --- | --- |
| `DISCOVERY_URL` | URL | [Step 1](#1-build-discovery) | Host base URL without a catalog path, for example `http://127.0.0.1:18480`. |
| `STORAGE_URL` | URL | [Step 2](#2-save-and-retrieve-file-versions) | Storage REST base URL without a version path. |
| `ADDRESS` | URI | [Step 2](#2-save-and-retrieve-file-versions) | Unencoded file URI, for example `file-storage://fileservice/scene.usda`. |
| `FIRST_ID` | String | [Step 2](#2-save-and-retrieve-file-versions) | Resource identity returned by the first write. |
| `METADATA_GRPC` | `host:port` | [Step 3](#3-add-metadata-and-test-a-restart) | Loopback Metadata gRPC listener. |
| `SECOND_ID` | String | [Step 3](#3-add-metadata-and-test-a-restart) | Resource identity returned by the second write. |

## What the running host should do

| Capability | How you can tell it works |
| --- | --- |
| Discovery | The v1 and v2 catalogs list only reachable services, with the correct schema and API versions. |
| Storage | Saving `scene.usda` twice gives you two distinct version identities. You can still read the original bytes. |
| Metadata | The file has a project name. Only the first version has a review status. Both survive a restart. |
| Client access | A client starts with the Discovery URL and finds the same scene you saved. |

## 1. Build Discovery

The [single-host guide](../../skills/usd-content-workspace-expert/references/deploy-local-process-single-host.md) supplies the design and contract details. Work outside component snapshots.

1. Send this prompt to your agent:

   ```text
   Read AGENTS.md and follow the single-host procedure in
   skills/usd-content-workspace-expert/references/deploy-local-process.md.
   Create one new Rust executable in workspace-host/ using this clone's
   contracts. Start with loopback Discovery. Build it, run it and show me
   both catalogs, the exact build and restart commands and the state path.
   Give me a shell export for DISCOVERY_URL that I can reuse in later steps.
   ```

   The agent reports the build and restart commands, the state path and an `export DISCOVERY_URL=` line.

2. Run the agent's `DISCOVERY_URL` export in your Bash terminal. For example, if your host owns HTTP port 18480, the base URL is `http://127.0.0.1:18480`. Use your actual port throughout. `echo "$DISCOVERY_URL"` prints the base URL without a path.

3. Check both catalogs:

   ```bash
   # Run in a Bash terminal.
   (
     set -euo pipefail
     # Compare the schema number with the requested catalog generation.
     for version in 1 2; do
       curl -fsS "${DISCOVERY_URL:?Set the host base URL}/api/v$version/services" |
         jq -se --argjson v "$version" 'length == 1 and (.[0] |
           ."schema-version" == $v and (.services | type == "array"))'
     done
   )
   ```

   **Expected result.** You see `true` twice. Inspect the advertised addresses with your agent.

| Symptom | Cause | Fix |
| --- | --- | --- |
| `curl: (7) Failed to connect to 127.0.0.1 port` followed by your port, ending in `Connection refused` | The host is not running or listens on another port. | Start the host with the agent's restart command and compare the port with `DISCOVERY_URL`. |
| `curl: (22) The requested URL returned error: 404` | The host does not serve that catalog path. | Serve both `/api/v1/services` and `/api/v2/services`. |
| `false` | The response has the wrong `schema-version` or no `services` array. | Compare the response with the catalog fields below. |

Resolve each symptom before adding Storage. The check reads these catalog fields. The [v2 catalog API](../../discovery/reference/discovery-service/operator/docs/api/docs/discovery-catalog-api.md) and [v1 response schema](../../discovery/reference/discovery-service/operator/docs/v1-response-schema.md) define the rest.

| Field | Type | Required | Meaning |
| --- | --- | --- | --- |
| `schema-version` | Integer | Yes | `1` at `/api/v1/services`, `2` at `/api/v2/services`. |
| `services` | Array | Yes | One entry per running service. A v1 entry has `id`, `name`, `type`, `rest` and `grpc`. A v2 entry has `name`, `capability_source` and optional `rest` and `grpc` transports. |
| `rest.url` (v2) | String | Yes, in a `rest` transport | Absolute REST base URL without a trailing `/`. |
| `rest.endpoints[].versions.<version>.path` (v2) | String | No | Path of one resource version, beginning with `/`. Clients append it to `rest.url`. |

The Auto Discovery operator used in the container guides serves the same v2 catalog at `/api/v2beta/services`, with `/api/v2/services` as an alias. This host serves `/api/v2/services`, the path [Navigator requests](../../examples/navigator-ui/src/services/discoveryService.ts).

## 2. Save and retrieve file versions

Choose the storage root before the first write. If you plan to test in Kit, choose a root your host advertises and Kit can resolve. For example, a host that advertises `file-storage://fileservice/` can use `file-storage://fileservice/scene.usda`. Kit treats a `file:///` address as a local path. Changing the URI after the writes can point to a different file. If you skip the Kit check, use the root the agent proposes.

1. Send this prompt in the same conversation:

   ```text
   Add managed filesystem Storage to the same executable. Serve the Storage
   Core REST and gRPC APIs, including the v1alpha endpoints Navigator uses.
   Save two different USD scenes at the same scene.usda address. Name the
   cubes Original and Revised. Show me the curl writes, version listing
   and reads, with the exact bytes and identities. Give me shell exports for
   STORAGE_URL, ADDRESS and FIRST_ID, using the first write's identity.
   ```

   The agent shows two write responses with different identities and the three exports.

2. Run the three exports in the same terminal. `STORAGE_URL` is the Storage REST base URL without a version path. `ADDRESS` is the file URI. `FIRST_ID` is the opaque `resource_identity` returned by the first write.

3. Check the versions and both reads against the [version listing](../../storage/api/openapi/versioning/v1beta/versioning-api.yaml) and [file reads](../../storage/api/openapi/fileobject/v1beta/fileobject-api.yaml) contracts:

   ```bash
   # Run in a Bash terminal.
   (
     set -euo pipefail
     # Encode each complete URI once so slashes stay inside one path segment.
     address=$(jq -rn --arg a "${ADDRESS:?Set the scene URI}" '$a|@uri')
     first=$(jq -rn --arg id "${FIRST_ID:?Set the first identity}" '$id|@uri')
     base="${STORAGE_URL:?Set the REST base URL}/v1beta"
     curl -fsS "$base/versioning/$address/versions" |
       jq -ser 'select(length == 1) | .[0].items[].resource_info.resource_identity'
     # Compare the current scene with the immutable first version.
     curl -fsS "$base/fileobject/by-address/$address?download_preference=body"
     curl -fsS "$base/fileobject/by-identity/$first?download_preference=body"
   )
   ```

   **Expected result.** On a fresh store you see two distinct identities, then `Revised` and `Original` in that order. Keep the original identity even if the server lists the newest version first.

| Symptom | Cause | Fix |
| --- | --- | --- |
| Only one identity is listed | The listing is paginated, or the second write failed. | Ask the agent for the next page and both write responses. |
| `curl: (22) The requested URL returned error: 404` | Wrong REST base URL, or the address was encoded twice or not at all. | Compare `STORAGE_URL` with the advertised REST URL and use the unencoded `ADDRESS` in the export. |
| The identity read returns `Revised` | `FIRST_ID` holds the second write's identity. | Export the identity from the first write response. |

## 3. Add metadata and test a restart

1. Send this prompt in the same conversation:

   ```text
   Back storage.metadata.v1alpha and metadata.v1beta with one embedded
   database. Set project=Demo on the file and review=ready on its first
   version. Write through one API and read through the other. Restart with
   the same state, repeat both file reads and confirm the second version
   has no review key. Show me the commands and outputs. Export METADATA_GRPC
   as the loopback host:port and SECOND_ID as the second write's identity.
   ```

   The agent shows the writes, the restart command and the two exports.

2. Run the `METADATA_GRPC` and `SECOND_ID` exports in the terminal that holds the exports from [step 2](#2-save-and-retrieve-file-versions).

3. From the clone root, run this [Metadata v1beta](metadata.md) check before the restart. It uses a resource address for the file and the contract's encoded identity for a specific version.

   ```bash
   # Run in a Bash terminal.
   (
     set -euo pipefail
     # Ask for one key at a time so a missing key is visible in the response.
     read_key() {
       jq -nc --argjson location "$1" --arg key "$2" \
         '{requests:[{resourceLocation:$location,userMetadataKey:$key}]}' |
         grpcurl -plaintext -max-time 10 -import-path metadata/api/proto \
           -proto nvidia/omniverse/metadata/v1beta/metadata.proto -d @ \
           "${METADATA_GRPC:?Set host:port}" nvidia.omniverse.metadata.v1beta.MetadataService/GetMetadataBatch |
         jq -se '[.[].results[]] | select(length == 1) |
           .[0] | .success.value // .error.code'
     }
     read_key "$(jq -nc --arg a "${ADDRESS:?}" '{resourceAddress:$a}')" project
     for id in "${FIRST_ID:?}" "${SECOND_ID:?}"; do
       read_key "$(jq -nc --arg i "$id" '{resourceIdentity:{encodedIdentity:$i}}')" review
     done
   )
   ```

   **Expected result.** The check prints `"Demo"`, `"ready"` and `"CODE_NOT_FOUND"` in order. The last result applies only to the second version's missing key.

4. Restart the host with the agent's restart command and the same state directory.

5. Run the same check again. **Expected result.** It prints the same three values.

| Symptom | Cause | Fix |
| --- | --- | --- |
| The values change after the restart | The host opened another database path, namespace or connection ID. | Compare the state path with the one the agent reported in step 1 and keep identities stable. |
| `UNIMPLEMENTED` | The host does not register `nvidia.omniverse.metadata.v1beta.MetadataService`. | Compare the registered service with the [Protobuf definition](../../metadata/api/proto/nvidia/omniverse/metadata/v1beta/metadata.proto). |
| grpcurl exits with an error before printing any value | `METADATA_GRPC` names the wrong port, or the host stopped. | Compare it with the gRPC listener the agent reported, and check that the host is running. |

## 4. Verify the build with a client

1. Send this prompt in the same conversation:

   ```text
   Run the Storage conformance suite on a separate disposable store. Then
   return to our saved scene. Help me connect Navigator or Kit using only
   the Discovery base URL. Show the commands, expected scene and actual
   result. Report passed, failed, skipped and unverified checks separately.
   Include the executable, state directory, logs and restart command.
   ```

   The agent reports the suite results and the client steps.

2. Repeat the [Storage suite run](implement.md#run-the-suite-against-your-adapter) yourself against the disposable store, with your host's actual addresses. **Expected result.** The runner reports each case as passed, failed or skipped.

3. For each failed case, look up its error in [Diagnose a Failed Check](implement.md#diagnose-a-failed-check), fix the host, then rerun the failed case and the complete suite. Record a skipped case as unverified for that capability.

4. Work through the [validation checklist](../../skills/usd-content-workspace-expert/references/deploy-local-process-validate.md). **Expected result.** Every item passes or is recorded as unverified.

5. Connect a client with [Build Storage Navigator locally](#build-storage-navigator-locally), [Open the same scene in Kit](#open-the-same-scene-in-kit) or both.

### Build Storage Navigator locally

Use [Navigator](../../examples/navigator-ui/README.md) in a fresh clone. Before you begin, keep the host running, install npm and select the Node.js version in `examples/navigator-ui/.nvmrc` (currently `v22.23.3`). Allow the exact browser origin `http://127.0.0.1:14173` on your local Discovery and Storage APIs. If that port is taken, use another unused port and update the allowed origin to match.

The block writes `public/config.json` with these feature flags, defined in the [Navigator README](../../examples/navigator-ui/README.md) and [configuration schema](../../examples/navigator-ui/src/services/appConfigService.ts):

| Field | Type | Default | Meaning |
| --- | --- | --- | --- |
| `features.archiveService` | Boolean | `true` | `true` downloads through the Archive service, a separate download service this host does not serve. `false` uses browser downloads. |
| `features.usdSearch` | Boolean | `true` | `false` hides the USD Search controls and skips its discovery and search requests. This host does not serve USD Search. |

1. From the clone root, build and serve Navigator:

   ```bash
   # Run in a Bash terminal.
   (
     set -euo pipefail
     cd examples/navigator-ui
     # Use the same Node.js version for the app and its client tests.
     test "$(node --version)" = "$(cat .nvmrc)"
     # Keep existing settings intact. This host serves neither Archive nor Search.
     test ! -e public/config.json
     jq '.features.archiveService = false | .features.usdSearch = false' \
       config.example.json > public/config.json
     # Install the locked dependencies and serve the compiled app on loopback.
     npm ci --no-audit --no-fund
     npm run build
     test -s dist/index.html
     npm run preview -- --host 127.0.0.1 --port 14173 --strictPort
   )
   ```

   **Expected result.** `npm run preview` prints a local preview URL. Leave the preview running until the test finishes.

2. Open [Storage Navigator](http://127.0.0.1:14173) on the workstation.
3. Choose **Add Connection**.
4. Enter your `DISCOVERY_URL` in **Discovery Hostname**.
5. Choose **Connect**.
6. Open the folder that contains your scene.
7. Right-click `scene.usda` and choose **Download**. Select a destination folder if prompted.
8. Compare the downloaded file with the agent's second upload using `cmp`. **Expected result.** `cmp` prints nothing and exits with status 0.
9. Press Ctrl+C in the preview terminal to stop it.

| Symptom | Cause | Fix |
| --- | --- | --- |
| The block exits right after the `node --version` check, with no message | Your Node.js version differs from `.nvmrc`. | Select `v22.23.3` with your Node.js version manager and rerun the block. |
| The block exits at `test ! -e public/config.json`, with no message | `public/config.json` already exists. | Review its feature flags against the table above. Then run only the `npm ci`, `npm run build` and `npm run preview` commands. |
| `Port 14173 is already in use` | Another process owns the preview port. | Choose another free port, pass it to `--port` and update the allowed origin. |
| `This deployment does not have any Storage API available for Navigator.` | The catalog advertises no Storage API that the [Navigator API registry](../../examples/navigator-ui/src/hooks/useServiceApi.ts) accepts. | For v2 Discovery, advertise working `v1alpha` REST paths for `filefolder`, `fileobject`, `versioning` and `capabilities`. For v1 Discovery, advertise a service of type `storage`; Navigator appends `/v1alpha` to its `rest` URL. Check browser origin errors separately. |
| Navigator connects but shows `Folder not found` | The [top-level addresses](../../examples/navigator-ui/src/services/storage/capabilitiesService.ts) request uses the wrong version path. Navigator appends `capabilities/top-level-addresses` to the version path. | If the host serves `/v1alpha/capabilities/top-level-addresses`, set `versions.v1alpha.path` to `/v1alpha` for all four Storage endpoints. If it serves another prefix, set `path` to that prefix. |
| A request contains `capabilities/capabilities` or `metadata/metadata/query` | The catalog `path` already includes the operation prefix. | Remove the operation name from that endpoint's `path`. |

### Open the same scene in Kit

Before you begin, get a Storage-enabled application built with Kit 110.4 or later, the minimum in [Requirements](developer/requirements.md). Get the SDK from NGC for [Linux](https://catalog.ngc.nvidia.com/orgs/nvidia/teams/omniverse/resources/kit-sdk-linux) or [Windows](https://catalog.ngc.nvidia.com/orgs/nvidia/teams/omniverse/resources/kit-sdk-windows). The screenshots are in [Kit’s illustrated connection instructions](https://docs.omniverse.nvidia.com/ovstorage/ovstorage-guide/1.3.0/dev-journey/local-deployment/kit-testing.html#route-a-kit-110-2-and-later). That guide's Route A covers Kit 110.2 and later, so it applies to the Kit 110.4 or later application required here. Its Route B is for Kit 109 through 110.1 and does not apply.

1. Open the **Content Browser** in Kit. It lists **Omniverse Storage**.
2. Expand **Omniverse Storage**. The **Add Omniverse Storage** entry appears under it.
3. Select **Add Omniverse Storage**. A dialog opens with an address field.
4. Enter the value of `DISCOVERY_URL` from [step 1](#1-build-discovery). Use the base URL, such as `http://127.0.0.1:18480`, without a catalog path.
5. Select **Add**. The new connection appears under **Omniverse Storage**.
6. Choose **File > Open**. A file dialog opens.
7. Paste the unencoded value of `ADDRESS` and open it. **Expected result.** You see the `Revised` cube.

| Symptom | Cause | Fix |
| --- | --- | --- |
| The Content Browser has no **Omniverse Storage** entry | The application is not Storage-enabled, or it is older than Kit 110.4. | Use a Storage-enabled Kit 110.4 or later application. |
| The connection is not added | The host stopped, or `DISCOVERY_URL` includes a catalog path. | Confirm that the executable is running and repeat the [catalog checks](#1-build-discovery). |
| The connection is added but the scene is missing | Wrong file address or advertised Storage endpoints | Compare `ADDRESS` with [step 2](#2-save-and-retrieve-file-versions) and the endpoints in the v2 catalog. |
| The cube looks like a dot | The viewport is not framed on it. | Select `Revised` in the **Stage** panel and frame the selection in the viewport. |

Record each client you could not run as unverified.
