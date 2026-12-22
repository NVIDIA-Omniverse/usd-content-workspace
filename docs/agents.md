<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# AI coding agents

Open [AGENTS.md](../AGENTS.md) and the [workspace skills](../skills/README.md) from the same checkout. Give the agent a task, a target environment and the checks you expect it to run. Use the [optional kind lab](getting_started/full/lab.md#run-the-test-with-an-agent) for an isolated test or the [Full Deployment guide](getting_started/deploy.md#deploy-to-a-private-test-environment) for your Kubernetes cluster.

| Term | Meaning |
| --- | --- |
| Quickstart path | The route you choose on the [Quickstart](getting_started/quickstart.rst) page: [Build an Executable](getting_started/local.md), [Local Developer Deployment](getting_started/dev-cluster.md) or [Full Deployment](getting_started/deploy.md). |
| Discovery URL | The base URL a client uses to find every API of a deployment. The [Discovery API](getting_started/discovery.md) page describes the catalog it serves. |
| Storage API, adapter | The [Storage API](getting_started/implement.md) is the contract for reading, writing and versioning files. An adapter is your implementation of it for one backend. |
| Storage Navigator | The [web client](getting_started/full/navigator.md) for browsing, uploading and downloading assets. |
| Chart checks | The render-only Helm checks in [Check all charts without deploying](getting_started/full/build.md#check-all-charts-without-deploying). They do not contact Kubernetes. |
| Live Edit | The [Live Edit Service](getting_started/full/live-edit.md), built from the public ovlive source at the tag pinned in [Build the companion](getting_started/full/live-edit.md#build-the-companion). |

## Start with a read-only check

**Prompt**

```text
Read AGENTS.md and skills/usd-content-workspace-expert/SKILL.md in this
checkout. Record the source revision. Compare the available tools with
the Quickstart path I chose. For container work, identify the Docker host.
For a deployment, identify the cluster without printing secrets. Say which tests
I can run locally, which need external access and what would change.
Do not build or deploy during this check.
```

Expect the agent to report a source revision, tool versions, target and missing dependencies. If it cannot identify the target, stop before allowing writes. If it identifies the target, choose [Build an Executable](getting_started/local.md) for one process, [Local Developer Deployment](getting_started/dev-cluster.md) for a single-node adapter or [Full Deployment](getting_started/deploy.md) for your cluster.

## Deploy with an agent

Use this prompt after you complete [Build the service images](getting_started/full/build.md). Give the agent access to a dedicated test environment and authorized registry project. Supply paths to private files through your local environment.

**Prompt**

```text
Use the Full Deployment guide in this checkout. Deploy only into the
approved test cluster and registry project I supplied. Verify the context
and namespace before writing. Run the chart checks and show the intended
images, hosts and Secret names without their contents. Stop on unresolved
placeholders. Keep the initial services private until policies are active.
Run each documented check in order. Include Live Edit from the pinned public
source. Report failures, skipped cases and external prerequisites separately.
Do not weaken authentication, modify existing deployments or publish logs.
```

Expect a report that lists each documented check as passed, failed or skipped. If a check fails, have the agent stop and match the first error with [Troubleshooting](getting_started/full/troubleshooting.md): image errors such as `No space left on device` or `ImagePullBackOff` under [Build and load images](getting_started/full/troubleshooting.md#build-and-load-images), cluster errors such as `Forbidden` or `CrashLoopBackOff` under [Connect to Kubernetes](getting_started/full/troubleshooting.md#connect-to-kubernetes), and `401 Unauthorized`, `403 Forbidden` or `UNIMPLEMENTED` responses under [Check a request](getting_started/full/troubleshooting.md#check-a-request). Rerun the failed check after the fix and keep dependent checks blocked until it passes.

Review [Integration Tests](getting_started/full/integration-tests.md) results before granting access to other users. A passing isolated test leaves cloud and directory access unverified.

## What you can ask

| Task | Example request |
| --- | --- |
| Choose services | We store USD files in S3 and want previews when artists upload new versions. Which services do we need, and in what order? |
| [Build an Executable](getting_started/local.md) | Use the workspace expert’s local process deployment guide to build Discovery, Storage and Metadata into one executable from this clone. Verify that my files and metadata survive a restart. |
| Connect a client | I have a Discovery URL. How do I browse a folder in Navigator and read the same file from my application? |
| Troubleshoot a deployment | Storage is running, but the Discovery catalog is empty. What should I check in my Helm values and service annotations? |
| Build an adapter | How do I map our storage backend to the Storage API and test reads, writes and versioning? |

Include the service version, your environment and the result you expected. Remove secrets from any logs or configuration you share. Agents working in this repository explain the steps by default. Ask explicitly if you want an agent to build, run or deploy something.
