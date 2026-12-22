# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Provision a temporary Valkey for the isolated kind lab only."""

import secrets
from pathlib import Path

from prepare import create_secret, kubectl


def main():
    password = secrets.token_hex(32)
    create_secret("live-edit-env", {
        "valkey-url": f"redis://:{password}@lab-valkey.ucw-lab.svc.cluster.local:6379",
        "valkey.conf": (
            f"requirepass {password}\nappendonly yes\n"
            "maxmemory-policy noeviction\ndir /data\n"
        ),
    })
    kubectl("create", "-f", str(Path(__file__).with_name("valkey.yaml")))
    kubectl("wait", "--for=condition=Ready", "pod/lab-valkey", "--timeout=3m")


if __name__ == "__main__":
    main()
