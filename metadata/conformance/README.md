# Metadata conformance

Back to the [usd-content-workspace README](../../README.md) · [Metadata](../README.md).

The current Metadata API snapshot publishes definitions only and does not include a conformance suite. The [Storage conformance suite](../../storage/api/conformance_tests/) covers legacy `nvidia.omniverse.storage.metadata.v1alpha`. It cannot certify `nvidia.omniverse.metadata.v1beta` or `v1beta2`. The [Storage Service](../../storage/reference/storage-service/storage-service/src/service/mod.rs) registers both top-level versions with a [configured metadata backend](../../storage/reference/storage-service/docs/helm/storage-metadata.rst). Use the [metadata round trip](../../docs/getting_started/metadata.md) as an integration check.
