# Apchi: design

Apchi is a management layer over a Trino deployment's configuration. It edits the official
Trino chart's `values.yaml` in each client's folder in Git and keeps the secrets in Vault. Every
merge request's pipeline validates it on a real Trino, and Git merges only what passed. Argo CD, with the Argo CD Vault
Plugin's Helm plugin, renders the folder and puts each merged change on the clusters; nothing is
installed in Argo CD for Apchi. Apchi owns *what*
Trino is configured to do; the platform owns *how* it is delivered. ADR-0012 records the
decision and the alternatives; the vocabulary is `CONTEXT.md`'s.

## 1. Shape

```
                 Git provider (GitLab; Forgejo in tests)
   Apchi  ──────▶  the configuration repository: a chart folder per client, its values.yaml
     │    ──────▶  Vault: every secret, versioned       │
     │                         │                        │ each merge request's pipeline
     │                         ▼                        ▼
     │            Argo CD + the Vault Plugin's    the validation namespace: a runner,
     │            Helm plugin                     and a throwaway Trino per job
     │                         │ one Application per cluster, on the client's folder
     ▼                         ▼
   the Trino namespace: each cluster, and delivery's status
```

Per client: one Apchi, one folder, and one to three clusters, each an Argo CD Application on
the folder. Shared by the platform: the Git provider, Vault, Argo CD and
the Trino Gateway. Apchi reaches the Git provider, Vault and the Kubernetes API in its own
namespace, and nothing else: it needs no route to Argo CD.

## 2. The configuration repository

The platform's setup automation creates the chart from `delivery/chart`: the official chart in
`charts/` and the delivery templates. Each client's values are either the chart folder's own
`values.yaml`, a copy of the chart per client, or the last of several layers in a folder of a
repository of their own, one chart serving every client. Settings name the folder and the file;
nothing in Apchi names a repository or a layout. Apchi edits only its keys in that one file,
keeping every other byte as written -- the automation's settings, an admin's hand edits,
comments (`app/values.py`, `delivery/README.md`).

Inside Apchi the configuration is Trino's own files, which `app/values.py` maps to and from those
keys:

| File | Section | Trino reads it |
|---|---|---|
| `catalogs/<name>.properties` | catalogs | by SQL, with no restart |
| `access-control/rules.json` | permissions | on a timer, with no restart -- once there |
| `resource-groups/resource-groups.json` | resource groups | at startup |
| `certificate-mapping/user-mapping.json` | certificate mapping | at startup |
| `certificates/<name>.pem`, `.key` | client certificates | on each connection, by the driver |
| `server/{config,coordinator,worker,node,log,event-listener}.properties` | server configuration, in Git | at startup |
| `raw/<name>` | Raw Files, in Git | at startup |

Certificates are at `/etc/trino/certificates/<name>` on every node and Raw Files at
`/etc/trino/raw/<name>`: those two paths are what a catalog or a property names them by.

### Secrets

A property is secret when its key looks like one -- `password`, `secret`, `token` and the like,
the rule log redaction uses. A private key is secret whole. Apchi writes each
secret value to Vault (KV version 2) and puts in its place the Argo CD Vault Plugin's
placeholder, pinned to the version written:

```
connection-password=<path:secret/data/apchi/catalogs/finance/connection-password#value#3>
```

An unchanged value keeps its version, so a commit names exactly the secrets it ran with and a
revert restores them. A value changed in Vault directly does nothing until it is changed
through Apchi. Apchi refuses `<path:` and `{{` in anything it writes: the Vault Plugin would
fill in the first, and Helm would run the second.

## 3. Editing

The **Candidate** is a branch off `main`, named `apchi-candidate-<folder>-<id>`; Apply opens its
merge request. One repository may hold every client's folder: each client has
its own Candidate, so clients apply independently, and its history is the commits that changed
its `values.yaml`. The repository merges with merge commits, not fast-forward, or one client's
merge would leave every other client's request behind. An edit reads the Candidate's files with their secrets resolved,
changes some, and commits them, named after the caller -- Git's history is the audit trail.
Each write carries the blob it read, so a stale edit gets 409. The first edit after a merge
starts a new branch: a Git provider deletes a merged branch, and closes its requests, in the
background.

Each Section checks what it can without a coordinator: names, the properties format, the
properties the platform sets, CPU limits Trino would refuse. Everything else is Validation's.

- **Catalogs**: a connector and its properties, one file each.
- **Permissions**: Grants by literal name; Apchi writes them as anchored, escaped rules, so a
  grant on `finance` is not a grant on `finance_archive`, and reads its own rules back. The
  file also holds what Apchi reserves: only delivery's Trino user manages catalogs, everyone
  may execute queries and see and kill their own, `kill_query` is allowed, and `/metrics` is
  readable. Until an Admin enforces the Grants, everything no Grant names stays allowed.
- **Resource groups** and the **certificate mapping**: Trino's own JSON, read and replaced
  whole.
- **Client certificates**: a ZIP holding a certificate and its key, in any common format; Apchi
  proves they are a pair and stores both as PEM.
- **Server configuration** and **Raw Files**: an Admin's, edited by hand in `values.yaml`.
  Apchi reads them, so the probe runs them, and never writes them: an Admin's merge request
  runs the same pipeline. A secret there is the Admin's to put in Vault, with its placeholder
  in the values (a server property's as `${ENV:<name>}`, the placeholder at `trino.apchi.env.<name>`).

## 4. Validation and Apply

Every merge request into `main` -- Apchi's, and an admin's made by hand -- runs the repository's
pipeline (`delivery/gitlab-ci.yml`). For each client folder the
merge request changes, a job runs `python -m app.validate <folder>` from Apchi's image, on a
runner in a validation namespace of its own. The job logs in to Vault with its ID token, so CI
holds no credentials for any client's namespace.

**Validation** layers the folder's values files as the Applications do (a setting lists them),
resolves every Vault placeholder, and runs a
coordinator in the job's namespace with the image the values name -- `trino.image`, whose tag
or digest must be pinned, or the chart would run a version the values do not say. Every file
is mounted where delivery puts it, with the properties that make Trino read it. A file Trino
refuses stops it starting, and the lines of its log that say why are printed against the file
Trino named. Then every catalog is created on it and asked to list its schemas, so a wrong
password or host fails here. A catalog the probe cannot reach is a warning unless
`APCHI_VALIDATION_UNREACHABLE_CATALOGS_FAIL` is set. Probes are named after their job, so
pipelines run side by side; each deletes its probe however it ends, and a probe whose job was
killed stops at its deadline.

**Apply** opens the Candidate's merge request -- edits open none, so the pipeline runs only for
what someone applies -- waits for its pipeline to start, and asks the Git provider to merge its
head once that passes: GitLab's auto-merge, pinned to that commit, deleting the branch then.
Apchi never sets it before the pipeline starts, since GitLab's auto-merge merges at once a
merge request with none: the gate is the pipeline, not a branch rule, and only the platform's
admins can write to the repository. A failed pipeline leaves the merge request open; the next
Apply closes it and opens a new one, which runs the pipeline again -- on the same commit, after a
database was briefly down, or on the fix. `GET /apply` reports the pipeline and links to it.

The repository holds other products too. Trino's pipeline runs only for merge requests that
change Trino's folder (`rules: changes`), and validates only the clients they change: a layer
every client shares changes them all.

## 5. Delivery

Each cluster's Application renders the chart with the client's values through the Vault
Plugin's Helm plugin -- `helm template <cluster> . <values files> | argocd-vault-plugin generate -`
-- which the platform already runs: the official chart, and beside it the delivery templates'
Secrets and hook Jobs. `delivery/README.md` is the contract.

Argo CD syncs when it sees a commit in the repository it renders. Where the values are in a
repository of their own, it sees none: after a merge, a person refreshes the client's
Applications and syncs them, and a revert waits for the same. Until then `GET /delivery` shows
each cluster on the change before.

A sync, per cluster:

1. **lock** (Sync hook, wave −1) creates ConfigMap `apchi-rollout-lock`; exactly one cluster
   holds it. A commit Apchi has abandoned stops here.
2. **The chart applies.** The official chart hashes its ConfigMaps into the pod template, and
   the delivery values hash `trino.apchi` (certificates, Raw Files, secret properties) beside
   them, so changing what Trino reads at startup rolls the pods, whoever changed it. Catalogs
   and access rules are outside both.
3. **catalogs** (PostSync) runs `CREATE`, `DROP` then `CREATE`, or `DROP`, against a record
   of what it applied: Trino does not report a catalog's properties back.
4. **verify** (PostSync): every worker joined, a query runs, the cluster is an active Gateway
   backend.
5. **unlock** (PostSync).
6. **report** (SyncFail): why, with the last lines of the failing pods' logs. The lock stays
   held, so a failed change stops at one cluster.

**Restarts drain** where there is a Gateway: the coordinator (`Recreate`; Trino has one) leaves
the Gateway's routing in `preStop` and waits for its queries, and returns once it serves;
workers use the chart's graceful shutdown. That covers every restart, whatever caused it.
Without a Gateway a restart is a plain `Recreate`. A secret in a server file reaches Trino as
`${ENV:...}`, because server files become ConfigMaps.

Each commit Apchi makes stamps a change id into the values (`apchi.change`): the chart cannot
know the commit it is rendered from, so the Jobs report the change id, and a ConfigMap carrying it
makes every cluster sync every change.

## 6. Watching, reverting, halting

Delivery writes each cluster's status to `apchi-delivery-<cluster>`: the commit, the phase
(`waiting`, `syncing`, `succeeded`, `failed`, `abandoned`), the step, a summary, and on failure
the reason and the log lines. Apchi reads it (`GET /delivery`, logs redacted) and, when a
cluster failed the change `main` holds, finds the commit on `main` that made it -- following
`main`'s own line, since `main`'s head may be another client's:

- it records the change as **abandoned** in `apchi-control`, so a sync of it still waiting for
  the lock stops -- Argo CD does not cancel a running sync when a new commit arrives;
- it checks Vault still holds every version the earlier commit names, and commits a **revert**
  of the client's `values.yaml` alone, with the reason, delivered like any other commit.

A revert that also fails **halts** delivery: nothing reverts a revert, Applies are refused, and
an Admin clears the halt once the cause is fixed. A failure of an older commit is ignored. A
sync Argo CD never starts -- Argo CD down, Vault unreachable, a render error -- leaves the status
unchanged, which `GET /delivery` shows against when `main` moved.

## 7. Sign-in

`none` (every caller is an Admin), a static password set when the chart is installed, or OIDC,
where an admin group maps to Admin. A session is an HMAC-signed cookie: Apchi stores nothing.

## 8. Operating

- One replica: the watch reverts, and two would race to.
- Vault keeps enough versions (`max_versions`) for the commits a revert may return to.
- Every Application has `retry.limit: 0`: Apchi reverts a failed sync instead.
- A single cluster has no Gateway to drain to, so it is unavailable to new queries while its
  coordinator restarts.
- Apchi and the probe meet Kubernetes' "restricted" Pod Security level; under OpenShift's
  restricted-v2 (`restrictedPodSecurity`, `APCHI_VALIDATION_RESTRICTED_POD_SECURITY`) the
  platform assigns the uid and group.
- The repository: merge commits, and Apchi's account allowed to push to `main` for reverts.

## 9. Technology

- Python, FastAPI, Pydantic models across every module boundary, rejecting unknown fields.
- The Git provider and Vault through `httpx` against their documented APIs: no Git CLI, no
  clone, no state.
- The official `kubernetes` and `trino` clients, synchronous, wrapped in a threadpool in
  `adapters/` only.
- Outbound TLS through `app/trust.py`: a configured CA is added to the public store, never
  substituted for it.
- Tests: tier 1 against a real Forgejo, Vault and Trino with Kubernetes faked; the delivery
  package rendered with Helm against the official chart; end to end on kind with Argo CD, the
  Vault Plugin and the Gateway (`tests/e2e`).

## 10. Conventions

- A comment states the constraint, not the mechanism: the Trino or Kubernetes behaviour a reader
  could not infer from the code.
- Every `except` names the exception; a failure inside a loop fails the operation.
- Log file names and change summaries, never a payload; redaction keyed on secret-bearing names
  runs at every level.
- `openapi.json` is committed and CI fails on a diff.
