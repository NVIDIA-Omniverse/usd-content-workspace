# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

{{/*
Expand the name of the chart.
*/}}
{{- define "event-aggregation-service.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Create a default fully qualified app name.
We truncate at 63 chars because some Kubernetes name fields are limited to this (by the DNS naming spec).
If release name contains chart name it will be used as a full name.
*/}}
{{- define "event-aggregation-service.fullname" -}}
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
Create a string name to be used in service and headless service
*/}}
{{- define "event-aggregation-service.servicename" -}}
{{- $name := default .Chart.Name .Values.service.nameOverride }}
{{- printf "%s" $name | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Create chart name and version as used by the chart label.
*/}}
{{- define "event-aggregation-service.chart" -}}
{{- printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Common labels
*/}}
{{- define "event-aggregation-service.labels" -}}
helm.sh/chart: {{ include "event-aggregation-service.chart" . }}
{{ include "event-aggregation-service.selectorLabels" . }}
{{- if .Chart.AppVersion }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
{{- end }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end }}

{{/*
Selector labels
*/}}
{{- define "event-aggregation-service.selectorLabels" -}}
app.kubernetes.io/name: {{ include "event-aggregation-service.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}

{{/*
Create the name of the service account to use
*/}}
{{- define "event-aggregation-service.serviceAccountName" -}}
{{- if .Values.serviceAccount.create }}
{{- default (include "event-aggregation-service.fullname" .) .Values.serviceAccount.name }}
{{- else }}
{{- default "default" .Values.serviceAccount.name }}
{{- end }}
{{- end }}

{{/*
Service account name for the smoke-test Job. Separate from the main
service SA so the test runs under its own AAD identity — the smoke-test
is a client of event-aggregation-service, not the service itself.
*/}}
{{- define "event-aggregation-service.smokeTestServiceAccountName" -}}
{{- if .Values.tests.serviceAccount.create -}}
{{- $default := printf "%s-test-smoke" (include "event-aggregation-service.fullname" .) -}}
{{- default $default .Values.tests.serviceAccount.name | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- default "default" .Values.tests.serviceAccount.name | trunc 63 | trimSuffix "-" -}}
{{- end -}}
{{- end }}

{{- define "event-aggregation-service.imagePullSecrets" -}}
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

{{- define "event-aggregation-service.tls-secret-name" -}}
{{- $defaultname := print "tls-cert-" (include "event-aggregation-service.fullname" .) -}}
{{- $name := default $defaultname .Values.httpProxy.tls.secretName }}
{{- printf "%s" $name | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Find the "default" client in openId.clientRegistrations. More than one entry
named "default" fails the render, since only one can supply the audience.
*/}}
{{- define "event-aggregation-service.findDefaultClient" -}}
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
{{- define "event-aggregation-service.jwtAudiences" -}}
{{- $additional := .Values.openId.additionalJwtAudience | default list -}}
{{- if not (kindIs "slice" $additional) -}}
{{- fail (printf "openId.additionalJwtAudience must be a YAML list of audiences, for example [\"api://my-api\"]; got kind %s (%v)." (kindOf $additional) $additional) -}}
{{- end -}}
{{- $audiences := list -}}
{{- range append $additional (include "event-aggregation-service.findDefaultClient" . | fromYaml).clientId -}}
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
{{- define "event-aggregation-service.principalSource" -}}
{{- .Values.principalSource | default "jwtUnverified" -}}
{{- end -}}

{{/*
A render-time copy of the auth checks the service runs at startup
(notification-common's AuthSettings validator, and the service's own
permissions.enabled-needs-permissions.endpoint check), so auth values the
service would refuse fail `helm template` and `helm upgrade` instead of
crash-looping the pods. The service's own Settings validators beyond the auth
checks mirrored here, and the library's CORS origin format check, are not
repeated. Prints nothing. jwtAudiences runs first, in every mode, so a
mistyped openId.additionalJwtAudience fails even where the audiences are not
rendered. permissions.enabled is read the way pydantic reads the rendered
string (pydanticBool): Go template truthiness would treat a quoted "false" as
true. A spelling pydantic cannot read counts as not enabled here, and the
service refuses it at startup.
*/}}
{{- define "event-aggregation-service.validateAuthSettings" -}}
{{- $_ := include "event-aggregation-service.jwtAudiences" . -}}
{{- $ps := include "event-aggregation-service.principalSource" . -}}
{{- $known := list "disabled" "jwtUnverified" "jwt" "opaque" "userInfoService" -}}
{{- if not (has $ps $known) -}}
{{- fail (printf "principalSource %q is not one of: %s." $ps (join ", " $known)) -}}
{{- end -}}
{{- $openIdUri := .Values.openId.openIdConfigurationUri -}}
{{- if and (eq $ps "jwt") (not $openIdUri) -}}
{{- fail "principalSource jwt needs openId.openIdConfigurationUri." -}}
{{- end -}}
{{- if and (eq $ps "jwt") (not (include "event-aggregation-service.jwtAudiences" .)) -}}
{{- fail "principalSource jwt needs at least one JWT audience: a default client registration in openId.clientRegistrations, or openId.additionalJwtAudience." -}}
{{- end -}}
{{- if and (eq $ps "opaque") (not $openIdUri) -}}
{{- fail "principalSource opaque needs openId.openIdConfigurationUri." -}}
{{- end -}}
{{- if and (eq $ps "userInfoService") (not .Values.userInfoService.uri) -}}
{{- fail "principalSource userInfoService needs userInfoService.uri." -}}
{{- end -}}
{{- $permissionsEnabled := eq (include "event-aggregation-service.pydanticBool" .Values.permissions.enabled) "true" -}}
{{- if and (eq $ps "disabled") $permissionsEnabled -}}
{{- fail "permissions.enabled requires an authenticated caller, but principalSource is disabled. Choose a principalSource that authenticates callers, or set permissions.enabled: false." -}}
{{- end -}}
{{- if and $permissionsEnabled (not .Values.permissions.endpoint) -}}
{{- fail "permissions.enabled needs permissions.endpoint, the permissions service the checks are made against. Set it, or set permissions.enabled: false." -}}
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
{{- define "event-aggregation-service.pydanticBool" -}}
{{- $text := toString . | lower -}}
{{- if has $text (list "true" "1" "yes" "on" "t" "y") -}}
true
{{- else if has $text (list "false" "0" "no" "off" "f" "n") -}}
false
{{- end -}}
{{- end -}}

{{/*
OMNI_EVENTS_CORS_ALLOW_ORIGINS as a JSON array. rest.corsAllowOrigins
must be null or a list of origin strings. The service answers every listed
origin with credentials allowed, so "*" and "null" (compared trimmed and
lower-cased, as the library compares them) would let pages the operator does
not control make credentialed calls; the service refuses both at startup, and
failing here keeps that out of a crash-loop. The origin format itself
(scheme://host[:port], no path) is checked only by the library, at startup.
*/}}
{{- define "event-aggregation-service.corsAllowOrigins" -}}
{{- $origins := .Values.rest.corsAllowOrigins -}}
{{- if not (or (kindIs "invalid" $origins) (kindIs "slice" $origins)) -}}
{{- fail (printf "rest.corsAllowOrigins must be a YAML list of origins, for example [\"https://app.example.com\"]; got kind %s." (kindOf $origins)) -}}
{{- end -}}
{{- range $origins -}}
{{- if kindIs "invalid" . -}}
{{- fail "rest.corsAllowOrigins contains a YAML null. List quoted origin strings such as \"https://app.example.com\"; the \"null\" origin is refused." -}}
{{- else if not (kindIs "string" .) -}}
{{- fail (printf "rest.corsAllowOrigins entries must be origin strings such as \"https://app.example.com\"; got %v (kind %s)." . (kindOf .)) -}}
{{- end -}}
{{- if has (lower (trim .)) (list "*" "null") -}}
{{- fail (printf "rest.corsAllowOrigins must not contain %q: the service allows credentials on CORS requests, so that origin would let pages you do not control make credentialed calls. List exact origins such as https://app.example.com, or leave it empty for no CORS." .) -}}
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
{{- define "event-aggregation-service.logLevel" -}}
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
{{- define "event-aggregation-service.traceSamplingRatio" -}}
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
service would refuse when its settings load. Messages name the field, never a
header value.
*/}}
{{- define "event-aggregation-service.accessLogHeaders" -}}
{{- $obs := .Values.observability | default dict -}}
{{- $headers := dig "logging" "access" "headers" dict $obs -}}
{{- if not (kindIs "map" $headers) -}}
{{- fail (printf "observability.logging.access.headers must be a map of record field name to request header name, such as {\"ua\": \"user-agent\"} (got a %s)" (kindOf $headers)) -}}
{{- end -}}
{{- range $field, $header := $headers -}}
{{- if not (kindIs "string" $header) -}}
{{- fail (printf "observability.logging.access.headers.%s must be a request header name (a string), not a %s" $field (kindOf $header)) -}}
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
(ACCESS_LOG_HOOKS.published_operations in
app/lib/observability/access_log_hooks.py); the chart tests tie the two
together. The access-records switch is read the way the service reads it
(pydanticBool), with an empty value counting as off.
*/}}
{{- define "event-aggregation-service.accessLogOperations" -}}
{{- $obs := .Values.observability | default dict -}}
{{- $published := list "batch_publish_events" "publish_event" -}}
{{- $enabled := eq (include "event-aggregation-service.pydanticBool" (dig "logging" "access" "enabled" false $obs)) "true" -}}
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
{{- define "event-aggregation-service.forwardHeaders" -}}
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
