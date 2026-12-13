# Changelog

What changed between releases, for whoever automates against Apchi's API.

While Apchi is `0.x` a breaking change may land in any minor release, and each one is named
under `## Breaking` below. The contract firms up at 1.0. There is no `/api/v2` planned and no
deprecation window.

`## Breaking` is the only part of an entry that has to be here. `openapi.json` is the contract
itself and the release notes carry the commit log, so neither is worth repeating.

Two breaks the committed contract cannot show you, and which belong here when they happen:

- Pydantic models reject unknown fields, so a client sending one gets a `422` that no schema
  diff announced.
- A response *value* can move with no schema change. A Client Certificate's
  `valid`/`expiring`/`expired` is recomputed on every read against
  `certificate_expiring_within_days`, so a client branching on it reads a different answer once
  an Admin changes that setting.

## Unreleased (the `gitops` branch)

### Breaking

Apchi edits the official Trino chart's `values.yaml` in each client's folder in Git, with the
secrets in Vault, and Argo CD renders the folder with the Vault Plugin's Helm plugin (ADR-0012).
There is no migration: nobody runs the earlier design.

- MongoDB, Snapshots, rollback, local users and API tokens are gone. History is the Git
  repository's; a failed sync is reverted.
- Apchi's chart installs no Trino and needs a Git provider and Vault (`git.*`, `vault.*`);
  `clusters` is a list of names.
- The API speaks Trino's formats: `PUT /catalogs/{name}`, `GET`/`PUT /permissions`,
  `PUT /resource-groups` and `PUT /certificate-mapping` with Trino's JSON,
  `PUT /client-certificates/{name}`. `POST /apply` validates and merges; `GET /delivery`
  reports each cluster.
- Trino's server configuration and Raw Files are edited in `values.yaml` by hand, in a merge
  request the pipeline validates: `/admin/server/{file}` and `/admin/files` are gone. Apchi
  reads them and never writes them, and a Raw File is no longer put in Vault whole.
- What Trino mounts from Apchi's Secrets moved under `trino.apchi` (`certificates`, `rawFiles`,
  `env`), where the delivery values' pod annotation hashes it: the chart restarts Trino for an
  edit by hand as for Apchi's. Apchi no longer writes `checksum/apchi`.
- The merge request's pipeline validates every change, an admin's included, and Apply has the
  Git provider merge it once that passes (`delivery/gitlab-ci.yml`, `python -m app.validate`).
  Edits open no merge request; Apply opens it, and after a failed pipeline the next Apply runs
  it again. The pipeline runs only for merge requests that change `trino/`.
  The probe runs the image the values pin. Apchi no longer validates or merges: its validation
  settings, `javaTruststore`, and its rights over pods, Secrets and Deployments are gone, and
  `GET /apply` reports the pipeline.
- One repository can hold every client's folder: each client's branches carry its folder
  (`<candidatePrefix>-<folder>-<id>`), `GET /history` lists the commits that changed its
  `values.yaml`, and a failed sync reverts its last change even when another client merged
  since.

The rest of this section describes the design on `main`.

`trino.https.clientCa` takes the CA client certificates are checked against from a Secret or
ConfigMap of its own, for an issuer that keeps only the server's certificate in
`trino.https.existingSecret` (#338). Unset, `clientCaKey` works as before.

Apchi can serve HTTPS itself, beside HTTP (`https.enabled`), so its Route or Ingress can pass TLS
through or re-encrypt it and present Apchi's own certificate (#339). The image now starts with
`python -m app.serve`; anything that ran the image with its own `uvicorn` command still works, and
gets HTTP only.

Under `restrictedPodSecurity` credentials stay `0640`, and no pod pins an `fsGroup` -- Trino's
included, so `trino.fsGroup`'s default no longer has to be set to `null` on OpenShift (#337).
`restricted-v2` gives a pod that sets none the namespace's group at admission, so `0644` was
never needed there. Apchi now reads the `fsGroup` of the pods the platform admitted, where a
template sets none, and refuses a pod without one. The files Apchi mounts on the coordinator
itself -- `resource-groups.properties` and Raw Files -- are restricted the same way, where they
were left at the kubelet's `0644` because the template named no group.

Trino 484 is the chart's default and what every suite runs against (#334).

The Validation pod pulls its image with the coordinator's `imagePullSecrets`, so it starts on a
registry that requires authentication (#340).

- Apchi writes `node.id=${ENV:HOSTNAME}` into both roles' `node.properties`. From 484 the image
  no longer names a node after its pod unless `node.properties` does, and Apchi replaces the
  image's copy; without the line every node would be a new random id on every start. It works
  on 483 as well.
- After upgrading, Review shows the Cluster as `rewired` until an Admin Apply
  (`POST /api/v1/admin/applies`) delivers the new `node.properties`. Until then a 484 node runs
  under a random id, which affects only what Trino's UI and logs call it.

## 0.6.0 — 2026-11-29

Several Trino clusters on one configuration, rolled out one at a time (#317), and Trino Gateway
taking each cluster out of routing while it restarts (#318). Validation checks every cluster
(#323). The quickstart runs on a local cluster of its own (#327), and Apchi removes the
temporary files it writes when it exits (#322).

**Upgrading from 0.5:**

- One cluster, the default, keeps every name it had, so nothing has to change in the values.
- Apchi now takes its Trino as `APCHI_CLUSTERS`, which the chart renders. A deployment that set
  `APCHI_TRINO_URL`, `APCHI_COORDINATOR_DEPLOYMENT_NAME`, `APCHI_WORKER_DEPLOYMENT_NAME` or
  `APCHI_TRINO_DISCOVERY_URI` itself, through `extraEnv` or outside the chart, must drop them:
  an `APCHI_` variable that is not a setting stops Apchi starting.
- The upgrade restarts Trino, because each pod now carries `TRINO_DISCOVERY_URI`. Then run an
  Admin Apply (`POST /api/v1/admin/applies`) to deliver the `config.properties` that reads it.
  Review shows that as `rewired` until then. The old file keeps working in the meantime.
- Trino Gateway is used only when the `trino-gateway` Secret exists (`gateway.secretName`).
  Behind a Gateway that forwards headers, which is its default, set
  `trino.processForwarded=true`.

`scripts/quickstart.sh` never uses the current kubectl context, which may be a real cluster. It
runs on a local cluster of its own named `apchi`: kind, or minikube where kind is not installed
(`CLUSTER` chooses). It goes through a kubeconfig of its own, `~/.kube/apchi-quickstart`, and
builds the image as `localhost/apchi:dev`, which works with Docker and with Podman. A
`.dockerignore` takes the image's build context from over half a gigabyte to a few megabytes.

Several Trino clusters, one configuration (#317). `trino.clusters` is how many identical
replicas to run: each gets a coordinator, workers and a Service, in one namespace and from one
set of Secrets, exposed at a host derived from `expose.trino.host` and spread across zones. An
Apply validates once and delivers the files once, then makes the live changes, restarts when
needed and verifies one cluster at a time.

Trino Gateway (#318), used when the `gateway.secretName` Secret exists. At startup Apchi adds a
backend for each cluster the Gateway lacks, in the routing group the clusters' hosts share.
Before an Apply or a rollback restarts a cluster's coordinator, every backend pointing at that
cluster is turned off and its queries are let finish. Afterwards Apchi turns back on only the
backends it turned off, and waits until the Gateway routes to that cluster again before taking
the next one out. What it turned off is kept in a ConfigMap until every one is back on.

While a cluster drains, the Apply's history says what it is waiting on, when the drain starts
and then once a minute. For each unfinished query it gives the phase: queued; computing, with a
rough time left from how fast its progress moves; or computed, with only its client's reading
left. It also says when the client last read and when Trino abandons the query if the client
never reads again.

Validation runs every Section's checks against every cluster, not only the first, so a catalog
name already taken on a later cluster is refused before any cluster is touched. A failure found
on only some clusters names them.

Naming is the installer's: `expose.trino.host` and `gateway.backendName` take `{cluster}` for
each cluster's letter, and `gateway.routingGroup` names the group outright, for regions
sharing one Gateway and one routing group. By default each backend is named by its cluster's
host, which is unique across installs; `trino-a` is not. `trino.coordinator.strategy` and `trino.worker.strategy` set each
Deployment's strategy. Recreate workers all stop at once, so a worker-only restart then takes
the cluster out of the Gateway's routing too.

`trino.processForwarded` decides whether Trino believes `X-Forwarded-*`. Set it `true` behind a
Gateway that forwards them, which is the Gateway's default: Trino refuses those requests
otherwise, and with it a query's `nextUri` points back at the Gateway.

### Breaking

- `APCHI_TRINO_URL`, `APCHI_COORDINATOR_DEPLOYMENT_NAME`, `APCHI_WORKER_DEPLOYMENT_NAME` and
  `APCHI_TRINO_DISCOVERY_URI` are gone, replaced by `APCHI_CLUSTERS`, a JSON list the chart
  renders. `discovery.uri` is now `${ENV:TRINO_DISCOVERY_URI}`, set on each Trino pod.
- With several clusters, a cluster after the first that fails its turn gets it once more, and
  failing again rolls every cluster back to the latest Snapshot: an Apply reaches all of them
  or none. Its history names each cluster's stages, and the retry.

## 0.5.0 — 2026-11-28

Trino serves HTTPS and authenticates its callers by default, by certificate unless an Admin
picks other methods, while Apchi uses the in-namespace HTTP port with no certificate of its own
(#295). The NetworkPolicy is on by default. Apchi creates Trino's shared secret. Each Trino
Deployment records what its pods were started from (#290), and Review says when the chart
rewired Trino's files (#308). Code for earlier designs and every upgrade path is gone (#298).

**Upgrading from 0.4:** the chart now refuses to render without `trino.https.existingSecret`,
a TLS Secret holding `tls.crt`, `tls.key` and `ca.crt` (the shape cert-manager writes), unless
you set `trino.https.enabled=false`. After the upgrade, run an Admin Apply
(`POST /api/v1/admin/applies`): the coordinator restarts on its old files until one delivers
the new wiring, and Review shows that as `rewired`.

### Breaking

- Apchi presents no certificate to Trino (#298): `APCHI_TRINO_AUTH_CERTIFICATE_FILE`,
  `APCHI_TRINO_AUTH_KEY_FILE` and the chart's `trino.tls` and `trino.url` are gone, and an
  `APCHI_` variable Apchi does not read stops it starting. Apchi reaches the chart's coordinator
  over its in-namespace HTTP port.
- `APCHI_ENVIRONMENT` and the chart's `environment` are gone: set `logging.level` and
  `logging.json`. `event_listeners` is no longer an audit category or a `ValidationFailure`
  section, and an import carrying it is refused as an unknown Section.
- `management.user` and `management.user.https-enabled` are refused in the workers' Server
  Configuration: they replace the identity of the drain Apchi sends a worker before it stops,
  and Trino then refuses it.
- Every label and annotation Apchi writes is under `apchi/` instead of `apchi.dev/`: the
  validation probe's `apchi/role` label and the restart annotations on the pod templates.
  `apchi.dev` is not a domain the project owns. A selector on `apchi.dev/role` finds nothing.
- **Trino serves HTTPS and authenticates its callers by default** (#295). `trino.https.enabled`
  defaults to `true` and is the one switch for how callers sign in. The coordinator serves
  HTTPS for clients outside the namespace and authenticates every one there, by client
  certificate unless an Admin sets other methods (`PASSWORD`, `OAUTH2`, a list) in the Server
  Configuration; its HTTP port takes the user name a client sends, and Apchi uses it, so no
  method locks Apchi out. The chart refuses to render without `trino.https.existingSecret`, and
  refuses an `edge` Route or Ingress for Trino. `trino.https.enabled=false` keeps plain HTTP
  alone, for development. An empty `http-server.authentication.type` is refused.
- `networkPolicy.enabled` defaults to `true`. With HTTPS the coordinator's HTTP port admits only
  the pods in Trino's namespace, and `networkPolicy.coordinator.from` no longer reaches it. With
  HTTPS or without, every pod in the namespace reaches both roles, so a scraper
  there, such as Alloy, needs nothing listed.
- `internal-communication.shared-secret`, `http-server.https.truststore.path` and
  `http-server.authentication.allow-insecure-over-http` are wiring, refused in the Server
  Configuration.

### Added

- **Review says when the chart rewired Trino's files** (#308). The cost carries `rewired`
  when Trino's files on the Cluster differ from what the Admin values last applied render to:
  nothing anyone staged moved them, so the chart's wiring did, or a hand edit. An Admin Apply
  delivers them.
- **Apchi creates Trino's shared secret** (#295), `trino-internal-shared-secret`, with a
  random value, the first time it starts without one, and never touches it after. Both roles
  read it, so internal requests are authenticated in either mode.
- **Validation leaves out the coordinator's authentication properties** (#295). The probe
  serves plain HTTP, where Trino starts no authenticator, so an added method such as
  `PASSWORD` is judged on the Cluster instead.
- **Each Trino Deployment records what its pods were started from** (#290). A restart writes
  `apchi/rolled-out-checksum`, a checksum of the files Trino reads only at start, onto the pod
  template, and an Apply restarts a role whose pods carry a different one even when its Secrets
  match. `apchi/verified-snapshot` on the Deployment itself names the Snapshot the Cluster was
  last verified on, and restarts nothing.
- **Workers serve their metrics to any named user** (#285). Apchi's rules for the workers now
  let anyone read system information, which is what a worker's `/metrics` checks. Before, every
  scrape got 403. Workers are reached only from inside the cluster. A scraper names a user with
  `X-Trino-User` or a Basic username with no password. The rules reach a running Cluster at its
  next Apply, which Review reports as a worker restart.
- **The coordinator serves its metrics to any named user too** (#288): its rules end their
  `system_information` block with read for everyone, beneath any an Admin preserved. Before,
  every scrape got 403. It reaches the coordinator at the next Apply, without a restart: Trino
  re-reads its rules on `security.refresh-period`.

### Fixed

- **Two Applies asked for at once both ran** against one Cluster (#304). One starts now, and the
  others get a `409` naming it.
- **A brief MongoDB outage during an Apply left the Candidate frozen** until Apchi restarted
  (#304). The Apply is resolved once MongoDB answers: failed, the Cluster put back, the
  Candidate released.
- **Raw Files could outgrow the one Secret they share**, and failed the Admin Apply at the
  Secret write (#304). A write or an import that would take them past 1 MiB is refused.
- **`quickstart.sh` re-run kept serving the old code.** It rebuilt the image under the same tag,
  which Kubernetes cannot tell from the one running, so nothing restarted. A re-run now
  restarts Apchi onto it, leaving Trino and the Snapshots alone. It also recognises a minikube
  profile of any name, not only `minikube`, and prints the right Service for a `RELEASE` that
  does not say apchi.
- **A catalog named `system` was accepted**, then failed Validation as one Apchi could adopt
  (#304). It is Trino's own, and is refused when staged.

## 0.4.0 — 2026-11-26

Apchi renders every Trino file and the chart renders none (ADR-0010); an Argo CD sync no longer
resets what Apchi applied; the Event Listener is the Admin's (ADR-0011); workers drain before
they restart.

### Upgrading from 0.3

In this order. The first two are lost if they are left until after the upgrade.

1. **Move every Trino property the chart set into Apchi**, with
   `PUT /api/v1/admin/server-configuration`: `trino.additionalCoordinatorProperties` under
   `coordinator`, `trino.additionalWorkerProperties` under `worker`. The chart refuses both
   values, and the first Apply after the upgrade renders the files without them.
2. **Move any Raw File at a path Apchi now renders**: `config.properties`, `jvm.config`,
   `node.properties`, `log.properties`, `catalog-store.properties`,
   `access-control.properties` and `worker-rules.json` under `/etc/trino`, and
   `/etc/trino/event-listener.properties` or anything under `/etc/trino/apchi`. One stored
   there stops every Apply until it is moved and deleted.
3. **Rewrite the chart values that moved, and delete the ones that are gone.** `trino.jvm`
   becomes `trino.<role>.jvm` and `trino.<role>.memory`, and `bootstrap.catalogs` becomes
   catalogs created through Apchi. `bootstrap.create` and `highWaterConfigMap` have no
   replacement. Left in, each fails the render and says what to do.
4. **Upgrade.** Apchi's own Secrets stay as they are, and Apchi writes any that are missing.
   An Event Listener is carried into the Admin values when Apchi starts; the next Admin Apply
   moves it to its new mount and removes the old one.
5. **Delete what 0.3 left behind**: `kubectl delete configmap <release>-high-water`.

If you install through Argo CD, upgrade before the next sync of 0.3: that chart's Secrets are
recreated with their starting contents on every sync, which empties the catalog seed and resets
the access-control rules.

### Breaking

- **The Event Listener is the Admin's** (#269, ADR-0011): `event-listener.properties` under
  `coordinator` in `PUT /api/v1/admin/server-configuration`. `/api/v1/event-listeners` and its
  revert are gone. An existing listener is carried into the Admin values when Apchi starts, and
  keeps running from its old mount until the next Admin Apply moves it and removes that mount.
  The chart mounts the coordinator's Server Configuration Secret whole at `/etc/trino/apchi`,
  which the ninth precondition now requires. `event-listener.config-files` in
  `config.properties` is refused: Apchi writes it. An import carrying a non-empty
  `event_listeners` Section is refused, naming where the listener goes now.
- **The chart creates none of the Secrets Apchi writes into** (#268). Apchi writes each one
  that is missing when it starts, from the latest Snapshot and the Admin values, and never
  rewrites one that exists. Created by the chart as Helm hooks, Argo CD recreated them with the
  chart's starting contents on every sync, wiping applied catalogs and grants.
  `bootstrap.create` and `bootstrap.catalogs` fail the render, the second saying to create
  catalogs through Apchi. Upgrading needs nothing -- the existing Secrets stay as they are.
- **Apchi renders the workers' own files too** (ADR-0010, stage 2): `config.properties`,
  `jvm.config`, `node.properties`, `log.properties` and their access control, into
  `trino-server-config-worker`. The chart's Trino ConfigMap is gone.
  `trino.additionalWorkerProperties` fails the render: set those properties with
  `PUT /api/v1/admin/server-configuration`, under `worker`, before upgrading.
- **Workers drain before they restart.** The chart adds a `preStop` hook and
  `trino.worker.gracefulShutdown.gracePeriodSeconds` (120) with
  `trino.worker.terminationGracePeriodSeconds` (600), and fails the render when the second is
  under twice the first. Apchi renders each worker a rule letting its identity, and nobody
  else, ask for the drain.
- **The ninth precondition covers the workers**, and each role must mount every file Apchi
  renders for it from Apchi's Secret.

- **Apchi renders the coordinator's own files** (ADR-0010): `config.properties`, `jvm.config`,
  `node.properties`, `log.properties`, `catalog-store.properties` and
  `access-control.properties`, into the Secret `trino-server-config-coordinator`, which the
  chart now mounts instead of its ConfigMap. The chart values move with it:
  - `trino.jvm` is gone. The heap and JVM flags are per role, under `trino.coordinator.jvm` and
    `trino.worker.jvm`, and query memory under `trino.<role>.memory`. They reach Trino on the
    pod, as `JDK_JAVA_OPTIONS` and `${ENV:...}` references, and the render fails when they do
    not fit the memory limit or each other.
  - `trino.additionalCoordinatorProperties` is gone. Set those properties with
    `PUT /api/v1/admin/server-configuration` -- before upgrading, or the first Apply after it
    drops them. Setting the value fails the render and says so.
- **A Raw File may no longer be at any of those six paths.** Writing one is a `422` naming the
  Server Configuration, an Admin import carrying one is refused, and a Raw File already stored
  at one stops every Apply until it is moved and deleted. A Raw File at a path the deployment
  already mounts is refused too.
- **A ninth precondition**: nothing under `/etc/trino` may be mounted from a volume Apchi does
  not write.

- **Adoption is removed** (ADR-0009). Every `/api/v1/admin/adoption/*` endpoint is gone: the
  discovery, the seed and the adopt step. To bring an existing Cluster's configuration under
  Apchi, import it with `PUT /api/v1/admin/configuration`, which carries the Sections and
  the Admin values, preserved rules and mapping patterns included. The first Apply after that
  makes Snapshot 1.
- **The high-water mark is removed.** The chart value `highWaterConfigMap` and the setting
  `APCHI_HIGH_WATER_CONFIG_MAP` are gone: the value fails the render, and an Apchi started with
  that variable refuses to start and names it. Apchi's Role now only reads ConfigMaps, where it could create and patch
  them before. The ConfigMap an earlier release created (`<release>-high-water`) is left
  behind; delete it with `kubectl delete configmap <release>-high-water`.

### Added

- **Startup and liveness probes on both Trino roles**, Trino's own `health-check`. Liveness is
  loose -- two minutes of no answer -- because restarting the coordinator ends every query.
- **Every container meets the `restricted` Pod Security level**: Apchi, both Trino roles, their
  initContainers, and the Validation pod Apchi creates. A namespace enforcing that level
  refused all of them before, the Validation pod included, which no chart value could fix.

- **A disruption budget for the workers**, on by default (`trino.worker.podDisruptionBudget`,
  `maxUnavailable: 1`): a node drain takes one worker at a time, and each drains its tasks.
- **A NetworkPolicy for Trino**, off by default (`networkPolicy.enabled`). On, only Trino's own
  pods, Apchi's API and the router or ingress controller reach the coordinator, plus the peers
  you list; only Trino reaches a worker. Proved against Calico by a CI job of its own, because
  kind's default network plugin enforces no policy at all.

- `worker` in `/api/v1/admin/server-configuration`: the Admin's properties for every worker,
  refused where they are wiring or sizing as the coordinator's are. A worker-only change
  restarts the workers and not the coordinator, so it costs no query; Review reports it as
  `restarts_workers`.
- `timeouts.workerRolloutSeconds` (1800), because a worker rollout drains one worker at a time.

- `GET`/`PUT /api/v1/admin/server-configuration`: the Admin's properties for the coordinator's
  `config.properties`, `node.properties` and `log.properties`, with no schema over them. Wiring
  and sizing are refused, naming the chart value that owns each; so is any key or value Trino
  would read differently from how it is written. `GET /api/v1/admin/server-configuration/files`
  shows the files as the next Apply writes them, wiring included.
- Apchi writes the coordinator's files on its first start when they do not exist, retrying
  until MongoDB and the API server answer. It never rewrites them at startup.

- **Routes and Ingresses.** `expose.apchi.host` and `expose.trino.host` each create a Route
  where the cluster serves `route.openshift.io/v1` and an Ingress elsewhere (`expose.kind:
  auto`). Termination is `edge` unless set: `passthrough` and `reencrypt` reach Trino over TLS.
- **Trino over HTTPS.** `trino.https` makes the coordinator serve HTTPS from a TLS Secret, which
  `passthrough` and `reencrypt` need.
- **The SSO redirect URL defaults from `expose.apchi.host`** when `auth.oidc.redirectUrl` is not
  set.
- **A CI job running the chart under a real Argo CD** (`tests/argo`), with automated sync, prune
  and self-heal: an Apply, then an unrelated sync, and everything Apchi wrote must survive.

### Fixed

- An Admin Apply interrupted by an Apchi restart is rolled back as an Admin Apply: its Admin
  values go back to what the Cluster last had. It used to be recovered the Operator's way, which
  keeps them. Apply records now say which kind ran (`kind`: `apply` or `admin_apply`).
- A Snapshot number is never reused. Deleting the latest Snapshot from MongoDB by hand used to
  hand its number to the next commit, under a different configuration.
- A Candidate derived from a Snapshot that has been deleted is refused by Review (409) and
  Apply, naming it, instead of being compared with nothing. `POST /candidate/reset` re-derives
  it from the latest remaining Snapshot.

- An Admin change is validated on the probe even when no Section has anything to probe.
  Before, an Admin Apply on such a Cluster delivered raw files to the coordinator unvalidated.
- An Admin Apply's rollback restarts the coordinator when it puts the Admin's files back.
  Before, the files were rewritten after the restart, so a restored raw file reached the
  coordinator only if a Section happened to restart it.
- An Admin Apply's rollback restores the Admin values the last successful Apply delivered.
  Before, it restored the document as it was one write back, so of two Admin changes made
  between Applies, only the second was undone.
- Review reports the coordinator restart that a staged Server Configuration or Raw File will
  cause at the next Apply, whoever starts it.
- Audit events and validations recorded under the Event Listeners Section still read after it
  was retired (#272). One such record used to fail the whole page of the audit log or the
  validation history it was on.

## 0.3.0 — 2026-11-24

### Breaking

- **`pod.caBundle` is now `caBundle`, and mounted into every pod** -- Apchi, MongoDB, the Trino
  coordinator and workers, and the Validation pod -- at `/etc/pki/tls/certs/ca-bundle.crt`.
  `pod.caBundle.mountPath` is gone, and `key` defaults to `ca-bundle.crt`, the key OpenShift's
  injected bundle uses, instead of `ca.crt`.
- **The CA bundle no longer turns on TLS to MongoDB by itself.** It is what every pod trusts
  now, and handed to PyMongo it made a plaintext MongoDB -- the bundled one included --
  unreachable. It reaches MongoDB when `mongodb.uri` says `tls=true` or a client certificate is
  configured. A TLS MongoDB used without a client certificate needs `tls=true` in its URI.

- **One chart: `charts/apchi` now installs Trino too**, and `charts/trino` is gone. It was
  never published, so anyone running it ran it from the repository. The Trino values move
  under `trino:` -- `worker.replicas` becomes `trino.worker.replicas`, `image.*` becomes
  `trino.image.*`, `coordinator.*` becomes `trino.coordinator.*`, `authentication.type`
  becomes `trino.authentication.type`, and so on; the ones already under `trino:` keep their
  names. `trino.coordinatorDeployment`, `trino.workerDeployment` and `trino.containerName` are
  gone: Apchi is configured from the names the chart gives Trino, set by `trino.name`
  (default `trino`). `trino.url` defaults to that Service.

  Moving an install from two releases to one restarts Trino once, because Helm cannot move
  resources between releases:

  1. `helm uninstall trino` -- the Trino release. Apchi's Secrets are kept on uninstall, so
     the catalogs, permissions and mapping survive.
  2. `helm upgrade apchi oci://ghcr.io/infinityhub123/charts/apchi --version <this>`, with the
     Trino values moved under `trino:`.
  3. If Resource Groups or an Event Listener are configured, run one Apply. Apchi adds those
     two volumes to the coordinator itself, and a recreated Deployment starts without them.

- **A coordinator that mounts `/etc/trino` as one volume is no longer supported** -- the
  official `trinodb/charts` chart and most hand-written manifests (ADR-0008). Apchi supports
  only the file-by-file shape its own chart renders, and refuses the other before an Apply as
  it always has. `APCHI_RESOURCE_GROUPS_PROPERTIES_FROM_DEPLOYMENT` and
  `APCHI_EVENT_LISTENER_CONFIG_FILES_FROM_DEPLOYMENT` are gone, with the chart's
  `deployment.providesResourceGroupsProperties` and `deployment.setsEventListenerConfigFiles`;
  an install still setting them stops at startup, naming them. `DELETE /event-listeners/{name}`
  no longer refuses to empty the Section, since that refusal existed only for that shape.

### Changed

- **`javaTruststore`: a Java truststore for every pod that runs Trino**, the Validation pod
  included, mounted at `/etc/pki/java/truststore/cacerts` with the JVM pointed at it -- in
  `jvm.config` on the Cluster, through `JDK_JAVA_OPTIONS` on the Validation pod. An optional
  password comes from a Secret. Apchi learns both through `APCHI_VALIDATION_CA_BUNDLE` and
  `APCHI_VALIDATION_JAVA_TRUSTSTORE`, which the chart sets.

## 0.2.1 — 2026-11-24

- **The bundled Trino chart starts under an arbitrary uid.** Its `node.properties` replaced
  the image's whole and dropped `node.data-dir`, so the launcher fell back to
  `/usr/lib/trino`, which only uid 1000 can write. It now sets `node.data-dir=/data/trino`
  and mounts a writable `emptyDir` there on both roles. `trino.fsGroup: null` renders no
  `fsGroup`, and `coordinator.seedResources` gives the seed initContainer requests and
  limits.
- **Neither chart nor the Validation pod sets a security context any more**, beyond the
  `fsGroup` they always had. 0.2.0 added `runAsNonRoot`, the seccomp profile and dropped
  capabilities. OpenShift adds those itself, so the charts no longer duplicate them. Under
  `restrictedPodSecurity` the Validation pod still carries no `fsGroup` and a writable
  `/data/trino`, which the platform cannot supply.

## 0.2.0 — 2026-11-24

### Breaking

- **Apchi refuses to start on an `APCHI_` variable it does not read**, naming it and the
  setting it is closest to. A misspelt or invented setting used to be ignored, leaving Apchi
  on the default it was meant to replace. Kubernetes' service-link variables are exempt.
- **Session cookies are always `Secure`.** They used to be only in `prep` and `prod`. Serve
  Apchi over TLS, or reach it on `http://localhost`, which browsers treat as secure.
- **`environment` is deprecated** and removed in the next release. Any value is accepted now,
  not only `np`/`test`/`prep`/`prod`; while set it still decides the log level and format,
  with a warning. Unset, logging defaults to INFO and console lines: set `APCHI_LOG_LEVEL` and
  `APCHI_LOG_JSON` (chart: `logging.level`, `logging.json`). The chart no longer sets it.

### Changed

- **MongoDB's client certificate and key can be two files**: `APCHI_MONGO_CERTIFICATE_FILE`
  and `APCHI_MONGO_KEY_FILE` (chart: `mongodb.tls.certificateKey`, `.keyKey`), joined by Apchi
  into one private file whatever newline either ends with. One combined file still works.
- The chart sets `enableServiceLinks: false`.
- **`/docs` and `/redoc` work without internet access.** Swagger UI 5.34.1 and Redoc 2.5.4 are
  served from the image instead of a public CDN, and Redoc no longer loads Google Fonts.
- **The chart's CA bundle can come from a ConfigMap** (`pod.caBundle.configMap`), such as
  OpenShift's injected trusted-CA bundle.
- **Apchi runs on OpenShift's `restricted-v2`.** The image runs as any uid: its tree belongs
  to group 0 and its `USER` is the number `10001`. Every pod the chart renders now sets
  `runAsNonRoot`, the `RuntimeDefault` seccomp profile, no privilege escalation and every
  capability dropped. A cluster that forbids pinning `fsGroup` sets `restrictedPodSecurity`
  (`APCHI_RESTRICTED_POD_SECURITY`). The Validation pod then carries no `fsGroup` and the
  same security context, and Apchi accepts `0644` credential mounts on the Trino pods
  instead of refusing them. `validation.resources` (`APCHI_VALIDATION_RESOURCES`) gives the
  Validation pod requests and limits.

## 0.1.1 — 2026-11-02

The first published release, and the baseline this file measures from. The six Sections
through the full lifecycle — stage, review, validate, apply, verify, commit — on both
deployment shapes, with Adoption, three authentication modes, the audit history, and outbound
TLS to all four destinations. Earlier history is the commit log.

Published as `ghcr.io/infinityhub123/apchi:0.1.1` and
`oci://ghcr.io/infinityhub123/charts/apchi` at version and appVersion `0.1.1`.
