.. SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
.. SPDX-License-Identifier: Apache-2.0

Quickstart
==========

Choose where you want your first USD file to live. Each path includes prompts for your coding agent and checks you can repeat yourself.

Before you begin
----------------

Use Git to clone the `usd-content-workspace repository <https://github.com/NVIDIA-Omniverse/usd-content-workspace>`_. Open the clone in your coding agent and start a terminal at its root. The :doc:`repo layout <../overview/components>` maps each service to its code, contracts and tests.

Choose a path
-------------

.. list-table::
   :header-rows: 1
   :widths: 26 34 40

   * - Path
     - What you build
     - What you need
   * - :doc:`Build an Executable <local>`
     - One program for Discovery, Storage and Metadata on a workstation.
     - rustup, a C/C++ toolchain, pkg-config, OpenSSL development headers, protoc and an empty data directory. See :doc:`local checks <local>` for client tools.
   * - :doc:`Local Developer Deployment <dev-cluster>`
     - A Python filesystem adapter and static Discovery on one Kubernetes node.
     - Linux, uv, Docker, Helm 3 and :doc:`MicroK8s <developer/requirements>`. Use this path to try changes to your adapter.
   * - :doc:`Full Deployment <deploy>`
     - A modular Kubernetes deployment that you can connect to S3 or Azure Blob Storage.
     - A Linux AMD64 host, Docker with Buildx and rustup for the images. You also need a registry and a :doc:`private Kubernetes environment <full/requirements>`.

For a separate local test of Storage, Auto Discovery and Metadata, try the :doc:`optional kind lab <full/lab>` under Local Developer Deployment. It runs Kubernetes in Docker.

After a deployment is running, :doc:`connect your application <integrate>` to it: sign in, find Storage through Discovery, read and write a file, and receive change events.

To integrate another backend, :doc:`customize a service <customize>` and test it against the same contracts.

Optional prebuilt artifacts
---------------------------

For a Kubernetes deployment, you can use released images and charts from NGC. Follow the `artifact access instructions <../../skills/usd-content-workspace-expert/references/deploy-artifact-access.md>`_ and check the `released versions <../../skills/usd-content-workspace-expert/references/versions-released-inventory.md>`_. The checked-out source may include newer changes.

.. toctree::
   :hidden:
   :maxdepth: 2
   :titlesonly:

   local
   dev-cluster
   deploy
   integrate
