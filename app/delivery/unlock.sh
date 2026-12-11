# The sync finished and was verified: let the next cluster go.
set -eu
me='{{ .Release.Name }}'

holder=$(kubectl get configmap apchi-rollout-lock -o jsonpath='{.data.holder}' 2>/dev/null || true)
if [ "$holder" = "$me" ]; then kubectl delete configmap apchi-rollout-lock > /dev/null; fi
echo "unlocked"
