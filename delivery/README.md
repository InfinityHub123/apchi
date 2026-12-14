# Apchi's delivery

How the configuration Apchi edits reaches Trino, with nothing installed in Argo CD beyond what a
platform already runs: Argo CD and the Argo CD Vault Plugin's Helm plugin (ADR-0012).

## The client's folder

The platform's setup automation creates the chart from `chart/` in this directory: the
official Trino chart, unmodified, and the delivery templates beside it.

```
├── Chart.yaml
├── charts/trino-1.45.0.tgz    the official Trino chart, committed beside it
├── templates/                  the catalogs, certificates, Raw Files and secrets Secrets, and
├── files/                      the Jobs and the coordinator's drain, with their scripts
└── values.yaml
```

Every cluster of the client is an Argo CD Application rendered by the Vault Plugin's Helm
plugin: `helm template <release> . <values files> | argocd-vault-plugin generate -`. The Helm
release is the cluster's name, and Apchi's `clusters` setting lists it. Where the values are is
the platform's choice, and Apchi's settings say it:

- **In the chart's folder.** Each client has its own copy of the chart, and Apchi edits its
  `values.yaml`: `git.folder` is the folder.
- **In a repository of their own.** One chart serves every client, and each client's folder
  in the values repository holds layers: the platform's, such as a size profile, and last the
  one Apchi edits. `git.folder` and `git.valuesFile` name it, and the pipeline layers the
  files as the Applications do (see Validation).

## When a change reaches the clusters

Argo CD syncs an Application when it sees a new commit in the repository it renders. With the
values in the chart's folder, that is every merge, Apchi's revert included. With the values in
a repository of their own -- the chart's repository reading it as a submodule, say -- Argo CD
sees no commit there: after a merge someone refreshes the client's Applications and syncs
them. Apchi shows each cluster still on the change before until then. A revert Apchi commits
waits for the same refresh.

## What the configuration is in the values

Apchi edits the keys below that are not marked an Admin's, and keeps everything else in the
file as written, comments included. An Admin edits the rest by hand; Apchi reads them, so the
pipeline's probe runs them, and never writes them.

| Key | What |
|---|---|
| `trino.additionalConfigProperties` | `config.properties` on every node (an Admin's, in Git) |
| `trino.server.coordinatorExtraConfig`, `workerExtraConfig` | one role's `config.properties` (an Admin's) |
| `trino.additionalNodeProperties`, `additionalLogProperties` | node and log properties (an Admin's) |
| `trino.eventListenerProperties` | the event listener (an Admin's) |
| `trino.accessControl` | the access rules, re-read without a restart |
| `trino.resourceGroups` | resource groups |
| `trino.coordinator.additionalConfigFiles."user-mapping.json"` | the certificate mapping |
| `trino.apchi.certificates` | client certificates, at `/etc/trino/certificates/` |
| `trino.apchi.rawFiles` | Raw Files, at `/etc/trino/raw/` (an Admin's) |
| `trino.apchi.env` | secret server properties, which reach Trino as `${ENV:...}` (an Admin's) |
| `apchi.catalogs` | catalogs, applied by SQL |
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

## Validation

Every merge request into `main` -- Apchi's, and an admin's made by hand -- runs the
repository's pipeline. `gitlab-ci.yml` is the reference: for
each client folder the merge request changes, a job runs `python -m app.validate <folder>` from
Apchi's image. It layers the folder's values files as the Applications do, resolves the values' Vault placeholders, starts a throwaway Trino with the
image the values name (`trino.image.tag` must be pinned), creates every catalog and asks each
to connect, and prints why anything failed. Apchi's Apply opens the merge request, and has the
Git provider merge it once its pipeline passes; the next Apply after a failure runs it again.
The repository holds other products too, so the jobs run only for merge requests that change
`TRINO_ROOT`, and the root `.gitlab-ci.yml` includes `gitlab-ci.yml`.

The job runs on a runner in a validation namespace that reaches every client's databases, as
`validation.yaml`'s service account. Its settings are `APCHI_VALIDATION_*`: `RESOURCES`,
`TIMEOUT_SECONDS`, `CA_BUNDLE` and `JAVA_TRUSTSTORE` (a ConfigMap or Secret key, as JSON),
`RESTRICTED_POD_SECURITY`, `UNREACHABLE_CATALOGS_FAIL`, and `VAULT_ROLE` for Vault's JWT login
with the job's `VAULT_ID_TOKEN` (or `VAULT_TOKEN`).

Which files make a client's values is `VALUES_FILES`, in Helm's order from the root of the
checkout, `{folder}/values.yaml` unless set. `{folder}` is the client's folder; with
`PARAMETERS_FILE`, a JSON file in it such as the one an ApplicationSet's Git files generator
reads, `{<key>}` is any of its keys, nested ones joined with dots:

```
APCHI_VALIDATION_PARAMETERS_FILE: config.json
APCHI_VALIDATION_VALUES_FILES: >-
  {folder}/config.json
  trino/resources/{infra_flavor}.yaml
  {folder}/client_values.yaml
```

## What the platform provides

- The setup automation that creates the chart and the client's folder, and an Application per
  cluster with `retry.limit: 0`: Apchi reverts a failed sync instead.
- The repository's pipeline and runner, a Vault JWT role for it, merge commits, and Apchi's
  account allowed to push to `main` for reverts.
- Vault keeping enough versions (`max_versions`) for the commits a revert may return to.
- Apchi's chart, which creates the `apchi-delivery` ServiceAccount the Jobs run as.
