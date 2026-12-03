#!/usr/bin/env bash
# Runs ./scripts/quickstart.sh exactly as docs/getting-started.md says to, then takes one
# catalog through an Apply and finds it in Trino, then --delete. CI runs it on a fresh kind
# cluster, so the page a new user follows first cannot rot unnoticed (#299, #300).
#
#   ./scripts/check_quickstart.sh        # against the current kubectl context
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
NAMESPACE="${NAMESPACE:-apchi}"
A=http://localhost:8000/api/v1
out="$(mktemp)"
trap 'rm -f "$out"' EXIT
# The quickstart's own cluster, never the current context: kubectl below reaches it the way the
# quickstart tells its user to.
export KUBECONFIG="${QUICKSTART_KUBECONFIG:-$HOME/.kube/apchi-quickstart}"

fail() { printf '\033[31mquickstart check failed: %s\033[0m\n' "$*" >&2; kubectl -n "$NAMESPACE" get pods -o wide >&2 || true; kubectl -n "$NAMESPACE" logs deploy/apchi --tail=100 >&2 || true; exit 1; }

# No sources the first time: what is under test is Apchi and Trino coming up, and a re-run.
SOURCES=none "$ROOT/scripts/quickstart.sh"

# Through the forward the quickstart leaves running, as its user reaches Apchi.
for _ in $(seq 30); do curl -sf "$A/health" >/dev/null && break; sleep 1; done
curl -sf "$A/health" | grep -q '"status":"ok"' || fail "health is not ok"

curl -sf -X POST "$A/catalogs" -H 'content-type: application/json' \
  -d '{"name":"sales","connector":"tpch","properties":{}}' >/dev/null || fail "staging a catalog"
apply=$(curl -sf -X POST "$A/applies" | python3 -c 'import sys,json; print(json.load(sys.stdin)["id"])')
for _ in $(seq 300); do
  stage=$(curl -sf "$A/applies/$apply" | python3 -c 'import sys,json; print(json.load(sys.stdin)["stage"])')
  case "$stage" in succeeded) break;; failed|incident) fail "the Apply ended $stage";; esac
  sleep 1
done
[[ "$stage" == succeeded ]] || fail "the Apply never finished; last stage $stage"

kubectl -n "$NAMESPACE" exec deploy/trino-coordinator -c trino -- \
  trino --execute "SELECT count(*) FROM sales.tiny.nation" 2>/dev/null | grep -q '"25"' \
  || fail "the applied catalog does not answer in Trino"

# Run again, as after changing Apchi: the image is rebuilt under the same tag, so Apchi has to
# be restarted onto it, and the Snapshot it made has to survive that.
SOURCES=none "$ROOT/scripts/quickstart.sh"
after=$(kubectl -n "$NAMESPACE" get deploy/apchi -o jsonpath='{.spec.template.metadata.annotations.kubectl\.kubernetes\.io/restartedAt}')
[[ -n "$after" ]] || fail "a re-run did not restart Apchi onto the image it rebuilt"
for _ in $(seq 30); do curl -sf "$A/health" >/dev/null && break; sleep 1; done
snapshots=$(curl -sf "$A/snapshots" | python3 -c 'import sys,json; print([s["number"] for s in json.load(sys.stdin)["items"]])')
[[ "$snapshots" == "[1]" ]] || fail "the Snapshot did not survive a re-run: $snapshots"

# And once more with two sample sources, one by client certificate and one by password, each
# made a Catalog exactly as the quickstart prints it, applied, and queried for its seeded rows.
SOURCES=postgres,mongo "$ROOT/scripts/quickstart.sh" | tee "$out"
grep -q "Upload this bundle in Apchi's Client Certificates section as quickstart-postgres-client" "$out" \
  || fail "the quickstart did not say how to use PostgreSQL's certificate"
grep -q "Sample data included:" "$out" || fail "the quickstart did not list the sample data"
bundle="$(grep -o '/[^ ]*client-bundle.zip' "$out" | head -1)"
[[ -s "$bundle" ]] || fail "the client bundle it printed is not there: $bundle"
for _ in $(seq 30); do curl -sf "$A/health" >/dev/null && break; sleep 1; done
curl -sf -X POST "$A/certificates" -F name=quickstart-postgres-client -F "archive=@$bundle" \
  >/dev/null || fail "uploading the client bundle"
curl -sf -X POST "$A/catalogs" -H 'content-type: application/json' -d '{
  "name": "qs_postgres", "connector": "postgresql", "certificate": "quickstart-postgres-client",
  "properties": {
    "connection-url": "jdbc:postgresql://quickstart-postgres:5432/apchi?sslmode=require",
    "connection-user": "apchi"}}' >/dev/null || fail "staging the PostgreSQL catalog"
curl -sf -X POST "$A/catalogs" -H 'content-type: application/json' -d '{
  "name": "qs_mongo", "connector": "mongodb", "properties": {
    "mongodb.connection-url": "mongodb://apchi:quickstart@quickstart-mongo:27017/?authSource=admin"}}' \
  >/dev/null || fail "staging the MongoDB catalog"
apply=$(curl -sf -X POST "$A/applies" | python3 -c 'import sys,json; print(json.load(sys.stdin)["id"])')
for _ in $(seq 300); do
  stage=$(curl -sf "$A/applies/$apply" | python3 -c 'import sys,json; print(json.load(sys.stdin)["stage"])')
  case "$stage" in succeeded) break;; failed|incident) fail "the sources' Apply ended $stage";; esac
  sleep 1
done
[[ "$stage" == succeeded ]] || fail "the sources' Apply never finished; last stage $stage"
# A Client Certificate reaches the pods when the kubelet next syncs their Secret, up to a minute
# after the Apply: measured, the catalog answered 20s after the Apply succeeded.
for catalog in qs_postgres qs_mongo; do
  rows=""
  for _ in $(seq 24); do
    rows=$(kubectl -n "$NAMESPACE" exec deploy/trino-coordinator -c trino -- \
      trino --execute "SELECT count(*) FROM $catalog.demo.customers" 2>/dev/null || true)
    [[ "$rows" == '"3"' ]] && break
    sleep 5
  done
  [[ "$rows" == '"3"' ]] || fail "$catalog did not answer with its 3 seeded rows: $rows"
done

state="${XDG_STATE_HOME:-$HOME/.local/state}/apchi-quickstart/apchi-$NAMESPACE"
"$ROOT/scripts/quickstart.sh" --delete
! kubectl get namespace "$NAMESPACE" >/dev/null 2>&1 || fail "--delete left the namespace behind"
[[ ! -e "$state" ]] || fail "--delete left the quickstart's state behind: $state"
! curl -sf "$A/health" >/dev/null 2>&1 || fail "--delete left the forward to Apchi running"
echo "quickstart ok"
