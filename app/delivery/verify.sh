# After the sync: the coordinator serves, every worker has joined it, a query runs, and the
# cluster is a backend in the Gateway's routing.
set -eu
trino='http://{{ include "trino.fullname" . }}:{{ .Values.service.port }}'
workers='{{ include "trino.fullname" . }}-worker'
backend='{{ .Release.Name }}'

# The header the Gateway's API takes, from its mounted Secret when there is one.
gateway_auth() {
  if [ -r /etc/apchi-gateway/authorization ]; then
    echo "Authorization: $(cat /etc/apchi-gateway/authorization)"
  else
    echo "X-Apchi-Gateway: unauthenticated"
  fi
}

query() {
  response=$(curl -sf -H "X-Trino-User: @TRINO_USER@" --data "$1" "$trino/v1/statement")
  rows='[]'
  while next=$(echo "$response" | jq -r '.nextUri // empty') && [ -n "$next" ]; do
    response=$(curl -sf -H "X-Trino-User: @TRINO_USER@" "$next")
    rows=$(echo "$rows" "$response" | jq -s -c '.[0] + (.[1].data // [])')
  done
  error=$(echo "$response" | jq -r '.error.message // empty')
  if [ -n "$error" ]; then echo "$1: $error" >&2; return 1; fi
  echo "$rows"
}

until curl -sf "$trino/v1/info" | grep -q '"starting":false'; do sleep 2; done

expected=$(kubectl get deployment "$workers" -o jsonpath='{.spec.replicas}' 2>/dev/null || echo 0)
for attempt in $(seq 60); do
  joined=$(query "SELECT count(*) FROM system.runtime.nodes WHERE coordinator = false AND state = 'active'" | jq '.[0][0]')
  if [ "$joined" -ge "$expected" ]; then break; fi
  sleep 5
done
if [ "$joined" -lt "$expected" ]; then echo "$joined of $expected workers joined"; exit 1; fi
query "SELECT count(*) FROM @VERIFICATION_CATALOG@.information_schema.schemata" > /dev/null

gateway='@GATEWAY_URL@'
if [ -n "$gateway" ]; then
  auth=$(gateway_auth)
  # The cluster's backend, at this cluster's address. Its other settings are the Gateway's.
  current=$(curl -sf -H "$auth" "$gateway/gateway/backend/all" | jq -c --arg b "$backend" '.[] | select(.name == $b)')
  if [ -z "$current" ]; then
    body=$(jq -nc --arg b "$backend" --arg to "$trino" --arg group '@ROUTING_GROUP@' \
      '{name: $b, proxyTo: $to, externalUrl: $to, active: true, routingGroup: $group}')
    curl -sf -X POST -H "$auth" -H 'Content-Type: application/json' -d "$body" \
      "$gateway/gateway/backend/modify/add" > /dev/null
  elif [ "$(echo "$current" | jq -r .proxyTo)" != "$trino" ]; then
    body=$(echo "$current" | jq -c --arg to "$trino" '.proxyTo = $to | .externalUrl = $to | .active = true')
    curl -sf -X POST -H "$auth" -H 'Content-Type: application/json' -d "$body" \
      "$gateway/gateway/backend/modify/update" > /dev/null
  fi
  curl -sf -X POST -H "$auth" "$gateway/gateway/backend/activate/$backend" > /dev/null
fi
echo "verified: $joined workers, a query ran"
