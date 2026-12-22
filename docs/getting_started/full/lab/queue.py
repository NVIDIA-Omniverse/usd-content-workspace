# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Start the broker only in the dedicated kind cluster."""

import secrets
from pathlib import Path

from prepare import create_secret, kubectl


def main():
    password = secrets.token_hex(24)
    create_secret("lab-broker", {
        "RABBITMQ_DEFAULT_USER": "lab",
        "RABBITMQ_DEFAULT_PASS": password,
    })
    create_secret("lab-events", {
        "rabbitmq_uri": f"amqp://lab:{password}@lab-broker.ucw-lab.svc.cluster.local:5672",
    })
    kubectl("create", "-f", str(Path(__file__).with_name("broker.yaml")))
    kubectl("wait", "--for=condition=Ready", "pod/lab-broker", "--timeout=3m")


if __name__ == "__main__":
    main()
