# Apchi

Control plane for configuring Trino: one cluster, or several in one namespace running one
configuration. On the `gitops` branch Apchi edits the official Trino chart's `values.yaml` in
each client's folder in Git, with secrets in Vault; Argo CD renders the folder with the Vault
Plugin's Helm plugin, nothing installed for Apchi (ADR-0012).
Apchi owns what Trino is configured to do, the platform how it is delivered. Everything for that
approach goes on `gitops`, never on `main`. Design and the reasoning behind every
choice below: `apchi_implementation.md`, §9 (technology) and §10 (conventions).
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

Backend first, end to end, before any frontend work begins.

## Layout

```
app/
  repo.py      the configuration in Git: the client's values.yaml, one candidate branch, and
               the merge request Apply opens from it
  values.py    where each Trino file lives in values.yaml; edits only Apchi's keys
  secrets.py   which parts of a file are secret, and Vault Plugin placeholders for them
  vault.py     Vault KV version 2
  git/         the Git provider: GitLab, and Forgejo/Gitea for tests
  sections/    one module per kind of file: catalogs, permissions, resource_groups,
               certificate_mapping, client_certificates
  validate.py  `python -m app.validate <folder>`: the merge request's pipeline runs it, and it
               runs the folder's configuration on a throwaway Trino in the job's namespace
  pipeline/    validation (the probe pod), and watch (revert the client's last change when
               delivery reports a failed sync; halt if the revert fails)
  adapters/    kubernetes (the probe and delivery's status), trino (the probe)
  auth/        identity, signed cookies, oidc
  api/         routers
delivery/      the client's folder the platform's automation copies (chart/): the Secrets, the
               hook Jobs and their scripts beside the official Trino chart
```

A Section models one kind of file: it reads it, writes it, and finds what is wrong with it
before a coordinator is asked. The validation probe is the authority on everything else.

## Vocabulary

`CONTEXT.md` is the glossary, and its terms are the identifiers. Where it defines a term, use
that term and no synonym for it. Two pairs are easy to conflate: `Identity` is an Apchi caller,
a Trino Identity is whoever runs a query; a Revert is a commit, a Halt is what follows a Revert
that failed too.

## Libraries

Reach for these rather than the ones most tutorials suggest:

- **Git providers and Vault** — `httpx`, against their documented APIs. No Git CLI and no
  local clone: Apchi reads and writes files through the provider's API, so it holds no state.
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

`delivery/chart` is the folder the platform's automation copies per client: the official chart
in `charts/`, templates for the catalogs, certificates, Raw Files and secrets Secrets and the
hook Jobs, and `values.yaml`. Argo CD renders it with the Vault Plugin's Helm plugin.

- **Validation is the repository's pipeline** (`delivery/gitlab-ci.yml`): every merge request
  into `main` runs `python -m app.validate` on a runner in a validation namespace
  (`delivery/validation.yaml`), and Apply has the Git provider merge it once that passes.

- **One cluster at a time:** a Sync hook takes a lock every cluster shares; PostSync Jobs apply
  catalogs, verify, and release it. A failed sync keeps the lock, and a SyncFail Job reports why.
- **Catalogs are SQL**, applied against a record of what was applied, so a catalog change never
  restarts Trino. Only delivery's Trino user may manage catalogs.
- **Restarts** are the chart's: it hashes its ConfigMaps, and the delivery values hash
  `trino.apchi`, the Secrets Trino reads at startup. With a Gateway the coordinator drains in
  `preStop`.
- **Status** is ConfigMaps in the Trino namespace: `apchi-delivery-<cluster>` from the Jobs,
  reporting the change id Apchi stamps into the values, and `apchi-control` (abandoned
  changes, a halt) from Apchi.
- Helm templates these values and the Vault Plugin fills in any placeholder, so Apchi refuses
  `{{` and `<path:` in anything it writes.

## Tests

Tier 1 drives the HTTP API against a real Forgejo, a real Vault (dev mode) and a real Trino
standing in for the validation probe; only Kubernetes is faked. Each test gets its own
repository and Vault path, so no test sees another's configuration. The delivery package is
rendered with helm against the official chart. `pytest tests/tier1` takes about two minutes.

`tests/e2e` runs on kind: Forgejo with an Actions runner standing in for the platform's CI, Vault,
Argo CD with the Vault Plugin's Helm plugin, the Gateway and two clusters. `tests/e2e/setup.sh` builds it; CI runs it on every pull request.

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
# timer. The two delays add. See apchi_implementation.md §5.
await self._wait_for_rules_reload()
```

## Logging

A `LOG_LEVEL` setting, defaulting to `INFO`, and `LOG_JSON`. An `APCHI_` variable that is not a
setting stops Apchi starting -- add a field before you add a variable. Log file names and
change summaries (`+catalogs/finance_pg.properties`); a redaction filter keyed on secret-bearing field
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
