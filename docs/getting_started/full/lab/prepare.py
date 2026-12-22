# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Initialize disposable, single-node kind storage for the developer guide."""

import json
import secrets
import subprocess
from pathlib import Path

NAMESPACE = "ucw-lab"
KUBECTL = ["kubectl", "--context", "kind-ucw-lab"]


def kubectl(*args, data=None):
    subprocess.run([*KUBECTL, "-n", NAMESPACE, *args], input=data, text=True, check=True)


def create_secret(name, fields):
    # Send generated material on stdin. Never log it or write it to the checkout.
    manifest = {"apiVersion": "v1", "kind": "Secret", "metadata": {"name": name},
                "stringData": fields}
    kubectl("create", "-f", "-", data=json.dumps(manifest))


def main():
    # Refuse to reuse any existing namespace, data or credentials.
    subprocess.run([*KUBECTL, "create", "namespace", NAMESPACE], check=True)
    access = secrets.token_hex(10)
    secret = secrets.token_hex(24)
    create_secret("lab-client", {"LAB_ACCESS_ID": access, "LAB_SECRET_KEY": secret,
                                 "LAB_DB_PASSWORD": secrets.token_hex(24)})
    kubectl("create", "-f", str(Path(__file__).with_name("backends.yaml")))
    kubectl("rollout", "status", "deployment/lab-store", "--timeout=5m")
    kubectl("rollout", "status", "deployment/lab-mock", "--timeout=5m")
    kubectl("wait", "--for=condition=complete", "job/init-mock-bucket", "--timeout=3m")


if __name__ == "__main__":
    main()
