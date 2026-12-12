#!/bin/bash
# Argo CD's generate command for a Trino cluster's Application, in the Vault Plugin's sidecar
# and a checkout of the configuration repository. It renders the official Trino chart with the
# platform's values and then this configuration's, renders what goes beside it, and lets the
# Vault Plugin fill in every secret.
#
# From the Application's plugin env:
#   CHART_VERSION     the official chart's version, such as 1.45.0
#   CHART_REPOSITORY  where to fetch it; https://trinodb.github.io/charts by default
#   HELM_VALUES       the platform's values for this cluster
#   DELIVERY_VALUES   this package's values: Gateway, drain timeout, Job image...
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

# -L: the package may be mounted from a ConfigMap, whose files are symlinks.
cp -rL "$here/chart" "$work/chart"
mkdir -p "$work/chart/config"
for directory in catalogs server access-control resource-groups certificate-mapping certificates raw; do
  if [ -d "$directory" ]; then cp -r "$directory" "$work/chart/config/"; fi
done
printf '%s\n' "${ARGOCD_ENV_HELM_VALUES:-}" > "$work/platform.yaml"
printf '%s\n' "${ARGOCD_ENV_DELIVERY_VALUES:-}" > "$work/delivery.yaml"

release=$ARGOCD_APP_NAME
namespace=$ARGOCD_APP_NAMESPACE
helm template "$release" "$work/chart" -n "$namespace" -f "$work/delivery.yaml" \
  --set mode=values > "$work/apchi.yaml"
{
  helm template "$release" trino -n "$namespace" \
    --repo "${ARGOCD_ENV_CHART_REPOSITORY:-https://trinodb.github.io/charts}" \
    --version "$ARGOCD_ENV_CHART_VERSION" \
    -f "$work/platform.yaml" -f "$work/apchi.yaml"
  echo ---
  helm template "$release" "$work/chart" -n "$namespace" -f "$work/delivery.yaml" \
    --set revision="$ARGOCD_APP_REVISION"
} | argocd-vault-plugin generate -
