# Storage API Introduction

The Storage API is designed to empower developers by providing a unified, flexible interface (gRPC and REST/OpenAPI specs) that seamlessly connects Omniverse, or other applications, to virtually any backend storage solution. You have the freedom to build storage integrations tailored to your infrastructure, leveraging the unique features and capabilities of your chosen storage systems. This is designed to be a service within a microservice architecture, but is also capable of being run on a local system.

Below we will go through some specific terminology and capabilities of the Storage APIs, so you can implement your own that best suits your needs.

## Understanding Resource Addressing and Identity

This user manual introduces the fundamental concepts of Resource Address and Resource Identity within the Storage API. These two concepts are crucial for understanding how data is located, accessed, and managed within the storage system. For their encoding, see section 4.

### 1\. Resource Address: Locating Data

A **Resource Address** is a URI, as defined by RFC 3986, that acts as a locator for objects within a storage system. Think of it like a traditional file path or URL that points to a specific location.

**Key characteristics and roles of a Resource Address:**

* **Storage Specific Semantics:** The format and meaning of a Resource Address can vary depending on the underlying storage backend. For example, it might look like an S3 bucket URL (e.g. `s3://bucket/path/to/file.ext`) or a custom database identifier (e.g. `my-custom-database://17A56A6F8734E`).  
* **Identifies Location:** Its primary role is to specify *where* a data object is and can be read from, or should be stored by a write operation. Specific storage systems might introduce query-based addresses which can be used to find a data object given a version identifier (e.g. `s3://bucket/path/to/file.ext?etag=a64be1231acd`) or query criteria (e.g. `my-custom-database://17A56A6F8734E?approval_status=prod`). Not all addresses might point to a writable location.  
* **Potentially Mutable Content:** The content at a given Resource Address is not considered immutable. A write operation to the same Resource Address can change the data associated with that address. This means that reading from the same address at different times might yield different data if modifications have occurred.  
* **Hierarchical Organization:** For storage systems that support a file-system-like structure, clients can construct new addresses from existing ones by resolving relative references as described in RFC 3986, Section 5. This enables navigation and referencing within hierarchical storage.  
* **Routable:** To allow the deployment of multiple storage services within the same application, it is recommended that a storage service be able to identify its own Resource Addresses. This enables a client working with multiple storage services to determine where to send a particular address.  
* **Role in API Functions:**  
  * **Enumerate:** Used to list the contents of a storage location (e.g., a folder or just a common prefix) by providing its Resource Address.  
  * **Stat:** Given a Resource Address, this function returns information about the data object currently stored at that location, including its Resource Identity.  
  * **ReadFromAddress:** This function allows you to read the binary data of the object currently located at a specific Resource Address. This is useful when the most up-to-date content at a given location is desired.  
  * **Write:** When you want to store new data, you provide a Resource Address to specify where the data should be written.   
  * **Delete:** Used to remove a data object from a specific Resource Address, including previous versions if the storage system is versioned.  
  * **Copy:** The destination of a copy operation is specified using a Resource Address.

### 2\. Resource Identity: Identifying Specific Data Object Instances

> **Deprecated.** Resource Identity is deprecated in the `v1alpha` and `v1beta` APIs and is not part of `v1beta2` or later versions. New clients and services should address data objects by **Resource Address** and validate them with an **ETag**, as described in the next section. The `v1alpha` and `v1beta` APIs keep working unchanged, so existing clients are not affected, but they should plan to move to `v1beta2`.

A **Resource Identity** is a URI, as defined by RFC 3986, that specifically identifies **a particular version or instance of a data object**. Unlike a Resource Address, which points to a location, a Resource Identity points to the exact content.

**Key characteristics and roles of a Resource Identity:**

* **Opaque and Storage Service Specific:** Beyond being an RFC 3986 URI, the format of a Resource Identity is not standardized; it is determined by the specific storage service implementation. Clients should treat it as opaque.  
* **Immutable Content Guarantee:** The most crucial guarantee of a Resource Identity is that it will always retrieve the *same content* every time the `Read` operation is called (provided the data is still available). It is directly linked to a specific version of data.  
* **Not a Unique Key:** While it identifies specific content, different Resource Identity values might, in some very rare cases, resolve to the same underlying object. Therefore, it should not be used as a globally unique key or for content-based hashing for equality comparison. It is suitable for use as a cache key as it should change infrequently for the same data.  
* **Durable:** Resource Identities are designed to be durable and survive the redeployment of storage services. Their lifetime is tied to the data they reference, not to the service itself.  
* **Shareable:** Resource Identities can be shared between different users, allowing them to access the same specific content, provided they have the necessary access permissions.  
* **Routable:** To allow deployment of multiple storage services within the same application, it is recommended to make sure a storage service can identify its own Resource Identifiers, so a client working with multiple storage services can determine where to send that identifier to.  
* **Role in API Functions:**  
  * **Stat:** Returns the Resource Identity of the data object currently located at a given Resource Address.  
  * **EnumerateVersions:** Returns a list of Resource Identities for all available versions of a data object at a specific Resource Address.  
  * **Write:** Upon successful completion of a write operation, the API returns a Resource Identity for the data that was just written. This allows clients to maintain a reference to the specific version of data they just stored.  
  * **Read:** Used to retrieve the binary data of a specific, immutable data object instance by providing its Resource Identity.  
  * **RestoreVersion:** Takes a Resource Identity to specify an old version of a data object that should be restored to become the current version at a given Resource Address.  
  * **Copy:** The source of a copy operation is specified using a Resource Identity, ensuring that a specific version of data is copied.

### 3\. Moving Forward: Resource Address + ETag (v1beta2)

The `v1beta2` FileObject, FileFolder and Versioning APIs replace Resource Identity with a **Resource Address** plus a strong **ETag**:

* **`resource_address`** is always the plain, unversioned address of the data object.
* **`etag`** is always present and is a strong entity-tag in RFC 9110 syntax (quotes included). It identifies the current content and is used to validate it; it is not a locator.
* **`versioned_resource_address`** is optional: it is present only where the backend supports versions, and unset on backends without versions, where `resource_address` already names the only instance. When present, it names one exact instance of the data object and can be passed to `Read` (and as the source of a `Copy`) to retrieve exactly those bytes for as long as that version is retained. The `v1beta` Versioning API reports the same address for each version in `VersionInfo.resource_address`, next to its Resource Identity, for reading that version with `ReadFromAddress`; it is empty on storage without versions as well.
* **Conditional operations:** `Read`, `Write` and `Delete` take `if_match_etag`; `Copy` and `Move` take `if_match_source_etag` and a destination precondition (`if_match_destination_etag` or `fail_if_exists`). These replace `previous_version`.
* **Address-based operations:** `Read`, `Copy` and `Move` take addresses directly. `Enumerate` returns `ResourceInfo` (address, metadata, etag) instead of `AddressInfo`.
* **REST:** routes follow `/<api>/{address}/<sub-operation>` with the address as one percent-encoded path segment. The ETag is reported in the `x-nvidia-omniverse-storage-etag` response header on Stat and Read, and in the `etag` field of the JSON `ResourceInfo` returned by other operations (Write, Copy, Move and the upload completions); it is sent back in the `if_match_*` query parameters. The standard `ETag` / `If-Match` headers are not used.

Migration summary:

| v1alpha / v1beta (deprecated) | v1beta2 |
| ----- | ----- |
| `resource_identity` | `resource_address` + `etag` (`versioned_resource_address` for an exact instance, where the backend has versions) |
| `Read` by identity | `Read` by (versioned) address |
| `ReadFromAddress` | `Read` |
| `previous_version` | `if_match_etag` (Write, Delete), `if_match_destination_etag` (Copy) |
| `Copy` by identity (v1alpha) | `Copy` by plain or versioned source address |
| `Move` by address, with optional `source_previous_version` / `destination_previous_version` checks (v1alpha) | `Move` by plain addresses only, with `if_match_source_etag` / `if_match_destination_etag` checks |

The v1alpha Metadata API is deprecated as well, in favour of the standalone metadata API; it is not carried into v1beta2.

### 4\. URI Encoding Requirements

Resource Addresses, Resource Identities, and Folder Addresses are URIs as defined by RFC 3986.

* Clients must encode these parameters per RFC 3986, and pass values received from a storage service back unchanged.  
* Servers must parse these parameters with a strict RFC 3986 parser, and must return them as valid RFC 3986 URIs.  
* If a server also accepts WHATWG URLs, which allow more lenient encoding, this is merely a coincidence that clients must not rely on.

Summary of Roles and Guarantees:

| Concept | Role | Key Guarantees | Used in API Functions |
| ----- | ----- | ----- | ----- |
| **Resource Address** | Locates data within the storage. Points to a mutable storage location. | RFC 3986 URI. Semantics are storage-specific. Content at the address can change over time. | Enumerate, Stat, ReadFromAddress, Write, Delete, Copy |
| **Resource Identity** | Identifies a specific, immutable instance of a data object. | RFC 3986 URI. Always retrieves the same content (if available). Durable and shareable. Opaque format. | Stat, EnumerateVersions, Read, Write (as return value), RestoreVersion, Copy (as source) |

By understanding these core concepts, users can effectively interact with the Storage API to manage and access their data.
