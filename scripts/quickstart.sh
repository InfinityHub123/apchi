#!/usr/bin/env bash
# Brings up a Trino and an Apchi on a local cluster, from nothing, in one command.
#
#   ./scripts/quickstart.sh
#
# Everything lands in one namespace (default: apchi) and `--delete` removes all of it.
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
#   NAMESPACE, RELEASE, IMAGE  as they say
set -euo pipefail

NAMESPACE="${NAMESPACE:-apchi}"
RELEASE="${RELEASE:-apchi}"
# localhost/ because that is what Podman names a local build whatever it is asked, and the
# chart's image has to be the name the cluster's runtime holds it under.
IMAGE="${IMAGE:-localhost/apchi:dev}"
CLUSTER_NAME="${CLUSTER_NAME:-apchi}"
export KUBECONFIG="${QUICKSTART_KUBECONFIG:-$HOME/.kube/apchi-quickstart}"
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

if [[ "${1:-}" == "--delete" ]]; then
  say "Removing everything"
  helm uninstall "$RELEASE" -n "$NAMESPACE" 2>/dev/null || true
  # Deleting the namespace is what removes the Secrets Apchi writes: no release owns them,
  # so helm uninstall leaves them -- they hold the Cluster's configuration and the only
  # durable copy of its catalogs.
  kubectl delete namespace "$NAMESPACE" --ignore-not-found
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

cat <<EOF

$(printf '\033[1mReady.\033[0m') It runs on the $CLUSTER cluster $CLUSTER_NAME, which kubectl reaches through
its own kubeconfig -- your current context is untouched. Open the API:

  export KUBECONFIG=$KUBECONFIG
  kubectl -n $NAMESPACE port-forward svc/$APCHI 8000:8000

and in another terminal:

  curl -s localhost:8000/api/v1/health
  curl -s -X POST localhost:8000/api/v1/catalogs -H 'content-type: application/json' \\
    -d '{"name":"sales","connector":"tpch","properties":{}}'
  curl -s localhost:8000/api/v1/review

localhost:8000/docs is the whole API. docs/getting-started.md walks one catalog through
review, validation, apply and rollback.

Remove everything:  $0 --delete
and the cluster too: $( [[ "$CLUSTER" == kind ]] && echo "kind delete cluster --name $CLUSTER_NAME" || echo "minikube delete -p $CLUSTER_NAME" )
EOF
