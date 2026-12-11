# Apchi

Control plane for configuring Trino: one cluster, or several in one namespace running one
configuration. On the `gitops` branch the configuration lives in Git and its secrets in Vault,
and Argo CD delivers it (ADR-0012): Apchi edits and validates, it does not apply. Everything for
that approach goes on `gitops`, never on `main`. Design and the reasoning behind every
choice below: `apchi_implementation.md`, §22 (technology) and §23 (conventions).
Vocabulary: `CONTEXT.md`.

## Agent skills

### Issue tracker

GitHub Issues on `InfinityHub123/apchi`, via the `gh` CLI. See `docs/agents/issue-tracker.md`.

### Triage labels

The five canonical roles, each label string equal to its name. See
`docs/agents/triage-labels.md`.

### Domain docs

Single-context: `CONTEXT.md` and `docs/adr/` at the repo root. See `docs/agents/domain.md`.

## Build order

Backend first, end to end, before any frontend work begins. Slice 1 is catalogs; slice 2 is
event listeners. §24.

## Layout

```
app/
  store.py    the configuration in Git, secrets in Vault: the Candidate is one working branch
  git/        the Git provider: GitLab, and Forgejo/Gitea for tests
  vault.py    Vault KV version 2
  secrets.py  which values are secrets, and swapping them for Vault references
  pipeline/   validation (the probe pod), apply (validate, then merge), and watch
              (revert main's head when a cluster's sync of it failed)
  delivery/   the official Trino chart's values Apchi commits beside each change, and
              the scripts its Jobs and the coordinator's hooks run
  sections/   catalogs, client_certificates, certificate_mapping, permissions,
              resource_groups, server_configuration -- the Admin's, Event Listener
              included -- and raw_files, which is the Admin's too
  adapters/   kubernetes (the probe pod only), trino (the probe only)
  auth/       identity, signed cookies, oidc
  api/        routers
```

A Section provides a model, the files it renders, the problems it finds without a coordinator,
and what it checks on the validation probe.

## Vocabulary

`CONTEXT.md`'s terms are the identifiers: `Snapshot`, `ConfigurationCandidate`, `Section`,
`apply`, `rollout`, `validate`, `verify`, `commit`, `reset`, `section_revert`,
`full_rollback`, `auto_rollback`, `maintenance_mode`, `TrinoIdentity`,
`CertificateMappingPattern`, `Identity`, `Role`, `RawFile`, `AuditEvent`. Where the glossary
defines a term, use that term and no synonym for it.

Two pairs are easy to conflate, and the glossary separates them deliberately: `Identity` is an
Apchi caller, `TrinoIdentity` is whoever runs a query; a `Section` enters a Snapshot, a
`RawFile` never does.

## Libraries

Reach for these rather than the ones most tutorials suggest:

- **Git providers and Vault** — `httpx`, against their documented APIs. No Git CLI and no
  local clone: Apchi reads and writes files through the provider's API, so it holds no state.
- **YAML** — PyYAML's `safe_load` and `safe_dump`, sorted, for the files Apchi commits.
- **Kubernetes** — the official `kubernetes` client.
- **Trino** — the official `trino` package; `httpx` for `/v1/info`. The coordinator is
  configured as a **URL**, never a host and a port: the client infers `https` from the port at
  *exactly* 443, so 8443 came out as plaintext against a TLS listener and said nothing.
  Trust configuration goes through `app.trust`, never per client.
- **Trino, Forgejo and Vault in tests** — Testcontainers.

## Outbound TLS

**All trust goes through `app/trust.py`; no client reads `ca_file` itself.** A CA *path* handed
to the Trino client's `requests` session trusts that CA **alone** -- 1 CA, against 147 for a
default context with the same CA loaded into it. So `app.trust` concatenates the public store
with the configured CA once and hands every client the result: the Git provider, Vault, the
OIDC provider and the validation probe all trust the same thing. Read once, at startup: a
rotated CA takes effect when the pod restarts.

## Delivery

Each cluster is an Argo CD Application of the official `trinodb/charts` chart, passed the
platform's values and then `delivery/values.yaml`, which Apchi renders and commits with every
change. Nothing of Trino's is in Apchi's own chart.

- **One cluster at a time:** a Sync hook Job takes a lock every cluster shares; PostSync Jobs
  apply catalogs, verify, and release it. A failed sync keeps the lock.
- **Catalogs are SQL**, applied by the catalogs Job against a record of what it applied, so a
  catalog change never restarts Trino.
- **Restarts drain:** the coordinator's `preStop` leaves the Gateway's routing and waits for its
  queries; workers use the chart's graceful shutdown. This covers every restart, not only
  Apchi's.
- **Secrets:** Vault Plugin placeholders inside Secrets, or `${ENV:...}` (versioned, so a rotation
  restarts) where the chart renders properties into ConfigMaps.
- Helm runs `tpl` over these values, so Apchi refuses `{{` in anything an Admin writes.

## Tests

Tier 1 drives the HTTP API against a real Forgejo, a real Vault (dev mode) and a real Trino
standing in for the validation probe; only Kubernetes is faked. Each test gets its own
repository and Vault path, so no test sees another's configuration. `pytest tests/tier1` runs
the suite in about seven minutes.

The end-to-end suite on kind -- Forgejo, Vault, Argo CD with the Vault Plugin, the Gateway and
two clusters -- is #353.

## Types

Strict type checking in `pipeline/` and `sections/`, relaxed in `adapters/`. Pydantic models
cross every module boundary, and reject unknown fields. Domain strings that could be
confused for one another — a catalog name, a certificate CN, a Section name — get distinct
types.

## Errors

Every `except` names the exception it catches. A failure inside a loop fails the operation:
catching per item and logging yields an operation that reports success having done nothing.

## Async

`run_in_threadpool` lives in `adapters/`, wrapping the synchronous Kubernetes and Trino
clients. Pipeline code and route handlers are plain `async` and never mention threads.

## Comments

Comment the constraint, not the mechanism. Name the Trino or Kubernetes behaviour a reader
could not infer from the code, and the section that argues it:

```python
# kubelet takes up to syncFrequency (60s) to project a ConfigMap change into the
# pod, and Trino then re-reads the rules file on its own security.refresh-period
# timer. The two delays add. See §7.5.
await self._wait_for_rules_reload()
```

## Logging

A `LOG_LEVEL` setting, defaulting to `INFO`, and `LOG_JSON`. An `APCHI_` variable that is not a
setting stops Apchi starting -- add a field before you add a variable. Log resource names and
diff summaries (`catalogs: +finance_pg`); a redaction filter keyed on secret-bearing field
names runs at every level in every environment.

`APCHI_DEBUG` is debugging mode. It never raises a dependency's logger: the Kubernetes
client's debug output prints Secrets, past any name-keyed redaction. The adapters log their
own calls by name and timing instead -- never a payload.

## OpenAPI

`openapi.json` is committed. CI regenerates it and fails on a diff, so every contract change
arrives as a reviewed diff.

## Docs site

`mkdocs.yml` at the root, Material, built by CI with `--strict` and published to GitHub Pages
from `main` by `.github/workflows/docs.yml`. `--strict` fails on a link whose target moved and
on a doc file that is in the tree but in no `nav` entry -- the second being how a docs site
rots, since the page still exists and nothing points at it.

**The prose does not move to serve the site.** `README.md`, `CONTEXT.md` and
`apchi_implementation.md` stay at the root because this file and `docs/agents/domain.md` send
agents to those exact paths, and each chart's README belongs beside its chart. The site
includes them from where they are and `include-markdown` rewrites their relative links, which
means a link between two of them has to resolve *both* in the repo and on the site -- why the
spec names `CONTEXT.md` in backticks instead of linking to it. `openapi.json` is copied in by
`scripts/mkdocs_hooks.py`, in `on_config` because hooks run after plugins, rather than
duplicated under `docs/`. `docs/agents/` is excluded: it is instructions to a tool.

## Commits

A commit message names the behaviour that changed and the reason it changed. Subject line
first; add a body whenever the reason is not obvious from the subject.
