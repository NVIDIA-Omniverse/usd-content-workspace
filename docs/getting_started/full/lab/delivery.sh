# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

# Publish two synthetic events in the isolated lab. No cloud change feed.
set -euo pipefail
. docs/getting_started/full/lab/forwards.sh
forward publisher event-aggregation-service :8000
forward consumer event-consumer-service :8000
publisher="http://127.0.0.1:$(port publisher 8000)/api/v1beta/events"
consumer="http://127.0.0.1:$(port consumer 8000)/api/v1beta/events/stream"
root="http://lab-mock.ucw-lab.svc.cluster.local/scenes"
prefix="$root/$(basename "$work")/"
filters=$(jq -cn --arg root "$prefix" \
  '[{event_type:"omni.storage.created",filters:[{filter_type:"starts_with_greedy",resource_id:$root}]}]')
curl -q -fsSN --max-time 60 -G "$consumer" --data-urlencode "filter_groups=$filters" > "$work/stream" &
pids+=("$!")
await_event() {
  for _ in {1..15}; do
    if grep -Fq "$1" "$work/stream"; then return 0; fi
    sleep 1
  done
  echo "No stream match for $1" >&2
  return 1
}
await_event 'event: connected'
for address in "$root/other/ignore.usda" "${prefix}expected.usda"; do
  event=$(jq -cn --arg path "$address" --arg now "$(date -u +%FT%TZ)" \
    '{event:{event_type:"omni.storage.created",resource:{resource_id:$path},occurred_at:$now,message:{test:$path}}}')
  curl -q -fsS --max-time 10 -H 'Content-Type: application/json' -X POST "$publisher" -d "$event" |
    jq -e '.result.event.event_type == "omni.storage.created"' >/dev/null
done
await_event "${prefix}expected.usda"
sleep 2
if grep -Fq 'ignore.usda' "$work/stream" || [[ $(grep -c '^event: event' "$work/stream") != 1 ]]; then
  echo 'Unexpected delivery for the test prefix' >&2
  exit 1
fi
echo 'PASS Notifications: one matching event and no unrelated event in the test window'
