#!/bin/bash
# The end-to-end environment on kind, in the kubeconfig $KUBECONFIG names and nowhere else:
#
#   e2e      Forgejo (the configuration repository), Vault (dev mode), the Trino Gateway and a
#            PostgreSQL a catalog reaches
#   argocd   Argo CD, with the delivery package as its plugin, and an Application per cluster
#   trino    Apchi, and the clusters trino-a and trino-b it configures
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
for namespace in e2e argocd trino; do
  kubectl create namespace "$namespace" --dry-run=client -o yaml | kubectl apply -f - > /dev/null
done

echo "== Apchi's image"
docker build -q -t apchi:e2e "$root" > /dev/null
"$kind" load docker-image apchi:e2e --name "$cluster" > /dev/null

echo "== Forgejo, Vault, the Gateway, the warehouse"
for manifest in forgejo vault gateway warehouse; do
  kubectl -n e2e apply -f "$here/manifests/$manifest.yaml" > /dev/null
done
kubectl -n e2e rollout status deploy --timeout=300s > /dev/null

forgejo() { kubectl -n e2e exec deploy/forgejo -- "$@"; }
if ! forgejo su git -c "forgejo admin user list" 2>/dev/null | grep -q apchi; then
  forgejo su git -c "forgejo admin user create --username apchi --password apchi-e2e \
    --email apchi@example.invalid --admin --must-change-password=false" > /dev/null
fi
api="http://apchi:apchi-e2e@localhost:3000/api/v1"
token=$(forgejo curl -sf -X POST "$api/users/apchi/tokens" -H 'Content-Type: application/json' \
  -d "{\"name\": \"e2e-$(date +%s%N)\", \"scopes\": [\"all\"]}" | jq -r .sha1)
forgejo curl -sf -X POST "$api/user/repos" -H 'Content-Type: application/json' \
  -d '{"name": "configuration", "auto_init": true, "default_branch": "main"}' > /dev/null || true

echo "== Argo CD $argocd_version, with the delivery package as its plugin"
kubectl -n argocd apply --server-side --force-conflicts -f \
  "https://raw.githubusercontent.com/argoproj/argo-cd/$argocd_version/manifests/install.yaml" > /dev/null
# Notice a new commit within seconds, rather than the default three minutes.
kubectl -n argocd patch configmap argocd-cm --type merge \
  -p '{"data": {"timeout.reconciliation": "10s"}}' > /dev/null
kubectl -n argocd create configmap apchi-delivery-plugin \
  --from-file=plugin.yaml="$root/delivery/plugin.yaml" --dry-run=client -o yaml | kubectl apply -f - > /dev/null
# The package's tree, flattened into ConfigMap keys and mounted back at its paths.
files=$(cd "$root/delivery" && find . -type f ! -name '*.md' ! -name application.yaml | sed 's|^\./||' | sort)
args=(); items=''
for file in $files; do
  key=$(echo "$file" | tr '/' '_')
  args+=(--from-file="$key=$root/delivery/$file")
  items="$items{\"key\": \"$key\", \"path\": \"$file\"},"
done
kubectl -n argocd create configmap apchi-delivery "${args[@]}" --dry-run=client -o yaml | kubectl apply -f - > /dev/null
kubectl -n argocd patch deployment argocd-repo-server --type strategic \
  --patch-file "$here/manifests/argocd-cmp.yaml" > /dev/null
kubectl -n argocd patch deployment argocd-repo-server --type strategic -p "{\"spec\": {\"template\": {
  \"metadata\": {\"annotations\": {\"e2e/package\": \"$(cat $(printf "$root/delivery/%s " $files) | sha256sum | cut -c1-16)\"}},
  \"spec\": {\"volumes\": [{\"name\": \"apchi-delivery\", \"configMap\": {\"name\": \"apchi-delivery\",
  \"defaultMode\": 493, \"items\": [${items%,}]}}]}}}}" > /dev/null
kubectl -n argocd rollout status deploy argocd-repo-server --timeout=300s > /dev/null

echo "== Apchi"
kubectl -n trino create secret generic apchi-git --from-literal=token="$token" \
  --dry-run=client -o yaml | kubectl apply -f - > /dev/null
kubectl -n trino create secret generic apchi-vault --from-literal=token=e2e \
  --dry-run=client -o yaml | kubectl apply -f - > /dev/null
helm upgrade --install apchi "$root/charts/apchi" -n trino --wait --timeout 300s \
  --set image.repository=apchi --set image.tag=e2e --set image.pullPolicy=Never \
  --set git.provider=forgejo --set git.url=http://forgejo.e2e:3000 \
  --set git.repository=apchi/configuration --set git.existingSecret=apchi-git \
  --set vault.url=http://vault.e2e:8200 --set vault.mount=secret --set vault.prefix=apchi \
  --set vault.tokenSecret=apchi-vault \
  --set 'clusters={trino-a,trino-b}' \
  --set validation.catalogConnectivityBlocksApply=true > /dev/null
# The rollout picks up a rebuilt image of the same tag.
kubectl -n trino rollout restart deploy/apchi > /dev/null
kubectl -n trino rollout status deploy/apchi --timeout=300s > /dev/null

echo "== The clusters' Applications"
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
    repoURL: http://forgejo.e2e:3000/apchi/configuration.git
    targetRevision: main
    path: .
    plugin:
      name: apchi-delivery
      env:
        - {name: CHART_VERSION, value: "$chart_version"}
        - name: HELM_VALUES
          value: |
            server:
              workers: 0
            coordinator:
              config:
                nodeScheduler:
                  includeCoordinator: true
                query:
                  maxMemoryPerNode: 400MB
              jvm:
                maxHeapSize: 1G
              resources:
                requests: {cpu: 100m, memory: 1Gi}
        - name: DELIVERY_VALUES
          value: |
            drainTimeoutSeconds: 60
            gateway:
              url: http://trino-gateway.e2e:8080
  destination:
    server: https://kubernetes.default.svc
    namespace: trino
  syncPolicy:
    automated: {}
    retry:
      limit: 0
EOF
done

cat > "$E2E_STATE" <<EOF
E2E_KUBECONFIG=$KUBECONFIG
E2E_FORGEJO_TOKEN=$token
EOF
echo "== ready: $E2E_STATE"
