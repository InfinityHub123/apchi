# The coordinator's preStop: leave the Gateway's routing, then wait for every query to finish,
# so a restart loses none. Rendered by Helm, which fills in the release.
backend='{{ .Release.Name }}'
gateway='@GATEWAY_URL@'
# The header the Gateway's API takes, from its mounted Secret when there is one.
gateway_auth() {
  if [ -r /etc/apchi-gateway/authorization ]; then
    echo "Authorization: $(cat /etc/apchi-gateway/authorization)"
  else
    echo "X-Apchi-Gateway: unauthenticated"
  fi
}
log() { echo "$(date -u +%FT%TZ) apchi drain: $*" >> /proc/1/fd/1; }

if [ -n "$gateway" ]; then
  curl -sf -X POST -H "$(gateway_auth)" \
    "$gateway/gateway/backend/deactivate/$backend" > /dev/null || log "could not leave routing"
  log "out of routing"
fi

while queries=$(curl -sf -H "X-Trino-User: @TRINO_USER@" http://localhost:8080/v1/query); do
  case "$queries" in
    *'"state":"QUEUED"'*|*'"state":"WAITING_FOR_RESOURCES"'*|*'"state":"DISPATCHING"'*|\
    *'"state":"PLANNING"'*|*'"state":"STARTING"'*|*'"state":"RUNNING"'*|*'"state":"FINISHING"'*)
      sleep 2 ;;
    *) break ;;
  esac
done

# Clients fetch a finished query's last page after it finishes.
sleep 10
log "drained"
