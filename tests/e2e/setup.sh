#!/bin/bash
# The end-to-end environment on kind, in the kubeconfig $KUBECONFIG names and nowhere else:
#
#   e2e         Forgejo (the chart's repository, and the configuration repository with the
#               values), Vault (dev mode), the Trino Gateway and a PostgreSQL a catalog reaches
#   argocd      Argo CD, with the Vault Plugin's Helm plugin, and an Application per cluster
#   validation  the CI runner whose jobs validate each pull request on a throwaway Trino
#   trino       Apchi, and the clusters trino-a and trino-b it configures
#
# Writes what the tests need to $E2E_STATE (an env file). Rerunning it on an existing cluster
# rebuilds and reloads Apchi's image and re-applies everything.
set -euo pipefail
: "${KUBECONFIG:?set KUBECONFIG to a file of its own}"
: "${E2E_STATE:=$(dirname "$KUBECONFIG")/e2e.env}"
export KUBECONFIG
root=$(cd "$(dirname "$0")/../.." && pwd)
here=$root/tests/e2e
cluster=apchi-e2e
argocd_version=v2.13.3
chart_version=1.45.0
kind=${KIND:-kind}

if ! "$kind" get clusters | grep -qx "$cluster"; then
  "$kind" create cluster --name "$cluster" --kubeconfig "$KUBECONFIG" --wait 120s
fi
for namespace in e2e argocd validation trino; do
  kubectl create namespace "$namespace" --dry-run=client -o yaml | kubectl apply -f - > /dev/null
done

echo "== Apchi's image, and the runner built on it"
# Named under localhost/: Podman names a local build so whatever it is asked, and a pod's image
# has to be the name the node holds it under.
docker build -q -t localhost/apchi:e2e "$root" > /dev/null
docker build -q -t localhost/apchi-runner:e2e "$here/runner" > /dev/null
"$kind" load docker-image localhost/apchi:e2e localhost/apchi-runner:e2e --name "$cluster" > /dev/null

echo "== Forgejo, Vault, the Gateway, the warehouse"
for manifest in forgejo vault gateway warehouse; do
  kubectl -n e2e apply -f "$here/manifests/$manifest.yaml" > /dev/null
done
kubectl -n e2e rollout status deploy --timeout=300s > /dev/null

forgejo() { kubectl -n e2e exec -i deploy/forgejo -- "$@"; }
if ! forgejo su git -c "forgejo admin user list" 2>/dev/null | grep -q apchi; then
  forgejo su git -c "forgejo admin user create --username apchi --password apchi-e2e \
    --email apchi@example.invalid --admin --must-change-password=false" > /dev/null
fi
api="http://apchi:apchi-e2e@localhost:3000/api/v1"
token=$(forgejo curl -sf -X POST "$api/users/apchi/tokens" -H 'Content-Type: application/json' \
  -d "{\"name\": \"e2e-$(date +%s%N)\", \"scopes\": [\"all\"]}" | jq -r .sha1)
for repository in charts configuration; do
  forgejo curl -sf -X POST "$api/user/repos" -H 'Content-Type: application/json' \
    -d "{\"name\": \"$repository\", \"auto_init\": true, \"default_branch\": \"main\"}" > /dev/null || true
done

echo "== The validation namespace's runner"
kubectl -n validation apply -f "$root/delivery/validation.yaml" > /dev/null
kubectl -n validation create secret generic runner --from-literal=token="$(
  forgejo su git -c "forgejo forgejo-cli actions generate-runner-token" | tail -1 | tr -d "\r\n")" \
  --dry-run=client -o yaml | kubectl apply -f - > /dev/null
kubectl -n validation apply -f "$here/manifests/runner.yaml" > /dev/null
kubectl -n validation rollout restart deploy/runner > /dev/null
kubectl -n validation rollout status deploy/runner --timeout=300s > /dev/null

echo "== Argo CD $argocd_version, with the Vault Plugin's Helm plugin"
kubectl -n argocd apply --server-side --force-conflicts -f \
  "https://raw.githubusercontent.com/argoproj/argo-cd/$argocd_version/manifests/install.yaml" > /dev/null
kubectl -n argocd create configmap avp-helm --from-file=plugin.yaml="$here/manifests/avp-helm.yaml" \
  --dry-run=client -o yaml | kubectl apply -f - > /dev/null
kubectl -n argocd patch deployment argocd-repo-server --type strategic \
  --patch-file "$here/manifests/argocd-cmp.yaml" > /dev/null
kubectl -n argocd rollout status deploy argocd-repo-server --timeout=300s > /dev/null

echo "== The chart, and client A's values, as the platform's setup automation writes them"
chart=$(mktemp -d)
seeds=$(mktemp -d)
cp -r "$root/delivery/chart/." "$chart"
mkdir -p "$chart/charts"
helm pull trino --repo https://trinodb.github.io/charts --version "$chart_version" -d "$chart/charts"
(cd "$root" && uv run python "$here/seed.py" "$chart" "$seeds")
for repository in charts configuration; do
  forgejo curl -sf -X POST "$api/repos/apchi/$repository/contents" \
    -H 'Content-Type: application/json' --data @- < "$seeds/$repository.json" > /dev/null ||
    echo "$repository is already there"
done

echo "== Apchi"
kubectl -n trino create secret generic apchi-git --from-literal=token="$token" \
  --dry-run=client -o yaml | kubectl apply -f - > /dev/null
kubectl -n trino create secret generic apchi-vault --from-literal=token=e2e \
  --dry-run=client -o yaml | kubectl apply -f - > /dev/null
helm upgrade --install apchi "$root/charts/apchi" -n trino --wait --timeout 300s \
  --set image.repository=localhost/apchi --set image.tag=e2e --set image.pullPolicy=Never \
  --set git.provider=forgejo --set git.url=http://forgejo.e2e:3000 \
  --set git.repository=apchi/configuration --set git.existingSecret=apchi-git \
  --set vault.url=http://vault.e2e:8200 --set vault.mount=secret --set vault.prefix=apchi \
  --set vault.tokenSecret=apchi-vault \
  --set 'clusters={trino-a,trino-b}' --set git.folder=trino/client-a \
  --set git.valuesFile=client_values.yaml > /dev/null
# The rollout picks up a rebuilt image of the same tag.
kubectl -n trino rollout restart deploy/apchi > /dev/null
kubectl -n trino rollout status deploy/apchi --timeout=300s > /dev/null

echo "== The clusters' Applications"
# Synced by hand: Argo CD renders the charts repository, and sees no commit to the values.
for name in trino-a trino-b; do
  kubectl apply -f - > /dev/null <<EOF
apiVersion: argoproj.io/v1alpha1
kind: Application
metadata:
  name: $name
  namespace: argocd
spec:
  project: default
  source:
    repoURL: http://forgejo.e2e:3000/apchi/charts.git
    targetRevision: main
    path: trino/chart
    plugin:
      name: avp-helm
      parameters:
        - {name: release-name, string: $name}
        - {name: values-repository, string: "http://forgejo.e2e:3000/apchi/configuration.git"}
        - name: values-files
          string: >-
            ../../clients/trino/client-a/config.json
            ../../clients/trino/resources/kind.yaml
            ../../clients/trino/client-a/client_values.yaml
  destination:
    server: https://kubernetes.default.svc
    namespace: trino
  syncPolicy:
    retry:
      limit: 0
EOF
done

cat > "$E2E_STATE" <<EOF
E2E_KUBECONFIG=$KUBECONFIG
E2E_FORGEJO_TOKEN=$token
EOF
echo "== ready: $E2E_STATE"
