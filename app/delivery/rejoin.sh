# The coordinator's postStart: back in the Gateway's routing once Trino serves.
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

for attempt in $(seq 300); do
  case "$(curl -sf http://localhost:8080/v1/info)" in
    *'"starting":false'*)
      if [ -n "$gateway" ]; then
        curl -sf -X POST -H "$(gateway_auth)" \
          "$gateway/gateway/backend/activate/$backend" > /dev/null
        echo "$(date -u +%FT%TZ) apchi: back in routing" >> /proc/1/fd/1
      fi
      exit 0 ;;
  esac
  sleep 2
done
exit 1
