#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0

# ODH deployment image-reference helpers. Keep image resolution in this
# downstream helper so the gate is independent of upstream E2E support code.
set -euo pipefail

export OPENSHELL_TELEMETRY_ENABLED="${OPENSHELL_TELEMETRY_ENABLED:-false}"

odh_image_reference_is_complete() {
	local image=$1
	local last_component="${image##*/}"
	[[ "${image}" == *@* || "${last_component}" == *:* ]]
}

odh_image_reference_has_digest() {
	[[ "$1" == *@* ]]
}

odh_resolve_image_reference() {
	local image=$1
	local tag=$2
	if odh_image_reference_is_complete "${image}"; then
		printf '%s\n' "${image}"
	else
		printf '%s\n' "${image%/}:${tag}"
	fi
}

odh_image_reference_repository() {
	local image=$1
	local repository="${image%%@*}"
	local last_component="${repository##*/}"
	if [[ "${last_component}" == *:* ]]; then
		repository="${repository%:*}"
	fi
	printf '%s\n' "${repository}"
}

odh_image_reference_registry() {
	local repository
	local first_component
	repository="$(odh_image_reference_repository "$1")"
	first_component="${repository%%/*}"
	if [[ "${repository}" == */* ]] \
		&& { [[ "${first_component}" == *.* ]] || [[ "${first_component}" == *:* ]] || [[ "${first_component}" == "localhost" ]]; }; then
		printf '%s\n' "${first_component}"
	fi
}

odh_image_reference_repository_path() {
	local repository
	local registry
	repository="$(odh_image_reference_repository "$1")"
	registry="$(odh_image_reference_registry "$1")"
	if [[ -n "${registry}" ]]; then
		printf '%s\n' "${repository#"${registry}"/}"
	else
		printf '%s\n' "${repository}"
	fi
}

odh_image_reference_tag() {
	local image=$1
	local repository="${image%%@*}"
	local last_component="${repository##*/}"
	if [[ "${image}" == *@* || "${last_component}" != *:* ]]; then
		return 0
	fi
	printf '%s\n' "${last_component##*:}"
}

odh_image_reference_digest() {
	if [[ "$1" == *@* ]]; then
		printf '%s\n' "${1#*@}"
	fi
}
