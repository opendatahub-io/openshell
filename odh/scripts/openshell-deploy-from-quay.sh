#!/usr/bin/env bash
# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
#
# Deploy OpenShell to the currently logged-in OpenShift cluster using images
# pushed to Quay, or remove a deployment created by this script.
#
# Usage:
#   ./openshell-deploy-from-quay.sh [deploy] [--yes] [--replace-existing]
#   ./openshell-deploy-from-quay.sh teardown [--yes]
#
# The e2e image entrypoint can run `deploy --yes`, run the tests, then call
# `teardown --yes` from an exit trap. A noninteractive deployment refuses to
# replace an existing namespace unless --replace-existing is also supplied.
#
# Prerequisites:
#   - oc logged in to the target OpenShift cluster with cluster-admin access
#   - helm and openshell installed
#   - Images already pushed to
#     quay.io/opendatahub/odh-openshell-{gateway,supervisor,sandbox}
#     as a tag or digest-pinned reference (CSV discovery supplies the latter)
#
# Env overrides:
#   IMAGE_TAG        tag for bare image repositories (otherwise inferred from Git)
#   QUAY_NAMESPACE   quay.io namespace (default: opendatahub)
#   GATEWAY_IMAGE    gateway image reference (bare repository uses IMAGE_TAG)
#   GATEWAY_IMAGE_DIGEST optional gateway digest override
#   SUPERVISOR_IMAGE supervisor image reference (bare repository uses IMAGE_TAG)
#   SUPERVISOR_IMAGE_DIGEST optional supervisor digest override
#   SANDBOX_IMAGE    sandbox image reference (bare repository uses IMAGE_TAG)
#   SANDBOX_IMAGE_DIGEST optional sandbox runtime digest override
#   NAMESPACE        target k8s namespace (default: openshell)
#   RELEASE          Helm release name (default: openshell)
#   ROUTE_HOST       gateway Route hostname (default: openshell.<apps domain>)
#   GATEWAY_NAME     local CLI gateway name (default: openshift)

set -euo pipefail

usage() {
	cat <<'USAGE'
Usage: openshell-deploy-from-quay.sh [deploy|teardown] [--yes] [--replace-existing] [--keep-local-gateway]

  deploy             Deploy OpenShell (default). Prompts before changing the cluster.
  teardown           Remove the Helm release, namespace, and local gateway.
  --yes              Skip the confirmation prompt for automation.
  --replace-existing Permit --yes to replace an existing namespace during deploy.
  --keep-local-gateway Preserve local CLI registration during teardown.
USAGE
}

fail() {
	echo "ERROR: $*" >&2
	exit 1
}

ACTION=deploy
ASSUME_YES=0
REPLACE_EXISTING=0
KEEP_LOCAL_GATEWAY=0

if [[ "${1:-}" == deploy || "${1:-}" == teardown ]]; then
	ACTION="$1"
	shift
fi

while (( $# > 0 )); do
	case "$1" in
		--yes) ASSUME_YES=1 ;;
		--replace-existing) REPLACE_EXISTING=1 ;;
		--keep-local-gateway) KEEP_LOCAL_GATEWAY=1 ;;
		-h|--help) usage; exit 0 ;;
		*) usage >&2; fail "unknown argument: $1" ;;
	esac
	shift
done

if [[ "${ACTION}" == teardown && "${REPLACE_EXISTING}" == 1 ]]; then
	fail "--replace-existing only applies to deploy"
fi
if [[ "${ACTION}" != teardown && "${KEEP_LOCAL_GATEWAY}" == 1 ]]; then
	fail "--keep-local-gateway only applies to teardown"
fi

confirm_action() {
	local response
	if [[ "${ASSUME_YES}" == 1 ]]; then
		return 0
	fi
	read -r -p "$1 [y/N] " response
	[[ "${response}" =~ ^[Yy]$ ]] || { echo "Aborted."; exit 1; }
}

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"
# shellcheck source=e2e/support/gateway-common.sh
source "${REPO_ROOT}/e2e/support/gateway-common.sh"
CHART="${REPO_ROOT}/deploy/helm/openshell"

QUAY_NAMESPACE="${QUAY_NAMESPACE:-opendatahub}"
NAMESPACE="${NAMESPACE:-openshell}"
RELEASE="${RELEASE:-openshell}"
GATEWAY_NAME="${GATEWAY_NAME:-openshift}"
QNS="quay.io/${QUAY_NAMESPACE}"
DEPLOY_LABEL="openshell.nvidia.com/deployed-by"
DEPLOY_LABEL_VALUE="odh-e2e"
if [[ "${RELEASE}" == *openshell* ]]; then
	HELM_FULLNAME="${RELEASE:0:63}"
else
	HELM_FULLNAME="${RELEASE}-openshell"
	HELM_FULLNAME="${HELM_FULLNAME:0:63}"
fi
HELM_FULLNAME="${HELM_FULLNAME%-}"

for tool in oc helm openshell; do
	command -v "${tool}" >/dev/null 2>&1 || fail "${tool} is required"
done
if [[ "${ACTION}" == deploy ]]; then
	command -v base64 >/dev/null 2>&1 || fail "base64 is required"
	[[ -d "${CHART}" ]] || fail "Helm chart not found at ${CHART}"
fi

echo ">> Verifying oc session"
oc whoami >/dev/null

if [[ "${ACTION}" == deploy ]]; then
	if ! oc api-resources --api-group=route.openshift.io 2>/dev/null | grep -q routes; then
		fail "route.openshift.io not found; this does not look like an OpenShift cluster"
	fi
fi

if [[ "${ACTION}" == teardown ]]; then
	teardown_status=0
	namespace_resource="$(oc get namespace "${NAMESPACE}" --ignore-not-found -o name)"
	if [[ -n "${namespace_resource}" ]]; then
		owner="$(oc get namespace "${NAMESPACE}" \
			-o go-template='{{index .metadata.labels "openshell.nvidia.com/deployed-by"}}')"
		if [[ "${owner}" != "${DEPLOY_LABEL_VALUE}" ]]; then
			fail "namespace ${NAMESPACE} was not created by this script; refusing to delete it"
		fi
		confirm_action "Remove OpenShell release '${RELEASE}' and namespace '${NAMESPACE}'?"
		echo ">> Uninstalling Helm release '${RELEASE}'"
		helm uninstall "${RELEASE}" --namespace "${NAMESPACE}" --wait 2>/dev/null || true
		echo ">> Deleting namespace '${NAMESPACE}'"
		oc delete namespace "${NAMESPACE}" --wait || teardown_status=$?
	else
		if [[ "${KEEP_LOCAL_GATEWAY}" != 1 ]]; then
			confirm_action "Remove local gateway '${GATEWAY_NAME}'?"
		fi
		echo ">> Namespace '${NAMESPACE}' is already absent"
	fi
	if [[ "${KEEP_LOCAL_GATEWAY}" != 1 ]]; then
		echo ">> Removing local gateway '${GATEWAY_NAME}'"
		openshell gateway remove "${GATEWAY_NAME}" 2>/dev/null || true
	fi
	if [[ "${teardown_status}" != 0 ]]; then
		fail "namespace ${NAMESPACE} could not be removed"
	fi
	echo ">> Teardown complete"
	exit 0
fi

GATEWAY_IMAGE="${GATEWAY_IMAGE:-${QNS}/odh-openshell-gateway}"
SUPERVISOR_IMAGE="${SUPERVISOR_IMAGE:-${QNS}/odh-openshell-supervisor}"
SANDBOX_IMAGE="${SANDBOX_IMAGE:-${QNS}/odh-openshell-sandbox}"
needs_image_tag=0
for image in "${GATEWAY_IMAGE}" "${SUPERVISOR_IMAGE}" "${SANDBOX_IMAGE}"; do
	if ! e2e_image_reference_is_complete "${image}"; then needs_image_tag=1; fi
done
if [[ "${needs_image_tag}" == 1 && -z "${IMAGE_TAG:-}" ]]; then
	if ! branch="$(git -C "${REPO_ROOT}" symbolic-ref --quiet --short HEAD)"; then
		fail "IMAGE_TAG is required for bare image repositories when the source tree has no Git branch metadata"
	fi
	IMAGE_TAG="${branch//\//-}"
	IMAGE_TAG="${IMAGE_TAG//[^a-zA-Z0-9._-]/}"
	IMAGE_TAG="${IMAGE_TAG:0:128}"
fi

# Helm receives image components through --set-string, so references must not
# carry Helm map separators (',' or '=') that could inject additional values.
validate_image_reference() {
	local name="$1" image="$2" repository tag digest
	repository="$(e2e_image_reference_repository "${image}")"
	[[ "${repository}" =~ ^[a-z0-9][a-z0-9.-]*(:[0-9]+)?(/[a-z0-9][a-z0-9._-]*)+$ ]] ||
		fail "${name} must be a lowercase registry/repository reference without Helm separators"
	# An absent tag is valid (digest-pinned or registry default), but a tag
	# delimiter must carry a tag: an empty one would silently fall back to
	# the cluster's default tag instead of failing the typo.
	local last_component="${image%%@*}"
	last_component="${last_component##*/}"
	if [[ "${last_component}" == *:* ]]; then
		# Extract the tag from the last path component before any digest,
		# not from e2e_image_reference_tag: that helper intentionally
		# returns an empty string for references that carry a digest,
		# which would reject the valid repo:tag@sha256:… form.
		tag="${last_component##*:}"
		[[ "${tag}" =~ ^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$ ]] ||
			fail "${name} must carry a valid image tag without Helm separators"
	fi
	# Likewise, a digest delimiter must carry a valid sha256 digest: an
	# empty digest would silently drop the pin and deploy an unpinned,
	# mutable reference.
	if [[ "${image}" == *@* ]]; then
		digest="$(e2e_image_reference_digest "${image}")"
		[[ "${digest}" =~ ^sha256:[a-f0-9]{64}$ ]] ||
			fail "${name} must carry a valid sha256 digest without Helm separators"
	fi
}

GATEWAY_IMAGE_REF="$(e2e_resolve_image_reference "${GATEWAY_IMAGE}" "${IMAGE_TAG:-}")"
SUPERVISOR_IMAGE_REF="$(e2e_resolve_image_reference "${SUPERVISOR_IMAGE}" "${IMAGE_TAG:-}")"
SANDBOX_IMAGE_REF="$(e2e_resolve_image_reference "${SANDBOX_IMAGE}" "${IMAGE_TAG:-}")"

# Validate the resolved references: an operator-supplied IMAGE_TAG joins the
# reference during resolution, and every component reaches Helm through
# --set-string.
validate_image_reference GATEWAY_IMAGE "${GATEWAY_IMAGE_REF}"
validate_image_reference SUPERVISOR_IMAGE "${SUPERVISOR_IMAGE_REF}"
validate_image_reference SANDBOX_IMAGE "${SANDBOX_IMAGE_REF}"

# Apply an explicit <component>_IMAGE_DIGEST override to a resolved image
# reference. A digest already embedded in the reference must agree with the
# override; silently picking one could deploy a different image than intended.
apply_image_digest() {
	local digest_var="$1" ref_var="$2" digest ref
	digest="${!digest_var:-}"
	ref="${!ref_var}"
	if [[ -z "${digest}" ]]; then
		return 0
	fi
	[[ "${digest}" =~ ^sha256:[a-f0-9]{64}$ ]] ||
		fail "${digest_var} must be a lowercase sha256 digest (sha256:<64 hex digits>)"
	if e2e_image_reference_has_digest "${ref}"; then
		[[ "${ref}" == *"@${digest}" ]] ||
			fail "${digest_var} conflicts with the digest already present in ${ref_var}: ${ref}"
		return 0
	fi
	printf -v "${ref_var}" '%s@%s' "$(e2e_image_reference_repository "${ref}")" "${digest}"
}

apply_image_digest GATEWAY_IMAGE_DIGEST GATEWAY_IMAGE_REF
apply_image_digest SUPERVISOR_IMAGE_DIGEST SUPERVISOR_IMAGE_REF
apply_image_digest SANDBOX_IMAGE_DIGEST SANDBOX_IMAGE_REF

for image_ref in "${GATEWAY_IMAGE_REF}" "${SUPERVISOR_IMAGE_REF}" "${SANDBOX_IMAGE_REF}"; do
	[[ -n "$(e2e_image_reference_registry "${image_ref}")" ]] ||
		fail "image reference must include a registry: ${image_ref}"
done

if [[ -z "${ROUTE_HOST:-}" ]]; then
	APPS="$(oc get ingresses.config/cluster -o jsonpath='{.spec.domain}')"
	ROUTE_HOST="openshell.${APPS}"
fi

echo
echo "====================================================="
echo "  Deploy OpenShell on OpenShift using custom images"
echo "====================================================="
echo "  Cluster:      $(oc whoami --show-server)"
echo "  User:         $(oc whoami)"
echo "  Namespace:    ${NAMESPACE}"
echo "  Helm release: ${RELEASE}"
echo "  Gateway name: ${GATEWAY_NAME}"
echo "  Route host:   ${ROUTE_HOST}"
echo "  Images:"
echo "    - ${GATEWAY_IMAGE_REF}"
echo "    - ${SUPERVISOR_IMAGE_REF}"
echo "    - ${SANDBOX_IMAGE_REF}"
echo "  Actions:"
echo "    1. Replace namespace '${NAMESPACE}' if it exists"
echo "    2. Create namespace"
echo "    3. Deploy Helm release '${RELEASE}' and wait for the gateway"
echo "    4. Register local gateway '${GATEWAY_NAME}'"
echo "====================================================="
echo

namespace_resource="$(oc get namespace "${NAMESPACE}" --ignore-not-found -o name)"
if [[ -n "${namespace_resource}" ]]; then
	owner="$(oc get namespace "${NAMESPACE}" \
		-o go-template='{{index .metadata.labels "openshell.nvidia.com/deployed-by"}}')"
	[[ "${owner}" == "${DEPLOY_LABEL_VALUE}" ]] ||
		fail "namespace ${NAMESPACE} was not created by this script; refusing to replace it"
fi
if [[ -n "${namespace_resource}" ]] &&
	[[ "${ASSUME_YES}" == 1 && "${REPLACE_EXISTING}" != 1 ]]; then
	fail "namespace ${NAMESPACE} already exists; pass --replace-existing to replace it noninteractively"
fi

confirm_action "Proceed with deploy?"

if [[ -n "${namespace_resource}" ]]; then
	echo ">> Uninstalling Helm release '${RELEASE}' (if present)"
	helm uninstall "${RELEASE}" --namespace "${NAMESPACE}" --wait 2>/dev/null || true
	echo ">> Deleting namespace '${NAMESPACE}'"
	oc delete namespace "${NAMESPACE}" --wait
fi

echo ">> Removing local gateway '${GATEWAY_NAME}' (if present)"
openshell gateway remove "${GATEWAY_NAME}" 2>/dev/null || true

echo ">> Creating namespace '${NAMESPACE}'"
# Apply the ownership label in the create request, so a failed label update
# cannot leave behind a namespace that teardown refuses to remove.
if [[ -n "${OPENSHELL_E2E_DEPLOY_STATE_DIR:-}" ]]; then
	: > "${OPENSHELL_E2E_DEPLOY_STATE_DIR}/namespace"
fi
oc create namespace "${NAMESPACE}" --dry-run=client -o yaml |
	oc label --local -f - "${DEPLOY_LABEL}=${DEPLOY_LABEL_VALUE}" -o yaml |
	oc create -f -

echo ">> Deploying OpenShell via Helm"
image_helm_args=()
append_image_helm_args() {
	local component="$1" image_ref="$2" value
	for value in \
		"registry=$(e2e_image_reference_registry "${image_ref}")" \
		"repository=$(e2e_image_reference_repository_path "${image_ref}")" \
		"tag=$(e2e_image_reference_tag "${image_ref}")" \
		"digest=$(e2e_image_reference_digest "${image_ref}")"; do
		image_helm_args+=(--set-string "${component}.image.${value}")
	done
}
append_image_helm_args gateway "${GATEWAY_IMAGE_REF}"
append_image_helm_args supervisor "${SUPERVISOR_IMAGE_REF}"
append_image_helm_args sandboxRuntime "${SANDBOX_IMAGE_REF}"
helm upgrade --install "${RELEASE}" "${CHART}" \
	--namespace "${NAMESPACE}" --create-namespace \
	"${image_helm_args[@]}" \
	--set "sandbox.image.pullPolicy=IfNotPresent" \
	--set "podSecurityContext.fsGroup=null" \
	--set "securityContext.runAsUser=null" \
	--set "openshiftRoute.enabled=true" \
	--set "openshiftRoute.host=${ROUTE_HOST}" \
	--set "pkiInitJob.serverDnsNames[0]=${ROUTE_HOST}" \
	--set "server.auth.allowUnauthenticatedUsers=true"

echo ">> Waiting for gateway rollout"
if ! oc -n "${NAMESPACE}" rollout status "statefulset/${HELM_FULLNAME}" --timeout=300s; then
	oc -n "${NAMESPACE}" get pods
	fail "gateway did not become ready"
fi

# Extract client mTLS materials so the CLI can reach the mandatory-mTLS gateway.
MTLS_DIR="${HOME}/.config/openshell/gateways/${GATEWAY_NAME}/mtls"
echo ">> Writing client mTLS materials to ${MTLS_DIR}"
umask 077
mkdir -p "${MTLS_DIR}"
chmod 0700 "${MTLS_DIR}"
for mtls_file in ca.crt tls.crt tls.key; do
	: > "${MTLS_DIR}/${mtls_file}"
	chmod 0600 "${MTLS_DIR}/${mtls_file}"
done
oc -n "${NAMESPACE}" get secret openshell-client-tls \
	-o jsonpath='{.data.ca\.crt}' | base64 -d > "${MTLS_DIR}/ca.crt"
oc -n "${NAMESPACE}" get secret openshell-client-tls \
	-o jsonpath='{.data.tls\.crt}' | base64 -d > "${MTLS_DIR}/tls.crt"
oc -n "${NAMESPACE}" get secret openshell-client-tls \
	-o jsonpath='{.data.tls\.key}' | base64 -d > "${MTLS_DIR}/tls.key"

echo ">> Registering gateway '${GATEWAY_NAME}' in the local CLI"
if [[ -n "${OPENSHELL_E2E_DEPLOY_STATE_DIR:-}" ]]; then
	: > "${OPENSHELL_E2E_DEPLOY_STATE_DIR}/gateway"
fi
openshell gateway add "https://${ROUTE_HOST}" --local --name "${GATEWAY_NAME}"

echo
echo ">> Done. Verify with:"
echo "     oc -n ${NAMESPACE} get pods,route"
echo "     openshell gateway select ${GATEWAY_NAME}"
echo "     openshell status"
