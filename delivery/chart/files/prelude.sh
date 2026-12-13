# Shared by every Job: which cluster and change this is, and how to report on it.
set -euo pipefail
release='{{ .Release.Name }}'
# The change Apchi committed, from values.yaml: the commit itself is not known to the chart.
change='{{ .Values.apchi.change }}'
# Qualified by namespace: the Gateway, which this address is registered with, runs elsewhere.
trino="http://{{ include "apchi.trino" . }}.${POD_NAMESPACE}.svc:8080"
gateway='{{ .Values.apchi.gateway.url }}'

# This cluster's status, which Apchi reads: `status <phase> <step> [kubectl --from-* ...]`.
# The summary the steps add to is carried forward.
status() {
  local phase=$1 step=$2; shift 2
  local summary
  summary=$(kubectl get configmap "apchi-delivery-${release}" -o jsonpath='{.data.summary}' 2>/dev/null || true)
  [ "$step" = lock ] && summary=''
  kubectl create configmap "apchi-delivery-${release}" --dry-run=client -o yaml \
    --from-literal=change="$change" --from-literal=phase="$phase" \
    --from-literal=step="$step" --from-literal=updated="$(date -u +%FT%TZ)" \
    --from-literal=summary="${SUMMARY:-$summary}" "$@" |
    kubectl apply -f - > /dev/null
}

# The header the Gateway's API takes, from its mounted Secret when there is one.
gateway_auth() {
  if [ -r /etc/apchi-gateway/authorization ]; then
    echo "Authorization: $(cat /etc/apchi-gateway/authorization)"
  else
    echo "X-Apchi-Gateway: unauthenticated"
  fi
}

# One statement, as delivery's Trino user. Prints the first column of every row; on an error,
# Trino's message and never the statement, which may carry a secret.
statement() {
  local response next
  response=$(curl -sf -H "X-Trino-User: {{ .Values.apchi.trinoUser }}" --data "$1" "$trino/v1/statement")
  while true; do
    echo "$response" | jq -r '.data // [] | .[] | .[0]'
    next=$(echo "$response" | jq -r '.nextUri // empty')
    [ -n "$next" ] || break
    response=$(curl -sf -H "X-Trino-User: {{ .Values.apchi.trinoUser }}" "$next")
  done
  local error
  error=$(echo "$response" | jq -r '.error.message // empty')
  if [ -n "$error" ]; then echo "$error" >&2; return 1; fi
}

wait_for_trino() {
  until curl -sf "$trino/v1/info" | grep -q '"starting":false'; do sleep 2; done
}
