# Apchi's delivery package

How a configuration repository that Apchi writes reaches Trino. The platform team pins a version
of this package and owns it. Apchi only writes the repository and reads the status described
below (ADR-0012).

## The configuration repository

Only native Trino files. Apchi writes every one of them.

| File | What Trino does with it |
|---|---|
| `catalogs/<name>.properties` | A catalog, applied by SQL. A change never restarts Trino. |
| `access-control/rules.json` | File-based access control. Re-read on a timer, so no restart. |
| `resource-groups/resource-groups.json` | File-based resource groups. Read at startup. |
| `certificate-mapping/user-mapping.json` | How certificate subjects become users. Read at startup. |
| `server/config.properties` | `config.properties` on every node. Read at startup. |
| `server/coordinator.properties`, `server/worker.properties` | `config.properties` on one role. |
| `server/node.properties`, `server/log.properties` | Those files on every node. |
| `server/event-listener.properties` | The event listener. |
| `certificates/<name>.pem`, `.key` | At `/etc/trino/certificates/` on every node. |
| `raw/<name>` | At `/etc/trino/raw/` on every node. |

A secret is a Vault Plugin placeholder pinned to a version, where the value goes:
`connection-password=<path:secret/data/apchi/catalogs/pg/connection-password#value#3>`. A key
or a Raw File is a placeholder in its entirety. A secret in a server file reaches Trino as
`${ENV:...}`, because those files are ConfigMaps.

## What a sync does

Each cluster is one Argo CD Application ([`application.yaml`](application.yaml)) rendered by
[`render.sh`](render.sh): the official chart with the platform's values and then this
configuration's, and [`chart/`](chart) beside it.

1. **lock** (Sync hook, wave −1): take ConfigMap `apchi-rollout-lock`. Exactly one cluster
   holds it, so clusters change one at a time. A revision Apchi has reverted stops here.
2. **The chart applies.** A file Trino reads at startup is in a checksum on the pod template,
   so changing it rolls the pods. With a Gateway, the coordinator's `preStop` leaves routing
   and waits for its queries; workers use the chart's graceful shutdown.
3. **catalogs** (PostSync): `CREATE`, `DROP` then `CREATE`, or `DROP`, against a record of
   what was applied. Only `trinoUser` may manage catalogs.
4. **verify** (PostSync): every worker joined, a query runs, the backend is active in the
   Gateway.
5. **unlock** (PostSync).
6. **report** (SyncFail): why, and the last lines of the failing pods' logs. The lock stays
   held, so a bad change stops at one cluster.

## What Apchi reads and writes

- `apchi-delivery-<cluster>`: each cluster's `revision`, `phase` (`waiting`, `syncing`,
  `succeeded`, `failed`, `abandoned`), `step`, `summary`, and on failure `message` and `logs`.
  Apchi reverts `main`'s head when a cluster failed it.
- `apchi-control`: Apchi's `abandoned` revisions, and `halted` when a revert failed too.

## Installing it

- A sidecar of `argocd-repo-server` with `helm` and `argocd-vault-plugin`, with this directory
  at `/home/argocd/apchi-delivery` and [`plugin.yaml`](plugin.yaml) as its plugin config.
- Each Application: `retry.limit: 0`, because Apchi reverts a failed sync instead; automated
  sync on.
- Vault keeps enough versions (`max_versions`) for the commits a revert may return to.
- Apchi's chart creates the `apchi-delivery` ServiceAccount the Jobs run as.

The platform's values must not set the lists [`chart/templates/trino-values.yaml`](chart/templates/trino-values.yaml)
sets, since a later values file replaces a list whole. The properties in `owned` in
[`chart/values.yaml`](chart/values.yaml) are the platform's, and a configuration that sets one
fails to render.
