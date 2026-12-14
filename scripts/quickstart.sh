#!/usr/bin/env bash
# Apchi, two Trino clusters and everything around them on a kind cluster of its own:
#
#   scripts/quickstart.sh          bring it up, deliver the first commit, and say how to reach it
#   scripts/quickstart.sh sync     refresh and sync both clusters: after a merge, or a revert
#   scripts/quickstart.sh delete   remove the cluster
#
# The environment the end-to-end tests run in (tests/e2e/setup.sh). It never uses the current
# kubectl context, which may well be a real cluster: the kind cluster has a kubeconfig of its
# own, QUICKSTART_KUBECONFIG (default ~/.kube/apchi-quickstart). Run it again after changing
# Apchi and it rebuilds the image and restarts Apchi on it.
#
# Argo CD renders the chart's repository and reads the values from the configuration
# repository as it renders, so it sees no commit to the values: `sync` is what a person does.
set -euo pipefail
root=$(cd "$(dirname "$0")/.." && pwd)
export KUBECONFIG=${QUICKSTART_KUBECONFIG:-$HOME/.kube/apchi-quickstart}
export E2E_STATE=${E2E_STATE:-$KUBECONFIG.env}
cluster=apchi-e2e
clusters=(trino-a trino-b)

die() { echo "error: $*" >&2; exit 1; }

sync() {
  for app in "${clusters[@]}"; do
    application=(-n argocd application "$app")
    until [ -z "$(kubectl get "${application[@]}" -o jsonpath='{.operation}')" ]; do sleep 3; done
    kubectl annotate "${application[@]}" argocd.argoproj.io/refresh=hard --overwrite > /dev/null
    until ! kubectl get "${application[@]}" -o yaml | grep -q argocd.argoproj.io/refresh; do
      sleep 2
    done
    kubectl patch "${application[@]}" --type merge \
      -p '{"operation": {"initiatedBy": {"username": "quickstart"}, "sync": {}}}' > /dev/null
    echo "$app: syncing"
  done
}

delivered() {
  local deadline=$((SECONDS + 1200))
  for app in "${clusters[@]}"; do
    until [ "$(kubectl -n trino get configmap "apchi-delivery-$app" \
      -o jsonpath='{.data.phase}' 2>/dev/null)" = succeeded ]; do
      [ $SECONDS -lt $deadline ] || die "$app has not synced: kubectl -n argocd get application $app"
      sleep 5
    done
    echo "$app: synced"
  done
}

case "${1:-up}" in
  up)
    for tool in docker kind kubectl helm jq uv; do
      command -v "$tool" > /dev/null || die "$tool is not installed"
    done
    mkdir -p "$(dirname "$KUBECONFIG")"
    "$root/tests/e2e/setup.sh"
    echo "== The first commit, to both clusters in turn"
    sync
    delivered
    cat <<EOF

Apchi is up. In another terminal:

  export KUBECONFIG=$KUBECONFIG
  kubectl -n trino port-forward svc/apchi 8000:8000

then http://localhost:8000 -- the API is under /api/v1, its reference at /docs. After a change
merges, and after Apchi reverts one: scripts/quickstart.sh sync
EOF
    ;;
  sync) sync ;;
  delete) kind delete cluster --name "$cluster" --kubeconfig "$KUBECONFIG" ;;
  *) die "usage: $0 [up|sync|delete]" ;;
esac
