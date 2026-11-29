# Apchi

Apchi is the control plane for configuring a Trino cluster. It exposes high-level
configuration resources through a Web UI and a versioned REST API, so that the people
running Trino never have to hand-edit Trino's configuration files.

## Language

### People

**Operator**:
A member of the platform staff at the organisation Apchi is operated for. The primary Apchi
user; owns every Section of the configuration.

**Admin**:
A member of the team that provides and operates the underlying platform. Can do everything an
Operator can. Owns infrastructure, the Server Configuration, Raw Files, Maintenance Mode, and
the freeze on Operator mutation.

**End User**:
A person or application issuing queries to Trino. Never an Apchi user; only ever the
subject of permissions and resource groups.

### Access

**Caller Identity**:
Who an Apchi request is from: a subject, a Role, and how they authenticated. `Identity` in the
code. Deliberately not the same thing as a **Trino Identity** below — this one is an Apchi
user, that one is whoever is running a query. Confusing the two is the mistake this glossary
exists to prevent.

**Role**:
`operator` or `admin`. Decided per request and never per Section: an Operator may do anything
to any Section, and an Admin may do that and more.

**API Token**:
An opaque bearer credential a Caller Identity mints for itself and can revoke. Not a session,
and not derived from one — a token outlives the login that created it. It is not a second kind
of principal either: it belongs to a user, acts as that user, and resolves to whatever Role
that user has *now*, so demoting somebody demotes their automations and disabling somebody
stops them. An Audit Event carries both the owner and which token, so "the nightly pipeline
did this" and "a person did this" stay distinguishable.

### Configuration

**Cluster**:
One Trino cluster: a coordinator and its workers. An Apchi deployment manages one or more, in
one namespace, and every one runs the same configuration -- an Apply reaches them one at a
time, in a fixed order.

**Snapshot**:
An immutable, complete record of the Apchi-managed desired configuration that has passed
validation, been applied to the Cluster, and been verified against it. Numbered
sequentially.

**Configuration Candidate**:
The single mutable configuration Operators edit, derived from the latest Snapshot. Every
Operator change lands here; nothing reaches the Cluster until Apply.

**Section**:
One managed area of a Configuration Candidate — catalogs, client certificates, certificate
mapping, permissions, resource groups. The unit of Section Revert.

**Raw File**:
A path under Trino's configuration directory and the content to put there, written by an Admin
and delivered without Apchi forming any opinion about it. Not a Section: raw values never
enter a Snapshot, so they survive a rollback and leave only when an Admin removes them.

**Server Configuration**:
The Trino properties an Admin sets for each role, in `config.properties`, `node.properties` and
`log.properties`, rendered by Apchi into Trino's own files. Like a Raw File it never enters a
Snapshot; unlike one, Apchi knows the file it belongs in.

**Wiring**:
The properties in Trino's files that the deployment decides: a port, a path, a Service, or the
heap and query memory, which are sized with the pod. Rendered by Apchi, edited by no one in
Apchi.

**Review**:
The diff between the Configuration Candidate and the latest Snapshot. What an Operator sees
before Apply.

**Effective Cluster State**:
The configuration the Cluster is actually running right now. Changed only by Apply.

**Apply Engine**:
One of the three ways a change reaches the Cluster: DDL, file without restart, or file with
rollout. Which engine a Section uses is a property of how Trino consumes that configuration,
never of when an Operator's edit takes effect — everything waits for Apply.

**Rollout-Required**:
Of a Section: one Trino adopts only by restarting, and so applied by the third engine.

**Deployment Shape**:
How the Trino coordinator mounts its configuration directory, which decides what Apchi can
deliver there. *File-by-file*: each file is its own mount, and Apchi can add single-file mounts
inside it -- the only shape Apchi supports. *Whole-directory*: `/etc/trino` is one volume,
and Kubernetes will not place a single file inside it, so Apchi refuses it (ADR-0008).
Asserted before every Apply, never guessed at.

**Trust Bundle**:
The one set of certificate authorities Apchi verifies every outbound TLS connection against —
the Cluster, MongoDB, the identity provider and the alert webhook. A configured authority is
*added* to the public store rather than replacing it, and the single bundle is what keeps one
meaning of "trust this CA" across the three HTTP libraries involved. Deployment configuration,
not a Section.

**Audit Event**:
One record of who changed what, and when: a Caller Identity, a Section or the Admin surface, an
action, and the resources it touched. Written for refusals as well as changes, at the point an
edit cannot avoid, so a shared Candidate stays attributable.

### Lifecycle

**Validation**:
Deciding whether the Candidate should be applied to the Cluster. Happens before the
Cluster is touched.

**Apply**:
Making the Effective Cluster State match the Candidate. The first and only point at which
Operator changes reach the Cluster.

**Rollout**:
Restarting Trino so it adopts configuration it cannot adopt while running. One possible
mechanism of Apply.

**Verification**:
Deciding whether the Cluster successfully adopted the configuration and is still healthy.
Happens after Apply. Distinct from Validation, which happens before.

**Commit**:
Recording a verified Candidate as a new Snapshot.

**Reset**:
Discarding the Candidate's changes and re-deriving it from the latest Snapshot. Because
nothing reaches the Cluster before Apply, Reset leaves the Effective Cluster State
untouched. A Reset can be scoped to one resource, which puts that resource back as the
Candidate's base Snapshot has it and leaves every other staged change alone; it is still a
Reset, not a Section Revert, because it goes back to where the Candidate started rather than
to an earlier Snapshot.

**Section Revert**:
Replacing one Section of the Candidate with its content from an earlier Snapshot, leaving
every other Section untouched. The routine recovery action.

**Full Rollback**:
Replacing the entire Candidate with an earlier Snapshot. Reserved for disaster; never
implicit. Produces a new Snapshot and never rewrites history.

**Auto Rollback**:
The bounded, single attempt to return the Cluster to the latest Snapshot after an Apply
or Verification failure. Creates no Snapshot, and is not a Full Rollback.

**Maintenance Mode**:
An Admin-controlled state in which Operators retain read access but all Operator
configuration changes are rejected. Used during platform upgrades and maintenance.

### Identity

**Certificate Mapping Pattern**:
The single Operator-configurable rule that derives a Trino Identity from the subject of a
certificate presented by a caller.

**Client Certificate**:
A certificate and private key Trino presents when connecting outward to an external system.
Distinct from the Certificate Mapping Pattern, which governs callers authenticating inward,
and from the certificate *Apchi* presents to the Cluster, which is not a Section, never
enters a Snapshot, and is configured as `trino_auth_certificate_file` for that reason.

**Trino Identity**:
The username a client certificate resolves to, and the subject of permissions and
resource group selection. Establishes who someone is, never what they may do.

**Catalog**:
A Trino-visible data source, as Operators configure it.

**Connector**:
The Trino plugin a Catalog uses to reach an external system.
