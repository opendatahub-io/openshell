#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# Run mapped upstream cases against the gateway deployed by the tier runner.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
PYTHON_BIN="${PYTHON_BIN:-python3}"
suite="$1"
phase="$2"
report="$(cd "$(dirname "$3")" && pwd)/${3##*/}"

if [[ "${OPENSHELL_BIN:-}" == */* && "${OPENSHELL_BIN}" != /* ]]; then
	export OPENSHELL_BIN="${ROOT}/${OPENSHELL_BIN}"
fi

case "${suite}" in
	conformance)
		workspace="${ROOT}/tests/suites/conformance"
		manifest="${workspace}/Cargo.toml"
		archive="${OPENSHELL_E2E_CONFORMANCE_NEXTEST_ARCHIVE:-}"
		;;
	connect-ssh-supervision)
		workspace="${ROOT}/tests/suites/features"
		manifest="${workspace}/connect-ssh-supervision/Cargo.toml"
		archive="${OPENSHELL_E2E_CONNECT_SSH_SUPERVISION_NEXTEST_ARCHIVE:-}"
		;;
	*) echo "Unknown upstream suite: ${suite}" >&2; exit 2 ;;
esac

selected_tests="$(awk -v section="[${phase}.${suite}]" '
	$0 == section { active = 1; next }
	/^\[/ { active = 0 }
	active && NF { print $1 }
' "${ROOT}/odh/e2e/upstream-tests.txt")"
if [[ -z "${selected_tests}" ]]; then
	echo "Missing upstream selection for ${phase}/${suite}" >&2
	exit 2
fi

list_tests="${OPENSHELL_E2E_LIST_TESTS:-0}"
if [[ "${list_tests}" != 1 && "${suite}" == connect-ssh-supervision && "$(uname -s)" != Linux ]]; then
	reason="SSH supervision tests read /proc and require a Linux test host"
	echo "==> Skipping ${phase}/${suite}: ${reason}"
	"${PYTHON_BIN}" - "${report}" "${suite}" "${reason}" "${selected_tests}" <<'PY'
import sys
import xml.etree.ElementTree as ET

report, suite, reason, selection = sys.argv[1:]
tests = selection.splitlines()
count = str(len(tests))
root = ET.Element("testsuite", name=suite, tests=count, failures="0", errors="0", skipped=count)
for name in tests:
    case = ET.SubElement(root, "testcase", classname=suite, name=name, time="0")
    ET.SubElement(case, "skipped", message=reason)
ET.ElementTree(root).write(report, encoding="utf-8", xml_declaration=True)
PY
	exit
fi

filter=""
separator=""
while IFS= read -r test_name; do
	filter+="${separator}test(=${test_name})"
	separator=" or "
done <<< "${selected_tests}"

config_file="$(mktemp)"
trap 'rm -f "${config_file}"' EXIT
"${PYTHON_BIN}" - "${config_file}" "${report}" <<'CONFIG'
import json
import sys
from pathlib import Path

Path(sys.argv[1]).write_text(
    "[profile.odh-upstream]\nfail-fast = false\n"
    "slow-timeout = { period = '60s', terminate-after = 5 }\n"
    "[profile.odh-upstream.junit]\n"
    f"path = {json.dumps(sys.argv[2])}\n"
)
CONFIG
args=(--profile odh-upstream --config-file "${config_file}" -E "${filter}")
if [[ -n "${archive}" ]]; then
	args+=(--archive-file "${archive}" --workspace-remap "${workspace}")
else
	args+=(--locked --manifest-path "${manifest}")
fi
if [[ "${list_tests}" == 1 ]]; then
	cargo nextest list "${args[@]}"
	exit
fi

# The Tier 1 restart case requests the Python fixture but only uses shell utilities.
if [[ "${phase}/${suite}" == tier1/shared/conformance && -z "${OPENSHELL_TEST_PYTHON_IMAGE:-}" ]]; then
	if [[ -n "${WORKLOAD_IMAGE:-}" ]]; then
		OPENSHELL_TEST_PYTHON_IMAGE="$(
			source "${ROOT}/odh/scripts/image-references.sh"
			digest="${WORKLOAD_IMAGE_DIGEST:-$(odh_image_reference_digest "${WORKLOAD_IMAGE}")}"
			if [[ -n "${digest}" ]]; then
				printf '%s@%s\n' "$(odh_image_reference_repository "${WORKLOAD_IMAGE}")" "${digest}"
			else
				odh_resolve_image_reference "${WORKLOAD_IMAGE}" "${WORKLOAD_IMAGE_TAG:-latest}"
			fi
		)"
	else
		OPENSHELL_TEST_PYTHON_IMAGE="${OPENSHELL_TEST_BASE_IMAGE:-nvcr.io/nvidia/base/ubuntu:24.04}"
	fi
	export OPENSHELL_TEST_PYTHON_IMAGE
fi

rm -f "${report}"
cargo nextest run --no-tests fail "${args[@]}"
if [[ ! -f "${report}" ]]; then
	echo "ERROR: cargo-nextest did not write a JUnit report at ${report}" >&2
	exit 1
fi
