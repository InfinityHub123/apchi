# The sync failed (Argo CD's SyncFail hook): say why, with the last lines of the failing pods'
# logs, so Apchi can show it and revert. The lock is kept: the failed change stops here.
phase=$(kubectl get configmap "apchi-delivery-${release}" -o jsonpath='{.data.phase}' 2>/dev/null || true)
# A revision Apchi already reverted stopped at the lock on purpose.
[ "$phase" = abandoned ] && exit 0
step=$(kubectl get configmap "apchi-delivery-${release}" -o jsonpath='{.data.step}' 2>/dev/null || echo apply)

logs=$(mktemp)
reasons=''
# This revision's hooks, the latest run of each: an earlier sync's failures are not this one's.
failing=$(kubectl get pods -l "apchi/release=${release},apchi/revision=${revision:0:12}" -o json |
  jq -r '[.items[]] | group_by(.metadata.labels["apchi/hook"]) | map(max_by(.metadata.creationTimestamp))
    | .[] | select(.status.phase == "Failed") | .metadata.name')
unready=$(kubectl get pods -l "app.kubernetes.io/instance=${release}" -o json |
  jq -r '.items[] | select(any(.status.containerStatuses[]?; .ready | not)) | .metadata.name')
for pod in $failing $unready; do
  reason=$(kubectl get pod "$pod" -o json | jq -r '[.status.containerStatuses[]? |
    (.state.waiting.reason // .state.terminated.reason // .lastState.terminated.reason // empty)] | first // .status.phase')
  reasons="$reasons${reasons:+; }$pod: $reason"
  restarts=$(kubectl get pod "$pod" -o jsonpath='{.status.containerStatuses[0].restartCount}' 2>/dev/null || echo 0)
  { echo "== $pod"; kubectl logs "$pod" --tail=50 $([ "${restarts:-0}" -gt 0 ] && echo --previous) 2>&1 || true; } >> "$logs"
done

status failed "$step" --from-literal=message="failed at ${step}${reasons:+: $reasons}" --from-file=logs="$logs"
echo "failed at $step${reasons:+: $reasons}"
