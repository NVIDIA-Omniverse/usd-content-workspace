{{/*
SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
SPDX-License-Identifier: Apache-2.0

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.
*/}}

{{/*
Expand the name of the chart.
*/}}
{{- define "permissions.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Create a default fully qualified app name.
We truncate at 63 chars because some Kubernetes name fields are limited to this (by the DNS naming spec).
If release name contains chart name it will be used as a full name.
*/}}
{{- define "permissions.fullname" -}}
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
Create a string name to be used in the Service K8s object
*/}}
{{- define "permissions.servicename" -}}
{{- $name := default .Chart.Name .Values.service.nameOverride }}
{{- printf "%s" $name | trunc 63 | trimSuffix "-" }}
{{- end }}


{{/*
Create chart name and version as used by the chart label.
*/}}
{{- define "permissions.chart" -}}
{{- printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Common labels
*/}}
{{- define "permissions.labels" -}}
helm.sh/chart: {{ include "permissions.chart" . }}
{{ include "permissions.selectorLabels" . }}
{{- if .Chart.AppVersion }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
{{- end }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end }}

{{/*
Selector labels
*/}}
{{- define "permissions.selectorLabels" -}}
app.kubernetes.io/name: {{ include "permissions.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}

{{- define "permissions.smokeTestLabels" -}}
helm.sh/chart: {{ include "permissions.chart" . }}
app.kubernetes.io/name: {{ printf "%s-smoke-test" (include "permissions.name" .) | trunc 63 | trimSuffix "-" }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/component: smoke-test
{{- if .Chart.AppVersion }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
{{- end }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end }}

{{/*
Create the name of the service account to use
*/}}
{{- define "permissions.serviceAccountName" -}}
{{- if .Values.serviceAccount.create }}
{{- default (include "permissions.fullname" .) .Values.serviceAccount.name }}
{{- else }}
{{- default "default" .Values.serviceAccount.name }}
{{- end }}
{{- end }}

{{- define "permissions.imagePullSecrets" -}}
  {{- $pullSecrets := list }}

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
Create the TLS secret name with an SSL certificate
*/}}
{{- define "permissions.tlsSecretName" -}}
{{- $defaultname := print "tls-cert-" (include "permissions.fullname" .) -}}
{{- $name := default $defaultname .Values.httpProxy.tls.secretName }}
{{- printf "%s" $name | trunc 63 | trimSuffix "-" }}
{{- end }}


{{/*
Create JWT audience value from allowedJwtAudience. Renders an empty string
when no audiences are configured.
*/}}
{{- define "permissions.jwtAudience" -}}
{{-   $audience := list -}}
{{-   range .allowedJwtAudience -}}
{{-     $audience = append $audience . -}}
{{-   end -}}
{{-   $audience = $audience | sortAlpha | uniq -}}
{{-   print (join ", " $audience) -}}
{{- end -}}

{{/*
Create JWT issuers value from allowedJwtIssuers. Renders an empty string
when no issuers are configured so that `permission-auth` skips `iss` validation.
*/}}
{{- define "permissions.jwtIssuers" -}}
{{-   $issuers := list -}}
{{-   range .allowedJwtIssuers -}}
{{-     $issuers = append $issuers . -}}
{{-   end -}}
{{-   $issuers = $issuers | sortAlpha | uniq -}}
{{-   print (join ", " $issuers) -}}
{{- end -}}

{{/*
Fails rendering when more than one replica can run in postgres mode without
publishing and consuming change events. Each replica caches decisions and
metadata in memory, and only these events invalidate them on the replicas that
did not handle a write.
*/}}
{{- define "permissions.validateReplicaCacheInvalidation" -}}
{{- if ne .Values.database.type "config-file" -}}
{{-   $replicas := int64 .Values.replicaCount -}}
{{-   $source := "replicaCount" -}}
{{-   if .Values.autoscaling.enabled -}}
{{-     $replicas = (include "permissions.autoscalingReplicas" . | fromYaml).maxReplicas | int64 -}}
{{-     $source = "autoscaling.maxReplicas" -}}
{{-   end -}}
{{-   $publisherEnabled := and (kindIs "bool" .Values.notifications.publisher.enabled) .Values.notifications.publisher.enabled -}}
{{-   $consumerEnabled := and (kindIs "bool" .Values.notifications.consumer.enabled) .Values.notifications.consumer.enabled -}}
{{-   if and (gt $replicas 1) (not (and $publisherEnabled $consumerEnabled)) -}}
{{-     fail (printf "%s is %d, but running more than one replica in postgres mode requires notifications.publisher.enabled and notifications.consumer.enabled set to boolean true; without them, a replica keeps serving cached decisions after another replica changes policies or metadata" $source $replicas) -}}
{{-   end -}}
{{- end -}}
{{- end -}}

{{/*
Validated replica bounds of the HorizontalPodAutoscaler, rendered as YAML with
`minReplicas` and `maxReplicas`.
*/}}
{{- define "permissions.autoscalingReplicas" -}}
{{- range $name := list "minReplicas" "maxReplicas" -}}
{{-   if not (include "permissions.isSet" (get $.Values.autoscaling $name)) -}}
{{-     fail (printf "autoscaling.%s is required when autoscaling.enabled is true" $name) -}}
{{-   end -}}
{{- end -}}
{{- $minReplicas := include "permissions.positiveInteger" (dict "name" "autoscaling.minReplicas" "value" .Values.autoscaling.minReplicas) | int64 -}}
{{- $maxReplicas := include "permissions.positiveInteger" (dict "name" "autoscaling.maxReplicas" "value" .Values.autoscaling.maxReplicas) | int64 -}}
{{- if lt $maxReplicas $minReplicas -}}
{{-   fail (printf "autoscaling.maxReplicas (%d) must not be less than autoscaling.minReplicas (%d)" $maxReplicas $minReplicas) -}}
{{- end -}}
minReplicas: {{ $minReplicas }}
maxReplicas: {{ $maxReplicas }}
{{- end -}}

{{/*
Renders "true" when a value is set, that is, neither null nor an empty string.
*/}}
{{- define "permissions.isSet" -}}
{{- if and (not (kindIs "invalid" .)) (ne (toString .) "") -}}
true
{{- end -}}
{{- end -}}

{{/*
Renders `.value` as an integer, failing rendering unless it is a whole number
of at least 1. `.name` names the value in the error message.
*/}}
{{- define "permissions.positiveInteger" -}}
{{- $value := .value -}}
{{- if not (or (kindIs "float64" $value) (kindIs "int64" $value) (kindIs "int" $value)) -}}
{{-   fail (printf "%s must be a positive integer, got %q" .name (toString $value)) -}}
{{- end -}}
{{- if or (lt (float64 $value) 1.0) (ne (float64 $value) (float64 (int64 $value))) -}}
{{-   fail (printf "%s must be a positive integer, got %v" .name $value) -}}
{{- end -}}
{{- int64 $value -}}
{{- end -}}

{{/*
Pod topology spread constraints from `topologySpreadConstraints`. A constraint
without `labelSelector` gets one that matches the pods of this release.
*/}}
{{- define "permissions.topologySpreadConstraints" -}}
{{- $constraints := list -}}
{{- range .Values.topologySpreadConstraints -}}
{{-   $constraint := deepCopy . -}}
{{-   if not $constraint.labelSelector -}}
{{-     $_ := set $constraint "labelSelector" (dict "matchLabels" (include "permissions.selectorLabels" $ | fromYaml)) -}}
{{-   end -}}
{{-   $constraints = append $constraints $constraint -}}
{{- end -}}
{{- with $constraints -}}
{{- toYaml . -}}
{{- end -}}
{{- end -}}

{{/*
Renders a PodDisruptionBudget `minAvailable` or `maxUnavailable` value: a whole
number of pods of at least 0, or a quoted percentage such as "50%". `.name`
names the value in the error message.
*/}}
{{- define "permissions.disruptionBudgetValue" -}}
{{- $value := .value -}}
{{- if kindIs "string" $value -}}
{{-   if not (regexMatch "^(100|[1-9]?[0-9])%$" $value) -}}
{{-     fail (printf "%s must be a number of pods or a percentage from \"0%%\" to \"100%%\", got %q" .name $value) -}}
{{-   end -}}
{{-   quote $value -}}
{{- else if and (or (kindIs "float64" $value) (kindIs "int64" $value) (kindIs "int" $value)) (ge (float64 $value) 0.0) (eq (float64 $value) (float64 (int64 $value))) -}}
{{-   int64 $value -}}
{{- else -}}
{{-   fail (printf "%s must be a number of pods or a percentage from \"0%%\" to \"100%%\", got %v" .name $value) -}}
{{- end -}}
{{- end -}}