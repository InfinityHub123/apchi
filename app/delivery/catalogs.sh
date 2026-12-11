# Make the coordinator's catalogs match the revision, by SQL, so a catalog change never restarts
# Trino. What was applied is recorded in a ConfigMap, because Trino does not report a catalog's
# properties back. A catalog the record does not match is dropped and created again -- the
# coordinator seeds its store from the same Secret when it starts, so it may already exist --
# and a recorded one the revision no longer has is dropped.
set -eu
trino='http://{{ include "trino.fullname" . }}:{{ .Values.service.port }}'
record='apchi-catalogs-{{ .Release.Name }}'
desired=/catalogs

statement() {
  response=$(curl -sf -H "X-Trino-User: @TRINO_USER@" --data "$1" "$trino/v1/statement")
  while next=$(echo "$response" | jq -r '.nextUri // empty') && [ -n "$next" ]; do
    response=$(curl -sf -H "X-Trino-User: @TRINO_USER@" "$next")
  done
  error=$(echo "$response" | jq -r '.error.message // empty')
  if [ -n "$error" ]; then echo "$1: $error" >&2; return 1; fi
}

# CREATE CATALOG from a properties file: connector.name picks the connector, and every other
# line is a property. Values are quoted for SQL, doubling any single quote.
create() {
  connector=''; with=''
  while IFS= read -r line || [ -n "$line" ]; do
    case "$line" in ''|'#'*) continue ;; esac
    key=${line%%=*}; value=${line#*=}
    if [ "$key" = connector.name ]; then connector=$value; continue; fi
    quoted=$(printf '%s' "$value" | sed "s/'/''/g")
    with="$with${with:+, }\"$key\" = '$quoted'"
  done < "$desired/$1.properties"
  echo "CREATE CATALOG \"$1\" USING $connector${with:+ WITH ($with)}"
}

until curl -sf "$trino/v1/info" | grep -q '"starting":false'; do sleep 2; done
kubectl get configmap "$record" > /dev/null 2>&1 || kubectl create configmap "$record" > /dev/null
applied=$(kubectl get configmap "$record" -o json | jq -c '.data // {}')

for file in "$desired"/*.properties; do
  [ -e "$file" ] || continue
  name=$(basename "$file" .properties)
  sum=$(sha256sum "$file" | cut -c1-64)
  if [ "$(echo "$applied" | jq -r --arg name "$name" '.[$name] // empty')" = "$sum" ]; then
    continue
  fi
  statement "DROP CATALOG IF EXISTS \"$name\""
  statement "$(create "$name")"
  kubectl patch configmap "$record" --type merge -p "{\"data\": {\"$name\": \"$sum\"}}" > /dev/null
  echo "applied $name"
done

for name in $(echo "$applied" | jq -r 'keys[]'); do
  if [ -e "$desired/$name.properties" ]; then continue; fi
  statement "DROP CATALOG IF EXISTS \"$name\""
  kubectl patch configmap "$record" --type json -p "[{\"op\": \"remove\", \"path\": \"/data/$name\"}]" > /dev/null
  echo "dropped $name"
done
