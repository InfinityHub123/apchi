# Apchi Helm chart

Installs Apchi and the Trino cluster it configures, as one release.

Published to GHCR on every tag:

```sh
helm install apchi oci://ghcr.io/infinityhub123/charts/apchi --version 0.6.0 \
  -n trino --set mongodb.uri=mongodb://your-mongo:27017 \
  --set trino.https.existingSecret=trino-tls
```

Or from a clone, while changing Apchi itself:

```sh
helm install apchi charts/apchi -n trino --set mongodb.uri=mongodb://your-mongo:27017 \
  --set trino.https.existingSecret=trino-tls
```

One release holds Apchi (a Deployment, a Service, a ServiceAccount and a namespaced Role) and
Trino: one coordinator, its workers and their Service. Apchi is configured from the same helpers
that name the Trino Deployments, so the two cannot disagree. Apchi writes the Secrets Trino
mounts its configuration from when it starts, and Trino's pods wait in `ContainerCreating`
until they exist -- Trino reads some of them while loading and refuses to boot without them.

To try it with nothing set up, `./scripts/quickstart.sh` from the repository root brings up
this chart and a MongoDB on minikube or kind in one command.

## What you have to set

**`mongodb.uri`**, or `mongodb.deploy=true`. Apchi keeps every Snapshot and all in-flight
state in MongoDB, so the install fails rather than starting an Apchi that cannot keep a
Snapshot. `mongodb.deploy=true` runs a single-replica MongoDB on an `emptyDir` beside Apchi —
fine for trying Apchi out, and it discards every Snapshot when its pod restarts.

**Nothing about Trino's names.** Its Deployments are `<trino.name>-coordinator` and
`<trino.name>-worker` and its Service `<trino.name>`, `trino` by default, and Apchi is told
exactly those. With `trino.clusters` above 1 each cluster's are `<trino.name>-a-…`, `<trino.name>-b-…`,
all in the release's namespace and all reading the same Secrets. The Secret names under `secrets.*` are likewise the ones Apchi writes and this
chart mounts; `scripts/check_trino_chart.py` fails CI if a pod would mount one Apchi does not
write.

## Values

| Value | Default | What it is |
| --- | --- | --- |
| `image.repository` | `ghcr.io/infinityhub123/apchi` | Published on every release for `linux/amd64` and `linux/arm64` |
| `image.tag` | `""` | Empty means the chart's `appVersion`, so an install gets the image that chart version was released with rather than whatever `latest` is today |
| `image.pullPolicy`, `imagePullSecrets` | `IfNotPresent`, `[]` | |
| `replicaCount` | `1` | Leave it. An Apply is in-process state, so a second Apchi runs a second pipeline against one Trino |
| `auth.mode` | `none` | `none`/`password`/`sso`. **`none` means every caller is treated as an Admin**: the default, so a new install answers with nothing to set up first. Use `password` or `sso` for anything other people can reach |
| `auth.initialAdmin.username` | `admin` | The one Admin a new install starts with, in `password` mode |
| `auth.initialAdmin.passwordHash` | `""` | An Argon2id **hash**, never the password. Applied only when Apchi has no users, so it cannot resurrect a deleted account or reset a changed password |
| `auth.initialAdmin.existingSecret`, `.existingSecretKey` | `""`, `password-hash` | A Secret holding that hash, preferred over the value above: the hash is offline-crackable, so it is worth keeping out of the release |
| `auth.sessionHours` | `12` | How long an untouched session lasts. Logout and disabling a user take effect at once regardless |
| `auth.oidc.issuer` | `""` | Required in `sso` mode. Every endpoint is discovered from here, so a provider that rotates keys or moves an endpoint keeps working |
| `auth.oidc.clientId` | `""` | Required in `sso` mode |
| `auth.oidc.redirectUrl` | `""` | Required in `sso` mode, and the one value nothing can guess: the URL a **browser** reaches Apchi on, registered with the provider verbatim. A wrong one is a login loop with no error anywhere |
| `auth.oidc.existingSecret`, `.existingSecretKey` | `""`, `client-secret` | A Secret holding the client secret, preferred over `auth.oidc.clientSecret`, which puts it in the release and in `helm get values` |
| `auth.oidc.scopes` | `openid profile email groups` | `groups` is not a standard OIDC scope and some providers reject one they do not know. Trim it if yours does |
| `auth.oidc.usernameClaim` | `preferred_username` | The person's Apchi username. Not `sub`, which providers routinely make an opaque blob, and the audit records an actor somebody must be able to read. It follows that a provider which *changes* a login name produces a new Apchi user |
| `auth.oidc.roleClaim`, `auth.oidc.adminGroups` | `groups`, `""` | Everyone who authenticates is an Operator; a member of one of `adminGroups` is an Admin. Empty means **nobody** is an Admin, which closes `/admin/*` rather than opening it |
| `audit.retentionDays` | `""` | How long §20's audit history is kept. **Empty means forever, deliberately** — a trail that deletes itself is worse than one that grows. Setting it creates a TTL index, so history past it is discarded |
| `candidateMaxBytes` | `15728640` | The most the Configuration Candidate may occupy. It is **one** MongoDB document, which MongoDB caps at 16MB, so this is a ceiling on all five Sections together rather than a per-Section quota. Below 16MB to leave room for BSON overhead and the Snapshot an Apply makes of the same content |
| `logging.level`, `logging.json` | `null` | INFO and console lines when null. An explicit level can be raised during an incident without a rebuild |
| `logging.debug` | `false` | Debugging mode: DEBUG unless `logging.level` says otherwise, each line naming the logger and line it came from, and every call to Kubernetes, Trino and MongoDB logged by name and timing. Payloads never, so it is safe to turn on in production. Dependencies' own debug output stays off, because PyMongo's prints Snapshots and the Kubernetes client's prints Secrets |
| `trino.user` | `apchi` | The identity Apchi issues DDL as, and the only one granted `owner` on catalogs |
| `trino.name` | `trino` | Names the Service and the `-coordinator` and `-worker` Deployments, and configures Apchi with the same |
| `trino.clusters` | `1` | How many identical clusters run the one configuration, rolled out by each Apply one at a time: `a`, then `b`, and so on. Each is exposed at `expose.trino.host` with its name added to the first label (`trino-a.example.com`), the address Trino Gateway knows it by |
| `trino.clusterTopologyKey` | `topology.kubernetes.io/zone` | With several clusters, each cluster's pods are preferred together and the clusters apart across this topology. A role's own `affinity` replaces it |
| `trino.image.repository`, `trino.image.tag` | `trinodb/trino`, `484` | Apchi is developed and tested against 484. Validation runs the coordinator's image, whatever it is |
| `trino.worker.replicas` | `2` | The coordinator is always one — Trino cannot drain one, so a restart destroys every running query (ADR-0003) |
| `trino.coordinator.resources`, `trino.worker.resources`, `trino.coordinator.seedResources` | `{}` | Requests and limits for the two roles and for the catalog-seeding initContainer. Each renders nothing when empty |
| `trino.coordinator.strategy`, `trino.worker.strategy` | `{}` | Each Deployment's strategy. Empty is Kubernetes' RollingUpdate: with one coordinator, the new one starts before the old stops. `{type: Recreate}` stops the old first, for a quota with no room for both. Recreate workers all stop at once, so with Trino Gateway such a restart takes the cluster out of routing too |
| `trino.coordinator.*`, `trino.worker.*` | | Also `nodeSelector`, `tolerations`, `affinity`, `podAnnotations` and `readinessProbe` |
| `trino.<role>.startupProbe`, `trino.<role>.livenessProbe` | 5s x 60; on, 15s x 8 | Trino's own `health-check`, like readiness. Startup covers the boot, then liveness restarts a Trino that has stopped answering for two minutes -- loose on purpose, because restarting the coordinator ends every query. `livenessProbe.enabled: false` turns it off per role |
| | | Every container Apchi and the chart run -- Apchi, both Trino roles, their initContainers, and the Validation pod Apchi creates -- meets Kubernetes' `restricted` Pod Security level: no privilege escalation, all capabilities dropped, `runAsNonRoot`, seccomp `RuntimeDefault`. The bundled MongoDB does not; it is for trying Apchi out |
| `trino.environment` | `production` | `node.environment`; lowercase alphanumeric and underscores only |
| `trino.coordinator.jvm.maxHeapSize`, `trino.worker.jvm.maxHeapSize` | `2G` | The heap, in `-Xmx` units. Into `JDK_JAVA_OPTIONS`, never a file: `jvm.config` is read after it and its last `-Xmx` would win. The render fails when it exceeds the role's `resources.limits.memory` |
| `trino.coordinator.jvm.extraArgs`, `trino.worker.jvm.extraArgs` | `[]` | JVM flags, after the chart's defaults (G1, exit on OOM), so one here wins over them |
| `trino.coordinator.memory.queryMaxMemory` | `20GB` | `query.max-memory`, in Trino's units (`MB`, `GB`): the whole Cluster's ceiling for one query |
| `trino.<role>.memory.maxMemoryPerNode`, `.heapHeadroomPerNode` | `600MB`, `600MB` | `query.max-memory-per-node` and `memory.heap-headroom-per-node`, reaching Trino as `${ENV:...}` from the pod. The render fails when their sum exceeds the heap -- Trino refuses that at startup anyway |
| `trino.fsGroup` | `1000` | The group that owns the credential volumes, which are `0640`. On OpenShift's `restricted-v2` it must be a group the namespace allows -- the first of its `openshift.io/sa.scc.supplemental-groups` annotation -- or the pods are refused. `null` renders none, which Apchi accepts only with `restrictedPodSecurity` set. See [OpenShift and other restricted clusters](../../docs/deploying/openshift.md) |
| `trino.securityRefreshPeriod` | `30s` | How soon a permission change takes effect. Lower is a faster Apply and more file reads. Required: Apchi refuses to start without it |
| `trino.worker.gracefulShutdown.gracePeriodSeconds` | `120` | How long a worker waits for the coordinator to notice it is draining, before and after its tasks finish. Apchi renders it as `shutdown.grace-period` |
| `trino.worker.terminationGracePeriodSeconds` | `600` | At least twice the grace period plus the longest task a drain should wait for; the render fails below twice it. A worker killed before then ends the tasks it was draining |
| `trino.worker.podDisruptionBudget.enabled`, `.maxUnavailable` or `.minAvailable` | `true`, `1` | How many workers a node drain or cluster upgrade may take at once. Each drains first, so the default lets a drain go one worker at a time without ending their tasks. One of the two, never both (the render refuses). Workers only: a budget on the single coordinator would protect nothing or block every node drain |
| `timeouts.workerRolloutSeconds` | `1800` | How long a worker rollout may take: workers are replaced one at a time and each drains first |
| | | Both roles' Trino properties are set in Apchi -- `PUT /api/v1/admin/server-configuration`. `trino.additionalCoordinatorProperties` and `trino.additionalWorkerProperties` fail the render, saying so |
| `trino.catalogStoreDir` | `/data/trino/catalogs` | Where Trino keeps its dynamic catalog store, inside its writable data directory `/data/trino` |
| `trino.verificationCatalog` | `system` | What the smoke query reads |
| `mongodb.uri` | — | Required unless `mongodb.deploy`. With `mongodb.tls` set it may carry `?authMechanism=MONGODB-X509`, which is worth preferring: the URI then holds no secret at all, where a SCRAM password in it sits in `helm get values` and the pod spec |
| `mongodb.database` | `apchi` | |
| `mongodb.tls.existingSecret` | `""` | A Secret holding the PEM files below, mounted read-only at `mongodb.tls.mountPath`. Required to reach a MongoDB that requires TLS |
| `mongodb.tls.certificateKeyKey` | `""` | One PEM holding Apchi's certificate **and its key** — PyMongo's `tlsCertificateKeyFile` shape. A client certificate turns TLS on by itself; without one, put `tls=true` in `mongodb.uri` |
| `mongodb.tls.certificateKey`, `mongodb.tls.keyKey` | `""`, `""` | Or the certificate and its key as two keys of the Secret, as most issuers write them (`tls.crt`, `tls.key`). Apchi joins them into one private file as it starts, whatever newline either ends with. Both or neither, and not alongside `certificateKeyKey` |
| `caBundle.existingSecret` or `.configMap`, `.key` | `""`, `""`, `ca-bundle.crt` | A PEM bundle mounted into **every** pod -- Apchi, MongoDB, the Trino coordinator and workers, and the Validation pod -- at `/etc/pki/tls/certs/ca-bundle.crt`, which replaces an image's own system bundle there. Apchi adds it to the public store for every connection it makes. A ConfigMap for OpenShift's injected trusted-CA bundle; named rather than looked up, because Helm's `lookup` finds nothing under `helm template` or Argo CD. It turns on TLS to MongoDB only if `mongodb.uri` or a client certificate already asks for it. It is also how a Catalog verifies its database: a PostgreSQL one names it in `connection-url` as `sslmode=verify-full&sslrootcert=/etc/pki/tls/certs/ca-bundle.crt`, and the path is the same on every Trino pod |
| `javaTruststore.existingSecret` or `.configMap`, `.key` | `""`, `""`, `cacerts` | A Java truststore mounted into every pod that runs Trino, at `/etc/pki/java/truststore/cacerts`, with the JVM pointed at it. It replaces the JDK's own store, so it must hold the public roots too if a catalog reaches anything they sign. What connectors use for outbound TLS; Trino's own HTTPS server is separate |
| `javaTruststore.password.existingSecret`, `.key` | `""`, `""` | Only for a store that needs its password to load. Read from the Secret into the JVM by Kubernetes, never written into a ConfigMap |
| `networkPolicy.enabled` | `true` | Who may reach Trino's pods. Every pod in the namespace reaches both roles. From outside it, with `trino.https.enabled`, only the coordinator's HTTPS port is open, to anyone; the HTTP port, which trusts a user name, admits nothing. Without it, the HTTP port also admits the router or ingress controller when `expose.trino` is set, and `networkPolicy.coordinator.from`. Egress is never restricted. Your network plugin must enforce NetworkPolicy -- kind's default does not |
| `networkPolicy.coordinator.from`, `networkPolicy.worker.from` | `[]` | Extra `NetworkPolicyPeer`s outside the namespace: a Trino Gateway or BI tools without HTTPS, a scraper elsewhere for the workers. `coordinator.from` reaches nothing with `trino.https.enabled`, where those clients use HTTPS |
| `networkPolicy.ingressControllerNamespaceSelector` | `{}` | The ingress controller's namespace labels, required when Trino is exposed by an Ingress. A Route needs nothing: OpenShift's router namespace is selected by its own labels, both the OVN-Kubernetes and the OpenShift SDN one |
| `restrictedPodSecurity` | `false` | Set on a cluster that forbids pinning `fsGroup` and runs each pod as an arbitrary uid -- OpenShift's `restricted-v2` SCC. A mounted file then reaches the process only by being world-readable, so Apchi's pod renders no `fsGroup` and mounts its credentials `0644`; the Validation pod Apchi creates carries no `fsGroup` either; and Apchi accepts `0644` credential mounts on the Trino pods instead of refusing them, while still refusing a writable one. The rest of the security context -- `runAsNonRoot`, seccomp, capabilities, the uid -- the platform adds itself, and the image runs as any uid. See [OpenShift and other restricted clusters](../../docs/deploying/openshift.md). The bundled MongoDB (`mongodb.deploy`) is for trying Apchi out and is not built for a restricted cluster |
| `pod.fsGroup` | `10001` | The group every mounted credential is owned by, which must be the one Apchi's process runs as. Ignored under `restrictedPodSecurity`. A Secret volume's files are root-owned whatever their mode, so a wrong value here is a key Apchi cannot read |
| `pod.credentialFileMode` | `0640` | Not `0600`: the kubelet ORs `0440` into every file in a read-only volume, so `0600` cannot be produced. `0644` would leave a private key world-readable. Ignored under `restrictedPodSecurity`, where `0644` is the only mode an arbitrary uid can read |
| `mongodb.deploy`, `mongodb.image` | `false`, `mongo:7` | A MongoDB beside Apchi, for trying it out. Loses Snapshots on restart |
| `secrets.*` | see above | Must be what Trino mounts |
| `secrets.workerServerConfiguration` | `trino-server-config-worker` | The workers' own files, including the access-control rule that lets Apchi's identity drain a worker. Written by Apchi like the coordinator's |
| `secrets.sharedSecret` | `trino-internal-shared-secret` | `internal-communication.shared-secret`, which both roles read from their environment. Created by Apchi with a random value on its first start when it is missing, and never touched once it exists |
| `secrets.serverConfiguration` | `trino-server-config-coordinator` | The coordinator's own files -- `config.properties`, `jvm.config`, `node.properties`, `log.properties`, `catalog-store.properties`, `access-control.properties`, and the Event Listener when one is configured -- which Apchi renders and this chart only mounts (ADR-0010). Not created by the chart: Apchi writes it on its first start, and the coordinator waits in `ContainerCreating` until then |
| `volumes.*` | `apchi-*` | The volumes Apchi adds to the coordinator's pod template. Everything else there is the Admin's. The user-mapping Secret is not here: the Admin mounts it as a directory and Apchi only fills it |
| `validation.resources` | `{}` | Requests and limits for the Validation pod's container. Apchi creates that pod itself, so this is the only place a cluster that requires them on every container can set them. Trino needs about `2Gi` to start. Empty sets none |
| `validation.catalogConnectivityBlocksApply` | `false` | Whether a Catalog the validation probe cannot reach **fails** the Apply rather than warning on it. Off by default because the probe's network is not the coordinator's: a firewall between the probe and a database would otherwise block every Apply for a configuration that works. Turn it on where the two are known to reach the same places (§6) |
| `timeouts.rolloutSeconds` | `600` | A coordinator that never comes back fails the Apply rather than hanging it |
| `timeouts.validationSeconds` | `300` | The hard limit on Validation. Also sets the liveness budget, so a Validation is never killed mid-Apply |
| `certificates.expiringWithinDays` | `30` | When Apchi starts calling a certificate expiring. Both a Client Certificate, where it sets the status an Operator filters on, and the certificates Apchi itself presents, which the Apply path then warns about in the log. Renewal is manual |
| `certificates.maxBytes` | `1048576` | What a Kubernetes Secret may hold; a larger upload is refused with that reason |
| `alertWebhookUrl` | `""` | Where a failed Auto Rollback is reported. Empty means log only |
| `gateway.secretName` | `trino-gateway` | Trino Gateway's address and credentials (`url`, and `token` or `username` and `password`). Used only when the Secret exists: Apchi registers each cluster with the Gateway and takes it out of routing while it cannot run queries |
| `gateway.routingGroup` | `""` | The routing group every cluster joins, shared across regions. Empty is the first label of `expose.trino.host` without its `{cluster}`, or `trino.name` when unexposed |
| `gateway.backendName` | `""` | Each cluster's backend name, with `{cluster}` for its letter: `datafactory-{cluster}.west`. The Gateway's key, so unique across every install it fronts. Empty is the cluster's host, or its Kubernetes name when unexposed |
| `gateway.drainTimeoutSeconds` | `3600` | How long a cluster out of routing is given to finish its queries before it restarts anyway |
| `extraEnv` | `[]` | `APCHI_`-prefixed environment, for a setting newer than this chart. A name Apchi does not read stops it starting, naming the variable -- which is the point: a misspelt one would otherwise leave it running on a default |
| `rbac.create` | `true` | `false` to bind your own Role. Without an equivalent one every Apply fails at the API server |
| `serviceAccount.create`, `.name`, `.annotations` | `true`, `""`, `{}` | |
| `service.type`, `service.port`, `service.httpsPort` | `ClusterIP`, `8000`, `8443` | `httpsPort` only with `https.enabled` |
| `https.enabled`, `.port`, `.existingSecret`, `.certificateKey`, `.keyKey` | `false`, `8443`, `""`, `tls.crt`, `tls.key` | Apchi serving HTTPS itself, beside HTTP, from a TLS Secret you provide, for a Route or Ingress that passes TLS through or re-encrypts it. HTTP stays, for the probes and the namespace. Read once at startup: a renewed certificate takes effect when the pod restarts |
| `expose.kind` | `auto` | `route`, `ingress`, or `auto` for a Route where the API serves `route.openshift.io/v1` and an Ingress elsewhere. See below |
| `expose.ingress.className`, `.controller` | `""`, `""` | `controller` is `nginx` or `haproxy`, for the annotations `passthrough` and `reencrypt` need |
| `expose.apchi.host`, `.termination`, `.tlsSecret`, `.destinationCACertificate`, `.annotations` | `""`, `edge`, `""`, `""`, `{}` | Apchi from outside, created only when `host` is set. `edge` reaches its HTTP port on the router's certificate; `passthrough` and `reencrypt` reach its HTTPS port and need `https.enabled` -- `passthrough` for Apchi's own certificate, when the router's does not cover the host |
| `expose.trino.host`, `.termination`, `.tlsSecret`, `.destinationCACertificate`, `.annotations` | `""`, `edge`, `""`, `""`, `{}` | Trino from outside, created only when `host` is set. `passthrough` and `reencrypt` need `trino.https`. `host` may name each cluster's host with `{cluster}` for its letter: `datafactory-{cluster}.west.company.com`. Without it, several clusters get `-a`, `-b` after its first label |
| `trino.https.enabled`, `.port`, `.existingSecret`, `.certificateKey`, `.keyKey`, `.clientCaKey` | `true`, `8443`, `""`, `tls.crt`, `tls.key`, `ca.crt` | How callers sign in, decided here and nowhere else. On: the coordinator serves HTTPS from a TLS Secret you provide, such as cert-manager writes, and authenticates every client there -- by certificate unless an Admin sets other methods -- while HTTP, kept to the namespace by the NetworkPolicy, takes a user name. Off: plain HTTP alone, for the quickstart and development. `clientCaKey` is the CA client certificates are checked against |
| `trino.https.clientCa.existingSecret` or `.configMap`, `.key` | `""`, `""`, `ca.crt` | The client CA from a Secret or ConfigMap of its own instead of `clientCaKey`, for an issuer that keeps only the server's certificate in `existingSecret`. Whoever it signs for can sign in, so the CA that issues your users' certificates -- never OpenShift's injected trusted-CA bundle or any bundle of public roots |
| `resources`, `nodeSelector`, `tolerations`, `affinity`, `podAnnotations`, `podLabels` | | The usual |

**Rotating anything under `mongodb.tls`, `caBundle` or `javaTruststore` needs a
`kubectl rollout restart`.** Apchi reads all of it once, at startup, so that every destination
trusts the same CA at every moment; the next Apply logs a warning naming a file that changed, and each certificate's expiry is logged
as it loads. §18 argues it and #193 has the measurements.

`scripts/check_chart_env.py` renders this chart and builds Apchi's own `Settings` out of the
result, so a value the application does not read, or a value it will not parse, fails CI
rather than becoming a pod that will not start. CI runs it.

## What the Role grants

Every verb is one Apchi calls; `templates/rbac.yaml` says why for each. Namespaced, with no
cluster-scoped rule.

| Resource | Verbs | Why |
| --- | --- | --- |
| `secrets` | get, list, create, patch, delete | The generated configuration. Create/delete is a Validation's ephemeral Secret; list is how a crashed Apchi finds ones it leaked |
| `configmaps` | get | Whether the access-control properties carry a refresh period |
| `pods`, `pods/log` | get, list, create, delete / get | The ephemeral validation coordinator. Its log is the only place a refusing Trino explains itself |
| `deployments` | get, patch | A Rollout. Apchi never creates or deletes one: it does not own the Trino deployment |

## The Secrets Apchi writes, and why the chart creates none of them

Apchi writes into eight Secrets: the catalog seed, the access-control rules, the user-mapping
file, the client certificates, Resource Groups, the raw files, and Trino's own files for each
role -- the coordinator's including its Event Listener. It also creates the internal shared
secret Trino's nodes sign requests with. **This chart creates none of them.** Apchi writes each
one that is missing when it starts -- rendered from the latest Snapshot and the Admin values in force, which
on a new install is the empty configuration -- and never rewrites one that exists. Trino's pods
wait in `ContainerCreating` until they appear, which Kubernetes retries by itself.

Not Helm `pre-install` hooks, which Helm runs once, because **Argo CD does not run Helm**: it
turns those hooks into sync hooks and runs them on every sync, deleting and
recreating each Secret with the chart's starting contents. Measured on kind with automated sync:
one sync for an unrelated pod annotation emptied the catalog seed, reset the access-control rules
to fail-open, and left the coordinator crash-looping on emptied Secrets its mounts still read
from. `tests/argo` runs that scenario in CI against the real chart and a real Argo CD.

Because no release owns them, `helm uninstall` and an Argo CD prune leave them behind, which is
correct: they hold the Cluster's configuration and, for the catalog seed, its only durable copy.
Remove them deliberately or not at all.

## The Trino cluster

`scripts/check_trino_chart.py` renders this chart and runs **Apchi's own precondition
checker**, configured as the chart configures Apchi, against the Trino it renders -- so the
chart cannot drift into something Apchi refuses. CI runs it. It proves:

1. **No Apchi-managed file is `subPath`-mounted.** A `subPath` mount never receives updates,
   so Apchi would rewrite a Secret, see the write succeed, and Trino would never see it. The
   access-control rules and the certificate directory are whole-volume mounts for that reason.
2. **The catalog seed initContainer exists.** It copies the durable catalogs into the
   writable store before Trino reads them. Without it the Cluster comes up with no catalogs.
3. **Nothing read-only is mounted over the catalog store.** Trino writes that directory
   itself, so every `CREATE CATALOG` would fail. An `emptyDir` is what belongs there.
4. **Nothing but Apchi is mounted at the paths Apchi owns.** Two volumes over one file means
   whichever wrote last wins, silently.
5. **`/etc/trino` is mounted file by file.** Kubernetes will not place a single file inside a
   read-only directory volume -- runc fails the container with `not a directory` and Trino
   never starts -- and Apchi mounts `resource-groups.properties` there itself. The official
   `trinodb/charts` chart mounts the whole directory, which is why Apchi does not support it
   (ADR-0008).
6. **Every credential volume is restricted, and still readable**, on both roles.
7. **Each role mounts every file Apchi renders for it from Apchi's Secret, and nothing else
   under `/etc/trino`.** Apchi renders all of them (ADR-0010), so a file from anywhere else is
   a second owner, and a missing mount is a change Apchi applies and Trino never reads.

**Every Trino pod serves its metrics to any named user** (#285, #288). Each one answers
`/metrics` on its own port, and the rules Apchi writes for both roles let anyone read them:
metrics and cluster information, never data. A scraper still has to name a user, because a
worker authenticates no one:

```yaml
- job_name: trino-workers
  kubernetes_sd_configs: [{role: pod}]
  relabel_configs:
    - source_labels: [__meta_kubernetes_pod_label_app_kubernetes_io_component]
      regex: worker
      action: keep
  basic_auth: {username: prometheus}   # no password: the worker refuses one
```

`regex: worker|coordinator` scrapes both, on the HTTP port -- a worker has no other, and the
coordinator's HTTPS port would want a client certificate. A scraper in Trino's namespace, such
as Alloy, needs nothing more: the NetworkPolicy admits every pod there. One in another
namespace goes in `networkPolicy.worker.from`, and without HTTPS in
`networkPolicy.coordinator.from` too.
`management.user` is refused on the workers, because it replaces the identity of Apchi's drain
request and Trino refuses it.

Both roles run with a writable `emptyDir` at `/data/trino`, which `node.properties` names as
`node.data-dir`: the launcher writes its pid file and an `etc` symlink there, and the image's
own copy belongs to uid 1000, so without it Trino cannot start as any other uid.

**Resource groups are not mounted by the chart.** The *absence* of the mount is how "none
configured" is expressed, since Trino refuses to start when a file it was told to read is
missing, so Apchi adds and removes that volume itself -- with the Admin's Raw Files, the only
part of the Trino pod template it writes besides the restart annotation.

**The Event Listener is.** The coordinator mounts its Server Configuration Secret a second
time, whole, at `/etc/trino/apchi`. When the Admin configures a listener, Apchi writes
`event-listener.properties` into that Secret and points `event-listener.config-files` in
`config.properties` at it; without one, neither exists. A fixed mount, so Argo CD sees nothing
change on the Deployment for it (#269).

**HTTPS is the default.** The coordinator serves HTTPS on `trino.https.port` for clients
outside the namespace and authenticates every one there: by client certificate unless an Admin
sets other methods in the Server Configuration, which the Certificate Mapping then follows.
A Route or Ingress for Trino must reach it (`passthrough` or `reencrypt`; `edge` is refused).
The HTTP port takes the user name a client sends, and the NetworkPolicy, on by default, keeps
it to the pods in Trino's namespace. Apchi is one of them, so it needs no certificate. The server
certificate is yours to provide: without `trino.https.existingSecret` the chart refuses to
render. A TLS Secret holds the certificate and the key apart and Trino's PEM keystore wants
them in one file, so an initContainer joins them at pod start into a memory-backed volume
only the pod can read.

`trino.https.enabled: false` is plain HTTP alone, which is what the quickstart installs. Only
this value moves a Cluster between the two.

**Autoscaling, exchange managers, JMX export, group providers** are not here. A value this
chart lacks is a gap to add.

## Reaching Apchi and Trino from outside

`expose.apchi.host` and `expose.trino.host` each create a Route on OpenShift and an Ingress
anywhere else. Neither has a default host, and nothing is exposed until one is set.

```yaml
expose:
  apchi: {host: apchi.apps.example.com}
  trino: {host: trino.apps.example.com, termination: passthrough}
trino:
  https: {enabled: true, existingSecret: trino-server-tls}
```

**`auto` asks the API being installed into.** `helm install`, `helm upgrade`, Flux and Argo CD
all give the chart the target cluster's API versions, so `auto` gets it right. Rendering with
no cluster -- `helm template | kubectl apply` -- does not, and always gets an Ingress: set
`kind: route` there, or pass `--api-versions route.openshift.io/v1/Route`.

**Termination, `edge` unless you say otherwise.**

| | Route | Ingress | Reaches |
| --- | --- | --- | --- |
| `edge` | the router's certificate; HTTP redirected | `tls` with `tlsSecret`, or the controller's default | `http` |
| `passthrough` | TLS straight to the pod | the controller's passthrough annotation | `https` |
| `reencrypt` | the router re-encrypts, checking `destinationCACertificate` | the controller's backend-HTTPS annotation | `https` |

`passthrough` and `reencrypt` speak TLS to the pod, so they are refused unless
`trino.https.enabled` is set, and refused for Apchi outright. Behind `edge` or `reencrypt`
Trino is given `http-server.process-forwarded=true`: it then sees plain HTTP from the router,
and without trusting `X-Forwarded-Proto` it refuses password and OAuth authentication.
`trino.processForwarded` overrides that either way. Behind a Trino Gateway that forwards
headers, which it does by default, set it `true`: Trino refuses those requests otherwise (406),
and processing them is also what points a query's `nextUri` back at the Gateway.

A `reencrypt` Route takes the CA to verify Trino with from `destinationCACertificate`, or else
from `caBundle` as it exists in the cluster. That second read happens only during `helm
install` and `helm upgrade`; Argo CD renders without it, so set the value there. With neither,
the router falls back to OpenShift's service CA. An Ingress has no portable way to say which
CA to check, so `reencrypt` there verifies only what the controller's own annotations say.

Ingress has no field for `passthrough` or `reencrypt`. `expose.ingress.controller: nginx` adds
`ssl-passthrough` or `backend-protocol: HTTPS` -- and nginx honours the first only when started
with `--enable-ssl-passthrough` -- and `haproxy` adds the HAProxy Technologies equivalents. Any
other controller takes its own through `annotations`.

With `auth.mode: sso` and no `auth.oidc.redirectUrl`, the redirect becomes
`https://<expose.apchi.host>/api/v1/auth/sso/callback`. Register that with the provider.

## Not covered by this chart

**MongoDB, properly.** `mongodb.deploy` is for trying Apchi out: one replica, no
authentication, an emptyDir, and every Snapshot gone when the pod restarts. A real install
points `mongodb.uri` at a MongoDB the platform operates. Keeping it is the platform's job,
Apchi does not back it up, schedule
anything, or manage retention.
