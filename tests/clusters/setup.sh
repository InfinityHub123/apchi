#!/usr/bin/env bash
# The system test_clusters.py runs against, on the current kubectl context: Apchi from
# charts/apchi with two Trino clusters, a and b, running one configuration. Plain HTTP: what is
# under test is that one Apply reaches both, in order, and that each cluster's workers join
# their own coordinator -- not how callers sign in, which tests/operator_sections covers.
#
#   IMAGE=apchi:clusters tests/clusters/setup.sh
#
# The image must already be in the cluster (kind load docker-image).
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
IMAGE="${IMAGE:?set IMAGE to the Apchi image loaded into the cluster}"
NAMESPACE=clusters

kubectl create namespace "$NAMESPACE" --dry-run=client -o yaml | kubectl apply -f - >/dev/null
helm install apchi "$ROOT/charts/apchi" -n "$NAMESPACE" \
  --set image.repository="${IMAGE%:*}" --set image.tag="${IMAGE##*:}" \
  --set mongodb.deploy=true \
  --set trino.https.enabled=false \
  --set 'trino.clusters[0].name=a' --set 'trino.clusters[1].name=b' \
  --set trino.worker.replicas=1 \
  --set trino.worker.gracefulShutdown.gracePeriodSeconds=5 \
  --set trino.worker.terminationGracePeriodSeconds=30 \
  --wait --timeout 15m >/dev/null
echo "two clusters ready in namespace $NAMESPACE"
