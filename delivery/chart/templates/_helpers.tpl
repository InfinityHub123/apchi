{{/*
A properties file from the configuration as `key=value` lines, as JSON. A secret value -- a
Vault Plugin placeholder -- becomes `${ENV:...}`, recorded in .env, because these lines land in
ConfigMaps. A property the platform owns fails the render.
Called with (dict "root" $ "path" "server/config.properties" "env" $env).
*/}}
{{- define "apchi.lines" -}}
{{- $lines := list -}}
{{- range $line := splitList "\n" (.root.Files.Get (printf "config/%s" .path)) -}}
{{- $line = trim $line -}}
{{- if and $line (not (hasPrefix "#" $line)) -}}
{{- $pair := regexSplit "=" $line 2 -}}
{{- $key := trim (index $pair 0) -}}
{{- $value := trim (index $pair 1) -}}
{{- if or (has $key $.root.Values.owned) (hasPrefix "http-server.authentication." $key) -}}
{{- fail (printf "%s: %s is set by the platform" $.path $key) -}}
{{- end -}}
{{- if contains "<path:" $value -}}
{{- $name := printf "APCHI_%s" (sha256sum (printf "%s/%s" $.path $key) | trunc 12 | upper) -}}
{{- $_ := set $.env $name $value -}}
{{- $value = printf "${ENV:%s}" $name -}}
{{- end -}}
{{- $lines = append $lines (printf "%s=%s" $key $value) -}}
{{- end -}}
{{- end -}}
{{- toJson $lines -}}
{{- end -}}

{{/* Every server file's lines, by file, and the secrets they name, as JSON. */}}
{{- define "apchi.server" -}}
{{- $env := dict -}}
{{- $files := dict -}}
{{- range $name := list "config" "coordinator" "worker" "node" "log" "event-listener" -}}
{{- $lines := include "apchi.lines" (dict "root" $ "path" (printf "server/%s.properties" $name) "env" $env) | fromJsonArray -}}
{{- $_ := set $files $name $lines -}}
{{- end -}}
{{- toJson (dict "files" $files "env" $env) -}}
{{- end -}}

{{/* The files under a directory of the configuration, by name. */}}
{{- define "apchi.directory" -}}
{{- $found := dict -}}
{{- range $path, $_ := .root.Files.Glob (printf "config/%s/*" .directory) -}}
{{- $_ := set $found (base $path) ($.root.Files.Get $path) -}}
{{- end -}}
{{- toJson $found -}}
{{- end -}}
