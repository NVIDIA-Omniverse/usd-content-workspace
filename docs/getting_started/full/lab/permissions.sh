# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

# Exercise a narrowly scoped allow and the conformance suite's denials.
set -euo pipefail
: "${IMAGE_PREFIX:?Set the local image prefix}"
: "${TAG:?Set the workspace image tag}"
fixtures="$PWD/docs/getting_started/full/lab"
(
  cd permissions/reference/permission-service
  cargo build --locked -p permission-service-conformance-test
)
# A private checkout may not be readable by the service UID. Copy only
# these public policy fixtures and mount the copies, never real policies.
copies=$(mktemp -d "${LAB:-$HOME}/workspace-policy.XXXXXXXX")
id=
cleanup() {
  if [[ -n $id ]]; then docker stop "$id" >/dev/null || true; fi
  rm -f "$copies"/{policies,metadata}.yaml
  rmdir "$copies"
}
trap cleanup EXIT
install -m 0644 "$fixtures"/{policies,metadata}.yaml "$copies/"
id=$(docker run -d --rm -p 127.0.0.1::3000 -p 127.0.0.1::3010 \
  -v "$copies/policies.yaml:/etc/permission-config/policies.yaml:ro" \
  -v "$copies/metadata.yaml:/etc/permission-config/metadata.yaml:ro" \
  -e ENABLE_AUTH=false -e DATABASE_TYPE=config-file \
  -e INIT_POLICIES_FILE=/etc/permission-config/policies.yaml \
  -e INIT_METADATA_FILE=/etc/permission-config/metadata.yaml \
  "$IMAGE_PREFIX/permission-service:$TAG")
rest=$(docker port "$id" 3000/tcp)
grpc=$(docker port "$id" 3010/tcp)
[[ $rest == 127.0.0.1:* && $grpc == 127.0.0.1:* ]]
cd permissions/reference/permission-service
cargo run --locked -p permission-service-conformance-test -- \
  --rest-url "http://$rest" --grpc-url "http://$grpc" \
  --principal conformance-test-principal --action-name read \
  --action-service conformance-test --resource-id conformance-test-resource \
  --resource-type ConformanceTestResource
