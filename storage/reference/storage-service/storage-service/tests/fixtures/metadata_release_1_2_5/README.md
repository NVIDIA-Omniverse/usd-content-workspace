# Metadata rows of storage-service 1.2.5

- Image: `storage-service:1.2.5`, digest `sha256:e922288d51087aefef0f4813166ccc20319a7ac4be3f0feefce8538cb020b146`.
- Source: commit `05ea4fb7f9f70148bf54fdc17413ff3383bfc339` (tag `1.2.5`).
- Note: revision label is unknown; identified by the image digest and the storage-core 0.11.0-rel125.1 pin.

## How the rows were produced

The released 1.2.5 image ran against an empty PostgreSQL 16 database, with one anonymous S3 endpoint, `https://s3.us-west-2.amazonaws.com/sapi-fixture`, whose `metadata_backend` is `default`, and with its default URL normalizer. Metadata writes do not contact the endpoint. Each case sent one write with its own metadata key through the API of the case (`api`): v1beta `UpdateMetadataBatch` over gRPC or REST, v1alpha `UpdateMetadataBatch` over gRPC, or v1alpha `UpdateMetadata` over gRPC. Nothing was inserted by hand.

- `rows.json`: `stored` lists the request of each case and the row that 1.2.5 stored for it, with the metadata value as hex of its protobuf encoding and the resource URI hash as hex; `rejected` lists the requests that 1.2.5 rejected and its error. Rows marked `etag_decoded_by_release` have a resource etag with `%26` or `%3D`, which 1.2.5 stored decoded, so that its key does not read back as the etag; 1.2.6 keeps them encoded and does not read these rows. Rows marked `plus_decoded_by_release` have a resource etag with a literal `+`, which 1.2.5 stored as `%20`; 1.2.6 treats `+` as any other character, stores it as `%2B`, and does not read these rows.
- `schema.sql`: the tables after the 1.2.5 migrations 0001 and 0002, from `pg_dump --schema-only`.
