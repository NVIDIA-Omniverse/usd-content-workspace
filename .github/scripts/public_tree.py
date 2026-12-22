# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Prepare a Git tree for git archive. The caller still excludes private paths."""

import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile

KEY = r'(?:OMPE|OSEC)-[0-9]+'
ISSUE = re.compile(KEY, re.I)
COMMENTS = {
    "notifications/reference/event-consumer-service/tests/integration_tests/rabbitmq/test_update_durable_queue_bindings.py",
    "thumbnails/reference/thumbnail-service/crates/common/src/storage/association.rs",
}


def clean(path, text):
    if path.endswith("/CHANGELOG.md"):
        # Preserve public advisories, version numbers and change descriptions.
        text = re.sub(r"(?im)^- Merge branch '[^'\n]*" + KEY + r"[^'\n]*' into 'main'\n\n?", "", text)
        text = re.sub(r'\n  \(' + KEY + r'\)\.', '.', text)
        text = re.sub(r' \(' + KEY + r'(?:, ' + KEY + r')*\)', '', text)
        text = re.sub(r'\(' + KEY + r'(?:, |\n)(?=SAST-)', '(', text)
        text = re.sub(r' \[' + KEY + r'\](?=$)', '', text, flags=re.M)
        text = re.sub(r'\[' + KEY + r'\] ', '', text)
        text = re.sub(KEY + r'(?:(?:/|, )' + KEY + r')*:? ', '', text)
        text = re.sub(r' See NVBUG-[0-9]+$', '', text, flags=re.M)
    elif path in COMMENTS:
        # Exact prose only. Never strip arbitrary tokens from executable code.
        text = re.sub(r'(?m)^was changed for \(' + KEY + r'\)\. The incident:', 'was changed for. The incident:', text)
        text = re.sub(r'(?m)^    /// NVBug [0-9]+ / ' + KEY + r': regenerating a thumbnail',
                      '    /// Regenerating a thumbnail', text)
    if ISSUE.search(text):
        raise ValueError(f"Review unhandled tracker reference in {path}")
    return text


def main():
    with tempfile.TemporaryDirectory() as tmp:
        env = dict(os.environ, GIT_INDEX_FILE=str(Path(tmp) / "index"))

        def git(*args, data=None):
            return subprocess.check_output(["git", *args], input=data, env=env)

        def replace(path, data):
            mode = git("ls-files", "-s", "--", path).split()[0].decode()
            if mode not in ("100644", "100755"):
                raise ValueError(f"Expected a regular tracked file at {path}")
            oid = git("hash-object", "-w", "--stdin", data=data).decode().strip()
            git("update-index", "--cacheinfo", mode, oid, path)

        git("read-tree", "HEAD")
        manifest = json.loads(git("show", ":SOURCE_MANIFEST.json"))
        changed = []
        for component in manifest["components"]:
            for rel, digest in component["files"].items():
                path = component["destination"] + "/" + rel
                if not path.endswith("/CHANGELOG.md") and path not in COMMENTS:
                    continue
                original = git("show", ":" + path)
                output = clean(path, original.decode()).encode()
                if original == output:
                    continue
                if hashlib.sha256(original).hexdigest() != digest:
                    raise ValueError(f"Refresh import records before publishing {path}")
                replace(path, output)
                component["files"][rel] = hashlib.sha256(output).hexdigest()
                changed.append(path)
        if changed:
            replace("SOURCE_MANIFEST.json", (json.dumps(manifest, indent=2, ensure_ascii=False) + "\n").encode())
            inventory = git("show", ":SOURCE_VERSIONS.md").decode()
            inventory += "\n## Public export adjustments\n\nInternal issue identifiers were removed from the following files. The manifest records the exported checksums.\n\n"
            inventory += "".join(f"- `{path}`\n" for path in sorted(changed))
            replace("SOURCE_VERSIONS.md", inventory.encode())
        print(git("write-tree").decode().strip())


if __name__ == "__main__":
    main()
