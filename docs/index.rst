.. SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
.. SPDX-License-Identifier: Apache-2.0

NVIDIA usd-content-workspace
============================

**usd-content-workspace** lets your team access, organize, secure and manage shared USD content on the storage and infrastructure you already operate. Its modular APIs and reference services connect your storage to the people, applications and automated pipelines that use your content.

What you can do
---------------

* **Work with files on existing storage.** Use the :doc:`Storage Service <getting_started/full/storage>` to list, read, write and manage files and folders in S3 or Azure Blob Storage over REST or gRPC. Access earlier versions when the backend supports versioning.
* **Control access with users, groups and policies.** Authenticate users and check :doc:`permissions <getting_started/full/permissions>` when they access content. The :doc:`User Info Service <getting_started/full/userinfo>` uses Microsoft Graph to look up users and groups in Microsoft Entra ID. You can also integrate your own directory or policy engine.
* **Attach metadata to content.** Use the :doc:`Metadata API <getting_started/metadata>` to read and write key/value pairs, such as a scene's review status, across applications.
* **React to changes.** Publish and subscribe to :doc:`notifications <getting_started/full/notifications>` so a file update can refresh a content browser or start a processing job.
* **Show previews.** Generate :doc:`thumbnails <getting_started/full/thumbnails>` and associate them with assets so users can find a scene visually before opening it.
* **Discover available services.** Give clients one :doc:`Discovery URL <getting_started/full/discovery>` to find service endpoints and supported API versions.
* **Build compatible services.** Use the Protobuf and OpenAPI specifications, reference implementations and available conformance suites to :doc:`adapt services <getting_started/customize>` to your storage, identity and permissions systems.

In this repository
------------------

The `usd-content-workspace repository on GitHub <https://github.com/NVIDIA-Omniverse/usd-content-workspace>`_ groups code by capability. The :doc:`repo layout <overview/components>` shows where to find each API specification, reference implementation and available conformance tests. For example, the Storage Service translates API requests into operations on your bucket or container. You can use it as supplied, extend it or replace it with a compatible implementation.

Components
----------

.. raw:: html
   :file: images/omniverse-content-services.svg

Select a component to open its source. The green outline highlights this workspace. The faded components come from companion repositories. :download:`Download the SVG <images/omniverse-content-services.svg>`.

License
-------

NVIDIA-authored code is licensed under the `Apache License 2.0 <https://github.com/NVIDIA-Omniverse/usd-content-workspace/blob/main/LICENSE>`_. Third-party components retain their own licenses.

.. toctree::
   :hidden:
   :caption: Getting Started
   :maxdepth: 5
   :titlesonly:

   Overview <overview/content_services>
   Capabilities <getting_started/choosing_components>
   Repo layout <overview/components>
   Quickstart <getting_started/quickstart>
   Customize <getting_started/customize>

.. toctree::
   :hidden:
   :caption: AI Coding Agents

   agents

.. toctree::
   :hidden:
   :caption: Reference

   Service versions <overview/service_versions>
   Source and releases <overview/source_and_releases>
   Known issues <overview/known-issues>
   Upgrade from 0.x to 1.0 <overview/migration-1.0>
   Documentation index <README>
   Dependency licenses <licenses/third-party-dependencies>
