#!/usr/bin/env bash
# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
#
# Exercise check-python-e2e-requirements.py: the dev group's pytest plugins
# must be mirrored in odh/requirements.in (names and pins), an allowlisted
# difference in either direction is tolerated, and any drift fails with the
# offending entry.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "${SCRIPT_DIR}/../../.." && pwd)"
CHECK="${SCRIPT_DIR}/../check-python-e2e-requirements.py"

PYTHON_BIN="${PYTHON_BIN:-${ROOT}/.venv/bin/python}"
if [[ ! -x "${PYTHON_BIN}" ]]; then
	PYTHON_BIN="$(command -v python3)"
fi

echo ">> the current repository passes the mirror check"
"${PYTHON_BIN}" "${CHECK}" "${ROOT}"

WORKDIR="$(mktemp -d)"
trap 'rm -rf "${WORKDIR}"' EXIT
mkdir -p "${WORKDIR}/odh"

reset_inputs() {
	cp "${ROOT}/pyproject.toml" "${WORKDIR}/pyproject.toml"
	cp "${ROOT}/odh/requirements.in" "${WORKDIR}/odh/requirements.in"
	cp "${ROOT}/odh/requirements.txt" "${WORKDIR}/odh/requirements.txt"
}

reset_inputs

expect_failure() {
	local label="$1"
	local expected="${2:-}"
	local output
	if output="$("${PYTHON_BIN}" "${CHECK}" "${WORKDIR}" 2>&1)"; then
		echo "FAIL: ${label} passed, expected drift failure" >&2
		return 1
	fi
	if [[ -n "${expected}" && "${output}" != *"${expected}"* ]]; then
		echo "FAIL: ${label} did not report '${expected}'" >&2
		echo "${output}" >&2
		return 1
	fi
	echo "ok: ${label} rejected"
}

sed_in_place() {
	local expression="$1" file="$2" before after
	before="$(cksum < "${file}")"
	if sed --version > /dev/null 2>&1; then
		sed -i "$@"
	else
		sed -i '' "$@"
	fi
	after="$(cksum < "${file}")"
	if [[ "${before}" == "${after}" ]]; then
		echo "FAIL: fixture edit did not change ${file}: ${expression}" >&2
		exit 1
	fi
}

echo ">> equivalent PEP 503 spellings do not create drift"
sed_in_place 's/"pytest>=9.0.3"/"Pytest>=9.0.3"/' "${WORKDIR}/pyproject.toml"
if ! "${PYTHON_BIN}" "${CHECK}" "${WORKDIR}" > /dev/null 2>&1; then
	echo "FAIL: equivalent pytest package spelling was rejected" >&2
	exit 1
fi
echo "ok: equivalent package spelling accepted"
reset_inputs

echo ">> pytest requirements with extras are parsed and mirrored"
sed_in_place 's/pytest>=9.0.3/pytest[extra]>=9.0.3/' "${WORKDIR}/pyproject.toml"
sed_in_place 's/pytest>=9.0.3/pytest[extra]>=9.0.3/' "${WORKDIR}/odh/requirements.in"
if ! "${PYTHON_BIN}" "${CHECK}" "${WORKDIR}" > /dev/null 2>&1; then
	echo "FAIL: mirrored pytest requirement with extras was rejected" >&2
	exit 1
fi
echo "ok: pytest requirement with extras accepted"
reset_inputs

echo ">> inline comments in requirements files are accepted"
sed_in_place 's/^pytest>=9.0.3$/pytest>=9.0.3  # core runner/' "${WORKDIR}/odh/requirements.in"
if ! "${PYTHON_BIN}" "${CHECK}" "${WORKDIR}" > /dev/null 2>&1; then
	echo "FAIL: inline requirement comment was rejected" >&2
	exit 1
fi
echo "ok: inline requirement comment accepted"
reset_inputs

echo ">> marker-split universal-lock pins are accepted"
printf 'pytest==9.2.0 ; python_version < "3.12"\n' >> "${WORKDIR}/odh/requirements.txt"
if ! "${PYTHON_BIN}" "${CHECK}" "${WORKDIR}" > /dev/null 2>&1; then
	echo "FAIL: marker-split compiled requirement was rejected" >&2
	exit 1
fi
echo "ok: marker-split compiled requirement accepted"
reset_inputs

echo ">> invalid pytest requirement syntax cannot be ignored"
sed_in_place 's/pytest>=9.0.3/pytest[extra>=9.0.3/' "${WORKDIR}/pyproject.toml"
expect_failure "invalid pytest requirement" "invalid pytest requirement"
reset_inputs

echo ">> a dev-group plugin missing from the image is drift"
awk '
	/^    "pytest>=9.0.3",$/ {
		print
		print "    \"pytest-fixturecheck>=1.0\","
		next
	}
	{ print }
' "${WORKDIR}/pyproject.toml" > "${WORKDIR}/pyproject.toml.tmp"
mv "${WORKDIR}/pyproject.toml.tmp" "${WORKDIR}/pyproject.toml"
expect_failure "unmirrored new dev plugin"
reset_inputs

echo ">> requirements.txt must include each image pytest plugin"
awk '
	/^    "pytest>=9.0.3",$/ {
		print
		print "    \"pytest-fixturecheck>=1.0\","
		next
	}
	{ print }
' "${WORKDIR}/pyproject.toml" > "${WORKDIR}/pyproject.toml.tmp"
mv "${WORKDIR}/pyproject.toml.tmp" "${WORKDIR}/pyproject.toml"
printf 'pytest-fixturecheck>=1.0\n' >> "${WORKDIR}/odh/requirements.in"
expect_failure "stale compiled image requirements" "compiled odh/requirements.txt"
reset_inputs

echo ">> a compiled-only pytest plugin is stale drift"
printf 'pytest-stale-plugin==1.0\n' >> "${WORKDIR}/odh/requirements.txt"
expect_failure "compiled-only pytest plugin" "compiled odh/requirements.txt"
reset_inputs

echo ">> requirements.txt must satisfy each image pytest plugin pin"
sed_in_place 's/pytest>=9.0.3/pytest>=99.0/' "${WORKDIR}/pyproject.toml"
sed_in_place 's/pytest>=9.0.3/pytest>=99.0/' "${WORKDIR}/odh/requirements.in"
expect_failure "stale compiled pytest version" "does not satisfy odh/requirements.in"
reset_inputs

echo ">> requirements.txt must satisfy each allowlisted image-only plugin pin"
sed_in_place 's/pytest-xdist>=3.0/pytest-xdist>=99.0/' "${WORKDIR}/odh/requirements.in"
expect_failure "stale compiled pytest-xdist version" "does not satisfy odh/requirements.in"
reset_inputs

echo ">> a pin that differs between the two files is drift"
sed_in_place 's/^pytest>=.*$/pytest>=1.0/' "${WORKDIR}/odh/requirements.in"
expect_failure "diverged pytest pin"
reset_inputs

echo ">> an image plugin absent from the dev group is drift"
# Also pin it in the compiled lock so the failure can only come from the
# dev-group membership rule, not from a missing compiled entry.
printf 'pytest-subprocess>=1.0\n' >> "${WORKDIR}/odh/requirements.in"
printf 'pytest-subprocess==1.0\n' >> "${WORKDIR}/odh/requirements.txt"
expect_failure "image-only plugin" "not in the dev group"
reset_inputs

echo ">> the runner-required pytest-xdist cannot be dropped entirely"
sed_in_place '/^pytest-xdist>=3.0$/d' "${WORKDIR}/odh/requirements.in"
# Delete the pinned entry: its header line plus the indented hash and
# comment continuations that follow it.
awk '
	/^pytest-xdist==/ { skip = 1; next }
	skip && /^[[:alnum:]]/ { skip = 0 }
	!skip
' "${WORKDIR}/odh/requirements.txt" > "${WORKDIR}/odh/requirements.txt.tmp"
mv "${WORKDIR}/odh/requirements.txt.tmp" "${WORKDIR}/odh/requirements.txt"
if grep -q '^pytest-xdist==' "${WORKDIR}/odh/requirements.txt"; then
	echo "FAIL: fixture did not remove the pytest-xdist pin" >&2
	exit 1
fi
expect_failure "dropped runner-required plugin" "required by the Python e2e runner"
reset_inputs

echo ">> an x86-only compiled pin fails the aarch64 image"
# The requirements.in entry stays unconditional; only the compiled pin is
# gated, so the per-arch compiled-pin rule must fire on the aarch64 image.
sed_in_place 's/^pytest-xdist==\([0-9.]*\) \\/pytest-xdist==\1 ; platform_machine == "x86_64" \\/' \
	"${WORKDIR}/odh/requirements.txt"
expect_failure "x86-only compiled pin" "on the aarch64 e2e image"
reset_inputs

echo ">> an arch-gated pin cannot drop a runner-required plugin on one image"
sed_in_place 's/^pytest-xdist>=3.0$/pytest-xdist>=3.0 ; platform_machine == "x86_64"/' \
	"${WORKDIR}/odh/requirements.in"
sed_in_place 's/^pytest-xdist==\([0-9.]*\) \\/pytest-xdist==\1 ; platform_machine == "x86_64" \\/' \
	"${WORKDIR}/odh/requirements.txt"
expect_failure "arch-gated runner-required plugin" "aarch64"
reset_inputs

echo ">> the allowlisted exclusion is tolerated"
# pytest-asyncio and pytest-xdist sit in odh/requirements.in without being in
# the tooling-only dev group; the baseline pass above covers that direction.
# This fixture covers the other one: a dev-group pytest-cov absent from the
# image is allowlisted.
awk '
	/^    "pytest>=9.0.3",$/ {
		print
		print "    \"pytest-cov>=4.0\","
		next
	}
	{ print }
' "${WORKDIR}/pyproject.toml" > "${WORKDIR}/pyproject.toml.tmp"
mv "${WORKDIR}/pyproject.toml.tmp" "${WORKDIR}/pyproject.toml"
if ! "${PYTHON_BIN}" "${CHECK}" "${WORKDIR}" > /dev/null 2>&1; then
	echo "FAIL: allowlisted pytest-cov exclusion was rejected" >&2
	exit 1
fi
echo "ok: allowlisted exclusion tolerated"

echo "requirements mirror checks passed"
