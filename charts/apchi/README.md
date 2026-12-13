# Apchi Helm chart

Installs Apchi in the Trino clusters' namespace. Nothing of Trino's: each cluster is an Argo CD
Application on the client's chart folder, whose `values.yaml` Apchi edits.

```sh
helm install apchi oci://ghcr.io/infinityhub123/charts/apchi -n trino \
  --set git.url=https://gitlab.example.com --set git.repository=data/trino-configuration \
  --set git.existingSecret=apchi-git \
  --set vault.url=https://vault.example.com --set vault.mount=secret --set vault.prefix=trino \
  --set 'clusters={trino-a,trino-b}'
```

One release holds Apchi (a Deployment, a Service, a ServiceAccount and a namespaced Role), and
the `apchi-delivery` ServiceAccount and Role the delivery package's Jobs run as.

## What you have to set

- **`git.url`, `git.repository`, `git.existingSecret`**: the configuration repository, and a
  Secret holding a token that can push branches, open and merge merge requests, and post
  commit statuses. `git.provider` is `gitlab`, or `forgejo` for Forgejo and Gitea.
- **`vault.url`**: a KV version 2 mount (`vault.mount`), and the path under it
  (`vault.prefix`). Apchi signs in through Vault's Kubernetes auth as `vault.role`, or with the
  token in `vault.tokenSecret`. The Vault Plugin needs to read what Apchi writes there.
- **`clusters`**: each cluster's Application name, which is also its Helm release.

## Values

| Value | Default | What it is |
|---|---|---|
| `git.folder` | `""` | This client's chart folder in the repository, holding the `values.yaml` Apchi edits |
| `git.mainBranch` | `main` | What the clusters run |
| `git.candidatePrefix` | `apchi-candidate` | How a change set's branch starts, followed by `git.folder` |
| `trinoUser` | `apchi` | The Trino user delivery's Jobs run as; the delivery package's `trinoUser` |
| `auth.mode` | `none` | `none` (every caller is an Admin), `password`, or `sso` |
| `auth.password.*` | | The static password, from a Secret, for `password` mode |
| `auth.sessionKey.*` | | The Secret that signs session cookies; required unless `none` |
| `auth.oidc.*` | | The identity provider, for `sso` mode; `adminGroups` map to Admin |
| `validation.catalogConnectivityBlocksApply` | `false` | Whether a catalog the probe cannot reach fails the Apply |
| `validation.resources` | `{}` | The probe's requests and limits; Trino needs about 2Gi |
| `validation.timeoutSeconds` | `300` | How long the probe has to start |
| `certificates.expiringWithinDays` | `30` | When a client certificate counts as expiring |
| `restrictedPodSecurity` | `false` | The platform assigns uid and group, as OpenShift's restricted-v2 does |
| `caBundle.*` | | A CA bundle Apchi and the probe trust, from a Secret or ConfigMap |
| `javaTruststore.*` | | A Java truststore for the probe |
| `https.*` | | Apchi's own HTTPS listener, beside HTTP |
| `expose.*` | | A Route or Ingress for Apchi |
| `logging.level`, `logging.json`, `logging.debug` | | Apchi's log |
| `rbac.create` | `true` | The Roles below |

## What the Role grants

In the release's namespace only:

- **Apchi**: pods and Secrets (the validation probe), pod logs (why a probe would not start),
  Deployments `get` (the coordinator's image), and ConfigMaps `get`, `create`, `update`
  (delivery's status, and its own abandoned commits and halt).
- **`apchi-delivery`**: ConfigMaps (the lock, the catalog record, status), pods and their logs
  (why a sync failed), Deployments `get` (how many workers should join).

## Reaching Apchi

`kubectl -n trino port-forward svc/apchi 8000:8000`, then <http://localhost:8000/docs>. For
anything more, `expose.kind` makes a Route on OpenShift or an Ingress elsewhere.
