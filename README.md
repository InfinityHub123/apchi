# Apchi

Apchi is a management layer over Trino's configuration: catalogs, permissions, resource groups,
certificates and Trino's own properties files. People edit them through a REST API (and a Web
UI); Apchi keeps them in the official Trino chart's `values.yaml` in Git, with their secrets in
Vault. Every merge request is validated on a real Trino by its pipeline before it merges, and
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

| Section | In the repository | A change restarts Trino? |
| --- | --- | --- |
| Catalogs | `catalogs/<name>.properties` | No: applied by SQL |
| Permissions | `access-control/rules.json` | No: Trino re-reads it (adding it is a restart) |
| Client certificates | `certificates/<name>.pem`, `.key` | No: read per connection |
| Certificate mapping | `certificate-mapping/user-mapping.json` | Yes |
| Resource groups | `resource-groups/resource-groups.json` | Yes |
| Server configuration (Admin, in Git) | `trino.additionalConfigProperties` and the chart's other property lists | Yes |
| Raw Files (Admin, in Git) | `trino.apchi.rawFiles.<name>` | Yes |

An Admin edits the server configuration and Raw Files in `values.yaml` by hand, in a merge
request the pipeline validates like any other; Apchi reads them and never writes them. A
secret goes in Vault, with its `<path:…>` placeholder in the values.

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
   chart, applies catalogs by SQL, verifies the cluster, and releases the lock.
4. **Status.** Each cluster reports how its sync went. If one fails `main`'s head, Apchi reverts
   the commit, and a cluster still waiting for the lock never applies it. If the revert fails
   too, Apchi halts until an Admin clears it.

## Try it

`tests/e2e/setup.sh` builds the whole thing on [kind](https://kind.sigs.k8s.io): Forgejo, Vault,
Argo CD with the Vault Plugin's Helm plugin, a Forgejo Actions runner validating each pull
request, the Trino Gateway, two clusters, and Apchi. See Getting started.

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
| `delivery/` | The delivery package and its contract |
| `openapi.json` | The API contract |

Documentation: <https://infinityhub123.github.io/apchi/>.

## Licence

Apache 2.0. See [`LICENSE`](https://github.com/InfinityHub123/apchi/blob/main/LICENSE).
