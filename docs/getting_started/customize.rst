.. SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
.. SPDX-License-Identifier: Apache-2.0

Customize
=========

Replace a reference service with an implementation that speaks the same API. Start with the contract your clients use, map its operations to your system, and validate the result with disposable data. This guide uses the contracts and test clients in the checked-out source snapshot; it does not assume all services share one release version.

Before You Begin
----------------

Clone the `public repository <https://github.com/NVIDIA-Omniverse/usd-content-workspace>`_ and record your source revision. Follow the selected page's toolchain and fixture requirements. Keep new implementation projects outside the imported component directories, which are replaced by upstream snapshots.

Use a private development endpoint, dedicated test identities, and a disposable store or directory. The reference services are modular: begin with Storage and Discovery, then add the APIs your workflow needs. A compatible implementation can replace the reference service without requiring its internal backend design.

Choose an Implementation
------------------------

Each page provides an agent exercise, the public contract, and concrete validation steps:

.. list-table:: Implementation Paths
   :header-rows: 1
   :widths: 20 40 40

   * - API
     - Implement When You Need To
     - Observable Result
   * - :doc:`Storage <implement>`
     - Connect a filesystem, object store, or other content backend.
     - A client reads the bytes and supported versions the adapter wrote.
   * - :doc:`Discovery <discovery>`
     - Advertise working service APIs and endpoints.
     - Capabilities conformance passes and a client calls the advertised service.
   * - :doc:`Permissions <permissions>`
     - Connect your policy engine.
     - An allowed action succeeds and a denied write leaves the object unchanged.
   * - :doc:`User Info <user-identity>`
     - Expose your directory's users and groups.
     - Stable IDs, filters, pagination, and direct memberships agree across transports.
   * - :doc:`Metadata <metadata>`
     - Store namespaced key/value metadata.
     - Batch results correlate correctly and failed conditional updates change nothing.
   * - :doc:`Notifications <notifications>`
     - Publish or deliver events through your infrastructure.
     - A matching subscriber receives the event; an unrelated prefix does not.
   * - :doc:`Thumbnails <thumbnails>`
     - Associate previews or connect a converter.
     - Association lifecycle works; generation is separately verified through readable output.

Verify Before Integration
-------------------------

Follow the selected page's build and test commands against your implementation. Record the command, API version, endpoints, fixture scope, and passed, failed, or skipped cases. A conformance pass covers the selected cases; it is not proof of every production behavior. Metadata has no standalone top-level conformance suite in this snapshot, and the Thumbnail suite does not wait for generation completion.

After API checks pass, :doc:`register the service with Discovery <discovery>` and exercise one real client workflow. Use the :doc:`local Kubernetes lab <full/lab>` for the reference Storage and Metadata round trip, or :doc:`Full Deployment <deploy>` for shared infrastructure. Resolve failures with the API page's recovery guidance and :doc:`deployment troubleshooting <full/troubleshooting>` before sharing the deployment.

.. toctree::
   :hidden:
   :maxdepth: 1
   :titlesonly:

   implement
   discovery
   permissions
   user-identity
   metadata
   notifications
   thumbnails
