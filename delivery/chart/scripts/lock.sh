# Before the sync changes anything: take the lock every cluster's sync shares, so clusters roll
# out one at a time. A sync that failed keeps it, which stops the others until that cluster
# syncs successfully again. Argo CD does not cancel a sync when a new commit arrives, so a
# revision Apchi has since reverted stops here, before it changes anything.
abandoned() {
  kubectl get configmap apchi-control -o jsonpath='{.data.abandoned}' 2>/dev/null | grep -qw "$revision"
}

status waiting lock
until kubectl create configmap apchi-rollout-lock --from-literal=holder="$release" > /dev/null 2>&1; do
  if abandoned; then status abandoned lock; echo "$revision was reverted"; exit 1; fi
  holder=$(kubectl get configmap apchi-rollout-lock -o jsonpath='{.data.holder}' 2>/dev/null || true)
  if [ "$holder" = "$release" ]; then break; fi
  echo "waiting for $holder"
  sleep 10
done
if abandoned; then status abandoned lock; echo "$revision was reverted"; exit 1; fi
status syncing apply
echo "locked by $release"
