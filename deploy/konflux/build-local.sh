#!/usr/bin/env bash
# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

# Build Konflux images locally using Hermeto prefetched dependencies.
# Replicates the Konflux hermetic build pipeline (--network none).
#
# Prerequisites:
#   - hermeto and rpm (the RPM backend requires a Linux environment)
#   - podman, logged in to registry.redhat.io (`podman login registry.redhat.io`)
#     to pull the rust-builder base image
#
# Usage:
#   ./deploy/konflux/build-local.sh gateway
#   ./deploy/konflux/build-local.sh supervisor
#   ./deploy/konflux/build-local.sh sandbox
#   ./deploy/konflux/build-local.sh openclaw
#   ./deploy/konflux/build-local.sh e2e-odh
#   ./deploy/konflux/build-local.sh all
#
# The openclaw smoke test additionally requires host openssl.
#
# Override architecture (default: host arch via uname -m):
#   PLATFORM=linux/arm64 ./deploy/konflux/build-local.sh supervisor
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
OUTPUT_DIR="${REPO_ROOT}/hermeto-output"

# Detect or override platform
HOST_ARCH=$(uname -m)
case "${HOST_ARCH}" in
    x86_64)  DEFAULT_PLATFORM="linux/amd64" ;;
    aarch64) DEFAULT_PLATFORM="linux/arm64" ;;
    *)       DEFAULT_PLATFORM="linux/${HOST_ARCH}" ;;
esac
PLATFORM="${PLATFORM:-${DEFAULT_PLATFORM}}"

CLEANUP_PATHS=()
RESTORE_FILES=()
CLEANUP_CARGO_CONFIGS=()
CONFIG_BACKUP_DIR="$(mktemp -d)"
cp -p "${REPO_ROOT}/.cargo/config.toml" "${CONFIG_BACKUP_DIR}/root-config.toml"

backup_cargo_config() {
    local config_path="$1" backup_name="$2"
    if [[ -f "${config_path}" ]]; then
        local backup_path="${CONFIG_BACKUP_DIR}/${backup_name}"
        cp -p "${config_path}" "${backup_path}"
        RESTORE_FILES+=("${backup_path}" "${config_path}")
    else
        CLEANUP_CARGO_CONFIGS+=("${config_path}")
    fi
}

cleanup() {
    local original_status=$?
    local cleanup_status=0
    local restore_failed=0
    local i config_path p preserve
    trap - EXIT
    set +e

    for config_path in "${CLEANUP_CARGO_CONFIGS[@]}"; do
        if ! rm -f "${config_path}"; then
            echo "ERROR: failed to remove temporary Cargo config ${config_path}" >&2
            cleanup_status=1
        fi
        rmdir "$(dirname "${config_path}")" 2>/dev/null || true
    done
    for ((i = 0; i < ${#RESTORE_FILES[@]}; i += 2)); do
        if ! mkdir -p "$(dirname "${RESTORE_FILES[i+1]}")"; then
            echo "ERROR: failed to prepare restore path ${RESTORE_FILES[i+1]}" >&2
            cleanup_status=1
            restore_failed=1
            continue
        fi
        if ! cp -p "${RESTORE_FILES[i]}" "${RESTORE_FILES[i+1]}"; then
            echo "ERROR: failed to restore ${RESTORE_FILES[i+1]}" >&2
            cleanup_status=1
            restore_failed=1
        fi
    done
    if ! cp -p "${CONFIG_BACKUP_DIR}/root-config.toml" "${REPO_ROOT}/.cargo/config.toml"; then
        echo "ERROR: failed to restore the root Cargo config" >&2
        cleanup_status=1
        restore_failed=1
    fi
    if ! rm -rf "${REPO_ROOT}/deploy/konflux/cargo-auditable/.cargo"; then
        echo "ERROR: failed to remove the temporary cargo-auditable Cargo config" >&2
        cleanup_status=1
    fi
    for p in "${CLEANUP_PATHS[@]}"; do
        preserve=0
        if (( restore_failed )); then
            for ((i = 0; i < ${#RESTORE_FILES[@]}; i += 2)); do
                if [[ "${RESTORE_FILES[i]}" == "${p}/"* ]]; then
                    preserve=1
                    break
                fi
            done
        fi
        if (( preserve )); then
            echo "WARNING: keeping restore backup directory ${p}" >&2
        elif ! rm -rf "$p"; then
            echo "ERROR: failed to remove temporary path ${p}" >&2
            cleanup_status=1
        fi
    done
    if (( restore_failed )); then
        echo "WARNING: keeping Cargo config backups at ${CONFIG_BACKUP_DIR}" >&2
    elif ! rm -rf "${CONFIG_BACKUP_DIR}"; then
        echo "ERROR: failed to remove Cargo config backup directory ${CONFIG_BACKUP_DIR}" >&2
        cleanup_status=1
    fi

    if (( original_status != 0 )); then
        exit "${original_status}"
    fi
    exit "${cleanup_status}"
}
trap cleanup EXIT

build_image() {
    local component="$1"
    local dockerfile konfig_dir output_dir repos_dir prefetch_input image_name
    image_name="openshell-${component}-konflux"

    prefetch_input=""
    case "$component" in
        gateway)
            dockerfile="deploy/docker/Dockerfile.konflux.gateway"
            konfig_dir="deploy/konflux/gateway"
            ;;
        supervisor)
            dockerfile="deploy/docker/Dockerfile.konflux.supervisor"
            konfig_dir="deploy/konflux/supervisor"
            ;;
        sandbox)
            dockerfile="deploy/docker/Dockerfile.konflux.sandbox"
            konfig_dir="deploy/konflux/sandbox"
            ;;
        cli)
            dockerfile="deploy/docker/Dockerfile.konflux.cli"
            konfig_dir="deploy/konflux/cli"
            ;;
        openclaw)
            dockerfile="deploy/docker/Dockerfile.konflux.openclaw"
            konfig_dir="deploy/konflux/openclaw"
            prefetch_input="[
            {\"path\": \"${konfig_dir}\", \"type\": \"npm\"},
            {\"path\": \"${konfig_dir}\", \"type\": \"rpm\"}
        ]"
            ;;
        e2e-odh)
            image_name="odh-openshell-e2e"
            dockerfile="deploy/docker/Dockerfile.konflux.e2e-odh"
            konfig_dir="deploy/konflux/e2e-odh"
            backup_cargo_config \
                "${REPO_ROOT}/tests/suites/odh/.cargo/config.toml" \
                "odh-config.toml"
            backup_cargo_config \
                "${REPO_ROOT}/tests/suites/conformance/.cargo/config.toml" \
                "conformance-config.toml"
            prefetch_input="[
            {\"path\": \".\", \"type\": \"cargo\"},
            {\"path\": \"tests/suites/odh\", \"type\": \"cargo\"},
            {\"path\": \"tests/suites/conformance\", \"type\": \"cargo\"},
            {\"path\": \"odh\", \"type\": \"pip\", \"requirements_files\": [\"requirements.txt\"], \"binary\": {\"packages\": \":all:\", \"arch\": \"x86_64,aarch64\", \"os\": \"linux\", \"py_version\": 311, \"py_impl\": \"cp\"}},
            {\"path\": \"${konfig_dir}\", \"type\": \"rpm\"},
            {\"path\": \"${konfig_dir}\", \"type\": \"generic\", \"lockfile\": \"generic-fetcher.yaml\"}
        ]"
            ;;
        *)
            echo "Unknown component: $component" >&2
            exit 1
            ;;
    esac

    if [[ -z "${prefetch_input}" ]]; then
        if [[ -f "${REPO_ROOT}/${konfig_dir}/rpms.in.yaml" ]]; then
            prefetch_input="[
            {\"path\": \".\", \"type\": \"cargo\"},
            {\"path\": \"deploy/konflux/cargo-auditable\", \"type\": \"cargo\"},
            {\"path\": \"${konfig_dir}\", \"type\": \"rpm\"}
        ]"
        else
            prefetch_input="[
            {\"path\": \".\", \"type\": \"cargo\"},
            {\"path\": \"deploy/konflux/cargo-auditable\", \"type\": \"cargo\"}
        ]"
        fi
    fi

    output_dir="${OUTPUT_DIR}/${component}"
    repos_dir=$(mktemp -d)
    CLEANUP_PATHS+=("${repos_dir}")

    if [[ -f "${REPO_ROOT}/${konfig_dir}/package-lock.json" ]]; then
        local npm_backup
        npm_backup=$(mktemp -d)
        CLEANUP_PATHS+=("${npm_backup}")
        cp -p "${REPO_ROOT}/${konfig_dir}/package.json" "${npm_backup}/package.json"
        cp -p "${REPO_ROOT}/${konfig_dir}/package-lock.json" "${npm_backup}/package-lock.json"
        RESTORE_FILES+=("${npm_backup}/package.json" "${REPO_ROOT}/${konfig_dir}/package.json")
        RESTORE_FILES+=("${npm_backup}/package-lock.json" "${REPO_ROOT}/${konfig_dir}/package-lock.json")
    fi

    echo "=== Prefetching ${component} dependencies ==="
    rm -rf "${output_dir}"
    hermeto fetch-deps \
        --source "${REPO_ROOT}" \
        --output "${output_dir}" \
        "${prefetch_input}"

    echo "=== Injecting files ==="
    hermeto inject-files "${output_dir}" --for-output-dir /cachi2/output
    hermeto generate-env "${output_dir}" \
        --format env --for-output-dir /cachi2/output \
        --output "${output_dir}/cachi2.env"

    echo "=== Preparing RPM repos ==="
    find "${output_dir}" -name "hermeto.repo" -execdir cp {} cachi2.repo \;
    local rpm_arch
    case "${PLATFORM}" in
        */amd64|*/x86_64) rpm_arch="x86_64" ;;
        */arm64|*/aarch64) rpm_arch="aarch64" ;;
        *)                 rpm_arch=$(uname -m) ;;
    esac
    if [[ -f "${output_dir}/deps/rpm/${rpm_arch}/repos.d/cachi2.repo" ]]; then
        cp "${output_dir}/deps/rpm/${rpm_arch}/repos.d/cachi2.repo" "${repos_dir}/"
    fi
    chmod -R go+rX "${repos_dir}"

    echo "=== Building ${component} (--network none, platform ${PLATFORM}) ==="
    local hermetic_dockerfile
    hermetic_dockerfile=$(mktemp)
    CLEANUP_PATHS+=("${hermetic_dockerfile}")
    cp "${REPO_ROOT}/${dockerfile}" "${hermetic_dockerfile}"
    awk '/^[[:space:]]*RUN / { match($0, /RUN /); $0 = substr($0, 1, RSTART - 1) "RUN . /cachi2/cachi2.env && " sprintf("%c", 92) "\n    " substr($0, RSTART + RLENGTH) } { print }' "${hermetic_dockerfile}" > "${hermetic_dockerfile}.injected"
    mv "${hermetic_dockerfile}.injected" "${hermetic_dockerfile}"

    # Disable subscription-manager so it doesn't inject RHEL repos that fail
    # DNS under --network=none. Same as Konflux Tekton script (unlink rhel secrets).
    local sm_conf
    sm_conf=$(mktemp)
    CLEANUP_PATHS+=("${sm_conf}")
    echo -e "[main]\nenabled=0" > "${sm_conf}"

    # Podman auto-mounts host RHEL subscription secrets into /run/secrets/
    # via /usr/share/containers/mounts.conf. The redhat.repo there adds
    # rhel-* repos that can't resolve under --network=none. Mount an empty
    # directory over /run/secrets to neutralize the injection entirely.
    local empty_secrets
    empty_secrets=$(mktemp -d)
    CLEANUP_PATHS+=("${empty_secrets}")

    podman build \
        -f "${hermetic_dockerfile}" \
        --platform "${PLATFORM}" \
        --volume "$(realpath "${output_dir}"):/cachi2/output:Z" \
        --volume "$(realpath "${output_dir}/cachi2.env"):/cachi2/cachi2.env:Z" \
        --volume "$(realpath "${repos_dir}"):/etc/yum.repos.d:Z" \
        --volume "${sm_conf}:/etc/dnf/plugins/subscription-manager.conf:Z" \
        --volume "${empty_secrets}:/run/secrets:Z" \
        --network none \
        -t "${image_name}" \
        "${REPO_ROOT}"

    echo "=== ${component} built successfully ==="
    # OpenClaw still installs crypto-policies-scripts; smoke-test.sh asserts
    # DEFAULT:PQ. Product runtimes (including sandbox) use ubi-minimal-pqc,
    # which has no update-crypto-policies binary, so read the policy file
    # instead. e2e-odh still has the binary.
    if [[ "${component}" == "gateway" || "${component}" == "supervisor" || "${component}" == "sandbox" || "${component}" == "cli" ]]; then
        test "$(podman run --rm --platform "${PLATFORM}" --user=0 --entrypoint /bin/sh "${image_name}" -c 'cat /etc/crypto-policies/config')" = "DEFAULT:PQ"
    elif [[ "${component}" == "e2e-odh" ]]; then
        test "$(podman run --rm --platform "${PLATFORM}" --user=0 --entrypoint /usr/bin/update-crypto-policies "${image_name}" --show)" = "DEFAULT:PQ"
    fi
    if [[ "${component}" == "openclaw" ]]; then
        PLATFORM="${PLATFORM}" bash "${REPO_ROOT}/deploy/konflux/openclaw/smoke-test.sh" "openshell-${component}-konflux"
    elif [[ "${component}" == "e2e-odh" ]]; then
        podman run --rm --platform "${PLATFORM}" --entrypoint openshell "${image_name}" --version
        podman run --rm --platform "${PLATFORM}" --entrypoint cargo-nextest "${image_name}" \
            nextest list --archive-file /opt/openshell/e2e-odh.tar.zst \
            --workspace-remap /home/odh/openshell-e2e-odh/tests/suites/odh \
            --config-file /home/odh/openshell-e2e-odh/.config/nextest.toml \
            --tool-config-file odh:/home/odh/openshell-e2e-odh/odh/e2e/nextest.toml \
            --profile e2e-odh --message-format json > /dev/null
        podman run --rm --platform "${PLATFORM}" --entrypoint cargo-nextest "${image_name}" \
            nextest list --archive-file /opt/openshell/workspace-managed.tar.zst \
            --workspace-remap /home/odh/openshell-e2e-odh/tests/suites/drivers/kubernetes \
            --config-file /home/odh/openshell-e2e-odh/odh/e2e/workspace-managed-nextest.toml \
            --profile e2e-odh-workspace-managed --message-format json > /dev/null
        local suite_phase suite phase
        for suite_phase in 'conformance tier1/shared' 'connect-ssh-supervision tier1/shared' \
            'conformance tier2/shared' 'conformance tier2/managed'; do
            read -r suite phase <<< "${suite_phase}"
            podman run --rm --platform "${PLATFORM}" \
                -e OPENSHELL_E2E_LIST_TESTS=1 \
                --entrypoint /home/odh/openshell-e2e-odh/odh/scripts/run-upstream-tests.sh \
                "${image_name}" "${suite}" "${phase}" /tmp/odh-list.xml
        done
    else
        podman run --rm --platform "${PLATFORM}" "openshell-${component}-konflux" --help 2>&1 | sed -n 1,3p
    fi
    echo ""
}

if [[ $# -eq 0 ]]; then
    echo "Usage: $0 {gateway|supervisor|sandbox|cli|openclaw|e2e-odh|all}" >&2
    exit 1
fi

target="$1"
if [[ "$target" == "all" ]]; then
    build_image gateway
    build_image supervisor
    build_image sandbox
    build_image cli
    build_image openclaw
else
    build_image "$target"
fi
