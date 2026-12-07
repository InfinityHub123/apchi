{{- define "apchi.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{- define "apchi.fullname" -}}
{{- if contains .Chart.Name .Release.Name -}}
{{- .Release.Name | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- printf "%s-%s" .Release.Name .Chart.Name | trunc 63 | trimSuffix "-" -}}
{{- end -}}
{{- end -}}

{{- define "apchi.labels" -}}
app.kubernetes.io/name: {{ include "apchi.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" }}
{{- end -}}

{{/*
Identifies the release. Never used alone as a selector: the release has more than one
workload in it when mongodb.deploy is on, and a Service selecting on these alone sent
half the API traffic to MongoDB. Always pair it with a component.
*/}}
{{- define "apchi.selectorLabels" -}}
app.kubernetes.io/name: {{ include "apchi.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end -}}

{{- define "apchi.apiSelectorLabels" -}}
{{ include "apchi.selectorLabels" . }}
app.kubernetes.io/component: api
{{- end -}}

{{- define "apchi.mongoSelectorLabels" -}}
{{ include "apchi.selectorLabels" . }}
app.kubernetes.io/component: mongodb
{{- end -}}

{{- define "apchi.serviceAccountName" -}}
{{- if .Values.serviceAccount.create -}}
{{- default (include "apchi.fullname" .) .Values.serviceAccount.name -}}
{{- else -}}
{{- default "default" .Values.serviceAccount.name -}}
{{- end -}}
{{- end -}}

{{- define "apchi.mongoName" -}}
{{- printf "%s-mongodb" (include "apchi.fullname" .) | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{/*
The MongoDB Apchi talks to. An explicit uri always wins, so a chart that also deploys
the dev MongoDB can still be pointed somewhere else; with neither, the install fails
rather than starting an Apchi that cannot keep a Snapshot.
*/}}
{{- define "apchi.mongoUri" -}}
{{- if .Values.mongodb.uri -}}
{{- .Values.mongodb.uri -}}
{{- else if .Values.mongodb.deploy -}}
{{- if .Values.mongodb.tls.existingSecret -}}
{{- /* The bundled MongoDB serves plaintext, so TLS files against it would make Apchi
       attempt a handshake nothing answers -- a crash at startup, with the cause two
       values apart. Said here instead. */ -}}
{{- fail "mongodb.tls is set but mongodb.deploy=true runs a plaintext MongoDB with no certificate. Point mongodb.uri at the TLS MongoDB instead, or clear mongodb.tls" -}}
{{- end -}}
{{- printf "mongodb://%s:27017" (include "apchi.mongoName" .) -}}
{{- else -}}
{{- fail "set mongodb.uri to your MongoDB, or mongodb.deploy=true to run one alongside Apchi for trying it out" -}}
{{- end -}}
{{- end -}}

{{/*
The mode of Apchi's own credential mounts, on every platform: under restrictedPodSecurity the
group that makes it readable is the one OpenShift gives the pod at admission.
*/}}
{{- define "apchi.credentialFileMode" -}}
{{- .Values.pod.credentialFileMode -}}
{{- end }}

{{/*
The Trino cluster. Its names are fixed by trino.name rather than derived from the release,
because Apchi reads its coordinator and worker Deployments by name and the Validation pod reads
the coordinator's image -- one value for all of them, and Apchi is configured from the same
helpers below, so the two cannot disagree.
*/}}
{{- define "trino.fullname" -}}
{{- $name := .Values.trino.name -}}
{{- with .cluster }}{{ with .name }}{{ $name = printf "%s-%s" $name . }}{{ end }}{{ end -}}
{{- $name | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{/*
The clusters this chart runs, as JSON: trino.clusters identical replicas of one Trino, named a,
b, c in the order an Apply rolls them out. One is today's install, under no name at all.
*/}}
{{- define "trino.clusters" -}}
{{- $count := int .Values.trino.clusters -}}
{{- if or (lt $count 1) (gt $count 26) }}
{{- fail (printf "trino.clusters is %d: between 1 and 26" $count) }}
{{- end }}
{{- if gt $count 1 }}
{{- with .Values.gateway.backendName }}
{{- if not (contains "{cluster}" .) }}
{{- fail (printf "gateway.backendName is %q: with more than one cluster it needs {cluster}, the replica's letter, or every cluster gets the same name" .) }}
{{- end }}
{{- end }}
{{- end }}
{{- $clusters := list -}}
{{- if eq $count 1 }}
{{- $clusters = list (dict) -}}
{{- else }}
{{- range $i := until $count }}
{{- $clusters = append $clusters (dict "name" (substr $i (add1 $i | int) "abcdefghijklmnopqrstuvwxyz")) -}}
{{- end }}
{{- end }}
{{- toJson $clusters -}}
{{- end -}}

{{/*
Where a role's pods are scheduled: the role's own affinity when it sets one. Otherwise, with
several clusters, each cluster's pods together and the clusters apart, across
trino.clusterTopologyKey -- preferred rather than required, so a cluster with fewer zones than
Trino clusters still schedules every one. Takes (dict "root" $ "role" "coordinator|worker").
*/}}
{{- define "trino.affinity" -}}
{{- $root := .root -}}
{{- $own := (index $root.Values.trino .role).affinity -}}
{{- if $own }}
affinity: {{- toYaml $own | nindent 2 }}
{{- else if and $root.cluster $root.cluster.name }}
{{- $selector := dict "app.kubernetes.io/name" "trino" "app.kubernetes.io/instance" $root.Release.Name }}
affinity:
  podAffinity:
    preferredDuringSchedulingIgnoredDuringExecution:
      - weight: 100
        podAffinityTerm:
          topologyKey: {{ $root.Values.trino.clusterTopologyKey }}
          labelSelector:
            matchLabels: {{- toYaml (merge (dict "apchi/cluster" $root.cluster.name) $selector) | nindent 14 }}
  podAntiAffinity:
    preferredDuringSchedulingIgnoredDuringExecution:
      - weight: 100
        podAffinityTerm:
          topologyKey: {{ $root.Values.trino.clusterTopologyKey }}
          labelSelector:
            matchLabels: {{- toYaml $selector | nindent 14 }}
            matchExpressions:
              - {key: apchi/cluster, operator: NotIn, values: [{{ $root.cluster.name }}]}
{{- end }}
{{- end -}}

{{/*
How a cluster is exposed: expose.trino, with the cluster's name added to the host's first label
-- trino.example.com becomes trino-a.example.com, trino-b.example.com.
*/}}
{{- define "trino.exposure" -}}
{{- $e := deepCopy .Values.expose.trino -}}
{{- if contains "{cluster}" ($e.host | default "") }}
{{- $_ := set $e "host" (replace "{cluster}" (include "trino.clusterLetter" .) $e.host) -}}
{{- else if and $e.host .cluster .cluster.name }}
{{- $labels := splitList "." $e.host -}}
{{- $_ := set $e "host" (join "." (prepend (rest $labels) (printf "%s-%s" (first $labels) .cluster.name))) -}}
{{- end -}}
{{- toJson $e -}}
{{- end -}}

{{/*
The letter a template's {cluster} stands for: the cluster's own, and a when there is only one.
*/}}
{{- define "trino.clusterLetter" -}}
{{- with .cluster }}{{ .name | default "a" }}{{ else }}a{{ end -}}
{{- end -}}

{{/*
The name a cluster's backend has in Trino Gateway, which is the Gateway's key and so must be
unique across everything it fronts: gateway.backendName, else the cluster's host, else its own
name when it is not exposed.
*/}}
{{- define "trino.gatewayBackend" -}}
{{- if .Values.gateway.backendName -}}
{{- replace "{cluster}" (include "trino.clusterLetter" .) .Values.gateway.backendName -}}
{{- else -}}
{{- (include "trino.exposure" . | fromJson).host | default (include "trino.fullname" .) -}}
{{- end -}}
{{- end -}}

{{/*
What Apchi is told about the clusters: each one's name, coordinator URL and Deployments, by the
same helpers that name them.
*/}}
{{- define "apchi.clusters" -}}
{{- $out := list -}}
{{- range (include "trino.clusters" . | fromJsonArray) }}
{{- $ctx := merge (dict "cluster" .) (omit $ "cluster") -}}
{{- $cluster := dict
  "name" (include "trino.fullname" $ctx)
  "url" (include "trino.discoveryUri" $ctx)
  "coordinator_deployment_name" (include "trino.coordinatorName" $ctx)
  "worker_deployment_name" (include "trino.workerName" $ctx)
  "gateway_name" (include "trino.gatewayBackend" $ctx) -}}
{{- with include "trino.externalUrl" $ctx }}{{ $_ := set $cluster "external_url" . }}{{ end -}}
{{- $out = append $out $cluster -}}
{{- end }}
{{- toJson $out -}}
{{- end -}}

{{/*
Where clients outside the namespace reach a cluster -- its Route or Ingress, always TLS -- and so
the address Trino Gateway knows it by. Empty when it is not exposed.
*/}}
{{- define "trino.externalUrl" -}}
{{- with (include "trino.exposure" . | fromJson).host }}https://{{ . }}{{ end -}}
{{- end -}}

{{- define "trino.labels" -}}
app.kubernetes.io/name: trino
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/version: {{ .Values.trino.image.tag | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" }}
{{- end -}}

{{- define "trino.selectorLabels" -}}
app.kubernetes.io/name: trino
app.kubernetes.io/instance: {{ .Release.Name }}
{{- with .cluster }}{{ with .name }}
apchi/cluster: {{ . }}
{{- end }}{{ end }}
{{- end -}}

{{- define "trino.image" -}}
{{ .Values.trino.image.repository }}:{{ .Values.trino.image.tag }}
{{- end -}}

{{- define "trino.coordinatorName" -}}
{{- printf "%s-coordinator" (include "trino.fullname" .) | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{- define "trino.workerName" -}}
{{- printf "%s-worker" (include "trino.fullname" .) | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{/*
The discovery URI every node registers with. It is the coordinator Service, so a worker
that restarts finds the coordinator again without knowing a pod IP.
*/}}
{{- define "trino.discoveryUri" -}}
{{- printf "http://%s:%d" (include "trino.fullname" .) (int .Values.trino.service.port) -}}
{{- end -}}

{{/*
Whether the coordinator serves HTTPS, and so authenticates whoever comes to it there.
Non-empty means yes.
*/}}
{{- define "trino.https" -}}
{{- if .Values.trino.https.enabled -}}true{{- end -}}
{{- end -}}

{{/*
Where the coordinator finds the CA that client certificates are checked against.
*/}}
{{- define "trino.clientCa" -}}/data/trino-https/client-ca.pem{{- end -}}

{{/*
What every pod trusts. Both optional: unset renders nothing at all. Each pod that gets them
mounts them at the same two paths, which are also Apchi's own constants (app.config), so the
Validation pod Apchi creates matches.
*/}}
{{/*
Whether Trino's client CA comes from a Secret or ConfigMap of its own rather than from the
server certificate's Secret.
*/}}
{{- define "trino.ownClientCa" -}}
{{- $s := .Values.trino.https.clientCa | default dict -}}
{{- if and $s.existingSecret $s.configMap -}}
{{- fail "trino.https.clientCa: set existingSecret or configMap, not both" -}}
{{- end -}}
{{- if or $s.existingSecret $s.configMap -}}true{{- end -}}
{{- end -}}

{{- define "apchi.hasCaBundle" -}}
{{- $s := .Values.caBundle -}}
{{- if and $s.existingSecret $s.configMap -}}
{{- fail "caBundle: set existingSecret or configMap, not both" -}}
{{- end -}}
{{- if or $s.existingSecret $s.configMap -}}true{{- end -}}
{{- end -}}

{{- define "apchi.hasTruststore" -}}
{{- $s := .Values.javaTruststore -}}
{{- if and $s.existingSecret $s.configMap -}}
{{- fail "javaTruststore: set existingSecret or configMap, not both" -}}
{{- end -}}
{{- if and $s.password.existingSecret (not $s.password.key) -}}
{{- fail "javaTruststore.password: key is required with existingSecret" -}}
{{- end -}}
{{- if or $s.existingSecret $s.configMap -}}true{{- end -}}
{{- end -}}

{{/* One key of a ConfigMap or a Secret, under a fixed filename. */}}
{{- define "apchi.trustVolumeSource" -}}
{{- if .source.existingSecret -}}
secret:
  secretName: {{ .source.existingSecret | quote }}
  items:
    - {key: {{ .source.key | quote }}, path: {{ .path }}}
{{- else -}}
configMap:
  name: {{ .source.configMap | quote }}
  items:
    - {key: {{ .source.key | quote }}, path: {{ .path }}}
{{- end -}}
{{- end -}}

{{/* Called with (dict "root" $ "java" <bool>): the truststore only for pods that run Java. */}}
{{- define "apchi.trustVolumes" -}}
{{- $root := .root -}}
{{- if include "apchi.hasCaBundle" $root }}
- name: ca-bundle
  {{- include "apchi.trustVolumeSource" (dict "source" $root.Values.caBundle "path" "ca-bundle.crt") | nindent 2 }}
{{- end }}
{{- if and .java (include "apchi.hasTruststore" $root) }}
- name: java-truststore
  {{- include "apchi.trustVolumeSource" (dict "source" $root.Values.javaTruststore "path" "cacerts") | nindent 2 }}
{{- end }}
{{- end -}}

{{/*
The bundle as one file, at the path RHEL-based images read their system trust from -- which
replaces the image's own bundle there rather than adding to it. In trinodb/trino that path is a
symlink to /etc/pki/ca-trust/extracted/pem/tls-ca-bundle.pem, and the kubelet mounts onto the
target: both paths then hold this bundle, though `ls` still shows the link. Measured. The truststore as a
directory, so a changed Secret or ConfigMap is projected into the pod without recreating it;
Java still reads it only at startup.
*/}}
{{- define "apchi.trustMounts" -}}
{{- $root := .root -}}
{{- if include "apchi.hasCaBundle" $root }}
- name: ca-bundle
  mountPath: /etc/pki/tls/certs/ca-bundle.crt
  subPath: ca-bundle.crt
  readOnly: true
{{- end }}
{{- if and .java (include "apchi.hasTruststore" $root) }}
- name: java-truststore
  mountPath: /etc/pki/java/truststore
  readOnly: true
{{- end }}
{{- end -}}

{{/* The same two, as the JSON settings Apchi builds its Validation pod from. */}}
{{- define "apchi.validationCaBundle" -}}
{{- $s := .Values.caBundle -}}
{{- if $s.existingSecret -}}
{{- dict "secret" $s.existingSecret "key" $s.key | toJson -}}
{{- else -}}
{{- dict "config_map" $s.configMap "key" $s.key | toJson -}}
{{- end -}}
{{- end -}}

{{- define "apchi.validationTruststore" -}}
{{- $s := .Values.javaTruststore -}}
{{- $d := ternary (dict "secret" $s.existingSecret) (dict "config_map" $s.configMap) (ne $s.existingSecret "") -}}
{{- $_ := set $d "key" $s.key -}}
{{- if $s.password.existingSecret -}}
{{- $_ := set $d "password_secret" $s.password.existingSecret -}}
{{- $_ := set $d "password_key" $s.password.key -}}
{{- end -}}
{{- $d | toJson -}}
{{- end -}}

{{/*
Route or Ingress. `auto` asks the API being installed into, which only `helm install` and
`helm upgrade` can do: `helm template` and GitOps renderers see no cluster, find no Route API,
and would always choose an Ingress -- so they set `route` or `ingress` outright.
*/}}
{{- define "trino.httpsKeystore" -}}/data/trino-https/keystore.pem{{- end -}}

{{- define "apchi.exposeKind" -}}
{{- $kind := .Values.expose.kind -}}
{{- if eq $kind "auto" -}}
{{- if .Capabilities.APIVersions.Has "route.openshift.io/v1/Route" -}}route{{- else -}}ingress{{- end -}}
{{- else if has $kind (list "route" "ingress") -}}
{{- $kind -}}
{{- else -}}
{{- fail (printf "expose.kind must be auto, route or ingress, not %q" $kind) -}}
{{- end -}}
{{- end -}}

{{/*
Whether Trino is exposed through something that ends TLS in front of it. Trino then sees
plain HTTP from the router and, without trusting X-Forwarded-Proto, refuses password and
OAuth authentication as insecure.
*/}}
{{- define "trino.behindTlsProxy" -}}
{{- $e := .Values.expose.trino -}}
{{- if and $e.host (ne ($e.termination | default "edge") "passthrough") -}}true{{- end -}}
{{- end -}}

{{/*
Whether Trino believes X-Forwarded-* headers: trino.processForwarded when set, otherwise behind
a router that terminates TLS.
*/}}
{{- define "trino.processForwarded" -}}
{{- $set := .Values.trino.processForwarded -}}
{{- if kindIs "bool" $set -}}{{ if $set }}true{{ end }}{{- else if include "trino.behindTlsProxy" . -}}true{{- end -}}
{{- end -}}

{{/*
The CA a `reencrypt` Route verifies its backend with: the value given, or the chart's
caBundle as it exists in the cluster. `lookup` sees the cluster only on install and upgrade,
so a rendered manifest carries no CA and the router falls back to the service CA.
*/}}
{{- define "apchi.reencryptCa" -}}
{{- $root := .root -}}
{{- if .exposure.destinationCACertificate -}}
{{- .exposure.destinationCACertificate -}}
{{- else if include "apchi.hasCaBundle" $root -}}
{{- $s := $root.Values.caBundle -}}
{{- if $s.configMap -}}
{{- $found := lookup "v1" "ConfigMap" $root.Release.Namespace $s.configMap -}}
{{- if $found -}}{{- index ($found.data | default dict) $s.key | default "" -}}{{- end -}}
{{- else -}}
{{- $found := lookup "v1" "Secret" $root.Release.Namespace $s.existingSecret -}}
{{- if $found -}}{{- index ($found.data | default dict) $s.key | default "" | b64dec -}}{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{/*
The annotations an Ingress controller needs for the terminations Ingress has no field for.
Only the controllers named; any other takes its own through `annotations`.
*/}}
{{- define "apchi.ingressTerminationAnnotations" -}}
{{- $controller := .controller -}}
{{- if eq .termination "passthrough" -}}
{{- if eq $controller "nginx" }}
nginx.ingress.kubernetes.io/ssl-passthrough: "true"
{{- else if eq $controller "haproxy" }}
haproxy.org/ssl-passthrough: "true"
{{- end }}
{{- else if eq .termination "reencrypt" -}}
{{- if eq $controller "nginx" }}
nginx.ingress.kubernetes.io/backend-protocol: "HTTPS"
{{- else if eq $controller "haproxy" }}
haproxy.org/server-ssl: "true"
{{- end }}
{{- end -}}
{{- end -}}

{{/*
One Route or one Ingress in front of one Service, or nothing when no host is set. `edge`
reaches the Service's `http` port; `passthrough` and `reencrypt` reach `https`, because the
router then speaks TLS to the pod.
*/}}
{{- define "apchi.exposure" -}}
{{- $root := .root -}}
{{- $e := .exposure -}}
{{- if $e.host }}
{{- $termination := $e.termination | default "edge" -}}
{{- if not (has $termination (list "edge" "passthrough" "reencrypt")) -}}
{{- fail (printf "expose.%s.termination must be edge, passthrough or reencrypt, not %q" .component $termination) -}}
{{- end -}}
{{- /* edge ends TLS at the router and reaches the pod on its HTTP port, which beside HTTPS
takes the name a client sends and is kept to the namespace. */ -}}
{{- if and (eq .component "trino") (eq $termination "edge") .https -}}
{{- fail "expose.trino.termination edge would bring outside clients to Trino's HTTP port, which beside HTTPS trusts the user name it is sent and is kept to the namespace. Use passthrough, which carries a client's certificate to Trino, or reencrypt, which ends it at the router and so suits password sign-in only." -}}
{{- end -}}
{{- if and (ne $termination "edge") (not .https) -}}
{{- if eq .component "trino" -}}
{{- fail (printf "expose.trino.termination %s sends TLS to the pod: set trino.https.enabled and trino.https.existingSecret, or use edge." $termination) -}}
{{- else -}}
{{- fail (printf "expose.%s.termination %s sends TLS to the pod: set https.enabled and https.existingSecret, or use edge." .component $termination) -}}
{{- end -}}
{{- end -}}
{{- $port := ternary "http" "https" (eq $termination "edge") -}}
{{- $controller := $root.Values.expose.ingress.controller -}}
{{- if not (has $controller (list "" "nginx" "haproxy")) -}}
{{- fail (printf "expose.ingress.controller must be nginx, haproxy or empty, not %q" $controller) -}}
{{- end }}
---
{{- if eq (include "apchi.exposeKind" $root) "route" }}
apiVersion: route.openshift.io/v1
kind: Route
metadata:
  name: {{ .name }}
  labels: {{- .labels | nindent 4 }}
  {{- with $e.annotations }}
  annotations: {{- toYaml . | nindent 4 }}
  {{- end }}
spec:
  host: {{ $e.host | quote }}
  to:
    kind: Service
    name: {{ .service }}
    weight: 100
  port:
    targetPort: {{ $port }}
  tls:
    termination: {{ $termination }}
    {{- if ne $termination "passthrough" }}
    insecureEdgeTerminationPolicy: Redirect
    {{- end }}
    {{- if eq $termination "reencrypt" }}
    {{- with include "apchi.reencryptCa" (dict "root" $root "exposure" $e) }}
    destinationCACertificate: |
      {{- . | trim | nindent 6 }}
    {{- end }}
    {{- end }}
  wildcardPolicy: None
{{- else }}
{{- $annotations := include "apchi.ingressTerminationAnnotations" (dict "controller" $controller "termination" $termination) | fromYaml | default dict }}
{{- $annotations = merge (deepCopy ($e.annotations | default dict)) $annotations }}
apiVersion: networking.k8s.io/v1
kind: Ingress
metadata:
  name: {{ .name }}
  labels: {{- .labels | nindent 4 }}
  {{- with $annotations }}
  annotations: {{- toYaml . | nindent 4 }}
  {{- end }}
spec:
  {{- with $root.Values.expose.ingress.className }}
  ingressClassName: {{ . | quote }}
  {{- end }}
  {{- if ne $termination "passthrough" }}
  tls:
    - hosts: [{{ $e.host | quote }}]
      {{- with $e.tlsSecret }}
      secretName: {{ . | quote }}
      {{- end }}
  {{- end }}
  rules:
    - host: {{ $e.host | quote }}
      http:
        paths:
          - path: /
            pathType: Prefix
            backend:
              service:
                name: {{ .service }}
                port:
                  name: {{ $port }}
{{- end }}
{{- end }}
{{- end -}}

{{/*
Bytes, from a size in one of three notations, so the chart can check that sizing fits before
anything is rolled out. Takes (dict "value" "2G" "kind" "java|trino|k8s" "name" "the.value").

- java:  -Xmx's units, powers of 1024: k, m, g, t (either case), or plain bytes.
- trino: Trino's DataSize, powers of 1024: B, kB, MB, GB, TB, PB.
- k8s:   a Kubernetes quantity: Ki, Mi, Gi, Ti (1024) or k, M, G, T (1000), or plain bytes.
*/}}
{{- define "apchi.bytes" -}}
{{- $v := toString .value | trim -}}
{{- if not (regexMatch "^[0-9]+(\\.[0-9]+)?[A-Za-z]*$" $v) -}}
{{- fail (printf "%s: %q is not a size" .name $v) -}}
{{- end -}}
{{- $n := regexReplaceAll "^([0-9.]+)([A-Za-z]*)$" $v "${1}" | float64 -}}
{{- $u := regexReplaceAll "^([0-9.]+)([A-Za-z]*)$" $v "${2}" -}}
{{- $units := dict -}}
{{- if eq .kind "java" -}}
{{- $units = dict "" 1.0 "k" 1024.0 "K" 1024.0 "m" 1048576.0 "M" 1048576.0 "g" 1073741824.0 "G" 1073741824.0 "t" 1099511627776.0 "T" 1099511627776.0 -}}
{{- else if eq .kind "trino" -}}
{{- $units = dict "B" 1.0 "kB" 1024.0 "MB" 1048576.0 "GB" 1073741824.0 "TB" 1099511627776.0 "PB" 1125899906842624.0 -}}
{{- else -}}
{{- $units = dict "" 1.0 "Ki" 1024.0 "Mi" 1048576.0 "Gi" 1073741824.0 "Ti" 1099511627776.0 "k" 1000.0 "M" 1000000.0 "G" 1000000000.0 "T" 1000000000000.0 -}}
{{- end -}}
{{- if not (hasKey $units $u) -}}
{{- fail (printf "%s: %q has a unit %q that is not one of %s" .name $v $u (keys $units | sortAlpha | join ", ")) -}}
{{- end -}}
{{- mulf $n (get $units $u) -}}
{{- end -}}

{{/*
A role's sizing, checked: the heap has to fit the container's memory limit, and query memory
plus headroom has to fit the heap. Trino refuses the second at startup anyway -- "Invalid
memory configuration" -- but a render that fails costs nothing, and a rollout that stalls on
it costs a stuck Deployment. Takes (dict "root" . "role" "coordinator|worker").
*/}}
{{- define "trino.checkSizing" -}}
{{- $role := index .root.Values.trino .role -}}
{{- $p := printf "trino.%s" .role -}}
{{- $heapName := printf "%s.jvm.maxHeapSize" $p -}}
{{- $heap := include "apchi.bytes" (dict "value" (required (printf "%s is required" $heapName) $role.jvm.maxHeapSize) "kind" "java" "name" $heapName) | float64 -}}
{{- $perNodeName := printf "%s.memory.maxMemoryPerNode" $p -}}
{{- $perNode := include "apchi.bytes" (dict "value" (required (printf "%s is required" $perNodeName) $role.memory.maxMemoryPerNode) "kind" "trino" "name" $perNodeName) | float64 -}}
{{- $headroomName := printf "%s.memory.heapHeadroomPerNode" $p -}}
{{- $headroom := include "apchi.bytes" (dict "value" (required (printf "%s is required" $headroomName) $role.memory.heapHeadroomPerNode) "kind" "trino" "name" $headroomName) | float64 -}}
{{- if gt (addf $perNode $headroom) $heap -}}
{{- fail (printf "%s + %s (%s + %s) is larger than the heap %s (%s); Trino refuses to start with that" $perNodeName $headroomName $role.memory.maxMemoryPerNode $role.memory.heapHeadroomPerNode $heapName $role.jvm.maxHeapSize) -}}
{{- end -}}
{{- with (($role.resources).limits).memory -}}
{{- $limit := include "apchi.bytes" (dict "value" . "kind" "k8s" "name" (printf "%s.resources.limits.memory" $p)) | float64 -}}
{{- if gt $heap $limit -}}
{{- fail (printf "%s (%s) is larger than %s.resources.limits.memory (%s); the pod would be OOM-killed under load" $heapName $role.jvm.maxHeapSize $p .) -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{/*
A role's JVM and sizing, as the pod's environment. The heap and every tuning flag travel in
JDK_JAVA_OPTIONS, which the java launcher reads itself; jvm.config carries none, because it is
read after this variable and its last -Xmx would win (measured). Query memory travels in the
three variables the rendered config.properties refers to by ${ENV:...}, and each is always
set: a reference to an unset one stops Trino with "Environment variable is not set".

The truststore password, when there is one, comes first, so that $(TRUSTSTORE_PASSWORD) in the
options below expands: Kubernetes expands a reference only to a variable defined earlier.
Takes (dict "root" . "role" "coordinator|worker").
*/}}
{{- define "trino.jvmEnv" -}}
{{- $root := .root -}}
{{- $role := index $root.Values.trino .role -}}
{{- include "trino.checkSizing" . -}}
{{- $options := list (printf "-Xmx%s" $role.jvm.maxHeapSize) "-XX:+UseG1GC" "-XX:+ExitOnOutOfMemoryError" "-XX:-OmitStackTraceInFastThrow" -}}
{{- $options = concat $options ($role.jvm.extraArgs | default list) -}}
{{- $p := $root.Values.javaTruststore.password -}}
{{- if and (include "apchi.hasTruststore" $root) $p.existingSecret }}
- name: TRUSTSTORE_PASSWORD
  valueFrom:
    secretKeyRef:
      name: {{ $p.existingSecret | quote }}
      key: {{ $p.key | quote }}
{{- $options = append $options "-Djavax.net.ssl.trustStorePassword=$(TRUSTSTORE_PASSWORD)" -}}
{{- end }}
- name: JDK_JAVA_OPTIONS
  value: {{ join " " $options | quote }}
{{- if eq .role "coordinator" }}
- name: TRINO_QUERY_MAX_MEMORY
  value: {{ required "trino.coordinator.memory.queryMaxMemory is required" $role.memory.queryMaxMemory | quote }}
{{- end }}
- name: TRINO_QUERY_MAX_MEMORY_PER_NODE
  value: {{ $role.memory.maxMemoryPerNode | quote }}
- name: TRINO_MEMORY_HEAP_HEADROOM_PER_NODE
  value: {{ $role.memory.heapHeadroomPerNode | quote }}
# What both roles sign internal requests with. Apchi creates the
# Secret on its first start; the pod waits for it until then.
- name: TRINO_INTERNAL_SHARED_SECRET
  valueFrom:
    secretKeyRef:
      name: {{ $root.Values.secrets.sharedSecret | quote }}
      key: internal-communication.shared-secret
{{- end -}}

{{/*
The workers' termination grace period, checked against the drain it has to outlast: Trino waits
its grace period, lets its tasks finish, and waits it again, so anything under twice that ends
the drain early -- the tasks it was letting finish with it.
*/}}
{{- define "trino.workerTerminationGrace" -}}
{{- $grace := int (required "trino.worker.gracefulShutdown.gracePeriodSeconds is required" .Values.trino.worker.gracefulShutdown.gracePeriodSeconds) -}}
{{- $termination := int (required "trino.worker.terminationGracePeriodSeconds is required" .Values.trino.worker.terminationGracePeriodSeconds) -}}
{{- if lt $grace 1 -}}
{{- fail "trino.worker.gracefulShutdown.gracePeriodSeconds must be at least 1" -}}
{{- end -}}
{{- if lt $termination (mul 2 $grace) -}}
{{- fail (printf "trino.worker.terminationGracePeriodSeconds (%d) is less than twice trino.worker.gracefulShutdown.gracePeriodSeconds (%d): Kubernetes would kill a worker before its drain can finish" $termination $grace) -}}
{{- end -}}
{{- $termination -}}
{{- end -}}

{{/*
A container's securityContext: what Kubernetes' "restricted" Pod Security level demands of
every container, and what OpenShift's restricted-v2 sets anyway. Both images run as a non-root
user already -- Apchi as 10001, Trino as 1000 -- so nothing here changes what runs, only what
the container may ask for.
*/}}
{{- define "apchi.containerSecurity" -}}
securityContext:
  allowPrivilegeEscalation: false
  capabilities: {drop: [ALL]}
  runAsNonRoot: true
  seccompProfile: {type: RuntimeDefault}
{{- end -}}

{{/*
The same for a Trino container, which also needs its uid stated: the image names its user
`trino` rather than a number, and with runAsNonRoot the kubelet cannot verify a name and
refuses the container -- measured on kind, "container has runAsNonRoot and image has
non-numeric user (trino), cannot verify user is non-root". 1000 is that user. Left out under
restrictedPodSecurity, where the platform assigns the uid and refuses one fixed here.
*/}}
{{- define "trino.containerSecurity" -}}
securityContext:
  allowPrivilegeEscalation: false
  capabilities: {drop: [ALL]}
  runAsNonRoot: true
  seccompProfile: {type: RuntimeDefault}
  {{- if and (not .Values.restrictedPodSecurity) .Values.trino.runAsUser }}
  runAsUser: {{ .Values.trino.runAsUser }}
  {{- end }}
{{- end -}}

{{/*
A Trino role's startup and liveness probes, both Trino's own health-check script, as the
readiness probe is. Startup covers the boot, so liveness never sees a coordinator still loading
and kills it. Liveness is loose on purpose: restarting the coordinator ends every query, so it
only fires on a Trino that has stopped answering for minutes, not one in a long GC pause. A
draining worker still answers, so a drain never trips it. Takes (dict "root" . "role" ...).
*/}}
{{- define "trino.probes" -}}
{{- $role := index .root.Values.trino .role -}}
startupProbe:
  exec: {command: ["/usr/lib/trino/bin/health-check"]}
  periodSeconds: {{ $role.startupProbe.periodSeconds }}
  failureThreshold: {{ $role.startupProbe.failureThreshold }}
{{- if $role.livenessProbe.enabled }}
livenessProbe:
  exec: {command: ["/usr/lib/trino/bin/health-check"]}
  periodSeconds: {{ $role.livenessProbe.periodSeconds }}
  timeoutSeconds: {{ $role.livenessProbe.timeoutSeconds }}
  failureThreshold: {{ $role.livenessProbe.failureThreshold }}
{{- end }}
{{- end -}}

{{/*
The ConfigMap naming the Gateway backends a rollout turned off, while any are.
*/}}
{{- define "apchi.gatewayDrainConfigMap" -}}
{{- printf "%s-gateway-drain" (include "apchi.fullname" .) | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{/*
The Trino Gateway routing group every cluster's backend joins: the first label of
expose.trino.host, which is each cluster's host without its replica suffix -- greenlantern for
greenlantern-a.public.com. Unexposed, the clusters' own name.
*/}}
{{- define "apchi.gatewayRoutingGroup" -}}
{{- if .Values.gateway.routingGroup }}{{ .Values.gateway.routingGroup }}
{{- else if .Values.expose.trino.host }}{{ first (splitList "." .Values.expose.trino.host) | replace "-{cluster}" "" | replace "{cluster}-" "" | replace "{cluster}" "" }}
{{- else }}{{ .Values.trino.name }}{{ end -}}
{{- end -}}
