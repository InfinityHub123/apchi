#!/usr/bin/env bash
# Brings up a Trino and an Apchi on a local cluster, from nothing, in one command.
#
#   ./scripts/quickstart.sh
#
# Everything lands in one namespace (default: apchi) and `--delete` removes all of it.
# Once Apchi and Trino are up it offers sample data sources -- PostgreSQL, MongoDB, Iceberg on
# Polaris or JDBC, Hive, Kafka and Redis, each seeded with a little demo data -- deploys the ones chosen, and forwards Apchi,
# Trino and PostgreSQL to localhost. It creates no catalogs: adding them is the point.
# This is the development path: one replica of everything, no TLS, no authentication,
# and Snapshots on an emptyDir. docs/getting-started.md says what to do next.
#
# Never against the current kubectl context, which may well be a real cluster: on a local
# cluster of its own -- kind, or minikube where kind is not installed -- named apchi and reached
# through a kubeconfig of its own, so neither the current context nor ~/.kube/config changes.
# It creates that cluster the first time and reuses it after. Run it again after changing Apchi
# and it rebuilds the image and restarts Apchi on it, leaving Trino and the Snapshots as they
# are.
#
#   CLUSTER       kind or minikube (default: kind if installed, else minikube)
#   CLUSTER_NAME  the kind cluster or minikube profile (default: apchi)
#   QUICKSTART_KUBECONFIG  where its kubeconfig goes (default: ~/.kube/apchi-quickstart)
#   SOURCES       the data sources, comma-separated, instead of asking (none for none):
#                 postgres, mongo, polaris, iceberg-jdbc, hive, kafka, redis
#   APCHI_LOCAL_PORT, TRINO_LOCAL_PORT, POSTGRES_LOCAL_PORT  the localhost ports
#                 (default: 8000, 8080, 55432)
#   NAMESPACE, RELEASE, IMAGE  as they say
set -euo pipefail

NAMESPACE="${NAMESPACE:-apchi}"
RELEASE="${RELEASE:-apchi}"
# localhost/ because that is what Podman names a local build whatever it is asked, and the
# chart's image has to be the name the cluster's runtime holds it under.
IMAGE="${IMAGE:-localhost/apchi:dev}"
CLUSTER_NAME="${CLUSTER_NAME:-apchi}"
export KUBECONFIG="${QUICKSTART_KUBECONFIG:-$HOME/.kube/apchi-quickstart}"
SEED_IMAGE="localhost/apchi-quickstart-iceberg-seed:dev"
APCHI_LOCAL_PORT="${APCHI_LOCAL_PORT:-8000}"
TRINO_LOCAL_PORT="${TRINO_LOCAL_PORT:-8080}"
POSTGRES_LOCAL_PORT="${POSTGRES_LOCAL_PORT:-55432}"
# Kept across runs, unlike /tmp: PostgreSQL's certificates have to stay the ones its pod and an
# uploaded Client Certificate hold, and the forwards' process ids have to be found to stop them.
STATE_DIR="${XDG_STATE_HOME:-$HOME/.local/state}/apchi-quickstart/${CLUSTER_NAME}-${NAMESPACE}"
POSTGRES_CERT_DIR="$STATE_DIR/postgres-tls"
# What the chart names Apchi's Deployment and Service: the release, or the release with
# "-apchi" after it when the release name does not already say apchi.
[[ "$RELEASE" == *apchi* ]] && APCHI="$RELEASE" || APCHI="$RELEASE-apchi"
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

say() { printf '\n\033[1m==> %s\033[0m\n' "$*"; }
die() { printf '\033[31merror: %s\033[0m\n' "$*" >&2; exit 1; }

for tool in kubectl helm; do
  command -v "$tool" >/dev/null || die "$tool is not installed"
done
if [[ -z "${CLUSTER:-}" ]]; then
  if command -v kind >/dev/null; then CLUSTER=kind
  elif command -v minikube >/dev/null; then CLUSTER=minikube
  else die "install kind or minikube: the quickstart runs on a local cluster of its own"; fi
fi
case "$CLUSTER" in
  kind)
    command -v kind >/dev/null || die "CLUSTER=kind but kind is not installed"
    if command -v docker >/dev/null; then BUILDER=docker
    elif command -v podman >/dev/null; then BUILDER=podman
    else die "kind needs docker or podman"; fi
    # Podman, under its own name or installed as `docker`, has to be named to kind.
    if [[ "$BUILDER" == podman ]] || docker --version 2>/dev/null | grep -qi podman; then
      export KIND_EXPERIMENTAL_PROVIDER="${KIND_EXPERIMENTAL_PROVIDER:-podman}"
    fi ;;
  minikube)
    command -v minikube >/dev/null || die "CLUSTER=minikube but minikube is not installed" ;;
  *) die "CLUSTER is '$CLUSTER': kind or minikube" ;;
esac
mkdir -p "$(dirname "$KUBECONFIG")"

exists() {
  if [[ "$CLUSTER" == kind ]]; then
    kind get clusters 2>/dev/null | grep -qx "$CLUSTER_NAME"
  else
    minikube profile list -o json 2>/dev/null | grep -q "\"Name\":\"$CLUSTER_NAME\""
  fi
}
if [[ "${1:-}" == "--delete" ]] && ! exists; then
  echo "There is no $CLUSTER cluster $CLUSTER_NAME, so nothing to remove."
  exit 0
fi

say "The $CLUSTER cluster $CLUSTER_NAME (kubeconfig $KUBECONFIG)"
if [[ "$CLUSTER" == kind ]]; then
  if exists; then
    kind export kubeconfig --name "$CLUSTER_NAME" --kubeconfig "$KUBECONFIG"
  else
    kind create cluster --name "$CLUSTER_NAME" --kubeconfig "$KUBECONFIG"
  fi
else
  # Writes its context into $KUBECONFIG, the file above, and starts the profile if it is not
  # running. A profile of this name only: whatever other profiles exist are left alone.
  minikube start -p "$CLUSTER_NAME"
fi
kubectl cluster-info >/dev/null 2>&1 || die "the $CLUSTER cluster $CLUSTER_NAME does not answer"

#: Every source the quickstart offers, in the order it offers them, and the ones ticked first.
SOURCE_NAMES=(postgres mongo polaris iceberg-jdbc hive kafka redis)
RECOMMENDED=(postgres mongo polaris)
describe() {
  case "$1" in
    postgres) echo "PostgreSQL: customers and orders, over TLS with a client certificate" ;;
    mongo) echo "MongoDB: a customers collection, by password" ;;
    polaris) echo "Iceberg on Polaris, a REST catalog: a customers table, by OAuth client credential" ;;
    iceberg-jdbc) echo "Iceberg with a JDBC catalog in PostgreSQL: a customers table on S3" ;;
    hive) echo "Hive metastore: a customers table on S3 storage" ;;
    kafka) echo "Kafka: an events topic" ;;
    redis) echo "Redis: event keys, by password" ;;
  esac
}

# The forwards outlive the script, so each one's process id is kept to stop it by later.
stop_forward() {
  local pidfile="$STATE_DIR/$1.pid" pid
  [[ -f "$pidfile" ]] || return 0
  pid="$(cat "$pidfile")"
  # Only if it is still a port-forward: the id may have been reused since.
  if [[ "$(ps -p "$pid" -o args= 2>/dev/null || true)" == *"port-forward svc/"* ]]; then
    kill "$pid" 2>/dev/null || true
  fi
  rm -f "$pidfile"
}
start_forward() {
  local name=$1 service=$2 local_port=$3 target_port=$4 log="$STATE_DIR/$1.log" pid
  stop_forward "$name"
  if command -v setsid >/dev/null; then
    setsid nohup kubectl -n "$NAMESPACE" port-forward "svc/$service" "$local_port:$target_port" \
      >"$log" 2>&1 </dev/null &
  else
    nohup kubectl -n "$NAMESPACE" port-forward "svc/$service" "$local_port:$target_port" \
      >"$log" 2>&1 </dev/null &
  fi
  pid=$!
  echo "$pid" >"$STATE_DIR/$name.pid"
  for _ in $(seq 10); do
    grep -q 'Forwarding from' "$log" && return 0
    kill -0 "$pid" 2>/dev/null || { cat "$log" >&2; die "the $name port-forward stopped"; }
    sleep 1
  done
  cat "$log" >&2
  stop_forward "$name"
  die "the $name port-forward did not start"
}

if [[ "${1:-}" == "--delete" ]]; then
  say "Removing everything"
  for forward in apchi trino postgres; do stop_forward "$forward"; done
  helm uninstall "$RELEASE" -n "$NAMESPACE" 2>/dev/null || true
  # Deleting the namespace is what removes the Secrets Apchi writes: no release owns them,
  # so helm uninstall leaves them -- they hold the Cluster's configuration and the only
  # durable copy of its catalogs.
  kubectl delete namespace "$NAMESPACE" --ignore-not-found
  rm -rf "${STATE_DIR:?}"
  echo "Gone."
  exit 0
fi

# Built into the cluster rather than pulled: neither kind nor minikube can pull from the host's
# daemon, and skipping this is an ImagePullBackOff that looks like a registry problem.
say "Building $IMAGE into the cluster"
if [[ "$CLUSTER" == minikube ]]; then
  minikube -p "$CLUSTER_NAME" image build -t "$IMAGE" "$ROOT"
else
  "$BUILDER" build -t "$IMAGE" "$ROOT"
  # As an archive, which kind loads the same from Docker and from Podman.
  archive="$(mktemp -d)"
  trap 'rm -rf "$archive"' EXIT
  "$BUILDER" save -o "$archive/apchi.tar" "$IMAGE"
  kind load image-archive "$archive/apchi.tar" --name "$CLUSTER_NAME"
fi

say "Namespace $NAMESPACE"
kubectl create namespace "$NAMESPACE" --dry-run=client -o yaml | kubectl apply -f -

# One release: Apchi, its Trino and a MongoDB. Plain HTTP and the name a client sends, so
# there are no certificates to make first; a real install keeps the chart's default, HTTPS,
# and provides its server certificate. The workers drain for seconds rather than the
# production two minutes, twice over, which is what --delete and every worker restart wait.
say "Apchi and Trino"
installed=$(helm status "$RELEASE" -n "$NAMESPACE" >/dev/null 2>&1 && echo yes || true)
helm upgrade --install "$RELEASE" "$ROOT/charts/apchi" \
  --namespace "$NAMESPACE" \
  --set image.repository="${IMAGE%:*}" \
  --set image.tag="${IMAGE##*:}" \
  --set mongodb.deploy=true \
  --set trino.worker.replicas=1 \
  --set trino.https.enabled=false \
  --set trino.worker.gracefulShutdown.gracePeriodSeconds=5 \
  --set trino.worker.terminationGracePeriodSeconds=30 \
  --wait --timeout 10m

# A re-run rebuilt the image under the same tag, which Kubernetes cannot tell from the one
# already running: the pod template is unchanged, so nothing would restart and the old code
# would keep serving. Only Apchi's pod -- Trino and the MongoDB holding the Snapshots stay up.
if [[ -n "$installed" ]]; then
  say "Restarting Apchi on the image just built"
  kubectl -n "$NAMESPACE" rollout restart deploy/"$APCHI"
  kubectl -n "$NAMESPACE" rollout status deploy/"$APCHI" --timeout=5m
fi

# --- Sample data sources ----------------------------------------------------------------------

deployed() {
  kubectl -n "$NAMESPACE" get deployments -l "quickstart.apchi.io/source=$1" -o name 2>/dev/null |
    grep -q .
}

# Asked once Apchi and Trino are up. A source already deployed is offered ticked and stays; the
# recommended ones are ticked on a first run.
choose_sources() {
  local ticked=() name i line number
  for name in "${SOURCE_NAMES[@]}"; do
    if deployed "$name"; then ticked+=("$name"); fi
  done
  ((${#ticked[@]})) || ticked=("${RECOMMENDED[@]}")
  is_ticked() { local t; for t in "${ticked[@]+"${ticked[@]}"}"; do [[ "$t" == "$1" ]] && return 0; done; return 1; }

  if [[ -n "${SOURCES+set}" ]]; then
    if [[ "$SOURCES" == none || -z "$SOURCES" ]]; then CHOSEN=(); else IFS=, read -r -a CHOSEN <<<"$SOURCES"; fi
    return
  fi
  if [[ ! -t 0 || ! -t 1 ]]; then
    # Nobody to ask -- a script, or CI -- so nothing new rather than a guess.
    CHOSEN=()
    for name in "${SOURCE_NAMES[@]}"; do
      if deployed "$name"; then CHOSEN+=("$name"); fi
    done
    echo "No terminal to ask on, so no new data sources. SOURCES=postgres,mongo,polaris adds them."
    return
  fi

  local prompt="Space ticks, Enter confirms. Two or three are plenty for a laptop."
  if command -v whiptail >/dev/null || command -v dialog >/dev/null; then
    local items=() picked
    for name in "${SOURCE_NAMES[@]}"; do
      items+=("$name" "$(describe "$name")" "$(is_ticked "$name" && echo on || echo off)")
    done
    if command -v whiptail >/dev/null; then
      picked=$(whiptail --title "Sample data sources" --separate-output --checklist "$prompt" \
        18 90 ${#SOURCE_NAMES[@]} "${items[@]}" 3>&1 1>&2 2>&3) || picked=""
    else
      picked=$(dialog --stdout --title "Sample data sources" --separate-output --checklist \
        "$prompt" 18 90 ${#SOURCE_NAMES[@]} "${items[@]}") || picked=""
      clear
    fi
    CHOSEN=()
    while IFS= read -r name; do
      if [[ -n "$name" ]]; then CHOSEN+=("$name"); fi
    done <<<"$picked"
    return
  fi

  # No dialog program installed: a numbered list, toggled until Enter.
  while true; do
    printf '\n\033[1mSample data sources\033[0m -- two or three are plenty for a laptop\n'
    for i in "${!SOURCE_NAMES[@]}"; do
      name=${SOURCE_NAMES[$i]}
      printf '  %d) [%s] %s\n' $((i + 1)) "$(is_ticked "$name" && echo x || echo ' ')" "$(describe "$name")"
    done
    read -r -p "Numbers to tick or untick, Enter to confirm: " line
    [[ -z "$line" ]] && break
    for number in ${line//,/ }; do
      if [[ "$number" =~ ^[0-9]+$ ]] && ((number >= 1 && number <= ${#SOURCE_NAMES[@]})); then
        name=${SOURCE_NAMES[$((number - 1))]}
        if is_ticked "$name"; then
          local kept=() t
          for t in "${ticked[@]}"; do
            if [[ "$t" != "$name" ]]; then kept+=("$t"); fi
          done
          ticked=("${kept[@]+"${kept[@]}"}")
        else
          ticked+=("$name")
        fi
      else
        echo "  '$number' is not one of 1-${#SOURCE_NAMES[@]}"
      fi
    done
  done
  CHOSEN=("${ticked[@]+"${ticked[@]}"}")
}

chosen() {
  local c
  for c in "${CHOSEN[@]+"${CHOSEN[@]}"}"; do [[ "$c" == "$1" ]] && return 0; done
  return 1
}

CHOSEN=()
choose_sources
for source in "${CHOSEN[@]+"${CHOSEN[@]}"}"; do
  [[ " ${SOURCE_NAMES[*]} " == *" $source "* ]] || die "'$source' is not a data source: ${SOURCE_NAMES[*]}"
done
# Iceberg's JDBC catalog keeps its metadata in PostgreSQL.
if chosen iceberg-jdbc && ! chosen postgres; then
  echo "Iceberg JDBC keeps its catalog in PostgreSQL, so PostgreSQL is added too."
  CHOSEN+=(postgres)
fi
DEPLOY=("${CHOSEN[@]+"${CHOSEN[@]}"}")
# Polaris, Iceberg JDBC and Hive all keep their data in the same S3 storage.
if chosen polaris || chosen iceberg-jdbc || chosen hive; then DEPLOY+=(storage); fi
mkdir -p "$STATE_DIR"

if chosen postgres; then
  for tool in openssl python3; do
    command -v "$tool" >/dev/null || die "$tool is not installed, and PostgreSQL's certificates need it"
  done
  say "PostgreSQL's certificates"
  # Made once and kept: the server's pod and a Client Certificate uploaded to Apchi hold them.
  certs="${POSTGRES_CERT_DIR:?}"
  mkdir -p "$certs"
  if [[ ! -s "$certs/client-bundle.zip" ]]; then
    openssl req -x509 -newkey rsa:2048 -sha256 -nodes -days 3650 \
      -subj "/CN=Apchi Quickstart Root CA" \
      -addext "basicConstraints=critical,CA:TRUE" \
      -addext "keyUsage=critical,keyCertSign,cRLSign" \
      -keyout "$certs/ca.key" -out "$certs/ca.crt" 2>/dev/null
    openssl req -newkey rsa:2048 -sha256 -nodes -subj "/CN=apchi" \
      -keyout "$certs/client.key" -out "$certs/client.csr" 2>/dev/null
    printf '%s\n' 'extendedKeyUsage=clientAuth' 'keyUsage=digitalSignature' >"$certs/client.ext"
    openssl x509 -req -sha256 -days 825 -in "$certs/client.csr" \
      -CA "$certs/ca.crt" -CAkey "$certs/ca.key" -CAcreateserial \
      -extfile "$certs/client.ext" -out "$certs/client.crt" 2>/dev/null
    openssl req -newkey rsa:2048 -sha256 -nodes -subj "/CN=quickstart-postgres" \
      -keyout "$certs/server.key" -out "$certs/server.csr" 2>/dev/null
    printf '%s\n' \
      'subjectAltName=DNS:quickstart-postgres,DNS:localhost,IP:127.0.0.1' \
      'extendedKeyUsage=serverAuth' 'keyUsage=digitalSignature,keyEncipherment' \
      >"$certs/server.ext"
    openssl x509 -req -sha256 -days 825 -in "$certs/server.csr" \
      -CA "$certs/ca.crt" -CAkey "$certs/ca.key" -CAcreateserial \
      -extfile "$certs/server.ext" -out "$certs/server.crt" 2>/dev/null
    chmod 600 "$certs/client.key" "$certs/server.key"
    # The shape Apchi's Client Certificates upload takes: the certificate and its key, zipped.
    python3 - "$certs" <<'PY'
import sys
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

directory = Path(sys.argv[1])
with ZipFile(directory / "client-bundle.zip", "w", ZIP_DEFLATED) as bundle:
    bundle.write(directory / "client.crt", "client.crt")
    bundle.write(directory / "client.key", "client.key")
PY
    chmod 600 "$certs/client-bundle.zip"
    # The CA's key signed both and is needed for nothing else.
    rm -f "${certs:?}/ca.key" "${certs:?}/client.csr" "${certs:?}/server.csr" \
      "${certs:?}/client.ext" "${certs:?}/server.ext" "${certs:?}/ca.srl"
  fi
  kubectl create secret generic quickstart-postgres-server-tls -n "$NAMESPACE" \
    --from-file=server.crt="$certs/server.crt" \
    --from-file=server.key="$certs/server.key" \
    --from-file=ca.crt="$certs/ca.crt" \
    --dry-run=client -o yaml | kubectl apply -f - >/dev/null
  kubectl create secret generic quickstart-postgres-client-tls -n "$NAMESPACE" \
    --from-file=client.crt="$certs/client.crt" \
    --from-file=client.key="$certs/client.key" \
    --from-file=ca.crt="$certs/ca.crt" \
    --dry-run=client -o yaml | kubectl apply -f - >/dev/null
fi

if chosen polaris || chosen iceberg-jdbc; then
  say "Building the Iceberg seed image into the cluster"
  if [[ "$CLUSTER" == minikube ]]; then
    minikube -p "$CLUSTER_NAME" image build -t "$SEED_IMAGE" "$ROOT/deploy/quickstart/seed"
  else
    "$BUILDER" build -t "$SEED_IMAGE" "$ROOT/deploy/quickstart/seed"
    "$BUILDER" save -o "$archive/seed.tar" "$SEED_IMAGE"
    kind load image-archive "$archive/seed.tar" --name "$CLUSTER_NAME"
  fi
fi

if ((${#DEPLOY[@]})); then
  say "Data sources: ${CHOSEN[*]}"
  selector="quickstart.apchi.io/source in ($(IFS=,; echo "${DEPLOY[*]}"))"
  # A Job cannot be changed once created, so one that has not succeeded -- an earlier run's,
  # stopped or failing -- is replaced. One that succeeded stays, and nothing is seeded twice.
  while IFS=' ' read -r job succeeded; do
    if [[ -n "$job" && "${succeeded:-0}" != 1 ]]; then
      kubectl -n "$NAMESPACE" delete job "$job" --wait=true >/dev/null
    fi
  done < <(kubectl -n "$NAMESPACE" get jobs -l "$selector" \
    -o jsonpath='{range .items[*]}{.metadata.name}{" "}{.status.succeeded}{"\n"}{end}')
  kubectl apply -n "$NAMESPACE" -f "$ROOT/deploy/quickstart/data-sources.yaml" -l "$selector"
  while IFS= read -r deployment; do
    [[ -z "$deployment" ]] || kubectl -n "$NAMESPACE" rollout status "$deployment" --timeout=10m
  done < <(kubectl -n "$NAMESPACE" get deployments -l "$selector" -o name)
  # Each source is seeded by a Job, which retries until its server answers.
  while IFS= read -r job; do
    [[ -z "$job" ]] || kubectl -n "$NAMESPACE" wait --for=condition=complete "$job" --timeout=10m
  done < <(kubectl -n "$NAMESPACE" get jobs -l "$selector" -o name)
fi

say "Forwarding to localhost"
start_forward apchi "$APCHI" "$APCHI_LOCAL_PORT" 8000
start_forward trino trino "$TRINO_LOCAL_PORT" 8080
if chosen postgres; then
  start_forward postgres quickstart-postgres "$POSTGRES_LOCAL_PORT" 5432
else
  stop_forward postgres
fi

cat <<EOF

$(printf '\033[1mReady.\033[0m') Local access:

  Apchi UI:  http://localhost:$APCHI_LOCAL_PORT/
  Apchi API: http://localhost:$APCHI_LOCAL_PORT/docs
  Trino:     http://localhost:$TRINO_LOCAL_PORT/

It runs on the $CLUSTER cluster $CLUSTER_NAME; kubectl reaches it through its own kubeconfig,
and your current context is untouched:

  export KUBECONFIG=$KUBECONFIG
EOF

if ((${#CHOSEN[@]})); then
  cat <<EOF

Quickstart does not create or stage catalogs in Apchi. Selected sources:
  ${CHOSEN[*]}
Configure the catalogs yourself with these connection details. Addresses are as Trino reaches
them inside Kubernetes, unless a localhost address is shown. The exact Catalog properties for
each are in docs/getting-started.md, under "Catalogs for the sample sources".
EOF
fi

if chosen postgres; then
  cat <<EOF

PostgreSQL (client certificate required, no password)
  Trino host: quickstart-postgres:5432    Database: apchi    User: apchi
  JDBC URL:   jdbc:postgresql://quickstart-postgres:5432/apchi?sslmode=require
  Local host: localhost:$POSTGRES_LOCAL_PORT
  Connect locally with:
    PGSSLMODE=verify-full PGSSLROOTCERT=$POSTGRES_CERT_DIR/ca.crt \\
    PGSSLCERT=$POSTGRES_CERT_DIR/client.crt PGSSLKEY=$POSTGRES_CERT_DIR/client.key \\
    psql -h localhost -p $POSTGRES_LOCAL_PORT -U apchi -d apchi

  Upload this bundle in Apchi's Client Certificates section as quickstart-postgres-client:
    $POSTGRES_CERT_DIR/client-bundle.zip
  In your PostgreSQL Catalog, select that client certificate.
EOF
fi

if chosen mongo; then
  cat <<'EOF'

MongoDB (password)
  URI:  mongodb://apchi:quickstart@quickstart-mongo:27017/?authSource=admin
  User: apchi    Password: quickstart    Sample collection: demo.customers
EOF
fi

if chosen polaris; then
  cat <<'EOF'

Iceberg with Polaris (OAuth client credential)
  REST URI:   http://quickstart-polaris:8181/api/catalog
  Warehouse:  quickstart_catalog    Credential: root:s3cr3t    Scope: PRINCIPAL_ROLE:ALL
  Storage:    the shared S3 storage below
EOF
fi

if chosen iceberg-jdbc; then
  cat <<'EOF'

Iceberg with JDBC (the PostgreSQL client certificate above)
  Metadata URL: jdbc:postgresql://quickstart-postgres:5432/apchi?sslmode=require&sslcert=${cert:quickstart-postgres-client}&sslkey=${key:quickstart-postgres-client}
  User:         apchi    Catalog name: quickstart_jdbc
  Warehouse:    s3://warehouse/jdbc, on the shared S3 storage below
EOF
fi

if chosen hive; then
  cat <<'EOF'

Hive metastore (no authentication)
  URI:      thrift://quickstart-hive:9083
  Storage:  the shared S3 storage below
EOF
fi

if chosen polaris || chosen iceberg-jdbc || chosen hive; then
  cat <<'EOF'

Shared S3 storage
  Endpoint:   http://quickstart-rustfs:9000    Bucket: warehouse    Region: us-west-2
  Access key: rustfsadmin                      Secret key: rustfsadmin
  Path-style access, no TLS.
EOF
fi

if chosen kafka; then
  cat <<'EOF'

Kafka (no authentication)
  Bootstrap server: quickstart-kafka:9092    Topic: events
EOF
fi

if chosen redis; then
  cat <<'EOF'

Redis (password)
  Address: quickstart-redis:6379    Password: quickstart    Keys: quickstart:events:*
EOF
fi

if ((${#CHOSEN[@]})); then
  printf '\nSample data included:\n'
  if chosen postgres; then printf '  PostgreSQL demo.customers and demo.orders (3 rows each)\n'; fi
  if chosen mongo; then printf '  MongoDB demo.customers (3 documents)\n'; fi
  if chosen polaris; then printf '  Iceberg with Polaris demo.customers (3 rows)\n'; fi
  if chosen iceberg-jdbc; then printf '  Iceberg with JDBC demo.customers (3 rows)\n'; fi
  if chosen hive; then printf '  Hive demo.customers (3 rows)\n'; fi
  if chosen kafka; then printf '  Kafka events topic (2 messages)\n'; fi
  if chosen redis; then printf '  Redis quickstart:events keys (2 keys)\n'; fi
fi

cat <<EOF

The forwards keep running after this script exits. Their logs and process IDs are in:

  $STATE_DIR

Run it again to add sources or to rebuild Apchi. Set APCHI_LOCAL_PORT, TRINO_LOCAL_PORT or
POSTGRES_LOCAL_PORT to choose different local ports.

Remove everything:   $0 --delete
and the cluster too: $( [[ "$CLUSTER" == kind ]] && echo "kind delete cluster --name $CLUSTER_NAME" || echo "minikube delete -p $CLUSTER_NAME" )
EOF
