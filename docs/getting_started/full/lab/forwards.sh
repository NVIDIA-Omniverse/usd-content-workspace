# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

# Shared loopback port forwards for the disposable lab.
umask 077
: "${KUBECONFIG:?Use the dedicated lab kubeconfig}"
[[ $(kubectl config current-context) == kind-ucw-lab ]] || { echo 'Expected kind-ucw-lab' >&2; exit 1; }
work=$(mktemp -d)
pids=()
cleanup() {
  for pid in "${pids[@]}"; do kill "$pid" 2>/dev/null || true; done
  for pid in "${pids[@]}"; do wait "$pid" 2>/dev/null || true; done
  rm -f "$work"/{publisher,consumer,stream,directory,discovery,storage,storage-navigator,permission-ui,page,bundle,catalog,source,copy,update,get,thumbnail,result,preview,create}
  rmdir "$work"
}
trap cleanup EXIT
forward() {
  local log=$1 name=$2
  shift 2
  : > "$work/$log"
  kubectl --context kind-ucw-lab -n ucw-lab port-forward --address 127.0.0.1 \
    "service/$name" "$@" > "$work/$log" 2>&1 &
  pids+=("$!")
}
port() {
  local result
  for _ in {1..30}; do
    result=$(sed -n "s/^Forwarding from 127\\.0\\.0\\.1:\\([0-9]*\\) -> $2$/\\1/p" "$work/$1")
    if [[ -n "$result" ]]; then echo "$result"; return; fi
    sleep 1
  done
  cat "$work/$1" >&2
  return 1
}
