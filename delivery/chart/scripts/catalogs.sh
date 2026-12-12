# Make the coordinator's catalogs match the revision, by SQL, so a catalog change never restarts
# Trino. Trino does not report a catalog's properties back, so what was applied is recorded in
# a ConfigMap; only delivery's Trino user may create or drop catalogs, so nothing else changes
# them. A catalog the record does not match is dropped and created again -- the coordinator
# seeds its store from the same Secret when it starts, so it may already exist -- and a
# recorded one the revision no longer has is dropped. The record is updated after each catalog,
# so a Job that fails halfway leaves it true.
record="apchi-catalogs-${release}"
desired=/catalogs
status syncing catalogs

# CREATE CATALOG from a properties file: connector.name picks the connector, and every other
# line is a property. Values are quoted for SQL, doubling any single quote.
create() {
  local connector='' with='' key value quoted
  while IFS= read -r line || [ -n "$line" ]; do
    case "$line" in ''|'#'*) continue ;; esac
    key=${line%%=*}; value=${line#*=}
    if [ "$key" = connector.name ]; then connector=$value; continue; fi
    quoted=$(printf '%s' "$value" | sed "s/'/''/g")
    with="$with${with:+, }\"$key\" = '$quoted'"
  done < "$desired/$1.properties"
  echo "CREATE CATALOG \"$1\" USING $connector${with:+ WITH ($with)}"
}

wait_for_trino
kubectl get configmap "$record" > /dev/null 2>&1 || kubectl create configmap "$record" > /dev/null
applied=$(kubectl get configmap "$record" -o json | jq -c '.data // {}')
changed=''

for file in "$desired"/*.properties; do
  [ -e "$file" ] || continue
  name=$(basename "$file" .properties)
  sum=$(sha256sum "$file" | cut -c1-64)
  [ "$(echo "$applied" | jq -r --arg n "$name" '.[$n] // empty')" = "$sum" ] && continue
  statement "DROP CATALOG IF EXISTS \"$name\"" > /dev/null || { echo "dropping $name failed"; exit 1; }
  statement "$(create "$name")" > /dev/null || { echo "creating $name failed"; exit 1; }
  kubectl patch configmap "$record" --type merge -p "{\"data\": {\"$name\": \"$sum\"}}" > /dev/null
  changed="$changed +$name"
done

for name in $(echo "$applied" | jq -r 'keys[]'); do
  [ -e "$desired/$name.properties" ] && continue
  statement "DROP CATALOG IF EXISTS \"$name\"" > /dev/null || { echo "dropping $name failed"; exit 1; }
  kubectl patch configmap "$record" --type json -p "[{\"op\": \"remove\", \"path\": \"/data/$name\"}]" > /dev/null
  changed="$changed -$name"
done

SUMMARY="catalogs:${changed:- unchanged}" status syncing catalogs
echo "catalogs:${changed:- unchanged}"
