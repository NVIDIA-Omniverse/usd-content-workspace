Migration guide
===============

This guide describes the configuration changes required when upgrading between chart versions.

Unreleased
----------

With a PostgreSQL metadata backend, the bootstrap init container creates the ``metadata_v2``, ``metadata_state`` and ``metadata_scan`` tables and a trigger on the ``metadata`` table, and copies no data, without blocking the reads of the replicas of the earlier release, which keep serving during the rollout. Metadata is kept by resource location, so that a resource address, the content at a resource address and a folder address keep values of their own, while every write also writes the ``metadata`` row that release 1.2.5 reads, so that a rollback to 1.2.5 remains possible. A versioned resource address, ``<address>?version-id=<id>`` or ``<address>?etag=<etag>``, keeps metadata of its own: it no longer reads the metadata of the plain resource address, of a resource identity, or of another version with the same etag. A v1alpha or v1beta resource address that ends in a slash is a resource address rather than the folder address of its path, and reads the metadata of that folder address only until it is written itself. The ``config.metadata.<id>.postgres.legacyKeyWritesEnabled``, ``legacyKeyResolutionEnabled`` and ``indexBuildLockTimeout`` values of 1.2.6 pre-releases are gone and ignored. See :ref:`postgres-database-migrations`. Per-version metadata held by Azure Cosmos DB or Amazon DynamoDB metadata backends for versioned storage is not migrated.

``created_timestamp`` is now recorded only when ``config.resourceAttribution.enabled`` is ``true``. The setting defaults to ``false``, so a deployment that does not set it stops recording ``created_timestamp`` for the resources it creates. Setting it also records ``created_by``, ``modified_by`` and ``modified_timestamp`` in the ``system`` metadata namespace, see :ref:`metadata-resource-attribution`. A resource created while the setting is off has no ``created_timestamp``, so the first write to it after the setting is enabled is recorded as its creation, with the caller of that write as ``created_by``.

1.2.1+
------

The ``serviceIdentity.clientCredentials`` configuration has been deprecated. To inject service identity access tokens into the pod, configure the :doc:`access token file credentials <storage-credentials>` provisioner sidecar instead.

The ``enablePermissions`` endpoint setting has been renamed to ``permissionsEnabled``. Update the parameter name for both S3 and Azure Blob storage backends:

``config.storage.s3.endpoints.<name>.enablePermissions``
  :Replacement: ``config.storage.s3.endpoints.<name>.permissionsEnabled``

``config.storage.azureBlob.endpoints.<name>.enablePermissions``
  :Replacement: ``config.storage.azureBlob.endpoints.<name>.permissionsEnabled``

1.2.0+
------

The legacy flat AWS credential parameters are no longer supported. For S3 storage endpoints, use the following replacements in the :doc:`credentials <storage-backend>` object:

``config.storage.s3.endpoints.<name>.accessKeyId``
  :Replacement: ``config.storage.s3.endpoints.<name>.credentials.accessKey.accessKeyId``

``config.storage.s3.endpoints.<name>.secretAccessKey``
  :Replacement: ``config.storage.s3.endpoints.<name>.credentials.accessKey.secretAccessKey``

``config.storage.s3.endpoints.<name>.sessionToken``
  :Replacement: ``config.storage.s3.endpoints.<name>.credentials.accessKey.sessionToken``

``config.storage.s3.endpoints.<name>.assumedRoleArn``
  :Replacement: ``config.storage.s3.endpoints.<name>.credentials.assumeRole.roleArn``

``config.storage.s3.endpoints.<name>.assumedRoleSessionName``
  :Replacement: ``config.storage.s3.endpoints.<name>.credentials.assumeRole.sessionName``

``config.storage.s3.endpoints.<name>.assumedRoleSessionLength``
  :Replacement: ``config.storage.s3.endpoints.<name>.credentials.assumeRole.sessionLength``

``config.storage.s3.endpoints.<name>.externalId``
  :Replacement: ``config.storage.s3.endpoints.<name>.credentials.assumeRole.externalId``
