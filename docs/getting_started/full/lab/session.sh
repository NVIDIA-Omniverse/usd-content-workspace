# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

# Exercise the public test identity only against a layer from this kind lab.
set -euo pipefail
: "${KUBECONFIG:?Set the dedicated lab kubeconfig}" "${OVLIVE_DIR:?Set the ovlive clone path}"
: "${CONFORMANCE_IMAGE:?Build the ovlive conformance image}" "${BASE_LAYER:?Use the lab Storage address}"
[[ $(kubectl config current-context) == kind-ucw-lab ]] || { echo "Expected kind-ucw-lab" >&2; exit 1; }
[[ $BASE_LAYER =~ ^http://lab-mock[.]ucw-lab[.]svc[.]cluster[.]local/scenes/[a-zA-Z0-9._-]+[.]usda$ ]] ||
  { echo "Expected a .usda address from the lab verifier" >&2; exit 1; }
k=(kubectl --context kind-ucw-lab -n ucw-lab)
"${k[@]}" rollout status deployment/live-edit-service --timeout=60s
"${k[@]}" rollout status deployment/lab-mock --timeout=60s
kind load docker-image "$CONFORMANCE_IMAGE" --name ucw-lab
name="lab-session-$(date +%s)-$$"
"${k[@]}" create configmap "$name" --from-file="fixture.jwt=$OVLIVE_DIR/service/conformance_tests/local-test-token.jwt"
jq -n --arg name "$name" --arg image "$CONFORMANCE_IMAGE" --arg layer "$BASE_LAYER" '{
  apiVersion: "v1", kind: "Pod", metadata: {name: $name},
  spec: {
    automountServiceAccountToken: false, restartPolicy: "Never", activeDeadlineSeconds: 300,
    containers: [{
      name: "verify", image: $image, imagePullPolicy: "Never", args: ["--profile", "deployment"],
      env: [
        {name: "CONFORMANCE_GRPC_ENDPOINT", value: "http://live-edit-service:50001"},
        {name: "CONFORMANCE_BASE_PATH", value: $layer},
        {name: "CONFORMANCE_AUTH_TOKEN_FILE", value: "/test/fixture.jwt"}
      ],
      volumeMounts: [{name: "fixture", mountPath: "/test", readOnly: true}]
    }],
    volumes: [{name: "fixture", configMap: {name: $name}}]
  }
}' | "${k[@]}" create -f -
for _ in {1..165}; do
  phase=$("${k[@]}" get pod "$name" -o jsonpath='{.status.phase}')
  case "$phase" in
    Succeeded|Failed) break ;;
  esac
  sleep 2
done
"${k[@]}" logs "$name"
[[ $phase == Succeeded ]] || { echo "Check pod $name ($phase)" >&2; exit 1; }
echo "PASS Live Edit v1alpha: deployment suite on $BASE_LAYER"
