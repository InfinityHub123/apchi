{{/* This release's Trino, named as the official chart's own `trino.fullname` names it. */}}
{{- define "apchi.trino" -}}
{{- $trino := .Values.trino | default dict -}}
{{- if $trino.fullnameOverride -}}
{{- $trino.fullnameOverride | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- $name := default "trino" $trino.nameOverride -}}
{{- if eq .Release.Name $name -}}{{ $name }}{{- else -}}{{ printf "%s-%s" .Release.Name $name | trunc 63 | trimSuffix "-" }}{{- end -}}
{{- end -}}
{{- end -}}

{{/* A script from files/, rendered with this release's values. */}}
{{- define "apchi.script" -}}
{{- tpl (.root.Files.Get (printf "files/%s.sh" .name)) .root -}}
{{- end -}}
