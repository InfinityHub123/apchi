# OpenShift and other restricted clusters

What Apchi needs on a cluster that runs OpenShift's `restricted-v2` SCC. Trino's own pods are
the official chart's and the platform's values; this covers Apchi and the validation probe it
creates.

## What such a cluster does

- **It runs every pod as an arbitrary uid** and ignores the image's `USER`.
- **It refuses any `fsGroup` but the namespace's, and gives a pod that sets none exactly that
  one.**
- **It adds the rest of the security context itself:** `runAsNonRoot`, the seccomp profile,
  the dropped capabilities.
- **Some fleets add a resource policy:** requests and limits on every container.

A mounted credential is `0640`, owned by root and by the pod's `fsGroup`, and the arbitrary uid
reads it through that group. So under `restrictedPodSecurity` neither Apchi's pod nor the probe
pins an `fsGroup`, and the platform gives each the namespace's.

## Values

```yaml
restrictedPodSecurity: true

resources:
  requests: {cpu: 100m, memory: 512Mi}
  limits: {cpu: "1", memory: 512Mi}

validation:
  # The probe is Apchi's to create, so this is the only place to give it limits. Trino sizes
  # its heap at 80% of the memory limit.
  resources:
    requests: {cpu: 500m, memory: 2Gi}
    limits: {cpu: "2", memory: 2Gi}

# A CA bundle the platform fills, for Apchi's outbound TLS and the probe. A ConfigMap labelled
# config.openshift.io/inject-trusted-cabundle: "true".
caBundle:
  configMap: trusted-ca
  key: ca-bundle.crt
```

The image runs as any uid. The probe mounts the data directory as a writable volume, because
the image's own belongs to uid 1000.

## Reaching Apchi

Set a host and the chart creates a Route, because the API serves `route.openshift.io/v1`:

```yaml
expose:
  apchi: {host: apchi.apps.example.com}
```

Apchi's Route is `edge` by default, on the router's certificate. Where that certificate does not
cover Apchi's host, have Apchi serve its own and pass it through:

```yaml
https: {enabled: true, existingSecret: apchi-tls}
expose:
  apchi: {host: apchi.apps.example.com, termination: passthrough}
```
