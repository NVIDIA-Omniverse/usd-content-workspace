#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Package the API definitions and rendered docs without implementation sources."""

import argparse
import os
from pathlib import Path, PurePosixPath
import re
import stat
import tempfile
import zipfile


DOCS = Path("docs/api/_build/docs/thumbnail-api/latest")
PROTO = Path("nvidia/omniverse/thumbnail/v1alpha/thumbnail_service.proto")
INPUTS = (
    (Path("thumbnail.openapi.yaml"), "openapi/thumbnail/v1alpha/thumbnail.openapi.yaml"),
    (Path("proto") / PROTO, f"protos/{PROTO.as_posix()}"),
    (Path("LICENSE.txt"), "LICENSE.txt"),
    (Path("docs/api/licenses/pydata-sphinx-theme.txt"), "licenses/pydata-sphinx-theme.txt"),
)


def checked_path(root: Path, relative: Path, *, directory: bool = False) -> Path:
    """Reject links at every component, including parents of an allowed input."""
    current = root
    for part in relative.parts:
        current /= part
        mode = current.lstat().st_mode
        if stat.S_ISLNK(mode):
            raise ValueError(f"Symlink input is not allowed: {current}")
        if current != root / relative and not stat.S_ISDIR(mode):
            raise ValueError(f"Input parent is not a directory: {current}")
    expected = stat.S_ISDIR if directory else stat.S_ISREG
    if not expected(mode):
        raise ValueError(f"Expected {'directory' if directory else 'file'}: {current}")
    return current


def archive_name(name: str) -> str:
    """Use portable, relative ZIP paths, including when extracted on Windows."""
    path = PurePosixPath(name)
    if path.is_absolute() or any(p in (".", "..") for p in path.parts) or "\\" in name or ":" in name:
        raise ValueError(f"Unsafe archive path: {name}")
    return name


def package_readme(version: str, commit: str) -> str:
    return f"""# Omniverse Storage Thumbnail API

API distribution version: `{version}`
Source commit: `{commit}`

This archive contains API definitions and rendered API documentation. It does
not contain the Thumbnail Service or worker implementation.

- Open `docs/index.html` with the adjacent assets to read the API documentation.
- Import `openapi/thumbnail/v1alpha/thumbnail.openapi.yaml` in an OpenAPI 3.1 tool.
- The Thumbnail protobuf definition is under `protos/{PROTO.as_posix()}`.
- `LICENSE.txt` contains the repository license.
- `licenses/pydata-sphinx-theme.txt` contains the BSD-3-Clause notice for the documentation theme.

## Protobuf compilation

Install a standard Protocol Buffers compiler (`protoc`) with its well-known type
definitions, including `google/protobuf/struct.proto`. From the extracted directory:

```sh
protoc --proto_path=protos --proto_path=/path/to/protobuf/include \\
  --include_imports --descriptor_set_out=thumbnail-api.pb \\
  {PROTO.as_posix()}
```

Replace `/path/to/protobuf/include` with your compiler installation's include
directory. No internal schema registry or service implementation is needed.

## Versions

The NGC resource and documentation use API distribution version `{version}`.
The protobuf wire namespace remains `v1alpha`. The committed OpenAPI definition
is copied unchanged: its `info.version` identifies the producing service version,
which is independent of the API distribution version.

Archive creation and staging upload do not indicate release approval. API
documentation/contract review and release checks remain separate requirements.
"""


def build_archive(source: Path, output: Path, version: str, commit: str) -> None:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.+-]*", version):
        raise ValueError("API version must be a nonempty version string")
    if not re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", commit):
        raise ValueError("Source commit must be a full Git commit ID")
    root = source.resolve(strict=True)
    if not root.is_dir():
        raise ValueError(f"Source is not a directory: {root}")
    docs = checked_path(root, DOCS, directory=True)
    checked_path(root, DOCS / "index.html")
    rendered_version = checked_path(root, DOCS / "VERSION").read_text().strip()
    if rendered_version != version:
        raise ValueError(f"Rendered VERSION {rendered_version!r} does not match API version {version!r}")

    entries = [(checked_path(root, path), name) for path, name in INPUTS]
    # os.walk's error callback prevents a partially unreadable tree being skipped.
    def walk_error(error: OSError) -> None:
        raise error

    for parent, directories, files in os.walk(docs, onerror=walk_error, followlinks=False):
        for name in sorted(directories):
            checked_path(root, (Path(parent) / name).relative_to(root), directory=True)
        for name in sorted(files):
            path = checked_path(root, (Path(parent) / name).relative_to(root))
            entries.append((path, archive_name(f"docs/{path.relative_to(docs).as_posix()}")))
    entries.sort(key=lambda entry: entry[1])

    output = output.absolute()
    if output.is_symlink():
        raise ValueError(f"Symlink output is not allowed: {output}")
    destination = output.resolve()
    if destination.is_relative_to(docs) or any(destination == path for path, _ in entries):
        raise ValueError("Archive output must be outside its inputs")

    # Replace the destination only after the complete ZIP passes its CRC check.
    # On failure a previous destination is preserved, never replaced by a partial ZIP.
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=output.parent, prefix=".thumbnail-api-", suffix=".zip", delete=False) as file:
            temporary = Path(file.name)
        with zipfile.ZipFile(temporary, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for path, name in entries:
                archive.write(path, name)
            archive.writestr("README.md", package_readme(version, commit))
        with zipfile.ZipFile(temporary) as archive:
            corrupt = archive.testzip()
            if corrupt is not None:
                raise ValueError(f"Archive verification failed: {corrupt}")
        os.replace(temporary, output)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=Path("."))
    parser.add_argument("--output", type=Path, default=Path("thumbnail-api.zip"))
    parser.add_argument("--version", required=True)
    parser.add_argument("--commit", required=True)
    args = parser.parse_args()
    try:
        build_archive(args.source, args.output, args.version, args.commit)
    except (OSError, ValueError, zipfile.BadZipFile) as error:
        parser.exit(1, f"API archive failed: {error}\n")
    print(f"Created {args.output} for API {args.version} at commit {args.commit}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
