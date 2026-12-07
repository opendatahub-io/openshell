#!/usr/bin/env bash
# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
#
# Container entrypoint for the Shift-Left ODH e2e image. Discover runtime
# images from the installed RHOAI/ODH operator CSV (unless overridden),
# deploy them, run one test tier, and remove that deployment on every exit.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"
DEPLOY_SCRIPT="${OPENSHELL_E2E_DEPLOY_SCRIPT:-${SCRIPT_DIR}/openshell-deploy-from-quay.sh}"
TEST_SCRIPT="${OPENSHELL_E2E_PHASE_RUNNER:-${ROOT}/e2e/rust/tests/odh/run-odh-test-tier.sh}"
MERGE_SCRIPT="${OPENSHELL_E2E_REPORT_MERGER:-${SCRIPT_DIR}/merge-e2e-odh-reports.py}"
PYTHON_BIN="${PYTHON_BIN:-python3}"
TIER="${1:-smoke}"
results_dir=""
merged_report=""

# Retry transient discovery failures at most three times, with 1s/2s backoff.
# Keep stderr separate so warnings cannot become part of the projected CSV data.
e2e_discovery_oc() {
	if ! command -v oc >/dev/null 2>&1; then
		echo "ERROR: oc is required for e2e image discovery" >&2
		return 1
	fi
	local error_file output error rc attempt=1 delay=1 transient
	error_file="$(mktemp)" || return 1
	while :; do
		if output="$(oc "$@" --request-timeout=30s 2>"${error_file}")"; then
			cat "${error_file}" >&2
			rm -f "${error_file}"
			printf '%s' "${output}"
			return 0
		else
			rc=$?
		fi
		error="$(cat "${error_file}")"
		transient=0
		case "${error}" in
			*Forbidden*|*Unauthorized*) ;;
			*Timeout*|*timeout*|*timed\ out*|*TooManyRequests*|*Too\ Many\ Requests*|*429*|*InternalError*|*ServiceUnavailable*|*connection\ reset*|*connection\ refused*|*EOF*|*temporarily\ unavailable*) transient=1 ;;
		esac
		if [[ "${transient}" == 0 || "${attempt}" -ge 3 ]]; then
			echo "ERROR: oc $* failed (rc=${rc}): ${error}" >&2
			rm -f "${error_file}"
			return "${rc}"
		fi
		echo ">> Transient oc failure; retrying in ${delay}s (${attempt}/3): ${error}" >&2
		if ! sleep "${delay}"; then
			rm -f "${error_file}"
			return 1
		fi
		attempt=$((attempt + 1))
		delay=$((delay * 2))
	done
}

# Resolve unset runtime images from the installed operator CSV. Bash 3.2 is
# supported. Write VARIABLE<TAB>IMAGE lines only after all images validate.
discover_e2e_images() {
	local needed=""
	[[ -n "${GATEWAY_IMAGE:-}" ]]    || needed="${needed} GATEWAY_IMAGE"
	[[ -n "${SANDBOX_IMAGE:-}" ]]    || needed="${needed} SANDBOX_IMAGE"
	[[ -n "${SUPERVISOR_IMAGE:-}" ]] || needed="${needed} SUPERVISOR_IMAGE"

	if [[ -z "${needed}" ]]; then
		echo ">> All runtime images explicitly set; skipping CSV discovery" >&2
		return 0
	fi

	# Check OLM CSV API availability. Distinguish "API absent" from "oc failed".
	local api_output
	api_output="$(e2e_discovery_oc api-resources --api-group=operators.coreos.com -o name)" || return 1
	if ! echo "${api_output}" | grep -qx 'clusterserviceversions.operators.coreos.com'; then
		echo ">> OLM CSV API absent; using explicit images and existing defaults" >&2
		return 0
	fi

	# List CSVs: namespace|name|phase|copiedFrom|reason
	local csv_table csv_ns csv_name csv_phase csv_copied csv_reason product
	csv_table="$(e2e_discovery_oc get clusterserviceversions.operators.coreos.com \
		--all-namespaces \
		-o jsonpath='{range .items[*]}{.metadata.namespace}{"|"}{.metadata.name}{"|"}{.status.phase}{"|"}{.metadata.labels.olm\.copiedFrom}{"|"}{.status.reason}{"\n"}{end}')" || return 1

	local candidate_count=0 any_match=0 selected=""
	while IFS='|' read -r csv_ns csv_name csv_phase csv_copied csv_reason; do
		[[ -n "${csv_name}" ]] || continue
		# Skip OLM copies.
		[[ -z "${csv_copied}" ]] || continue
		[[ "${csv_reason}" != "Copied" ]] || continue
		# Match known operator prefixes.
		case "${csv_name}" in
			rhods-operator.*)          product="RHOAI" ;;
			opendatahub-operator.*)    product="ODH" ;;
			*) continue ;;
		esac
		any_match=1
		# Only accept Succeeded CSVs.
		if [[ "${csv_phase}" == "Succeeded" ]]; then
			candidate_count=$((candidate_count + 1))
			selected="${product}|${csv_ns}|${csv_name}"
		fi
	done <<< "${csv_table}"

	if [[ "${candidate_count}" -eq 0 ]]; then
		if [[ "${any_match}" -eq 1 ]]; then
			echo "ERROR: expected one Succeeded RHOAI/ODH operator CSV, found 0. Set GATEWAY_IMAGE, SANDBOX_IMAGE, and SUPERVISOR_IMAGE to bypass discovery" >&2
			return 1
		fi
		echo ">> No RHOAI or ODH operator CSV installed; using explicit images and existing defaults" >&2
		return 0
	fi

	if [[ "${candidate_count}" -ne 1 ]]; then
		echo "ERROR: expected one Succeeded RHOAI/ODH operator CSV, found ${candidate_count}. Set GATEWAY_IMAGE, SANDBOX_IMAGE, and SUPERVISOR_IMAGE to bypass discovery" >&2
		return 1
	fi

	product="${selected%%|*}"
	local rest="${selected#*|}"
	csv_ns="${rest%%|*}"
	csv_name="${rest#*|}"
	local source="${csv_ns}/${csv_name}"
	echo ">> Detected ${product} operator CSV ${source}" >&2

	# Registry allowlist per product.
	local allowed_prefix
	case "${product}" in
		RHOAI) allowed_prefix="registry.redhat.io/rhoai/" ;;
		ODH)   allowed_prefix="quay.io/opendatahub/" ;;
	esac

	# Fetch env vars and relatedImages in one request, so they describe the same
	# CSV revision. Tag each row with its source to preserve env precedence.
	local image_data
	image_data="$(e2e_discovery_oc get clusterserviceversions.operators.coreos.com "${csv_name}" \
		-n "${csv_ns}" \
		-o jsonpath='{range .spec.install.spec.deployments[*].spec.template.spec.containers[*].env[*]}{"env|"}{.name}{"|"}{.value}{"\n"}{end}{range .spec.relatedImages[*]}{"related|"}{.name}{"|"}{.image}{"\n"}{end}')" || return 1

	local image_var csv_env_name related_name image source_kind wanted_name
	local row_kind row_name row_value resolved=""
	for image_var in ${needed}; do
		case "${image_var}" in
			GATEWAY_IMAGE) related_name="odh_openshell_gateway_image" ;;
			SANDBOX_IMAGE) related_name="odh_openshell_sandbox_image" ;;
			SUPERVISOR_IMAGE) related_name="odh_openshell_supervisor_image" ;;
		esac
		csv_env_name="RELATED_IMAGE_ODH_OPENSHELL_${image_var}"
		image=""
		for source_kind in env related; do
			if [[ "${source_kind}" == env ]]; then
				wanted_name="${csv_env_name}"
			else
				wanted_name="${related_name}"
			fi
			while IFS='|' read -r row_kind row_name row_value; do
				[[ "${row_kind}" == "${source_kind}" && "${row_name}" == "${wanted_name}" && -n "${row_value}" ]] || continue
				if [[ -n "${image}" && "${image}" != "${row_value}" ]]; then
					echo "ERROR: CSV ${source} has conflicting ${csv_env_name}; set ${image_var} explicitly" >&2
					return 1
				fi
				image="${row_value}"
			done <<< "${image_data}"
			[[ -z "${image}" ]] || break
		done

		if [[ -z "${image}" ]]; then
			echo "ERROR: CSV ${source} has missing ${csv_env_name}; set ${image_var} explicitly" >&2
			return 1
		fi
		# Strict reference validation: lowercase alphanumeric, dots, hyphens,
		# underscores, slashes, followed by @sha256:<64 hex>. Rejects
		# commas, equals, whitespace, and uppercase — preventing Helm
		# --set-string injection.
		if [[ ! "${image}" =~ ^[a-z0-9._/-]+@sha256:[0-9a-f]{64}$ ]]; then
			echo "ERROR: CSV ${source} ${csv_env_name} is not a valid sha256-pinned reference; set ${image_var} explicitly" >&2
			return 1
		fi

		# Registry allowlist: fail closed if the image is not from the
		# expected registry for this product.
		if [[ "${image}" != "${allowed_prefix}"* ]]; then
			echo "ERROR: CSV ${source} ${csv_env_name} does not start with ${allowed_prefix}; set ${image_var} explicitly" >&2
			return 1
		fi

		resolved="${resolved}${image_var}"$'\t'"${image}"$'\n'
	done
	printf '%s' "${resolved}"
}

if [[ $# -gt 1 ]]; then
	echo "Usage: $0 [smoke|tier1|tier2|tier3|odh|full]" >&2
	exit 2
fi
case "${TIER}" in
	smoke|tier1|tier2|tier3|odh|full) ;;
	*) echo "ERROR: unknown test tier: ${TIER}" >&2; exit 2 ;;
esac

results_dir="${OPENSHELL_E2E_RESULTS_DIR:-${ROOT}/results}"
mkdir -p "${results_dir}"
results_dir="$(cd "${results_dir}" && pwd)"
export OPENSHELL_E2E_RESULTS_DIR="${results_dir}"
merged_report="${results_dir}/agent-ops_xunit.xml"
rm -f "${merged_report}" "${results_dir}/e2e-odh-${TIER}.html"

cleanup_enabled=0
child_pid=""
deploy_state_dir=""
cleanup() {
	local status=$?
	local cleanup_status=0
	local merge_status=0
	trap - EXIT
	if [[ -n "${merged_report}" && ! -f "${merged_report}" ]]; then
		"${PYTHON_BIN}" "${MERGE_SCRIPT}" "${TIER}" "${results_dir}/e2e-odh.xml" || {
			merge_status=$?
			echo "ERROR: failed to merge ODH JUnit report" >&2
			[[ "${status}" != 0 ]] || status="${merge_status}"
		}
	fi
	if [[ "${cleanup_enabled}" == 1 && -f "${deploy_state_dir}/namespace" ]]; then
		teardown_args=(teardown --yes)
		if [[ ! -f "${deploy_state_dir}/gateway" ]]; then
			teardown_args+=(--keep-local-gateway)
		fi
		"${DEPLOY_SCRIPT}" "${teardown_args[@]}" || cleanup_status=$?
		if [[ "${cleanup_status}" != 0 ]]; then
			echo "ERROR: OpenShell teardown failed (${cleanup_status})" >&2
			[[ "${status}" != 0 ]] || status="${cleanup_status}"
		fi
	fi
	if [[ -n "${deploy_state_dir}" ]]; then
		rm -rf "${deploy_state_dir}"
	fi
	exit "${status}"
}
stop_child() {
	local signal="$1" code="$2"
	trap '' INT TERM
	if [[ -n "${child_pid}" ]]; then
		kill -"${signal}" "${child_pid}" 2>/dev/null || true
		wait "${child_pid}" || true
	fi
	exit "${code}"
}
run_child() {
	local status=0
	"$@" &
	child_pid=$!
	wait "${child_pid}" || status=$?
	child_pid=""
	return "${status}"
}

trap cleanup EXIT
# Bash background jobs inherit SIGINT ignored; use TERM to stop the child.
trap 'stop_child TERM 130' INT
trap 'stop_child TERM 143' TERM

if [[ -z "${KUBECONFIG:-}" ]]; then
	KUBECONFIG="${ROOT}/.kube/config"
	export KUBECONFIG
fi
if [[ ! -f "${KUBECONFIG}" ]]; then
	echo "ERROR: kubeconfig not found at ${KUBECONFIG}" >&2
	exit 1
fi

if [[ "${OPENSHELL_E2E_DEPLOY_GATEWAY:-1}" != 0 ]]; then
	# Resolve once before deploy. Explicit per-image overrides take
	# precedence; stdout contains data, never shell code.
	discovered_images="$(discover_e2e_images)" || {
		echo "ERROR: e2e image discovery failed" >&2
		exit 1
	}
	while IFS=$'\t' read -r image_var image_ref; do
		[[ -n "${image_var}" ]] || continue
		case "${image_var}" in
			GATEWAY_IMAGE|SANDBOX_IMAGE|SUPERVISOR_IMAGE)
				export "${image_var}=${image_ref}"
				echo ">> Discovered ${image_var}=${image_ref}"
				;;
			*) echo "ERROR: unexpected discovered image variable: ${image_var}" >&2; exit 1 ;;
		esac
	done <<< "${discovered_images}"

	deploy_args=(deploy --yes)
	if [[ "${OPENSHELL_E2E_REPLACE_EXISTING:-0}" == 1 ]]; then
		deploy_args+=(--replace-existing)
	fi
	deploy_state_dir="$(mktemp -d)"
	export OPENSHELL_E2E_DEPLOY_STATE_DIR="${deploy_state_dir}"
	cleanup_enabled=1
	run_child "${DEPLOY_SCRIPT}" "${deploy_args[@]}"
	echo ">> Importing example provider profiles"
	run_child "${OPENSHELL_BIN:-openshell}" provider profile import --from "${ROOT}/providers" --global
fi

run_child "${TEST_SCRIPT}" "${TIER}"
