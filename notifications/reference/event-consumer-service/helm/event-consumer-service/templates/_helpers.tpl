{{/*
SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
SPDX-License-Identifier: Apache-2.0
*/}}
{{/*
Expand the name of the chart.
*/}}
{{- define "event-consumer-service.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Create a default fully qualified app name.
We truncate at 63 chars because some Kubernetes name fields are limited to this (by the DNS naming spec).
If release name contains chart name it will be used as a full name.
*/}}
{{- define "event-consumer-service.fullname" -}}
{{- if .Values.fullnameOverride }}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- $name := default .Chart.Name .Values.nameOverride }}
{{- if contains $name .Release.Name }}
{{- .Release.Name | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- printf "%s-%s" .Release.Name $name | trunc 63 | trimSuffix "-" }}
{{- end }}
{{- end }}
{{- end }}

{{/*
Create chart name and version as used by the chart label.
*/}}
{{- define "event-consumer-service.chart" -}}
{{- printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Create a string name to be used in service and headless service
*/}}
{{- define "event-consumer-service.servicename" -}}
{{- $name := default .Chart.Name .Values.service.nameOverride }}
{{- printf "%s" $name | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Service name used by the Contour HTTPProxy. This Service sets
publishNotReadyAddresses: true so that a pod that has gone
not-ready at the readiness reserve -- the soft scaling signal,
not the memory bound -- stays in Envoy's EDS cluster. That both
preserves its existing streaming connections and keeps it
reachable for pinned streams packing into the overflow band.
*/}}
{{- define "event-consumer-service.envoy-servicename" -}}
{{- $base := default .Chart.Name .Values.service.nameOverride }}
{{- printf "%s-envoy" $base | trunc 63 | trimSuffix "-" }}
{{- end }}


{{/*
Common labels
*/}}
{{- define "event-consumer-service.labels" -}}
helm.sh/chart: {{ include "event-consumer-service.chart" . }}
{{ include "event-consumer-service.selectorLabels" . }}
{{- if .Chart.AppVersion }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
{{- end }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end }}

{{/*
Selector labels
*/}}
{{- define "event-consumer-service.selectorLabels" -}}
app.kubernetes.io/name: {{ include "event-consumer-service.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}

{{/*
Create the name of the service account to use
*/}}
{{- define "event-consumer-service.serviceAccountName" -}}
{{- if .Values.serviceAccount.create }}
{{- default (include "event-consumer-service.fullname" .) .Values.serviceAccount.name }}
{{- else }}
{{- default "default" .Values.serviceAccount.name }}
{{- end }}
{{- end }}

{{/*
Service account name for the smoke-test Job. Separate from the main
service SA so the test runs under its own AAD identity — the smoke-test
is a client of event-consumer-service, not the service itself.
*/}}
{{- define "event-consumer-service.smokeTestServiceAccountName" -}}
{{- if .Values.tests.serviceAccount.create -}}
{{- $default := printf "%s-test-smoke" (include "event-consumer-service.fullname" .) -}}
{{- default $default .Values.tests.serviceAccount.name | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- default "default" .Values.tests.serviceAccount.name | trunc 63 | trimSuffix "-" -}}
{{- end -}}
{{- end }}

{{/*
Name of the post-install/post-upgrade Job that applies the event-queue
bounds policy and the dead-letter-queue policy to the broker. Its own name
(rather than the release fullname) so it never collides with the Deployment
or the smoke-test Job.
*/}}
{{- define "event-consumer-service.queuePolicyJobName" -}}
{{- printf "%s-queue-policy" (include "event-consumer-service.fullname" .) | trunc 63 | trimSuffix "-" -}}
{{- end }}

{{/*
Refuse a non-numeric value for one of the policies' numeric bounds, or for
the dead-letter-queue policy's priority.

Takes a dict of `path` (the FULL values path, such as
`policyHook.deadLetterPolicy.definition.deliveryLimit`, for the message) and
`value`. The full path is what tells the event-queue policy's keys apart from
the dead-letter-queue policy's keys of the same name.

The range guards in templates/queue-policy-hook-job.yaml are not enough on
their own, because they run through `int`, and Helm's `int` maps ANY
unparseable string to 0 -- so `--set ...deliveryLimit=abc` (or `=""`, or a
value quoted in an operator's own values file) sails through a `>= 0` check
and ships a REAL `delivery-limit: 0`, which dead-letters every requeued
message on its first redelivery. The same coercion turns a string `expiresMs`
into a 0 that the broker REJECTS, failing the release with a broker-side
error rather than an actionable one. Refusing at render is the only point
where the operator's actual typo can be named back to him.

The message names the failing key twice -- once as the values path, once in
the "write X as a bare number" instruction -- and spells out what a coerced 0
would mean for EACH key, so the operator is not left to work out which of the
listed consequences is his. Any new numeric policy bound must be added to that
enumeration, or its failure message silently describes only the other keys.

Numbers arrive as `float64` from a values file (Helm parses YAML through
JSON) and as `int64` from `--set`, so both are accepted.
*/}}
{{- define "event-consumer-service.requireNumericPolicyBound" -}}
{{- if not (or (kindIs "int64" .value) (kindIs "float64" .value)) -}}
{{- fail (printf "%s must be a number, but got %s (%v). Helm coerces an unparseable string to 0, so this would otherwise ship a bound of 0. For the event-queue policy (policyHook.policy.definition.*) that is silently destructive for deliveryLimit/messageTtlMs/maxLength, rejected by the broker for expiresMs, and below RabbitMQ's supported floor for consumerTimeoutMs (a consumer-timeout of 0 cancels every consumer on every durable queue). For the dead-letter-queue policy (policyHook.deadLetterPolicy.definition.*) a deliveryLimit of 0 deletes every dead letter on its first return to the dead-letter queue, and a messageTtlMs or maxLength of 0 expires or evicts every dead letter on arrival; its priority (policyHook.deadLetterPolicy.priority) at 0 ties with a priority-0 policy of your own, so which one applies is nondeterministic. Quote nothing here: write %s as a bare number, or leave it null on the keys whose null omits the bound (the event-queue policy's expiresMs and consumerTimeoutMs, and the dead-letter-queue policy's messageTtlMs and maxLength). Set policyHook.enabled=false to manage both the event-queue policy and the dead-letter-queue policy outside this chart." .path (kindOf .value) .value .path) -}}
{{- end -}}
{{- end }}

{{/*
Render a value bound for an integer setting (an `int` or `int | None` field)
as the text pydantic parses, without coercing it.

Call with the value itself: (include "event-consumer-service.integer" .Values.x).

Why it exists: Helm reads a values file through JSON, so every number in one
arrives as float64, and the template prints a float64 of 1,000,000 or more in
exponent form ("1e+06"), which pydantic refuses for an int field. So a values
file that sets an integer setting to a million or more would crash-loop the pod.

The rule: a float64 that is integral and whose magnitude is below 2^53 (where
every integer is exactly representable) is printed through int64, as plain
digits. Every other value is printed exactly as the template would print it
without this helper -- a string (including a `--set` value Helm kept as a
string), a non-integral number, an int64 from `--set`, a bool, and null (which
prints as nothing) -- so a value the setting cannot take still reaches pydantic
and fails loudly at startup, as before.

It deliberately does not use a bare `int` or `int64` on every value: Helm's
`int` maps an unparseable string to 0 (see requireNumericPolicyBound above),
truncates 15.5 to 15, and wraps a value of 2^63 or more to a negative number,
each of which would ship a value the operator did not write. Float rows do not
need it: pydantic's float accepts exponent form.
*/}}
{{- define "event-consumer-service.integer" -}}
{{- $rendered := false -}}
{{- if kindIs "float64" . -}}
{{- if and (lt . 9007199254740992.0) (gt . -9007199254740992.0) -}}
{{- if eq (floor .) . -}}
{{- int64 . -}}
{{- $rendered = true -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- if not $rendered -}}
{{- . -}}
{{- end -}}
{{- end }}

{{- define "event-consumer-service.imagePullSecrets" -}}
  {{- $pullSecrets := list }}

  {{- range ((.global).imagePullSecrets) -}}
    {{- $pullSecrets = append $pullSecrets (get . "name") -}}
  {{- end -}}

  {{- range .images -}}
    {{- range .pullSecrets -}}
      {{- $pullSecrets = append $pullSecrets (get . "name") -}}
    {{- end -}}
  {{- end -}}

  {{- if (not (empty $pullSecrets)) -}}
imagePullSecrets:
    {{- range $pullSecrets | uniq }}
  - name: {{ . }}
    {{- end -}}
  {{- end -}}
{{- end -}}

{{/*
Header policy included on exactly ONE route -- the gRPC
ConsumeNonDurableEvents route in http-proxy.yaml -- not on every
route. REST/SSE is deliberately left unstamped: the service
classifies every REST/SSE stream as re-routable unconditionally,
so a stamp there would carry no information.

What the stamp means: it marks the stream RE-ROUTABLE for
admission classification. A proxied client's retry is
load-balanced afresh, so such streams are refused at the shed
threshold (max_re_routable_streams_per_pod), which reserves the
band between that threshold and the memory cap for pinned streams
that scale-out cannot rescue. This is permanently load-bearing
for admission classification, not a rolling-upgrade migration
artifact; a helm-template retention test pins the header.

Trust boundary: Envoy's "set" semantics overwrite the header on
every request that TRAVERSES the proxy, so a proxied client can
neither forge nor suppress its own classification. That guarantee
does not extend to requests that bypass the proxy, and the stamp
is trusted as-is. A direct (pinned) client that self-applies
X-Via-Proxy only classifies its own streams as re-routable and
gets them shed below the cap -- self-harm rather than an
escalation, which is why no anti-spoof hardening exists.
*/}}
{{- define "event-consumer-service.proxy-request-headers" -}}
requestHeadersPolicy:
  set:
    - name: X-Via-Proxy
      value: "true"
{{- end -}}

{{/*
Route policies come in TWO sibling helpers, deliberately not one:
"streaming-route-policies" below serves the long-lived streaming routes,
and "unary-route-policies" after it serves the non-streaming catch-all.
They are NOT collapsible into one helper called with a different
settings path, because the streaming helper also emits a
loadBalancerPolicy and the catch-all must never carry a strategy:
Contour hashes the strategy into the Envoy cluster name (Clustername()),
so a strategy on the catch-all would split its connection pool off from
the default cluster and rename its per-cluster stats. Their retry
policies differ in kind as well -- see each helper's own comment.

Policies applied to the long-lived STREAMING routes of both HTTPProxy
objects: the load-balancing strategy (steering only -- it never affects
admission) and the retry policy that re-places a stream open onto a
fresh load-balancer selection that can land on another pod, never a
guaranteed different one, in two cases: a pod's capacity refusal, when
it arrives as a trailers-only RESOURCE_EXHAUSTED before any response
commits, and a stream open Envoy could not deliver to the selected pod
at all. Bounded retries exhaust into the documented 503 /
RESOURCE_EXHAUSTED + backoff.

Call with (dict "settings" <merged proxySettings> "kind" "grpc"|"rest").

The retry CONDITIONS are intentionally not operator-tunable. The first
mirrors this service's capacity-refusal contract exactly --
RESOURCE_EXHAUSTED on gRPC, 503 on REST. The other two, connect-failure
and refused-stream, are the provably-unsent pair the unary helper below
retries on: a terminating pod stays in Envoy's endpoint set until its
pod object is deleted, after its servers have stopped, and without them
a stream opened in that window reaches the client as UNAVAILABLE / 503.
refused-stream is inert against the HTTP/1.1 REST backend, so the list
is uniform. All spellings are always emitted explicitly, because Contour
honours retriableStatusCodes only when retryOn contains
retriable-status-codes, and an EMPTY retryOn is not "no conditions" --
Contour substitutes 5xx, which would retry genuine server errors.
perTryTimeout is deliberately never emitted: it applies to the initial
attempt too and would cut healthy 240m streams.
*/}}
{{- define "event-consumer-service.streaming-route-policies" -}}
{{- $streaming := .settings.streaming | default dict -}}
{{- with (($streaming.loadBalancerPolicy).strategy) }}
loadBalancerPolicy:
  strategy: {{ . }}
{{- end }}
{{- if ($streaming.retryPolicy).enabled }}
retryPolicy:
  retryOn:
  {{- if eq .kind "grpc" }}
    - resource-exhausted
  {{- else }}
    - retriable-status-codes
  {{- end }}
    - connect-failure
    - refused-stream
  {{- if ne .kind "grpc" }}
  retriableStatusCodes:
    - 503
  {{- end }}
  count: {{ dig "count" 2 ($streaming.retryPolicy | default dict) }}
{{- end }}
{{- end -}}

{{/*
Retry policy applied to the non-streaming CATCH-ALL route of both
HTTPProxy objects -- the unary REST calls and unary gRPC RPCs, including
the non-idempotent durable-queue create / update / delete.

Call with (dict "settings" <merged proxySettings>). Unlike the streaming
helper this needs NO "kind" branch: connect-failure is a TCP-level
condition and refused-stream is an HTTP/2 one that is simply inert
against the HTTP/1.1 REST backend, so one uniform list serves both
proxies.

The chart retries on two conditions, both of them provably-unsent:
connect-failure is a failed or timed-out upstream TCP connect, and
refused-stream is an upstream REFUSED_STREAM reset, which a gRPC
server's graceful GOAWAY produces for any stream above its
last-stream-id. A request that never left Envoy can be replayed on
another pod safely even when the method is not idempotent, which is what
makes this policy correct for DeleteDurableQueue. This is deliberately
much narrower than the streaming routes' policy: 5xx,
retriable-status-codes, reset and gateway-error all admit cases where
the app may already have processed the request, so none of them appear
here. retriableStatusCodes is never emitted for the same reason.

These two are not an exhaustive enumeration of the provably-unsent
conditions Envoy defines -- reset-before-request is another, and
Contour's enum accepts it from v1.31 -- they are the two this chart
retries on. Name the residual honestly: on the HTTP/1.1 REST leg there
is no refused-stream analogue, so a pooled keep-alive connection to a
terminating pod that is found dead at dispatch (Envoy response flag UC)
is not retried by the proxy and still surfaces to the client.

Both conditions are always emitted explicitly when the policy is
enabled, because an EMPTY retryOn is not "no conditions" -- Contour
substitutes 5xx, exactly the unsafe policy ruled out above. To turn the
policy off, set httpProxy.unary.retryPolicy.enabled: false, which omits
the block outright. perTryTimeout is deliberately never emitted.
*/}}
{{- define "event-consumer-service.unary-route-policies" -}}
{{- $unary := .settings.unary | default dict -}}
{{- if ($unary.retryPolicy).enabled }}
retryPolicy:
  retryOn:
    - connect-failure
    - refused-stream
  count: {{ dig "count" 3 ($unary.retryPolicy | default dict) }}
{{- end }}
{{- end -}}

{{- define "event-consumer-service.tls-secret-name" -}}
{{- $defaultname := print "tls-cert-" (include "event-consumer-service.fullname" .) -}}
{{- $name := default $defaultname .Values.httpProxy.tls.secretName }}
{{- printf "%s" $name | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Find the "default" client in openId.clientRegistrations. More than one entry
named "default" fails the render, since only one can supply the audience.
*/}}
{{- define "event-consumer-service.findDefaultClient" -}}
  {{- $defaults := list }}
  {{- range .Values.openId.clientRegistrations }}
    {{- if eq .name "default" }}
      {{- $defaults = append $defaults . }}
    {{- end }}
  {{- end }}
  {{- if gt (len $defaults) 1 }}
    {{- fail "openId.clientRegistrations has more than one entry named \"default\"; keep one." }}
  {{- end }}
  {{- range $defaults }}
    {{- . | toYaml }}
  {{- end }}
{{- end }}

{{/*
The accepted JWT audiences as one comma-separated string:
openId.additionalJwtAudience plus the "default" client registration's
clientId, each trimmed, with empty entries dropped (as the library's
parsed_jwt_audiences reads them). OMNI_EVENTS_JWT_AUDIENCES renders this
helper, and validateAuthSettings reads it for jwt's audience requirement, so
the check sees exactly the audiences the service receives.
openId.additionalJwtAudience must be a list; null or an empty string mean no
extra audience, and any other value fails with a message naming the value
path rather than a raw template error from append.
*/}}
{{- define "event-consumer-service.jwtAudiences" -}}
{{- $additional := .Values.openId.additionalJwtAudience | default list -}}
{{- if not (kindIs "slice" $additional) -}}
{{- fail (printf "openId.additionalJwtAudience must be a YAML list of audiences, for example [\"api://my-api\"]; got kind %s (%v)." (kindOf $additional) $additional) -}}
{{- end -}}
{{- $audiences := list -}}
{{- range append $additional (include "event-consumer-service.findDefaultClient" . | fromYaml).clientId -}}
{{- if . -}}
{{- $audiences = append $audiences (toString . | trim) -}}
{{- end -}}
{{- end -}}
{{- $audiences | compact | join "," -}}
{{- end -}}

{{/*
The effective principalSource: .Values.principalSource as given, or
jwtUnverified when it is empty. jwtUnverified reads the principal from a token
that an upstream component, such as the Envoy auth extension, has already
verified. validateAuthSettings refuses an unknown value.
*/}}
{{- define "event-consumer-service.principalSource" -}}
{{- .Values.principalSource | default "jwtUnverified" -}}
{{- end -}}

{{/*
A render-time copy of the auth checks the service runs at startup
(notification-common's AuthSettings validator, and the service's own
permissions.enabled-needs-permissions.endpoint and
permissions.per_queue.enabled-needs-permissions.enabled checks), so an unknown
principalSource, a mode without the values it needs, and the permissions
conflicts checked below fail `helm template` and `helm upgrade` instead of
crash-looping the pods. openId.tokenVerificationType is not checked here: the
service refuses a value outside its case-sensitive jwt | opaque enum only at
startup. The openId block is a cross-service standard, so a check here would
tie it to this service's enum, and the value selects no auth behavior, since
principalSource selects validation. The service's own Settings validators
beyond the auth checks mirrored here, and the library's CORS origin format
check, are not repeated either. Prints nothing. jwtAudiences runs first, in
every mode, so a mistyped openId.additionalJwtAudience fails even where the
audiences are not rendered. permissions.enabled and
permissions.per_queue.enabled are read the way pydantic reads the rendered
string (pydanticBool): Go template truthiness would treat a quoted "false" as
true. A spelling pydantic cannot read counts as not enabled here, and the
service refuses it at startup.
*/}}
{{- define "event-consumer-service.validateAuthSettings" -}}
{{- $_ := include "event-consumer-service.jwtAudiences" . -}}
{{- $ps := include "event-consumer-service.principalSource" . -}}
{{- $known := list "disabled" "jwtUnverified" "jwt" "opaque" "userInfoService" -}}
{{- if not (has $ps $known) -}}
{{- fail (printf "principalSource %q is not one of: %s." $ps (join ", " $known)) -}}
{{- end -}}
{{- $openIdUri := .Values.openId.openIdConfigurationUri -}}
{{- if and (eq $ps "jwt") (not $openIdUri) -}}
{{- fail "principalSource jwt needs openId.openIdConfigurationUri." -}}
{{- end -}}
{{- if and (eq $ps "jwt") (not (include "event-consumer-service.jwtAudiences" .)) -}}
{{- fail "principalSource jwt needs at least one JWT audience: a default client registration in openId.clientRegistrations, or openId.additionalJwtAudience." -}}
{{- end -}}
{{- if and (eq $ps "opaque") (not $openIdUri) -}}
{{- fail "principalSource opaque needs openId.openIdConfigurationUri." -}}
{{- end -}}
{{- if and (eq $ps "userInfoService") (not .Values.userInfoService.uri) -}}
{{- fail "principalSource userInfoService needs userInfoService.uri." -}}
{{- end -}}
{{- $permissionsEnabled := eq (include "event-consumer-service.pydanticBool" .Values.permissions.enabled) "true" -}}
{{- if and (eq $ps "disabled") $permissionsEnabled -}}
{{- fail "permissions.enabled requires an authenticated caller, but principalSource is disabled. Choose a principalSource that authenticates callers, or set permissions.enabled: false." -}}
{{- end -}}
{{- if and $permissionsEnabled (not .Values.permissions.endpoint) -}}
{{- fail "permissions.enabled needs permissions.endpoint, the permissions service the checks are made against. Set it, or set permissions.enabled: false." -}}
{{- end -}}
{{- $perQueueEnabled := eq (include "event-consumer-service.pydanticBool" .Values.permissions.per_queue.enabled) "true" -}}
{{- if and $perQueueEnabled (not $permissionsEnabled) -}}
{{- fail "permissions.per_queue.enabled needs permissions.enabled: per-queue durable-queue checks are made by the permissions service. Set permissions.enabled: true, or set permissions.per_queue.enabled: false." -}}
{{- end -}}
{{- end -}}

{{/*
How the service reads a value as a bool once it is rendered into an env var,
as pydantic parses a bool from a string: "true" for true, "false" for false,
and "" for a value it cannot read, which the service refuses when its settings
load. Call it with the value itself as the context. pydantic reads true, 1,
yes, on, t and y as true and false, 0, no, off, f and n as false, in any case,
with no trimming. A YAML boolean renders as true or false and a number as its
digits, so those are read the same way. Go template truthiness differs: it
treats a quoted "false" or "0" as true.
*/}}
{{- define "event-consumer-service.pydanticBool" -}}
{{- $text := toString . | lower -}}
{{- if has $text (list "true" "1" "yes" "on" "t" "y") -}}
true
{{- else if has $text (list "false" "0" "no" "off" "f" "n") -}}
false
{{- end -}}
{{- end -}}

{{/*
Whether the service uses the RabbitMQ management API:
rabbitmq.managementApi.enabled, or false when the key, or any block above it,
is absent or null, or when the value is empty, because the service cannot read
an empty string as a bool.

The value is read the way the service reads the rendered string (the
pydanticBool helper), as the observability switches are: any other value the
service could not read as a bool fails the render, with the same message as
those switches. Otherwise the value renders as given, which the service reads
the same way.

It is the only reader of the value: the settings ConfigMap renders it as
OMNI_EVENTS_RABBITMQ_MANAGEMENT_ENABLED and decides from it whether the
management API URL row and its validation render, and deployment.yaml decides
from it whether the credential rows and the credential Secret's checksum
annotation render, so the two cannot disagree. A template gates on it with
`eq (include "event-consumer-service.pydanticBool" (include
"event-consumer-service.managementApiEnabled" .)) "true"`.
*/}}
{{- define "event-consumer-service.managementApiEnabled" -}}
{{- $rabbitmq := .Values.rabbitmq | default dict -}}
{{- $value := dig "managementApi" "enabled" false $rabbitmq -}}
{{- if eq (toString $value) "" }}{{ $value = false }}{{ end -}}
{{- if not (include "event-consumer-service.pydanticBool" $value) -}}
{{- fail (printf "%s must be true or false (got %q). Any case is accepted, and so are 1, yes, on, t and y for true and 0, no, off, f and n for false." "rabbitmq.managementApi.enabled" (toString $value)) -}}
{{- end -}}
{{- $value -}}
{{- end -}}

{{/*
The RabbitMQ management API base URL the service reads queue bindings from:
rabbitmq.managementApi.baseUrl, or policyHook.managementApi.baseUrl when that is
empty, so a broker URL already set for the policy hook is not configured twice.
Only the URL is shared; the credential never is (see
validateManagementApiSettings).
*/}}
{{- define "event-consumer-service.managementApiBaseUrl" -}}
{{- .Values.rabbitmq.managementApi.baseUrl | default .Values.policyHook.managementApi.baseUrl -}}
{{- end -}}

{{/*
A render-time copy of the service's startup check on the RabbitMQ management
API settings (Settings.require_rabbitmq_management_settings, which
app.main.run() calls at service startup before anything starts), so a release
the service would refuse fails `helm template` and `helm upgrade` instead of
crash-looping the pods. Like that check, it applies only while
rabbitmq.managementApi.enabled is on: the settings ConfigMap calls it only
then, and with the switch off the management API values are inert.

The URL checks run on the effective URL and are never stricter than the
service's, so every URL the service accepts renders. Before matching, they
drop a leading run of ASCII control characters and spaces, U+0085 and every
Unicode separator (\p{Z}, which includes U+00A0 and U+3000). That is a superset
of what the service drops, which is str.strip()'s Unicode whitespace followed by
urlsplit's leading control characters and spaces. Trailing whitespace needs no
stripping, because no check below looks at the end of the URL. Like urlsplit,
they also drop every tab, CR and LF anywhere in the URL, and they take the
scheme in any case. They refuse a raw `?` or `#` anywhere (the service
checks the raw value too), a scheme other than http or https, an `@` in the
authority (urlsplit reads it as credentials), and an authority with no host
before the port. A port and a path prefix are allowed, and a bracketed IPv6
host counts as a host. What a regex cannot judge, such as whether the port is a
number, stays with the startup check. Messages name the value key that supplied
the URL, never the URL.

It also refuses to give the service the policy hook's Secret, whether or not
the hook is enabled: that Secret holds a policymaker credential meant for deploy
time only, while the service's credential must be read-only.
Prints nothing.
*/}}
{{- define "event-consumer-service.validateManagementApiSettings" -}}
{{- $url := include "event-consumer-service.managementApiBaseUrl" . -}}
{{- if not $url -}}
{{- fail "rabbitmq.managementApi.baseUrl is required: the RabbitMQ management API base URL (scheme, host, port) the service pods read queue bindings from, e.g. http://rabbitmq.<namespace>.svc.cluster.local:15672. Set it, or set policyHook.managementApi.baseUrl, which it falls back to when empty." -}}
{{- end -}}
{{- $key := ternary "rabbitmq.managementApi.baseUrl" "policyHook.managementApi.baseUrl" (not (empty .Values.rabbitmq.managementApi.baseUrl)) -}}
{{- $shape := "an http or https URL: scheme, host, an optional port and an optional path prefix, e.g. http://rabbitmq.<namespace>.svc.cluster.local:15672" -}}
{{- if or (contains "?" $url) (contains "#" $url) -}}
{{- fail (printf "%s must not carry a query or a fragment (no '?' or '#'): the service appends the bindings API path to it. Set it to %s." $key $shape) -}}
{{- end -}}
{{- $clean := regexReplaceAll `[\t\r\n]` (regexReplaceAll `^[\x00-\x20\x85\p{Z}]+` $url "") "" -}}
{{- if not (regexMatch `^(?i)https?://` $clean) -}}
{{- fail (printf "%s must be %s." $key $shape) -}}
{{- end -}}
{{- $authority := regexFind `^[^/?#]*` (regexReplaceAll `^(?i)https?://` $clean "") -}}
{{- if contains "@" $authority -}}
{{- fail (printf "%s must not carry credentials. Remove them from the URL; the service's credential comes from rabbitmq.managementApi.existingSecret." $key) -}}
{{- end -}}
{{- if or (not $authority) (hasPrefix ":" $authority) -}}
{{- fail (printf "%s has no host name. Set it to %s." $key $shape) -}}
{{- end -}}
{{- $secret := .Values.rabbitmq.managementApi.existingSecret.name -}}
{{- if not $secret -}}
{{- fail "rabbitmq.managementApi.existingSecret.name is required: a Secret in the release namespace holding a read-only RabbitMQ management credential (a user tagged management, with a permission entry on the service's vhost whose patterns are empty: rabbitmqctl set_user_tags <user> management; rabbitmqctl set_permissions -p <vhost> <user> '' '' ''). Its keys are named by rabbitmq.managementApi.existingSecret.usernameKey and passwordKey." -}}
{{- end -}}
{{- if eq $secret .Values.policyHook.managementApi.existingSecret.name -}}
{{- fail (printf "rabbitmq.managementApi.existingSecret.name must not be the policy hook's Secret (%s, from policyHook.managementApi.existingSecret.name), whether or not the hook is enabled: that Secret holds the policymaker credential, which is used at deploy time only and must never reach the running service. Create a separate Secret holding a read-only management credential and set rabbitmq.managementApi.existingSecret.name to it." $secret) -}}
{{- end -}}
{{- end -}}

{{/*
OMNI_EVENTS_CORS_ALLOW_ORIGINS as a JSON array. service.rest.corsAllowOrigins
must be null or a list of origin strings. The service answers every listed
origin with credentials allowed, so "*" and "null" (compared trimmed and
lower-cased, as the library compares them) would let pages the operator does
not control make credentialed calls; the service refuses both at startup, and
failing here keeps that out of a crash-loop. The origin format itself
(scheme://host[:port], no path) is checked only by the library, at startup.
*/}}
{{- define "event-consumer-service.corsAllowOrigins" -}}
{{- $origins := .Values.service.rest.corsAllowOrigins -}}
{{- if not (or (kindIs "invalid" $origins) (kindIs "slice" $origins)) -}}
{{- fail (printf "service.rest.corsAllowOrigins must be a YAML list of origins, for example [\"https://app.example.com\"]; got kind %s." (kindOf $origins)) -}}
{{- end -}}
{{- range $origins -}}
{{- if kindIs "invalid" . -}}
{{- fail "service.rest.corsAllowOrigins contains a YAML null. List quoted origin strings such as \"https://app.example.com\"; the \"null\" origin is refused." -}}
{{- else if not (kindIs "string" .) -}}
{{- fail (printf "service.rest.corsAllowOrigins entries must be origin strings such as \"https://app.example.com\"; got %v (kind %s)." . (kindOf .)) -}}
{{- end -}}
{{- if has (lower (trim .)) (list "*" "null") -}}
{{- fail (printf "service.rest.corsAllowOrigins must not contain %q: the service allows credentials on CORS requests, so that origin would let pages you do not control make credentialed calls. List exact origins such as https://app.example.com, or leave it empty for no CORS." .) -}}
{{- end -}}
{{- end -}}
{{- $origins | default list | toJson -}}
{{- end -}}

{{/*
The service's log level: observability.logging.level when set, else the
deprecated top-level logging.level (kept so values written for earlier chart
versions still apply), else INFO.

The value is trimmed and upper-cased, so any case works: the service hands it
to Python logging, which accepts only upper-case names. The Python aliases
WARN, FATAL and NOTSET become WARNING, CRITICAL and DEBUG, because uvicorn,
which serves the REST API, does not accept them. Any other value fails the
render instead of crash-looping the pods: the result must be one of the five
names that Python logging and uvicorn both accept. The message names the key
that supplied the value.
*/}}
{{- define "event-consumer-service.logLevel" -}}
{{- $logging := (.Values.observability | default dict).logging | default dict -}}
{{- $legacy := .Values.logging | default dict -}}
{{- $key := "observability.logging.level" -}}
{{- if empty $logging.level -}}
{{- $key = "logging.level" -}}
{{- end -}}
{{- $given := $logging.level | default $legacy.level | default "INFO" | toString -}}
{{- $level := $given | trim | upper -}}
{{- $aliases := dict "WARN" "WARNING" "FATAL" "CRITICAL" "NOTSET" "DEBUG" -}}
{{- $level = get $aliases $level | default $level -}}
{{- $allowed := list "DEBUG" "INFO" "WARNING" "ERROR" "CRITICAL" -}}
{{- if not (has $level $allowed) -}}
{{- fail (printf "%s %q is not a log level. Use one of %s; any case is accepted. The service takes a single level name, not per-module directives." $key $given (join ", " $allowed)) -}}
{{- end -}}
{{- $level -}}
{{- end -}}

{{/*
Whether log lines are written as JSON: observability.logging.structured.enabled,
or false when the key, or any block above it, is absent or null, or when the
value is empty, because the service cannot read an empty string as a bool.

The value is read the way the service reads the rendered string (the
pydanticBool helper), as the tracing, metrics and access-records switches are
in the settings ConfigMap: any other value the service could not read as a
bool fails the render, with the same message as those switches. Otherwise the
value renders as given, which the service reads the same way.

Every pod that logs through the service's shared logging setup reads the same
setting, so the settings ConfigMap row and the explicit env entries of the
autoscaler and queue-policy hook pods all render this helper rather than
reading the value themselves, and the pods cannot disagree on the format.
*/}}
{{- define "event-consumer-service.structuredLogging" -}}
{{- $obs := .Values.observability | default dict -}}
{{- $value := dig "logging" "structured" "enabled" false $obs -}}
{{- if eq (toString $value) "" }}{{ $value = false }}{{ end -}}
{{- if not (include "event-consumer-service.pydanticBool" $value) -}}
{{- fail (printf "%s must be true or false (got %q). Any case is accepted, and so are 1, yes, on, t and y for true and 0, no, off, f and n for false." "observability.logging.structured.enabled" (toString $value)) -}}
{{- end -}}
{{- $value -}}
{{- end -}}

{{/*
The service name reported in telemetry: observability.serviceName, trimmed,
or the chart name when that is empty, whitespace-only, absent or null, so the
rendered value is never empty.

It renames telemetry's service.name only; permission checks keep the
service's own name. It is not called `serviceName`, because
event-consumer-service.servicename above is the Kubernetes Service name and
the two would differ only in case. Like structuredLogging, every pod that
logs renders this helper, so their JSON lines name the same service.
*/}}
{{- define "event-consumer-service.telemetryServiceName" -}}
{{- $obs := .Values.observability | default dict -}}
{{- dig "serviceName" "" $obs | toString | trim | default .Chart.Name -}}
{{- end -}}

{{/*
The trace sampling ratio: observability.tracing.samplingRatio, trimmed, or
"1.0" when the key is absent or null.

A value that is not a number from 0 to 1 fails the render instead of
crash-looping the pods, because the service refuses such a ratio when its
settings load. The render also refuses an empty value, which the service would
treat as unset.

The text test is the shutdown bounds' pattern in deployment.yaml: plain or
exponent notation, no sign other than "+", no nan or inf. That grammar is
deliberately narrower than the service's, so the render also refuses some text
the service would accept: a negative zero ("-0", "-0.0", "-.0"), which the
service reads as 0, and digit-grouping underscores ("0.2_5"), which it reads
as 0.25.

sprig's float64 yields 0 for text it cannot represent as a float64, such as
"1e400", which overflows and would otherwise pass the range check here and
reach the service as inf. So a value that is numeric, does not spell zero and
yet converts to 0 is refused. That also refuses text that underflows to 0,
such as "1e-400", which the service would read as 0: write such a ratio as 0.
*/}}
{{- define "event-consumer-service.traceSamplingRatio" -}}
{{- $obs := .Values.observability | default dict -}}
{{- $ratio := dig "tracing" "samplingRatio" "1.0" $obs | toString | trim -}}
{{- $numeric := regexMatch "^\\+?([0-9]+(\\.[0-9]*)?|\\.[0-9]+)([eE][-+]?[0-9]+)?$" $ratio -}}
{{- $zero := regexMatch "^\\+?(0+(\\.0*)?|\\.0+)([eE][-+]?[0-9]+)?$" $ratio -}}
{{- $unrepresentable := and (not $zero) (eq ($ratio | float64) 0.0) -}}
{{- if or (not $numeric) $unrepresentable (gt ($ratio | float64) 1.0) -}}
{{- fail (printf "observability.tracing.samplingRatio must be a number from 0 to 1, such as \"0.25\" (got %q); a nonzero value that a float64 cannot represent, such as \"1e-400\", is refused too: write 0 instead" $ratio) -}}
{{- end -}}
{{- $ratio -}}
{{- end -}}

{{/*
The access-log header map, as the JSON object OMNI_EVENTS_ACCESS_LOG_HEADERS
takes: observability.logging.access.headers, or {} when the key, or any block
above it, is absent or null.

The render fails on a value that is not a map of string to string, which the
service would refuse when its settings load, and on an entry whose header is
Last-Event-ID in any case: that header carries the non-durable stream's
reconnect token, which never goes into an access record. The service matches
header names case-insensitively, and its settings refuse the same entry at
startup, which covers a deployment made without this chart. Messages name the
field, never a header value.
*/}}
{{- define "event-consumer-service.accessLogHeaders" -}}
{{- $obs := .Values.observability | default dict -}}
{{- $headers := dig "logging" "access" "headers" dict $obs -}}
{{- if not (kindIs "map" $headers) -}}
{{- fail (printf "observability.logging.access.headers must be a map of record field name to request header name, such as {\"ua\": \"user-agent\"} (got a %s)" (kindOf $headers)) -}}
{{- end -}}
{{- range $field, $header := $headers -}}
{{- if not (kindIs "string" $header) -}}
{{- fail (printf "observability.logging.access.headers.%s must be a request header name (a string), not a %s" $field (kindOf $header)) -}}
{{- end -}}
{{- if eq (lower $header) "last-event-id" -}}
{{- fail (printf "observability.logging.access.headers.%s names the Last-Event-ID header, which carries the non-durable stream's reconnect token; the reconnect token is never written to access records. Remove the entry." $field) -}}
{{- end -}}
{{- end -}}
{{- $headers | toJson -}}
{{- end -}}

{{/*
The access-record operation filter, as a JSON object of two comma-joined
lists, {"include": "...", "exclude": "..."}, for
OMNI_EVENTS_ACCESS_LOG_INCLUDE_OPERATIONS and
OMNI_EVENTS_ACCESS_LOG_EXCLUDE_OPERATIONS:
observability.logging.access.operations, with "" for a list that is empty,
null or absent, as it is when the key, or any block above it, is absent or
null. Entries are joined as given; the service strips the whitespace around
each one.

These checks fail the render whether access records are on or off, so a
mistake shows at install, before records are turned on. A message about an
entry quotes it: operation names are a closed, public set. The render fails
when operations is not a map, a list is not a list (a common --set slip
without {}), an entry is not a string, an entry contains a comma, which the
service would split into two names, or both lists are set; those five checks
and their messages are the sapi-helm-observability skill's, verbatim. It also
fails on an entry that is empty or only whitespace, which the service would
silently drop, so the list would select other operations than it reads as
selecting; this check and its message are this chart's own.

While access records are on, the render also fails on an entry that, trimmed,
is not one of the operations the service publishes, as the service refuses to
start on one then; this check and its message are this chart's own too. While
they are off, the service ignores the lists, and so does this check. The
published names below are the chart's copy of the service's published set
(PUBLISHED_OPERATIONS in app/lib/observability/access_log_hooks.py); the chart
tests tie the two together. The access-records switch is read the way the
service reads it (pydanticBool), with an empty value counting as off.
*/}}
{{- define "event-consumer-service.accessLogOperations" -}}
{{- $obs := .Values.observability | default dict -}}
{{- $published := list "consume_durable_events" "consume_durable_events_with_acks" "consume_non_durable_events" "create_durable_queue" "delete_durable_queue" "manage_dead_lettered_events" "update_durable_queue" -}}
{{- $enabled := eq (include "event-consumer-service.pydanticBool" (dig "logging" "access" "enabled" false $obs)) "true" -}}
{{- $operations := dig "logging" "access" "operations" dict $obs | default dict -}}
{{- if not (kindIs "map" $operations) -}}
{{- fail "observability.logging.access.operations must be a map with include and exclude lists" -}}
{{- end -}}
{{- $includeOperations := get $operations "include" | default (list) -}}
{{- $excludeOperations := get $operations "exclude" | default (list) -}}
{{- range $setting, $names := dict "include" $includeOperations "exclude" $excludeOperations -}}
{{- if not (kindIs "slice" $names) -}}
{{- fail (printf "observability.logging.access.operations.%s must be a list of operation names; with --set, use {name1,name2}" $setting) -}}
{{- end -}}
{{- range $names -}}
{{- if not (kindIs "string" .) -}}
{{- fail (printf "observability.logging.access.operations.%s entry %v must be a string" $setting .) -}}
{{- end -}}
{{- if contains "," . -}}
{{- fail (printf "observability.logging.access.operations.%s entry %q must not contain a comma" $setting .) -}}
{{- end -}}
{{- if not (trim .) -}}
{{- fail (printf "observability.logging.access.operations.%s entry %q must not be empty or only whitespace" $setting .) -}}
{{- end -}}
{{- if and $enabled (not (has (trim .) $published)) -}}
{{- fail (printf "observability.logging.access.operations.%s entry %q is not an operation this service publishes; use one of: %s" $setting . (join ", " $published)) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- if and $includeOperations $excludeOperations -}}
{{- fail "observability.logging.access.operations.include and observability.logging.access.operations.exclude must not both be set" -}}
{{- end -}}
{{- dict "include" (join "," $includeOperations) "exclude" (join "," $excludeOperations) | toJson -}}
{{- end -}}

{{/*
The forwarded request headers, as the comma-separated list
OMNI_EVENTS_FORWARD_HEADERS takes: observability.headers.forward, or "" when
the key, or any block above it, is absent or null. An empty list renders "",
which forwards nothing.

The render fails on a value that is not a list of strings, which the service
could not read as header names, and on an entry that is blank or contains a
comma: the service splits the rendered value on commas and silently drops a
blank name, so such an entry would forward a different set of headers than
the list names. Messages name the entry's index, never its value. Whether
each name is a valid header name is left to the service, which refuses an
invalid one at startup.
*/}}
{{- define "event-consumer-service.forwardHeaders" -}}
{{- $obs := .Values.observability | default dict -}}
{{- $forward := dig "headers" "forward" (list) $obs -}}
{{- if not (kindIs "slice" $forward) -}}
{{- fail (printf "observability.headers.forward must be a list of request header names, such as [\"x-request-id\"] (got a %s)" (kindOf $forward)) -}}
{{- end -}}
{{- range $index, $name := $forward -}}
{{- if not (kindIs "string" $name) -}}
{{- fail (printf "observability.headers.forward[%d] must be a request header name (a string), not a %s" $index (kindOf $name)) -}}
{{- end -}}
{{- if or (not (trim $name)) (contains "," $name) -}}
{{- fail (printf "observability.headers.forward[%d] must be one header name: it is empty or contains a comma" $index) -}}
{{- end -}}
{{- end -}}
{{- join "," $forward -}}
{{- end -}}
