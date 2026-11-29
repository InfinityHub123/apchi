#!/usr/bin/env bash
# The system test_clusters.py runs against, on the current kubectl context: Apchi from
# charts/apchi with two Trino clusters, a and b, running one configuration, behind a real Trino
# Gateway. Plain HTTP: what is under test is that one Apply reaches both, in order, that each
# cluster's workers join their own coordinator, and that a cluster leaves the Gateway's routing
# while it restarts -- not how callers sign in, which tests/operator_sections covers.
#
#   IMAGE=apchi:clusters tests/clusters/setup.sh [extra helm arguments, e.g. smaller heaps]
#
# The image must already be in the cluster (kind load docker-image).
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
IMAGE="${IMAGE:?set IMAGE to the Apchi image loaded into the cluster}"
NAMESPACE=clusters

kubectl create namespace "$NAMESPACE" --dry-run=client -o yaml | kubectl apply -f - >/dev/null

# The Gateway first, and Apchi's Secret for it before Apchi: Apchi reads it once, at start.
KEYS="$(mktemp -d)"
trap 'rm -rf "$KEYS"' EXIT
openssl genpkey -algorithm RSA -pkeyopt rsa_keygen_bits:2048 -out "$KEYS/private.pem" 2>/dev/null
openssl pkey -in "$KEYS/private.pem" -pubout -out "$KEYS/public.pem"
kubectl -n "$NAMESPACE" create secret generic trino-gateway-keys \
  --from-file="$KEYS/private.pem" --from-file="$KEYS/public.pem"
kubectl -n "$NAMESPACE" create secret generic apchi-gateway \
  --from-literal=url=http://trino-gateway:8080 \
  --from-literal=username=apchi \
  --from-literal=password="$(openssl rand -hex 16)"
kubectl -n "$NAMESPACE" apply -f "$ROOT/tests/clusters/gateway.yaml" >/dev/null
helm install apchi "$ROOT/charts/apchi" -n "$NAMESPACE" \
  --set image.repository="${IMAGE%:*}" --set image.tag="${IMAGE##*:}" \
  --set mongodb.deploy=true \
  --set trino.https.enabled=false \
  --set trino.clusters=2 \
  --set trino.processForwarded=true \
  --set trino.worker.replicas=1 \
  --set trino.worker.gracefulShutdown.gracePeriodSeconds=5 \
  --set trino.worker.terminationGracePeriodSeconds=30 \
  "$@" \
  --wait --timeout 15m >/dev/null
kubectl -n "$NAMESPACE" rollout status deploy/trino-gateway --timeout 5m >/dev/null
echo "two clusters ready in namespace $NAMESPACE"
