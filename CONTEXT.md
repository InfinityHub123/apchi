# Apchi

Apchi is a management layer over a Trino deployment's configuration. People edit
the configuration through Apchi's Web UI and REST API; Apchi keeps the files in Git and their
secrets in Vault, every change is validated against a real Trino before it merges, and the
platform's delivery puts each merged change on the clusters. Apchi owns what Trino is
configured to do; the platform owns how that reaches the clusters.

## Language

### People

**Operator**:
A member of the staff that runs Trino for its users. Edits every Section but the Admin's.

**Admin**:
A member of the team that operates the underlying platform. Can do everything an Operator can,
and owns the Server Configuration and Raw Files, which they edit in Git, whether Grants are
enforced, and clearing a Halt.

**End User**:
A person or application issuing queries to Trino. Never an Apchi user; only ever the subject
of Grants, resource groups and the Certificate Mapping.

### Access

**Identity**:
Who an Apchi request is from: a subject, a Role, and how they signed in.
_Avoid_: user (ambiguous with Trino Identity)

**Trino Identity**:
Whoever runs a query in Trino. Not an Apchi caller: confusing the two is the mistake this pair
of terms exists to prevent.

**Role**:
`operator` or `admin`, decided per request.

### Configuration

**Cluster**:
One Trino cluster: a coordinator and its workers. One Apchi manages one or more in a namespace,
and they all run the same configuration.

**Configuration Repository**:
The Git repository holding each client's folder and the values file Apchi edits in it, beside
the official Trino chart or apart from it.
Apchi writes its part of the values; admins may edit the rest by hand. Its main branch is what
the clusters run.

**Section**:
One kind of file in the Configuration Repository, as Apchi edits it: catalogs, permissions,
resource groups, the Certificate Mapping, Client Certificates, the Server Configuration, and Raw
Files.

**Secret Reference**:
What a file holds where a secret value goes: the value's place in Vault and the version it was
written as. A commit therefore names exactly the secrets it ran with.
_Avoid_: placeholder (the delivery mechanism's word for it)

**Grant**:
Privileges an Identity gives a Trino Identity on a catalog, schema or table, by literal name.

**Enforced**:
Whether a Trino Identity reaches only what Grants give it. Until an Admin enforces them,
everything no Grant names stays allowed, as it was before any Grant existed.

**Client Certificate**:
A certificate and key Trino presents when it connects out, to a database behind mutual TLS.

**Certificate Mapping**:
How the subject of a certificate a client signs in with becomes a Trino Identity.

**Server Configuration**:
Trino's own properties files: `config.properties` for every node or one role, and the node,
log and event listener properties. An Admin's, edited in Git.

**Raw File**:
Any file an Admin's properties refer to, delivered as written. An Admin's, edited in Git.

### Changing it

**Candidate**:
The configuration being edited: a branch of its own, off the main branch. With no such branch,
the Candidate is the main branch and has no changes.

**Apply**:
Opening the Candidate's merge request, whose pipeline Validates it, and asking the Git provider
to merge it once that passes. After a failed Validation, the next Apply runs it again.

**Validation**:
Running a merge request's configuration on a throwaway coordinator, with the secrets resolved
and the image the values name, creating every catalog on it and asking each to connect. The
merge request's pipeline runs it, for Apchi's merge requests and an admin's alike.
_Avoid_: dry run

**Review**:
What applying the Candidate would change, file by file.

### Delivering it

**Delivery**:
What puts the main branch on the clusters: Argo CD rendering the official Trino chart and the
Delivery Package with each client's values, through the Vault Plugin's Helm plugin. The
platform's.

**Delivery Package**:
The templates and hook scripts this repository ships in `delivery/chart`, from which the
platform's setup automation creates the chart beside the official one: the Secrets Trino mounts,
and the steps of a Sync. Nothing of it is installed in Argo CD.

**Sync**:
One Cluster taking one commit of the main branch, from taking the Lock to releasing it.

**Lock**:
What every Cluster's Sync takes first, so Clusters change one at a time. A failed Sync keeps it.

**Restart**:
A Cluster's pods replaced because a file Trino reads only at startup changed. Catalogs and
access rules change without one.

**Drain**:
A coordinator leaving the Gateway's routing and waiting for its queries before it stops. Only
where there is a Gateway.

**Status**:
What Delivery reports for each Cluster: the commit, how far its Sync got, and why it failed.

**Revert**:
A commit putting the main branch back to what it was before a commit a Cluster failed to Sync.
Delivered like any other.
_Avoid_: rollback

**Abandoned**:
A commit Apchi reverted. A Sync of it still waiting for the Lock stops before changing anything.

**Halt**:
What follows a Revert that also failed to Sync: Apchi refuses every Apply until an Admin clears
it, because two failures in a row mean the cause is not the configuration.

## Relationships

- A **Configuration Repository** holds one **Section** per kind of file; a **Secret Reference**
  stands wherever a secret goes.
- An **Apply** opens the **Candidate**'s merge request, whose pipeline **Validates** it, and
  merges it once that passes.
- Each merge is **Synced** by every **Cluster** in turn, under the **Lock**.
- A failed **Sync** of the main branch's head causes a **Revert**, which makes that commit
  **Abandoned**; a failed **Revert** causes a **Halt**.

## Example dialogue

> **Operator:** "I rotated the warehouse catalog's password. Does Trino restart?"
> **Admin:** "No. The catalog is recreated on each **Cluster** during its **Sync**; only a file
> Trino reads at startup causes a **Restart**."
> **Operator:** "And if trino-a fails to take it?"
> **Admin:** "Apchi **Reverts** it. trino-b, waiting for the **Lock**, sees it was **Abandoned**
> and never applies it."
