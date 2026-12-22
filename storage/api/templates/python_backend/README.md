# Python Backend Template

This directory contains a template for creating a new storage backend for the Omniverse Storage API Python service.

## Quick Start

1. **Copy this template** to `filesystem_example/src/local_filesystem_service/your_backend_name/`

2. **Rename files and classes** - Replace `MyStorage` with your storage system name

3. **Implement the methods** in `my_storage_provider.py` (see comments for guidance)

4. **Register CLI options** in `__init__.py`

5. **Add import** to `filesystem_example/src/local_filesystem_service/backends/__init__.py`:
   ```python
   from local_filesystem_service.your_backend_name import my_storage_provider
   ```

6. **Test it**:
   ```bash
   cd filesystem_example
   poetry install
   source .venv/bin/activate
   local-filesystem-service your_backend --help
   local-filesystem-service your_backend [options]
   ```

7. **Run conformance tests**:
   ```bash
   cd conformance_tests
   source .venv/bin/activate
   run-conformance-tests
   ```

## Files

- `__init__.py` - Package init and CLI registration
- `my_storage_provider.py` - Main implementation (THE FILE TO EDIT)

## Implementation Tips

### Start Simple
Implement basic methods first:
1. `base_uri`, `is_address_valid()`
2. `exists()`, `is_file()`, `is_dir()`
3. `stat()` - this is heavily tested
4. `read_from_address()`, `write_version()`
5. Then add the rest incrementally

### Resource Identity Design
Your resource identity should encode everything needed to retrieve a specific version:
- Storage-specific location info
- Version identifier

Make it a valid RFC 3986 URI with an opaque, base64url-encoded part (e.g. `my-storage-id://authority/<base64url>`) so clients don't try to parse it.

### URI Encoding
Resource addresses, resource identities, and folder addresses are RFC 3986 URIs:
- Parse them with a strict RFC 3986 parser (e.g. in `is_address_valid()`); `urllib.parse` is not strict
- Return only valid RFC 3986 URIs

### Error Handling
The conformance tests check specific error conditions. Make sure to:
- Return `NOT_FOUND`/404 for missing resources
- Return `PERMISSION_DENIED`/403 for access denied
- Return `INVALID_ARGUMENT`/400 for bad addresses
- Return appropriate errors for folder vs file operations

### Versioning
If your storage doesn't have native versioning:
- You can create a separate version store
- Or use a versioning scheme like `key.v1`, `key.v2`
- Or disable versioning (implement `enumerate_versions` to return single version)

## Licensing

NVIDIA distributes this template under the Apache License, Version 2.0 — the same
license as the rest of this project — so that you are free to copy it into your own
project.

Apache-2.0 requires that the copyright and license notices carried by the code you
received stay with the derivative work you distribute. So when you copy these files:

- **Keep** the existing `SPDX-FileCopyrightText` line and the Apache-2.0 notice that
  the template ships with.
- **Add** your own copyright line alongside it, for example:

  ```python
  # SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
  # SPDX-FileCopyrightText: Copyright (c) 2026 Your Organization. All rights reserved.
  # SPDX-License-Identifier: Apache-2.0
  ```

- If you keep your derivative under Apache-2.0, that is all you need to do.
- If you release your derivative under a different license, change the
  `SPDX-License-Identifier` **and** the license notice text below it together, so the
  two agree — changing only the SPDX identifier while leaving the Apache-2.0 notice in
  place leaves the file self-contradictory. Note that Apache-2.0 still requires you to
  retain the original NVIDIA notice and to state what you changed.

Once the scaffold code has been replaced wholesale with your own implementation, the
original notice no longer applies to what remains and may be dropped.
