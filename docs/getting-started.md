# Getting started

The quickest way to see Apchi is the environment its end-to-end tests run in: a kind cluster
with Forgejo, Vault, Argo CD with the Vault Plugin's Helm plugin, a Trino Gateway, two Trino
clusters and Apchi. Forgejo holds two repositories: `charts`, the delivery chart beside the
official one, and `configuration`, each client's values. It takes about ten minutes and
nothing outside its own kubeconfig.

## What you need

Docker, [kind](https://kind.sigs.k8s.io), `kubectl`, `helm`, `jq`, and about 8 GB of memory
for the cluster.

## Bring it up

```sh
export KUBECONFIG=$PWD/.e2e/kubeconfig     # a file of its own: your contexts are untouched
mkdir -p .e2e && tests/e2e/setup.sh
```

When it finishes, both Applications exist but nothing is synced. Argo CD renders `charts`
and reads the values from `configuration` as it renders, so it never sees a commit to the
values: after a merge, refresh each Application and sync it. This is how to do it here:

```sh
sync() {
  for app in trino-a trino-b; do
    kubectl -n argocd annotate application $app argocd.argoproj.io/refresh=hard --overwrite
    sleep 5
    kubectl -n argocd patch application $app --type merge -p '{"operation": {"sync": {}}}'
  done
}
sync
```

The second cluster waits for the first one's lock. Reach Apchi:

```sh
kubectl -n trino port-forward svc/apchi 8000:8000 &
api=http://localhost:8000/api/v1
curl -s $api/delivery | jq '.clusters[] | {cluster, phase}'
```

The console is at <http://localhost:8000> and the API reference at
<http://localhost:8000/docs>. Sign-in is off (`auth.mode=none`), so everyone is an Admin. Every
step below can be done in the console too; the API calls show what it does.

## Add a catalog

```sh
curl -s -X PUT $api/catalogs/warehouse -H 'Content-Type: application/json' -d '{
  "connector": "postgresql",
  "properties": {
    "connection-url": "jdbc:postgresql://warehouse.e2e:5432/warehouse",
    "connection-user": "reader",
    "connection-password": "warehouse-password"
  }
}'
curl -s $api/review | jq
```

The edit is a commit on the Candidate's branch in Forgejo, changing the client's
`trino/client-a/client_values.yaml` under `apchi.catalogs`. That file is the last of the
client's values layers, after its `config.json` and the `trino/resources/kind.yaml` size
profile it names. The password is in Vault: the values hold
`<path:secret/data/apchi/catalogs/warehouse/connection-password#value#1>`.

## Apply it

```sh
curl -s -X POST $api/apply | jq
curl -s $api/apply | jq '{state, pipeline}'    # until the merge request is gone, or "failure"
```

Apply opens the merge request, which starts its pipeline.

The pull request's pipeline -- a Forgejo Actions runner in the `validation` namespace -- starts
a throwaway coordinator there with the client's configuration, creates the catalog on it and
connects to the database, with the client's values files layered as the Applications layer
them. Change the password to a wrong one and apply again to see it refused: the pipeline fails,
its job log says why, and `main` is unchanged.

Once it passes, Forgejo merges. Run `sync`, and each cluster syncs in turn:

```sh
curl -s $api/delivery | jq '.clusters[] | {cluster, phase, step, summary}'
```

The catalog was created by SQL on each cluster, with no restart.

## A change that restarts Trino

```sh
curl -s -X PUT $api/resource-groups -H 'Content-Type: application/json' -d '{
  "rootGroups": [{"name": "all", "hardConcurrencyLimit": 10, "maxQueued": 100}],
  "selectors": [{"group": "all"}]}'
curl -s -X POST $api/apply
sync    # once it merged
```

Trino reads the resource groups only at startup, so each cluster restarts, one at a time. Each
coordinator leaves the Gateway's routing first and waits for its queries.

## A change that fails

A resource group that refuses every query passes validation, since the probe runs none, and
fails a cluster's verification:

```sh
curl -s -X PUT $api/resource-groups -H 'Content-Type: application/json' -d '{
  "rootGroups": [{"name": "none", "hardConcurrencyLimit": 0, "maxQueued": 0}],
  "selectors": [{"group": "none"}]
}'
curl -s -X POST $api/apply
sync    # once it merged
curl -s $api/history | jq '.[0:2]'
```

The first cluster to take it fails, and Apchi reverts the commit; `sync` again delivers the
revert. The other cluster, waiting for the lock, sees the commit was abandoned and never
applies it. `GET /delivery` shows why it failed,
with the failing pods' last log lines.

## Clean up

```sh
kind delete cluster --name apchi-e2e --kubeconfig .e2e/kubeconfig
```

## Next

- [The design](design/specification.md): how each part works, and why.
- [Delivery](deploying/delivery.md): what the platform team installs.
- [The chart](reference/apchi-chart.md): installing Apchi for real.
