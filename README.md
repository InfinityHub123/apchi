# Apchi

Apchi is a management layer over Trino's configuration: catalogs, permissions, resource groups,
client certificates and the certificate mapping. People edit them through a REST API (and a Web
UI); Apchi keeps them in a client's values file for the official Trino chart in Git, with their
secrets in Vault. Every merge request is validated on a real Trino by its pipeline before it merges, and
the platform's GitOps delivery puts each merged change on the clusters.

```
edit → review → apply → the pipeline validates, GitLab merges → delivery syncs each cluster
                                                   in turn → status
                                                   └─ a cluster fails it → Apchi reverts it
```

Apchi owns *what* Trino is configured to do. The platform team owns *how* it is delivered:
Argo CD, the official [Trino chart](https://github.com/trinodb/charts), and the delivery
package in `delivery/`, which this repository ships for them to pin.

## What it configures

| Section | In the values | A change restarts Trino? |
| --- | --- | --- |
| Catalogs | `apchi.catalogs.<name>` | No: applied by SQL |
| Permissions | `trino.accessControl` | No: Trino re-reads it (adding it is a restart) |
| Client certificates | `trino.apchi.certificates.<name>` | No: read per connection |
| Certificate mapping | `trino.coordinator.additionalConfigFiles` | Yes |
| Resource groups | `trino.resourceGroups` | Yes |
| Server configuration (Admin, in Git) | `trino.additionalConfigProperties` and the chart's other property lists | Yes |
| Raw Files (Admin, in Git) | `trino.apchi.rawFiles.<name>` | Yes |

An Admin edits the server configuration and Raw Files in the values by hand, in a merge
request the pipeline validates like any other; Apchi reads them and never writes them. A
secret goes in Vault, with its `<path:…>` placeholder in the values.

The values are either the chart folder's own `values.yaml`, a copy of the chart per client, or
the last of several layered files in a repository of their own, one chart serving every client.
Settings name the folder and the file (`delivery/README.md`).

Clusters restart one at a time, and with a Trino Gateway each coordinator leaves its routing and
waits for its queries first.

## How a change goes

1. **Edit.** Each edit is a commit on the Candidate's branch, named after who made
   it. Secret values go to Vault; the file holds a reference pinned to a version.
2. **Apply.** Apchi opens the merge request. Its pipeline runs the configuration on a throwaway
   coordinator, with the image the values name, creating every catalog and asking it to connect
   (`python -m app.validate`), and GitLab merges it once that passes. After a failure, the next
   Apply runs the pipeline again. An admin's own merge request is validated the same way.
3. **Delivery.** Argo CD syncs each cluster: it takes a lock every cluster shares, applies the
   chart, applies catalogs by SQL, verifies the cluster, and releases the lock. Where the
   values are in a repository Argo CD does not render, it sees no commit there: a person
   refreshes the Applications and syncs them.
4. **Status.** Each cluster reports how its sync went. If one fails `main`'s head, Apchi reverts
   the commit, and a cluster still waiting for the lock never applies it. If the revert fails
   too, Apchi halts until an Admin clears it.

## Try it

```sh
scripts/quickstart.sh
```

It builds the whole thing on a [kind](https://kind.sigs.k8s.io) cluster of its own: Forgejo
with a chart repository and a configuration repository, Vault, Argo CD with the Vault Plugin's
Helm plugin, a Forgejo Actions runner validating each pull request, the Trino Gateway, two
clusters, and Apchi. `docs/getting-started.md` walks through it; the end-to-end tests run on
the same environment.

## Install

- Apchi: the chart in `charts/apchi`, in the Trino namespace.
- Delivery: nothing to install in Argo CD. The platform's setup automation creates the chart
  from `delivery/chart`, in each client's folder or once for every client with the values
  kept apart (`delivery/README.md`).
- Validation: the repository's pipeline (`delivery/gitlab-ci.yml`) on a runner in a validation
  namespace (`delivery/validation.yaml`).

Requirements: Kubernetes 1.28+, a GitLab (or Forgejo/Gitea) repository with a runner, Vault with
KV version 2, Argo CD with the Argo CD Vault Plugin, and the official Trino chart 1.45.

## Where things are

| | |
|---|---|
| `apchi_implementation.md` | The design |
| `CONTEXT.md` | The vocabulary |
| `docs/adr/` | Decisions, ADR-0012 above all |
| `delivery/` | The template for a client's chart, and what it needs from the platform |
| `openapi.json` | The API contract |

Documentation: <https://infinityhub123.github.io/apchi/>.

## Licence

Apache 2.0. See [`LICENSE`](https://github.com/InfinityHub123/apchi/blob/main/LICENSE).
