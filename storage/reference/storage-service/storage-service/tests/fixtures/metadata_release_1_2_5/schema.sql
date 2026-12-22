-- Tables of storage-service 1.2.5 after its migrations 0001 and 0002, from pg_dump --schema-only of the database
-- that the 1.2.5 image wrote rows.json into. The test runs it with the search path set to its own schema.
CREATE TABLE metadata (
    resource_uri_hash bytea NOT NULL,
    resource_uri text NOT NULL,
    metadata_key text NOT NULL,
    metadata_value bytea NOT NULL,
    etag text NOT NULL,
    namespace text DEFAULT 'default'::text NOT NULL
);
CREATE TABLE migrations (
    name text NOT NULL
);
ALTER TABLE ONLY metadata
    ADD CONSTRAINT metadata_unique_resource_namespace_key UNIQUE (resource_uri_hash, namespace, metadata_key);
ALTER TABLE ONLY migrations
    ADD CONSTRAINT migrations_pkey PRIMARY KEY (name);
INSERT INTO migrations (name) VALUES ('0001');
INSERT INTO migrations (name) VALUES ('0002');
