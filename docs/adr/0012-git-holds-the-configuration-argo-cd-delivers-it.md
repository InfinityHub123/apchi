---
status: accepted
---

# Git holds the configuration, and Argo CD delivers it

Apchi stops storing configuration and stops applying it. It becomes the only writer of a
client-configuration Git repository. Each change is a merge request, validated in the Trino
namespace before it merges. Argo CD delivers `main` to the clusters through sync waves, and a
failed sync makes Apchi revert the merge. Secret values live in Vault, and Git holds only
references to them. MongoDB goes.

Two things drove it:

- **The platform team wants client configuration kept apart from infrastructure, with no
  database to run.** Git already gives history, diffs and an off-site copy, Vault already
  versions secrets, and Argo CD already delivers everything else on the platform.
- **Trino's configuration changes rarely**, so a merge-then-sync round trip costs little.

The decision was reached by challenging the platform team's proposal for a GitOps-native Apchi.
It keeps that proposal's shape and adds the rules below, which are what make it safe.

## The flow

1. An Operator edits in Apchi. Apchi checks the edit as it does today, writes secret values to
   Vault and the configuration to a branch, and opens a merge request.
2. On Apply, Apchi runs the validation pod in the Trino namespace, with the merge request's
   configuration, the secret values it reads from Vault, and the running Trino's image. It
   reaches the real databases, so a wrong password or host fails here. The result is posted
   as the merge request's commit status.
3. On success, Apchi merges the merge request into `main`.
4. Argo CD syncs `main`. Waves take one cluster at a time: apply its catalogs with SQL, and,
   when its other files changed, drain it from the Gateway, restart it, verify, and put it
   back in routing.
5. Success means `main` is what is running. On failure, Apchi reverts the merge, and Argo CD
   syncs the revert like any other change.

## The rules

1. **One open merge request per Trino deployment.** Two merge requests validated against the
   same `main` were never validated together. This is the single Configuration Candidate of
   ADR-0002, carried over.
2. **Argo CD does not retry a failed sync of this Application.** A retry would re-apply the
   revision Apchi is about to revert.
3. **Each Job makes the cluster match the revision. It never replays a diff.** A cluster whose
   running configuration already has the revision's checksum is neither drained nor
   restarted, and the catalogs Job changes only catalogs whose checksum differs from its
   record. Catalogs are left out of the restart checksum. A revert is then an ordinary sync, and there is no separate undo logic.
4. **If the revert's sync fails too, stop.** Nothing reverts the revert. The cluster stays out
   of routing and someone is alerted. Two failures in a row mean the problem is not the
   configuration (ADR-0004).
5. **Configuration and infrastructure never roll out at the same time.** The first wave of
   either Application takes a shared Lease, and the other waits for it.

## The choices inside it

- **GitLab is the target, and Forgejo is supported too.** Apchi reaches the provider through
  one small interface with two implementations. The test suites run Forgejo, which is light
  enough for kind.
- **Apchi runs the validation, not CI.** It already has the validation pod, and it holds the
  Vault access the pod needs. No CI runner has to live in the Trino namespace.
- **Secrets reach Trino through the Argo CD Vault Plugin.** Git holds placeholders pinned to a
  Vault version, such as `<path:kv/data/trino/catalogs/finance#connection-password#3>`, and
  the plugin fills them in when Argo CD renders the manifests.
- **Sign-in needs no storage.** `none`, a static password set when the chart is installed, or
  OIDC. The session is a signed cookie. Local users and API tokens go.
- **Catalogs stay SQL, so a catalog change never restarts Trino** (ADR-0001). The catalogs Job
  reads the revision's catalogs from their Secret and a record of what it last applied to that
  cluster, a ConfigMap of each catalog's checksum, because Trino does not report a catalog's
  properties back. A catalog that is new or changed is created (a changed one is dropped
  first), and one that is in the record but not the revision is dropped. Only catalogs in the
  record are ever dropped, so Trino's own `system` and anything Apchi does not manage are safe.
  The coordinator still copies the catalog Secret into its catalog store at startup.
- **Permissions and client certificates still need no restart.** Their Secrets are mounted as
  directories, which Trino re-reads on its own, as today.

## The Jobs are simple

Each Job is a short script in a small standard image, such as one with `kubectl`, `curl`, `jq`
and the Trino CLI, and does one thing that a reader can follow from top to bottom: take the
lock, apply a cluster's catalogs, drain it, restart it, verify it and put it back in routing,
release the lock. None of them runs Apchi's image.

## Considered

- **Apchi applies, and Argo CD only delivers infrastructure.** Apchi is the only writer, so it
  could apply straight after writing and advance `main` only after a verified Apply. That gives
  a simpler failure story and a `main` that is always true. It was rejected so that everything
  reaching the cluster goes through Argo CD, the tool the platform team operates.
- **The Jobs run Apchi's engine.** That reuses tested code, but it gives Apchi two roles, a
  service and something Argo CD runs, with two lifecycles that must stay on one version. The
  Jobs are also meant to be readable on their own.
- **Validate in a PreSync hook rather than on the merge request.** That validates after the
  merge, so a rejected configuration would already be on `main`.
- **Keep MongoDB as the store and use Git only as an export.** That avoids the work, but it
  leaves the database the platform team does not want to run.

## Consequences

- The Jobs are a second implementation of draining, waiting for queries and verifying, and
  Apchi's own versions are what CI tests today. The proof of concept (#349) has to run them against
  the two-cluster suite, with a real Gateway, before anything is removed.
- Snapshots, the Candidate and Admin values move to Git. Validations and Applies become the
  merge request's pipeline and Argo CD's sync, which Apchi reads to report status.
- The audit trail is Git's history: each commit names the person who made the change.
- Snapshots stop holding secret values (§12). Rolling back to an earlier commit uses the Vault
  versions that commit pins.
- ADR-0002 (one Candidate), ADR-0004 (non-atomic Apply) and ADR-0006 (the validation pod Apchi
  connects to) are superseded in part. ADR-0001 (catalogs by DDL) still holds, with the
  catalogs Job issuing the DDL instead of Apchi. The glossary's Snapshot, Candidate and Apply change
  meaning, and `CONTEXT.md` changes with the code, not before it.
