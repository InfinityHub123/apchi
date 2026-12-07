# OpenShift and other restricted clusters

What Apchi needs on a cluster that runs OpenShift's `restricted-v2` SCC.

## What such a cluster does

- **It runs every pod as an arbitrary uid** and ignores the image's `USER`.
- **It refuses any `fsGroup` but the namespace's, and gives a pod that sets none exactly that
  one.** The namespace's is the first group of its `openshift.io/sa.scc.supplemental-groups`
  annotation; Trino's own group, 1000, is far below any range OpenShift allocates. The group is
  given at admission, to the Pod, and never shows on its Deployment.
- **It adds the rest of the security context itself:** `runAsNonRoot`, the seccomp profile,
  the dropped capabilities. Nothing in Apchi's chart sets them.
- **Some fleets add a resource policy:** requests and limits on every container. Every
  container the chart renders takes them as a value, and renders none when it is unset.

A consequence worth knowing first: a mounted credential is `0640`, owned by root and by the pod's
`fsGroup`, and the arbitrary uid reads it through that group. So the chart pins no `fsGroup`
under `restrictedPodSecurity` and leaves it to the platform -- and before every Apply Apchi reads
the group the running pods were admitted with, refusing a pod that has none rather than letting
Trino start without its keys. A custom SCC whose `fsGroup` is `RunAsAny` assigns none.

## Apchi

```yaml
# No pod pins an fsGroup -- Apchi's, Trino's, or the Validation pod Apchi creates -- and the
# platform gives each the namespace's. Credentials stay 0640.
restrictedPodSecurity: true

resources:
  requests: {cpu: 100m, memory: 512Mi}
  limits: {cpu: "1", memory: 512Mi}

validation:
  # The Validation pod is Apchi's to create, so this is the only place to give it limits.
  # Trino sizes its heap at 80% of the memory limit.
  resources:
    requests: {cpu: 500m, memory: 2Gi}
    limits: {cpu: "2", memory: 2Gi}

# Every pod: at /etc/pki/tls/certs/ca-bundle.crt, and Apchi adds it to what it trusts. A
# ConfigMap labelled config.openshift.io/inject-trusted-cabundle: "true", which the platform
# fills with the cluster's trusted CAs.
caBundle:
  configMap: trusted-ca
  key: ca-bundle.crt

# Every pod that runs Trino: at /etc/pki/java/truststore/cacerts, and the JVM is pointed at
# it. It replaces the JDK's own store, so it must hold the public roots too if a catalog
# reaches anything they sign.
javaTruststore:
  existingSecret: trino-truststore
  key: cacerts

mongodb:
  uri: mongodb://mongo.example:27017/?authMechanism=MONGODB-X509
  tls:
    existingSecret: apchi-mongo-client
    # The certificate and its key as the issuer wrote them. Apchi joins the two itself.
    certificateKey: tls.crt
    keyKey: tls.key
```

The image runs as any uid. The bundled MongoDB (`mongodb.deploy`) is for trying Apchi out and
is not built for a restricted cluster: point `mongodb.uri` at your own.

## Trino

The chart sets `node.data-dir=/data/trino` and mounts a writable volume there on both roles,
because the launcher writes its pid file and an `etc` symlink at that path and the image's own
copy belongs to uid 1000. `trino.fsGroup` is not rendered under `restrictedPodSecurity`, so what
is left is the limits:

```yaml
trino:
  coordinator:
    resources: {requests: {cpu: "1", memory: 4Gi}, limits: {cpu: "2", memory: 4Gi}}
    # The initContainer that seeds the catalog store.
    seedResources: {requests: {cpu: 50m, memory: 64Mi}, limits: {cpu: 100m, memory: 64Mi}}
  worker:
    resources: {requests: {cpu: "1", memory: 4Gi}, limits: {cpu: "2", memory: 4Gi}}
```

## Routes

Set the hosts and the chart creates a Route for each, because the API serves
`route.openshift.io/v1`. Argo CD passes the cluster's API versions to the chart, so this holds
there too; only a manifest rendered with no cluster needs `expose.kind: route`.

```yaml
expose:
  apchi: {host: apchi.apps.example.com}
  trino: {host: trino.apps.example.com, termination: passthrough}
trino:
  https: {existingSecret: trino-server-tls}
```

Apchi's Route is `edge` by default, on the router's certificate. Where that certificate does not
cover Apchi's host -- a router's wildcard is one label deep -- have Apchi serve its own and pass
it through:

```yaml
https: {enabled: true, existingSecret: apchi-tls}
expose:
  apchi: {host: apchi.apps.example.com, termination: passthrough}
```

Trino's has to reach its HTTPS
port, the default: `passthrough` carries a client's
certificate to Trino, and `reencrypt` ends it at the router, which suits password sign-in only.
`edge` is refused, because it would reach the HTTP port, which trusts the user name it is sent.

The initContainer that joins the certificate and the key takes `trino.coordinator.seedResources`,
the same limits as the one that seeds the catalog store.

## NetworkPolicy

On by default. Every pod in Trino's namespace reaches both roles -- Apchi, and a scraper such
as Alloy. From outside it, with HTTPS, the default, only the coordinator's HTTPS port is open,
to anyone, the router included, since it authenticates them. Without HTTPS the HTTP port also
admits OpenShift's router when `expose.trino` is a Route. The router's namespace is
selected by both labels in use, `policy-group.network.openshift.io/ingress: ""` (OVN-Kubernetes)
and `network.openshift.io/policy-group: ingress` (OpenShift SDN), so nothing has to be set for
it. Anything else that queries Trino directly, such as a Trino Gateway in its own namespace,
goes in `networkPolicy.coordinator.from` when Trino has no HTTPS:

```yaml
networkPolicy:
  coordinator:
    from:
      - namespaceSelector:
          matchLabels: {kubernetes.io/metadata.name: trino-gateway}
```

With HTTPS nothing has to be listed: such a client uses it.
