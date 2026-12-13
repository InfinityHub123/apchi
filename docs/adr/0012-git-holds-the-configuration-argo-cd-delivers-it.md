---
status: accepted
---

# Git holds the configuration, and Argo CD delivers it

Apchi stops storing configuration and stops applying it. Each client's configuration is a folder
in a Git repository: a Helm chart wrapping the official Trino chart, whose `values.yaml` Apchi
edits. Each change is a merge request, which its pipeline validates on a real Trino before it
merges. Argo
CD renders the folder with the Argo CD Vault Plugin's Helm plugin and applies `main` to the
clusters, and a failed sync makes Apchi revert the merge. Secret values live in Vault, and the
values hold only references to them. MongoDB goes.

**Apchi owns what Trino is configured to do. The platform owns how it is delivered**: Argo CD,
the setup automation that creates each client's folder, and the platform's settings in it.

Two things drove it:

- **The platform team wants client configuration kept apart from infrastructure, with no
  database to run.** Git already gives history, diffs and an off-site copy, Vault already
  versions secrets, and Argo CD already delivers everything else on the platform.
- **Trino's configuration changes rarely**, so a merge-then-sync round trip costs little.

## The folder

```
<client>/
  Chart.yaml
  charts/trino-<version>.tgz   the official chart, unmodified
  templates/, files/           delivery: the Secrets and the hook Jobs, from delivery/chart
  values.yaml                  the platform's settings, and Apchi's keys
```

The platform's setup automation creates it and writes `values.yaml` first. Apchi edits only its
own keys -- the official chart's property lists, access rules, resource groups and certificate
mapping, and an `apchi:` block for catalogs, certificates, Raw Files and secret environment --
and keeps every other byte as written: the automation's settings, an admin's hand edits, and
comments. Inside Apchi those keys are Trino's own files, so a Section edits a catalog's
properties, not YAML.

A secret is the Vault Plugin's placeholder, pinned to a Vault version:
`connection-password=<path:secret/data/apchi/catalogs/finance_pg/connection-password#value#3>`.
An unchanged secret keeps its version, so every commit names exactly the values it ran with.

## The flow

1. An Operator or Admin edits in Apchi. Apchi checks the edit, writes new secret values to
   Vault, and commits the values to the one candidate branch.
2. On Apply, Apchi opens the branch's merge request. Its pipeline -- like that of an admin's merge
   request made by hand -- validates it: a job in a validation namespace runs the client
   folder's configuration on a throwaway Trino, with the image the values name and the
   placeholders resolved from Vault. It reaches the real databases, so a wrong password or host
   fails here.
3. Apchi has the Git provider merge the merge request once its pipeline passes, pinned to the
   commit it validated. After a failure, the next Apply runs the pipeline again.
4. Argo CD renders each cluster's Application on the folder and syncs them one at a time.
5. Delivery reports each cluster's outcome in the Trino namespace. On a failure Apchi reverts the
   merge, and Argo CD syncs the revert like any other change.

## The rules

1. **One candidate branch per client.** Two changes validated against the same `main` were never
   validated together (ADR-0002).
2. **Argo CD does not retry a failed sync.** A retry would re-apply what Apchi is about to
   revert.
3. **Delivery makes a cluster match the commit. It never replays a diff.** A revert is then an
   ordinary sync.
4. **If the revert's sync fails too, stop.** Apchi halts: it refuses new Applies until an Admin
   clears the halt. Two failures in a row mean the problem is not the configuration (ADR-0004).
5. **Clusters roll out one at a time**, every sync -- the platform's included -- taking one
   shared lock first. A failed sync keeps it, so a bad change stops at one cluster.

## Delivery

- **Restarts** follow Kubernetes: a changed pod template rolls the pods. The chart hashes its
  ConfigMaps, and the delivery values' own pod annotation hashes `trino.apchi`: the Secrets
  Trino reads at startup. Apchi computes nothing, so an edit made by hand restarts Trino too.
- **Reloads without a restart:** access rules, through `accessControl.refreshPeriod`; catalogs,
  through SQL. Resource groups, server properties and the certificate mapping are read only at
  startup -- tested on Trino 484.
- **Catalogs are SQL** (ADR-0001). They are one Secret outside every checksum. A Job compares them
  with a record of what it applied, because Trino does not report a catalog's properties back,
  and runs `CREATE`, `DROP` then `CREATE`, or `DROP`. Only that Job's Trino user may manage
  catalogs, so the record cannot drift. The coordinator seeds its catalog store from the same
  Secret when it starts.
- **Draining.** The coordinator runs with `Recreate`; its `preStop` leaves the Gateway's routing
  and waits for its queries, its `postStart` returns it. Workers use the chart's graceful
  shutdown. This covers every restart, whatever caused it.
- **The Jobs are simple:** short scripts in a small standard image. Lock (a Sync hook), catalogs,
  verify, unlock (PostSync), report (SyncFail). None runs Apchi's image.
- **Status.** The Jobs write each cluster's phase, step, and on failure the reason and the
  failing pods' last log lines, to a ConfigMap in the Trino namespace. Apchi needs no route to
  Argo CD. The chart cannot know the commit it is rendered from, so Apchi stamps a change id
  into the values with every commit, and the Jobs report that.
- **Abandoned changes.** When Apchi reverts a change it records it, and a sync of it still
  waiting for the lock fails before changing anything: Argo CD does not cancel a running sync
  when a new commit arrives.

## The choices inside it

- **GitLab is the target, and Forgejo is supported too**, through one small interface.
- **CI runs the validation, not Apchi.** A merge request an admin makes by hand -- an image
  upgrade above all, which is exactly when a property disappears -- is validated like Apchi's,
  and the Git provider merges only what passed. The runner needs rights only in its own namespace and
  logs in to Vault with its job's ID token; one region's runners validate for every region,
  since all reach the same databases. Apchi keeps no probe and no merge.
- **Sign-in needs no storage.** `none`, a static password, or OIDC, with a signed-cookie
  session.

## Considered

- **Trino's files in Git, mapped onto the chart by a plugin in Argo CD.** Cleaner in Git, but it
  needs a plugin installed in Argo CD, which the team running Apchi does not manage. The Vault
  Plugin's own Helm plugin renders a chart folder with nothing more.
- **An Apchi-specific format in Git, with values generated beside it.** The format gave nothing
  Trino's own did, and the generated values duplicated it.
- **Static catalogs, restarted on change.** The chart's own way, and simpler, but every catalog
  change would restart every cluster.
- **Apchi applies, and Argo CD only delivers infrastructure.** Rejected so that everything
  reaching the cluster goes through the tool the platform operates.
- **The Jobs run Apchi's engine.** Two roles for Apchi with two lifecycles on one version.
- **Validate in a PreSync hook.** That validates after the merge.
- **Apchi runs the probe in its own namespace.** Apchi already had the pod and the Vault access,
  but an admin's hand edit -- an image upgrade -- would reach `main` unvalidated, and the gate
  would be Apchi's to keep. Chosen first, and replaced when the platform's runners turned out to
  run inside the clusters.
- **Keep MongoDB and use Git only as an export.** It leaves the database the platform does not
  want to run.

## Consequences

- An admin's commit pushed straight to `main` is delivered without validation; a failed sync of it is reverted
  like any other. An admin's edit to Apchi's keys simply shows in Apchi.
- The audit trail is Git's history: each commit names the person who made the change.
- A secret changed directly in Vault does nothing until it is changed through Apchi. Vault must
  keep enough versions for the commits a revert may return to, and Apchi checks they exist
  before reverting.
- A single cluster has no other cluster to take queries, so it is unavailable to new ones while
  its coordinator restarts.
- ADR-0002, ADR-0004 and ADR-0006 are superseded in part. ADR-0001 still holds, with the catalogs
  Job issuing the DDL.
