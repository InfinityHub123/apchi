# After the sync: the coordinator serves, every worker has joined it, a query runs, and the
# cluster is an active backend in the Gateway's routing.
status syncing verify
wait_for_trino

expected=$(kubectl get deployment "{{ include "apchi.trino" . }}-worker" -o jsonpath='{.spec.replicas}' 2>/dev/null || echo 0)
joined=0
for attempt in $(seq 60); do
  joined=$(statement "SELECT count(*) FROM system.runtime.nodes WHERE coordinator = false AND state = 'active'")
  [ "$joined" -ge "$expected" ] && break
  sleep 5
done
if [ "$joined" -lt "$expected" ]; then echo "$joined of $expected workers joined"; exit 1; fi
statement "SELECT count(*) FROM system.information_schema.schemata" > /dev/null

if [ -n "$gateway" ]; then
  auth=$(gateway_auth)
  # The cluster's backend, at this cluster's address. Its other settings are the Gateway's.
  current=$(curl -sf -H "$auth" "$gateway/gateway/backend/all" | jq -c --arg b "$release" '.[] | select(.name == $b)')
  if [ -z "$current" ]; then
    body=$(jq -nc --arg b "$release" --arg to "$trino" --arg group '{{ .Values.apchi.gateway.routingGroup }}' \
      '{name: $b, proxyTo: $to, externalUrl: $to, active: true, routingGroup: $group}')
    curl -sf -X POST -H "$auth" -H 'Content-Type: application/json' -d "$body" \
      "$gateway/gateway/backend/modify/add" > /dev/null
  elif [ "$(echo "$current" | jq -r .proxyTo)" != "$trino" ]; then
    body=$(echo "$current" | jq -c --arg to "$trino" '.proxyTo = $to | .externalUrl = $to | .active = true')
    curl -sf -X POST -H "$auth" -H 'Content-Type: application/json' -d "$body" \
      "$gateway/gateway/backend/modify/update" > /dev/null
  fi
  curl -sf -X POST -H "$auth" "$gateway/gateway/backend/activate/$release" > /dev/null
fi
summary=$(kubectl get configmap "apchi-delivery-${release}" -o jsonpath='{.data.summary}')
SUMMARY="$summary; verified: $joined workers" status syncing verify
echo "verified: $joined workers, a query ran"
