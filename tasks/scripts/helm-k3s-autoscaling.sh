#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cluster="${HELM_K3S_CLUSTER_NAME:-}"
if [[ -z "${cluster}" ]]; then
  branch="$(git -C "${ROOT}" rev-parse --abbrev-ref HEAD)"
  suffix="$(printf '%s' "${branch##*/}" | tr '[:upper:]' '[:lower:]' | tr -cs 'a-z0-9' '-' | sed 's/-*$//')"
  cluster="openshell-dev${suffix:+-${suffix}}"
fi
context="k3d-${cluster}"
kubeconfig="${HELM_K3S_KUBECONFIG:-${KUBECONFIG:-${ROOT}/kubeconfig}}"
kubectl_args=(--kubeconfig "${kubeconfig}" --context "${context}")
helm_args=(--kubeconfig "${kubeconfig}" --kube-context "${context}")

case "${1:-}" in
  install)
    kubectl "${kubectl_args[@]}" wait apiservice/v1beta1.metrics.k8s.io \
      --for=condition=Available --timeout=120s
    helm upgrade --install openshell-prometheus prometheus \
      --repo https://prometheus-community.github.io/helm-charts --version 31.2.0 \
      --namespace observability --create-namespace "${helm_args[@]}" \
      --values "${ROOT}/deploy/helm/dev/prometheus-values.yaml" \
      --wait --timeout 5m
    helm upgrade --install keda keda \
      --repo https://kedacore.github.io/charts --version 2.21.1 \
      --namespace keda --create-namespace "${helm_args[@]}" \
      --wait --timeout 5m
    kubectl "${kubectl_args[@]}" wait --for=condition=Established \
      crd/scaledobjects.keda.sh --timeout=120s
    kubectl "${kubectl_args[@]}" create namespace openshell --dry-run=client -o yaml \
      | kubectl "${kubectl_args[@]}" apply -f -
    kubectl "${kubectl_args[@]}" apply \
      -f "${ROOT}/deploy/kube/manifests/openshell-autoscaling-metrics.yaml"
    ;;
  status)
    helm list "${helm_args[@]}" --all-namespaces --filter '^(keda|openshell-prometheus)$'
    kubectl "${kubectl_args[@]}" get apiservice v1beta1.metrics.k8s.io v1beta1.external.metrics.k8s.io
    kubectl "${kubectl_args[@]}" -n openshell get scaledobjects,hpa
    ;;
  delete)
    # A failed list must not look like an empty cluster: active scalers may
    # still depend on these add-ons. Require a successful safety check.
    if ! scaledobjects="$(kubectl "${kubectl_args[@]}" get scaledobjects --all-namespaces -o name)"; then
      echo "error: could not check ScaledObjects; leaving KEDA and Prometheus installed." >&2
      exit 1
    fi
    if [[ -n "${scaledobjects}" ]]; then
      echo "error: remove ScaledObjects or switch their releases to the hpa provider before removing KEDA." >&2
      exit 1
    fi
    helm uninstall keda --namespace keda "${helm_args[@]}" --ignore-not-found --wait
    helm uninstall openshell-prometheus --namespace observability "${helm_args[@]}" --ignore-not-found --wait
    kubectl "${kubectl_args[@]}" delete \
      -f "${ROOT}/deploy/kube/manifests/openshell-autoscaling-metrics.yaml" --ignore-not-found
    ;;
  *)
    echo "usage: $0 <install|status|delete>" >&2
    exit 2
    ;;
esac
