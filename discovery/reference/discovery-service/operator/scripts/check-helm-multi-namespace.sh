#!/usr/bin/env bash
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
#
# Renders the chart for two releases and fails if both would create the same
# RBAC object (same kind, namespace and name), which makes the second install
# fail. Covers the same release name in two namespaces, two releases watching
# one shared namespace, and release/namespace pairs whose joined names could
# be confused, in both the default and rbac.clusterWide=true modes. Also
# renders single releases and fails unless KUBE_NAMESPACE and the RBAC objects
# match the normalized watched namespaces, and rbac.create=false renders none.
set -euo pipefail

chart="${1:-helm/auto-discovery-service}"

# Prints "Kind namespace/name" for each Role, RoleBinding, ClusterRole and
# ClusterRoleBinding rendered for release $1 in namespace $2; extra arguments
# go to helm template. Cluster-scoped objects print an empty namespace.
rbac_identities() {
  local rendered
  rendered=$(helm template "$1" "$chart" --namespace "$2" "${@:3}") || return
  awk '
    function flush() {
      if (kind ~ /^(Cluster)?Role(Binding)?$/) print kind " " ns "/" name
      kind = ""; name = ""; ns = ""; meta = 0
    }
    /^---/                { flush(); next }
    /^kind:/              { kind = $2; next }
    /^metadata:/          { meta = 1; next }
    /^[^ #]/              { meta = 0; next }
    meta && /^  name:/      { name = $2 }
    meta && /^  namespace:/ { ns = $2 }
    END { flush() }
  ' <<<"$rendered"
}

status=0

# check DESCRIPTION RELEASE_A NAMESPACE_A RELEASE_B NAMESPACE_B [helm args...]
check() {
  local desc="$1" first second dupes
  # Assign separately so a failed render fails the check rather than being
  # masked by the other one.
  if ! first=$(rbac_identities "$2" "$3" "${@:6}") ||
    ! second=$(rbac_identities "$4" "$5" "${@:6}"); then
    echo "FAIL ($desc): helm template failed" >&2
    status=1
    return
  fi
  if [[ -z "$first" || -z "$second" ]]; then
    echo "FAIL ($desc): a render produced no RBAC objects" >&2
    status=1
    return
  fi
  dupes=$(printf '%s\n%s\n' "$first" "$second" | sort | uniq -d)
  if [[ -n "$dupes" ]]; then
    echo "FAIL ($desc): RBAC objects created by both releases:" >&2
    echo "$dupes" >&2
    status=1
  else
    echo "ok ($desc)"
  fi
}

name=auto-discovery-service
for mode in default clusterWide; do
  args=()
  [[ "$mode" == clusterWide ]] && args=(--set rbac.clusterWide=true)
  check "$mode, same release name in two namespaces" \
    "$name" ns-one "$name" ns-two "${args[@]+"${args[@]}"}"
  check "$mode, same release name, both watching one namespace" \
    "$name" ns-one "$name" ns-two --set config.kubeNamespace=shared "${args[@]+"${args[@]}"}"
  check "$mode, release/namespace pairs that join alike" \
    "$name" prod-team "$name-prod" team --set config.kubeNamespace=shared "${args[@]+"${args[@]}"}"
done

# expect DESCRIPTION KUBE_NAMESPACE IDENTITIES [helm args...]: renders release
# "r" in namespace "rel" and fails unless the Deployment's KUBE_NAMESPACE and
# the sorted RBAC identities are exactly as expected and every binding subject
# is in the release namespace.
expect() {
  local desc="$1" want_ns="$2" want="$3" rendered got_ns got subjects
  if ! rendered=$(helm template r "$chart" --namespace rel "${@:4}") ||
    ! got=$(rbac_identities r rel "${@:4}"); then
    echo "FAIL ($desc): helm template failed" >&2
    status=1
    return
  fi
  got=$(LC_ALL=C sort <<<"$got")
  got_ns=$(awk '/- name: KUBE_NAMESPACE$/ { getline; sub(/^ *value: /, ""); gsub(/"/, ""); print }' <<<"$rendered")
  subjects=$({ grep -A2 -- '- kind: ServiceAccount' <<<"$rendered" || true; } | awk '$1 == "namespace:" { print $2 }' | sort -u)
  if [[ "$got_ns" != "$want_ns" || "$got" != "$want" ]] ||
    [[ "$subjects" != "${want:+rel}" ]]; then
    printf 'FAIL (%s): KUBE_NAMESPACE=%s subjects=%s RBAC:\n%s\n' "$desc" "$got_ns" "$subjects" "$got" >&2
    status=1
  else
    echo "ok ($desc)"
  fi
}
rn=r-auto-discovery-service.rel
expect "default, a Role and RoleBinding in each normalized watched namespace" b,a \
  "Role a/$rn
Role b/$rn
RoleBinding a/$rn
RoleBinding b/$rn" --set 'config.kubeNamespace= b\, a\,b\,\,'
expect "default, a list is normalized like a string" b,a \
  "Role a/$rn
Role b/$rn
RoleBinding a/$rn
RoleBinding b/$rn" --set 'config.kubeNamespace={b, a,b,}'
expect "default, separator-only kubeNamespace falls back to the release namespace" rel \
  "Role rel/$rn
RoleBinding rel/$rn" --set 'config.kubeNamespace= \, '
expect "clusterWide, one ClusterRole and binding" b,a \
  "ClusterRole /$rn
ClusterRoleBinding /$rn" --set rbac.clusterWide=true --set 'config.kubeNamespace=b\,a'
expect "rbac.create=false renders no RBAC objects" rel "" --set rbac.create=false
exit "$status"
