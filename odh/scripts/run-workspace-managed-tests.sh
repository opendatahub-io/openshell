#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# Run the upstream Kubernetes managed-workspace suite on the current gateway.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"
WORKSPACE="${ROOT}/tests/suites/drivers/kubernetes"
MANIFEST="${WORKSPACE}/workspace-managed/Cargo.toml"
PYTHON_BIN="${PYTHON_BIN:-python3}"
REPORT="${1:-}"
if [[ -z "${REPORT}" || $# -ne 1 ]]; then
	echo "Usage: $0 <phase-report.xml>" >&2
	exit 2
fi

results_dir="${OPENSHELL_E2E_RESULTS_DIR:-${ROOT}/results}"
mkdir -p "${results_dir}"
results_dir="$(cd "${results_dir}" && pwd)"
export OPENSHELL_E2E_RESULTS_DIR="${results_dir}"
report_parent="$(cd "$(dirname "${REPORT}")" 2>/dev/null && pwd)" || {
	echo "ERROR: phase report parent directory does not exist" >&2
	exit 2
}
report_name="${REPORT##*/}"
if [[ "${report_parent}" != "${results_dir}" || "${report_name}" != *.xml ]]; then
	echo "ERROR: phase report must be an XML file directly inside ${results_dir}" >&2
	exit 2
fi
report="${results_dir}/${report_name}"

if [[ "${OPENSHELL_E2E_LIST_TESTS:-0}" != 1 ]]; then
	export OPENSHELL_TEST_KUBECONFIG="${OPENSHELL_TEST_KUBECONFIG:-${KUBECONFIG:-}}"
	export OPENSHELL_TEST_KUBE_NAMESPACE="${OPENSHELL_TEST_KUBE_NAMESPACE:-${NAMESPACE:-openshell}}"
	export OPENSHELL_TEST_KUBE_RELEASE="${OPENSHELL_TEST_KUBE_RELEASE:-${RELEASE:-openshell}}"
	export OPENSHELL_TEST_KUBE_IMAGE_PULL_SECRET="${OPENSHELL_TEST_KUBE_IMAGE_PULL_SECRET:-e2e-regcred}"
	if [[ -z "${OPENSHELL_TEST_KUBECONFIG}" || ! -f "${OPENSHELL_TEST_KUBECONFIG}" ]]; then
		echo "ERROR: OPENSHELL_TEST_KUBECONFIG must name the active cluster kubeconfig" >&2
		exit 2
	fi
fi

config_file="$(mktemp)"
trap 'rm -f "${config_file}"' EXIT
"${PYTHON_BIN}" - "${ROOT}/odh/e2e/workspace-managed-nextest.toml" "${config_file}" "${report}" <<'PY'
import json, pathlib, sys
source, destination = map(pathlib.Path, sys.argv[1:3])
report = pathlib.Path(sys.argv[3])
text = source.read_text()
placeholder = '"__WORKSPACE_MANAGED_JUNIT_REPORT__"'
if text.count(placeholder) != 1:
    raise SystemExit("downstream workspace-managed nextest report placeholder must appear once")
destination.write_text(text.replace(placeholder, json.dumps(str(report))))
PY

# `--test` selects a Cargo target and cannot be combined with archive replay.
# Select the archived target through nextest's filterset instead.
nextest_args=(
	--profile e2e-odh-workspace-managed
	--config-file "${config_file}"
	-E 'binary(=kubernetes-workspace-managed) and (test(=managed_creates_namespace_with_labels) or test(=managed_isolates_workspaces_into_separate_namespaces) or test(=managed_supervisor_reads_client_tls_from_its_bootstrap_secret) or test(=managed_rejects_namespace_owned_by_different_gateway) or test(=managed_full_lifecycle_with_multiple_sandboxes))'
)
if [[ -n "${OPENSHELL_E2E_WORKSPACE_MANAGED_NEXTEST_ARCHIVE:-}" ]]; then
	nextest_args+=(
		--archive-file "${OPENSHELL_E2E_WORKSPACE_MANAGED_NEXTEST_ARCHIVE}"
		--workspace-remap "${WORKSPACE}"
	)
else
	nextest_args+=(
		--locked
		--manifest-path "${MANIFEST}"
		--target-dir "${WORKSPACE}/target"
	)
fi

if [[ "${OPENSHELL_E2E_LIST_TESTS:-0}" == 1 ]]; then
	cargo nextest list "${nextest_args[@]}"
	exit
fi
echo ">> Running upstream Kubernetes workspace-managed tests against ${OPENSHELL_TEST_KUBE_NAMESPACE}/${OPENSHELL_TEST_KUBE_RELEASE}"
rm -f "${report}"
cd "${ROOT}"
cargo nextest run --no-tests fail "${nextest_args[@]}"
if [[ ! -f "${report}" ]]; then
	echo "ERROR: cargo-nextest did not write a JUnit report" >&2
	exit 1
fi
printf 'JUnit report: %s\n' "${report}"
