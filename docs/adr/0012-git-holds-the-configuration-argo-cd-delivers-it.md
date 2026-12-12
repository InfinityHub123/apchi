---
status: accepted
---

# Git holds the configuration, and Argo CD delivers it

Apchi stops storing configuration and stops applying it. It becomes a management layer over
**native Trino configuration files** in a client-configuration Git repository, of which it is
the only writer. Each change is a merge request, validated in the Trino namespace before it
merges. The platform team's delivery, Argo CD with the official Trino chart, applies `main` to
the clusters, and a failed sync makes Apchi revert the merge. Secret values live in Vault, and
the files hold only references to them. MongoDB goes.

**Apchi owns what Trino is configured to do. The platform team owns how that configuration is
delivered and applied.** The two meet at a documented contract: the repository's layout, and
the status delivery reports back.

Two things drove it:

- **The platform team wants client configuration kept apart from infrastructure, with no
  database to run.** Git already gives history, diffs and an off-site copy, Vault already
  versions secrets, and Argo CD already delivers everything else on the platform.
- **Trino's configuration changes rarely**, so a merge-then-sync round trip costs little.

## The repository

Only native Trino files, in the formats Trino reads:

```
catalogs/<name>.properties
access-control/rules.json
resource-groups/resource-groups.json
server/config.properties, coordinator.properties, worker.properties
server/node.properties, log.properties, event-listener.properties
certificate-mapping/user-mapping.json
certificates/<name>.pem, <name>.key
raw/<name>
```

A secret is the Argo CD Vault Plugin's placeholder, pinned to a Vault version, written where
the value goes:
`connection-password=<path:secret/data/apchi/catalogs/finance_pg/connection-password#value#3>`.
A file that is secret in its entirety, a key or a Raw File, holds only its placeholder. An
unchanged secret keeps its version, so every commit names exactly the values it ran with.

## The flow

1. An Admin or Operator edits in Apchi, through forms over these files. Apchi checks the edit,
   writes new secret values to Vault, and commits the files to the one candidate branch.
2. On Apply, Apchi opens or updates the merge request and runs the validation pod in the Trino
   namespace, with **the merge request's files as they are**, their placeholders resolved from
   Vault, and the running Trino's image. It reaches the real databases, so a wrong password or
   host fails here. The result is the merge request's commit status.
3. On success, Apchi merges, pinned to the commit it validated.
4. Argo CD renders each cluster's Application -- the official `trinodb/charts` chart, the
   platform's values, and these files mapped onto the chart's keys -- and syncs them one at a
   time.
5. Delivery reports each cluster's outcome in the Trino namespace. On a failure Apchi reverts
   the merge, and Argo CD syncs the revert like any other change.

## The rules

1. **One open merge request per Trino deployment.** Two merge requests validated against the
   same `main` were never validated together (ADR-0002).
2. **Argo CD does not retry a failed sync.** A retry would re-apply the revision Apchi is about
   to revert.
3. **Delivery makes a cluster match the revision. It never replays a diff.** A revert is then an
   ordinary sync, with no separate undo logic.
4. **If the revert's sync fails too, stop.** Nothing reverts the revert. Apchi halts: it refuses
   new Applies until an Admin clears the halt, after the cause is fixed. Two failures in a row
   mean the problem is not the configuration (ADR-0004).
5. **Clusters roll out one at a time**, every sync -- the platform's included -- taking one
   shared lock first. A failed sync keeps it, so a bad change stops at one cluster.

## Delivery, which the platform team owns

This repository ships a reference delivery package; the platform team pins a version and owns
it. Its parts:

- **Mapping.** The Vault Plugin's Helm command passes each file to the chart key that consumes
  it (`server.coordinatorExtraConfig`, `accessControl`, `resourceGroups`, mounted Secrets and
  ConfigMaps), then substitutes the placeholders. Apchi writes no Helm values: which keys the
  files may reach, and which properties are the platform's, is delivery's to decide and
  enforce. Apchi checks the same denylist only to report it early.
- **Restarts** follow Kubernetes: a changed pod template rolls the pods. The chart's checksums
  cover its ConfigMaps, and delivery adds one over the files Trino reads at startup that the
  chart does not hash -- certificates, the certificate mapping, Raw Files, secrets in server
  properties.
- **Reloads without a restart:** access rules, through the chart's `accessControl.refreshPeriod`
  (Trino re-reads the file); catalogs, through SQL. Resource groups, server properties and the
  certificate mapping are read only at startup -- tested on Trino 484.
- **Catalogs are SQL, so a catalog change never restarts Trino** (ADR-0001). The catalogs are
  one Secret outside every checksum. A Job compares them with a record of what it applied to
  that cluster, because Trino does not report a catalog's properties back, and runs
  `CREATE`, `DROP` then `CREATE`, or `DROP`. Only that Job's Trino user may manage catalogs, so
  the record cannot drift. The coordinator seeds its catalog store from the same Secret when it
  starts.
- **Draining, when a Gateway is configured.** The coordinator runs with `Recreate`; its
  `preStop` leaves the Gateway's routing and waits for its queries, its `postStart` returns
  it. Workers use the chart's graceful shutdown. This covers every restart, whatever caused
  it. Without a Gateway there is nothing to drain to, and a restart is a plain `Recreate`.
- **The Jobs are simple:** short scripts in a small standard image with `kubectl`, `curl` and
  `jq`. Lock (a Sync hook), catalogs, verify, unlock (PostSync), report (SyncFail). None runs
  Apchi's image.

## The contract between them

- **The repository layout** above, which Apchi writes and delivery reads.
- **Status.** Delivery writes each cluster's revision, phase, step and summary to a ConfigMap in
  the Trino namespace, and on failure the reason and the last lines of the failing pods' logs.
  Apchi reads it there, so it needs no route to Argo CD.
- **Abandoned revisions.** When Apchi reverts a revision it records it, and a sync of that
  revision still waiting for the lock fails before changing anything. Argo CD does not cancel a
  running sync when a new commit arrives.

## The choices inside it

- **GitLab is the target, and Forgejo is supported too**, through one small interface. The test
  suites run Forgejo.
- **Apchi runs the validation, not CI.** It already has the validation pod, and holds the Vault
  access the pod needs.
- **Sign-in needs no storage.** `none`, a static password set when the chart is installed, or
  OIDC, with a signed-cookie session. Local users and API tokens go.

## Considered

- **An Apchi-specific format in Git, with Helm values generated beside it.** The first version
  of this design. The format gave nothing native files do not -- they parse and validate as
  easily, the placeholder marks a secret, and Git gives history -- and the generated values
  duplicated it, put Apchi in charge of the platform's plumbing, and let Apchi's values override
  the platform's with no boundary.
- **Static catalogs, restarted on change.** The chart's own way, and much simpler, but every
  catalog change would restart every cluster.
- **Apchi applies, and Argo CD only delivers infrastructure.** A simpler failure story, rejected
  so that everything reaching the cluster goes through the tool the platform team operates.
- **The Jobs run Apchi's engine.** Two roles for Apchi with two lifecycles on one version; the
  Jobs are meant to be readable on their own.
- **Validate in a PreSync hook.** That validates after the merge, so a rejected configuration
  would already be on `main`.
- **Keep MongoDB and use Git only as an export.** It leaves the database the platform team does
  not want to run.

## Consequences

- Apchi's renderer of Kubernetes resources goes; its Sections read and write native files.
- The delivery package is a second implementation of draining and verifying, and the end-to-end
  suite on kind (#353) is what proves it.
- The audit trail is Git's history: each commit names the person who made the change.
- A secret changed directly in Vault does nothing until it is changed through Apchi. Vault must
  keep enough versions (`max_versions`) for the commits a revert may return to, and Apchi checks
  they exist before reverting.
- A single cluster has no Gateway to drain to, so it is unavailable to new queries while its
  coordinator restarts.
- ADR-0002, ADR-0004 and ADR-0006 are superseded in part. ADR-0001 still holds, with the catalogs
  Job issuing the DDL. The glossary changes with the code.
