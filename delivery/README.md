# Apchi's delivery

How the configuration Apchi edits reaches Trino, with nothing installed in Argo CD beyond what a
platform already runs: Argo CD and the Argo CD Vault Plugin's Helm plugin (ADR-0012).

## The client's folder

Each client has one folder in the configuration repository, which the platform's setup
automation creates from `chart/` in this directory:

```
<client>/
├── Chart.yaml
├── charts/trino-1.45.0.tgz    the official Trino chart, unmodified, committed beside it
├── templates/                  the catalogs, certificates, Raw Files and secrets Secrets, and
├── files/                      the Jobs and the coordinator's drain, with their scripts
└── values.yaml                 written by the automation, edited by Apchi and by admins
```

Every cluster of the client is an Argo CD Application on this folder (`application.yaml` is an
example), rendered by the Vault Plugin's Helm plugin: `helm template <app> . |
argocd-vault-plugin generate -`. The Application's name is the cluster's name, and Apchi's
`clusters` setting lists it.

## What Apchi edits in values.yaml

Apchi edits only these keys, and keeps everything else in the file as written, comments
included. A property the platform sets stays where it is, and Apchi neither shows nor
changes it.

| Key | What |
|---|---|
| `trino.additionalConfigProperties` | `config.properties` on every node (Apchi's lines) |
| `trino.server.coordinatorExtraConfig`, `workerExtraConfig` | one role's `config.properties` (Apchi's lines) |
| `trino.additionalNodeProperties`, `additionalLogProperties` | node and log properties |
| `trino.eventListenerProperties` | the event listener |
| `trino.accessControl` | the access rules, re-read without a restart |
| `trino.resourceGroups` | resource groups |
| `trino.coordinator.additionalConfigFiles."user-mapping.json"` | the certificate mapping |
| `checksum/apchi` in `trino.coordinator.annotations`, `trino.worker.annotations` | restarts Trino when something it reads at startup changed |
| `apchi.catalogs` | catalogs, applied by SQL |
| `apchi.certificates`, `apchi.rawFiles` | client certificates and Raw Files, at `/etc/trino/certificates/` and `/etc/trino/raw/` |
| `apchi.env` | secret properties, which reach Trino as `${ENV:...}` |
| `apchi.change` | the change each commit is, which every cluster reports |

Every secret is a Vault Plugin placeholder pinned to a version, such as
`<path:secret/data/apchi/catalogs/pg/connection-password#value#3>`. The Vault Plugin fills it in
when Argo CD renders.

## What a sync does

1. **lock** (Sync hook, wave −1): take ConfigMap `apchi-rollout-lock`. Exactly one cluster holds
   it, so clusters change one at a time. A change Apchi has reverted stops here.
2. **The chart applies.** With the Gateway, the coordinator's `preStop` leaves its routing and
   waits for its queries; workers finish their tasks.
3. **catalogs** (PostSync): `CREATE`, `DROP` then `CREATE`, or `DROP`, against a record of what
   was applied. Only `apchi.trinoUser` may manage catalogs.
4. **verify** (PostSync): every worker joined, a query runs, the cluster is active in the
   Gateway.
5. **unlock** (PostSync).
6. **report** (SyncFail): why, with the failing pods' last log lines. The lock stays held, so a
   failed change stops at one cluster.

Each step writes `apchi-delivery-<cluster>` in the Trino namespace: the change, the phase, the
step, and on failure the reason and the log lines. Apchi reads it, reverts a change a cluster
failed, and records the change as abandoned in `apchi-control`.

## What the platform provides

- The setup automation that creates the folder, and an Application per cluster on it with
  `retry.limit: 0`: Apchi reverts a failed sync instead.
- Vault keeping enough versions (`max_versions`) for the commits a revert may return to.
- Apchi's chart, which creates the `apchi-delivery` ServiceAccount the Jobs run as.
