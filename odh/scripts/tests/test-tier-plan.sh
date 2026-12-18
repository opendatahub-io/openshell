#!/usr/bin/env bash
# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
#
# Exercise tier-plan runner support: the Python and upstream managed suites are
# plan data, a phase may run several runners, reports are phase-scoped, unknown
# runners are rejected, and Python-only phases need no nextest test selection.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "${SCRIPT_DIR}/../../.." && pwd)"
PLAN_RESOLVER="${ROOT}/odh/e2e/tier_plan.py"
TIERS_FILE="${ROOT}/odh/e2e/tiers.toml"

PYTHON_BIN="${PYTHON_BIN:-$(command -v python3)}"

plan_json() {
	"${PYTHON_BIN}" "${PLAN_RESOLVER}" "$1" "${TIERS_FILE}"
}

expect_error() {
	local label="$1" tier="$2"
	if plan_json "${tier}" > /dev/null 2>&1; then
		echo "FAIL: ${label} resolved, expected a validation error" >&2
		return 1
	fi
	echo "ok: ${label} rejected"
}

echo ">> the python tier resolves from plan data with the python runner only"
python_plan="$(plan_json python)"
python_phases="$(printf '%s' "${python_plan}" | "${PYTHON_BIN}" -c '
import json, sys
plan = json.load(sys.stdin)
phases = plan["phases"]
assert len(phases) == 1, "expected 1 phase, got %d" % len(phases)
phase = phases[0]
assert phase["mode"] == "shared", phase["mode"]
assert phase["runners"] == ["python"], phase["runners"]
print("ok")
')"
printf '%s\n' "${python_phases}"

echo ">> tier2's shared phase runs nextest and the python ride-along as data"
tier2_plan="$(plan_json tier2)"
printf '%s' "${tier2_plan}" | "${PYTHON_BIN}" -c '
import json, sys
plan = json.load(sys.stdin)
shared = next(p for p in plan["phases"] if p["name"] == "shared")
assert shared["runners"] == ["nextest", "conformance", "python"], shared["runners"]
managed = next(p for p in plan["phases"] if p["name"] == "managed")
assert managed["runners"] == ["nextest", "workspace-managed", "conformance"], managed["runners"]
assert managed["mode"] == "managed", managed["mode"]
print("ok")
'

echo ">> tiers without a runners key default to nextest only"
printf '%s' "$(plan_json smoke)" | "${PYTHON_BIN}" -c '
import json, sys
plan = json.load(sys.stdin)
assert all(p["runners"] == ["nextest"] for p in plan["phases"])
print("ok")
'

echo ">> every declared tier still resolves"
while IFS= read -r tier; do
	plan_json "${tier}" > /dev/null || {
		echo "FAIL: tier ${tier} stopped resolving" >&2
		exit 1
	}
done < <("${PYTHON_BIN}" -c '
import sys, tomllib
with open(sys.argv[1], "rb") as stream:
    raw = tomllib.load(stream)
for key in raw:
    if key != "modes":
        print(key)
' "${TIERS_FILE}")
echo "ok: all tiers resolve"

echo ">> only the four quality-gate tiers and standalone python lane are available"
"${PYTHON_BIN}" -c '
import sys, tomllib
with open(sys.argv[1], "rb") as stream:
    raw = tomllib.load(stream)
tiers = set(raw) - {"modes"}
assert tiers == {"smoke", "tier1", "tier2", "tier3", "python"}, tiers
' "${TIERS_FILE}"
expect_error "removed ODH-wide tier" odh
expect_error "removed full tier" full

echo ">> every tier selects tests from the standalone ODH suite"
"${PYTHON_BIN}" - "${ROOT}" <<'PY'
import importlib.util
import re
import sys
import tomllib
from pathlib import Path

root = Path(sys.argv[1])
suite = root / "tests/suites/odh"
manifest = tomllib.loads((suite / "Cargo.toml").read_text())
targets = {target["name"]: target for target in manifest.get("test", [])}
assert set(targets) == {"odh"}, set(targets)
assert "required-features" not in targets["odh"], targets["odh"]

# Keep this check static so the Python-only gate can validate that tier
# selectors still match real tests without building the Rust suite.
tests = set()
test_attribute = re.compile(r"^\s*#\[(?:testkit|tokio)::test\]\s*$")
test_function = re.compile(r"^\s*(?:async\s+)?fn\s+([A-Za-z_][A-Za-z0-9_]*)\b")

# The upstream suite is selected as a package from the managed phase, not
# copied into the downstream ODH workspace.
workspace_manifest = root / "tests/suites/drivers/kubernetes/workspace-managed/Cargo.toml"
workspace_package = tomllib.loads(workspace_manifest.read_text())
workspace_targets = {target["name"]: target for target in workspace_package.get("test", [])}
assert "kubernetes-workspace-managed" in workspace_targets, workspace_targets
workspace_source = (
    workspace_manifest.parent / workspace_targets["kubernetes-workspace-managed"]["path"]
)
workspace_tests = set()
pending_test = False
for line in workspace_source.read_text().splitlines():
    if line.strip() == "#[testkit::test]":
        pending_test = True
        continue
    if pending_test:
        function = test_function.match(line)
        if function:
            workspace_tests.add(function.group(1))
            pending_test = False
        elif line.strip() and not line.lstrip().startswith(("#", "///", "//")):
            pending_test = False
assert "managed_creates_namespace_with_labels" in workspace_tests, workspace_tests

for source in suite.rglob("*.rs"):
    if "target" in source.relative_to(suite).parts:
        continue
    relative = source.relative_to(suite)
    modules = list(relative.parts[:-1])
    if source.name != "mod.rs":
        modules.append(source.stem)
    pending_test = False
    for line in source.read_text().splitlines():
        if test_attribute.match(line):
            pending_test = True
            continue
        if not pending_test:
            continue
        function = test_function.match(line)
        if function:
            tests.add("::".join([*modules, function.group(1)]))
            pending_test = False
        elif line.strip() and not line.lstrip().startswith(("#", "///", "//")):
            pending_test = False

assert tests, "no Rust tests found in the standalone ODH suite"
spec = importlib.util.spec_from_file_location(
    "tier_plan", root / "odh/e2e/tier_plan.py"
)
resolver = importlib.util.module_from_spec(spec)
spec.loader.exec_module(resolver)
raw = tomllib.loads((root / "odh/e2e/tiers.toml").read_text())
for tier in raw.keys() - {"modes"}:
    for phase in resolver.load_plan(tier)["phases"]:
        if "nextest" not in phase["runners"]:
            continue
        filterset = resolver.nextest_filter(phase)
        assert "binary(=" not in filterset, f"{tier}/{phase['name']} selects a legacy binary"
        assert "test(/^" in filterset, f"{tier}/{phase['name']} has no standalone test filter"
        prefixes = []
        if phase["odh_filter"]:
            prefixes.append(phase["odh_filter"])
            assert any(name.startswith(phase["odh_filter"]) for name in tests), (
                f"{tier}/{phase['name']} ODH filter matches no tests: {phase['odh_filter']}"
            )
        provenance = "smoke::image_provenance::"
        if phase["include_image_provenance"] and not (
            phase["odh_filter"] and provenance.startswith(phase["odh_filter"])
        ):
            prefixes.append(provenance)
            assert any(name.startswith(provenance) for name in tests), (
                f"{tier}/{phase['name']} requests image provenance but the suite has no such test"
            )
        exclusions = phase.get("excluded_odh_filters", [])
        for excluded in exclusions:
            assert any(name.startswith(excluded) for name in tests), (
                f"{tier}/{phase['name']} exclusion matches no tests: {excluded}"
            )
        selected = {
            name for name in tests
            if any(name.startswith(prefix) for prefix in prefixes)
            and not any(name.startswith(excluded) for excluded in exclusions)
        }
        assert selected, f"{tier}/{phase['name']} selects no tests from the standalone suite"
print("ok: every Rust phase selects real tests from the ungated standalone ODH target")

selection_file = root / "odh/e2e/upstream-tests.txt"
sections = {}
for line in selection_file.read_text().splitlines():
    if line.startswith("["):
        section = line[1:-1]
        assert section not in sections, section
        sections[section] = set()
    elif line:
        assert line not in sections[section], line
        sections[section].add(line)

planned = {
    f"{tier}/{phase['name']}.{runner}"
    for tier in raw.keys() - {"modes"}
    for phase in resolver.load_plan(tier)["phases"]
    for runner in phase["runners"]
    if runner in {"conformance", "connect-ssh-supervision"}
}
assert set(sections) == planned, (set(sections), planned)
assert {section: len(names) for section, names in sections.items()} == {
    "tier1/shared.conformance": 17,
    "tier1/shared.connect-ssh-supervision": 2,
    "tier2/shared.conformance": 2,
    "tier2/managed.conformance": 1,
}
for section, names in sections.items():
    for name in names:
        if section.endswith(".conformance"):
            module, function = name.split("::")
            source = root / f"tests/suites/conformance/src/{module}.rs"
        else:
            function = name
            source = root / (
                "tests/suites/features/connect-ssh-supervision/tests/connect_ssh_supervision.rs"
            )
        assert re.search(rf"#\[testkit::test\]\s+async fn {function}\(", source.read_text()), (
            section, name
        )
print("ok: upstream selectors match testkit registrations")
PY

echo ">> upstream archives use the prefetched Cargo dependencies"
"${PYTHON_BIN}" - "${ROOT}" <<'PY'
import json
import sys
import tomllib
from pathlib import Path

root = Path(sys.argv[1])
dockerfile = (root / "deploy/docker/Dockerfile.konflux.e2e-odh").read_text()
build_local = (root / "deploy/konflux/build-local.sh").read_text()
runner = (root / "odh/scripts/run-workspace-managed-tests.sh").read_text()
config = tomllib.loads((root / "odh/e2e/workspace-managed-nextest.toml").read_text())
profile = config["profile"]["e2e-odh-workspace-managed"]
assert profile["junit"]["path"] == "__WORKSPACE_MANAGED_JUNIT_REPORT__", profile
assert "e2e-kubernetes.xml" not in runner, "runner depends on the legacy upstream JUnit path"
for required in (
    "cargo nextest archive",
    "-p workspace-managed",
    "COPY tests/suites/drivers/kubernetes/ tests/suites/drivers/kubernetes/",
    "COPY tests/support/ tests/support/",
    "--archive-file /opt/openshell/workspace-managed.tar.zst",
    "COPY --from=builder /opt/openshell/workspace-managed.tar.zst /opt/openshell/workspace-managed.tar.zst",
    "OPENSHELL_E2E_WORKSPACE_MANAGED_NEXTEST_ARCHIVE=/opt/openshell/workspace-managed.tar.zst",
    "tests/suites/drivers/kubernetes/Cargo.toml",
    "tests/suites/drivers/kubernetes/Cargo.lock",
    "tests/suites/drivers/kubernetes/workspace-managed/",
    "tests/suites/drivers/kubernetes/workspace-managed/.cargo/config.toml",
    'directory = "/opt/openshell/cargo-vendor"',
    "(cd tests/suites/odh && cargo nextest archive",
    "(cd tests/suites/drivers/kubernetes/workspace-managed && \\",
    "(cd tests/suites/features && cargo nextest archive --config ../conformance/.cargo/config.toml "
    "--locked -p connect-ssh-supervision",
):
    assert required in dockerfile, f"Dockerfile missing {required!r}"
assert "--archive-file /opt/openshell/workspace-managed.tar.zst" in build_local
assert "workspace-managed-nextest.toml" in build_local
prefetch_paths = {".", "tests/suites/odh", "tests/suites/conformance"}
for path in (root / ".tekton").glob("odh-openshell-e2e-*.yaml"):
    prefetch = path.read_text().split("- name: prefetch-input", 1)[1].split("[", 1)[1]
    inputs, _ = json.JSONDecoder().raw_decode("[" + prefetch)
    cargo_paths = {entry["path"] for entry in inputs if entry["type"] == "cargo"}
    assert cargo_paths == prefetch_paths, f"unexpected Cargo prefetch inputs in {path}: {cargo_paths}"
for path in prefetch_paths:
    assert rf'{{\"path\": \"{path}\", \"type\": \"cargo\"}}' in build_local
assert r'{\"path\": \"tests/suites/features\", \"type\": \"cargo\"}' not in build_local
assert r'{\"path\": \"tests/suites/drivers/kubernetes\", \"type\": \"cargo\"}' not in build_local
workflow = (root / ".github/workflows/odh-python-gates.yml").read_text()
for required in (
    '"tests/suites/drivers/kubernetes/**"',
    '"deploy/docker/Dockerfile.konflux.e2e-odh"',
    '"deploy/konflux/build-local.sh"',
    '".tekton/odh-openshell-e2e-*.yaml"',
):
    assert required in workflow, f"ODH gate workflow filter missing {required!r}"

for required in (
    "tests/suites/odh/.cargo/config.toml",
    "CLEANUP_CARGO_CONFIGS=()",
    "backup_cargo_config",
    "trap - EXIT",
    "set +e",
    'if ! cp -p "${RESTORE_FILES[i]}" "${RESTORE_FILES[i+1]}"; then',
    'if ! cp -p "${CONFIG_BACKUP_DIR}/root-config.toml" "${REPO_ROOT}/.cargo/config.toml"; then',
    "restore_failed=1",
    'keeping Cargo config backups at ${CONFIG_BACKUP_DIR}',
):
    assert required in build_local, f"local build config handling missing {required!r}"
assert '"kubernetes-config.toml"' not in build_local, (
    "local helper must not back up the Kubernetes workspace Cargo config; it is not a Hermeto input"
)
for required in (
    "-E 'binary(=kubernetes-workspace-managed) and (test(=managed_creates_namespace_with_labels) or test(=managed_isolates_workspaces_into_separate_namespaces) or test(=managed_supervisor_reads_client_tls_from_its_bootstrap_secret) or test(=managed_rejects_namespace_owned_by_different_gateway) or test(=managed_full_lifecycle_with_multiple_sandboxes))'",
):
    assert required in runner, f"managed-workspace runner missing {required!r}"
assert "--test kubernetes-workspace-managed" not in runner, (
    "archive replay must not pass Cargo's --test target selector"
)

def locked_packages(lockfile):
    packages = tomllib.loads(lockfile.read_text()).get("package", [])
    return {
        (package["name"], package["version"], package["source"], package.get("checksum"))
        for package in packages
        if package.get("source")
    }

hermeto_locks = set().union(*(locked_packages(root / path / "Cargo.lock") for path in prefetch_paths))
crates_io_source = "registry+https://github.com/rust-lang/crates.io-index"
for workspace in ("tests/suites/drivers/kubernetes", "tests/suites/features"):
    packages = locked_packages(root / workspace / "Cargo.lock")
    assert all(package[2] == crates_io_source for package in packages), (
        f"{workspace}: the combined vendor configuration supports crates.io packages only"
    )
    missing = sorted(packages - hermeto_locks)
    assert not missing, f"{workspace} has locked dependencies absent from Hermeto inputs: {missing[:10]}"
print("ok: the managed-workspace and SSH supervision archives have locked crates.io coverage")
PY

echo ">> validation: unknown runner, phase-scoped python runner, python-only without selection"
WORKDIR="$(mktemp -d)"
trap 'rm -rf "${WORKDIR}"' EXIT

echo ">> build-local restores remaining Cargo configs after one restore fails"
BUILD_LOCAL_FIXTURE="${WORKDIR}/build-local-cleanup"
MOCK_BIN="${BUILD_LOCAL_FIXTURE}/bin"
mkdir -p \
	"${MOCK_BIN}" \
	"${BUILD_LOCAL_FIXTURE}/repo/.cargo" \
	"${BUILD_LOCAL_FIXTURE}/repo/deploy/konflux" \
	"${BUILD_LOCAL_FIXTURE}/repo/tests/suites/odh/.cargo" \
	"${BUILD_LOCAL_FIXTURE}/repo/tests/suites/drivers/kubernetes/.cargo"
cp "${ROOT}/deploy/konflux/build-local.sh" \
	"${BUILD_LOCAL_FIXTURE}/repo/deploy/konflux/build-local.sh"
printf 'original root config\n' > "${BUILD_LOCAL_FIXTURE}/repo/.cargo/config.toml"
printf 'original ODH config\n' > \
	"${BUILD_LOCAL_FIXTURE}/repo/tests/suites/odh/.cargo/config.toml"
printf 'untouched Kubernetes config\n' > \
	"${BUILD_LOCAL_FIXTURE}/repo/tests/suites/drivers/kubernetes/.cargo/config.toml"
cat > "${MOCK_BIN}/cp" <<'SH'
#!/usr/bin/env bash
set -euo pipefail
args=("$@")
last=$((${#args[@]} - 1))
source_path="${args[last-1]}"
destination="${args[last]}"
if [[ "${source_path}" == */odh-config.toml && "${destination}" == */tests/suites/odh/.cargo/config.toml ]]; then
	echo "deliberate ODH restore failure" >&2
	exit 1
fi
exec /bin/cp "$@"
SH
cat > "${MOCK_BIN}/hermeto" <<'SH'
#!/usr/bin/env bash
set -euo pipefail
printf 'mutated root config\n' > "${BUILD_LOCAL_TEST_ROOT}/.cargo/config.toml"
printf 'mutated ODH config\n' > "${BUILD_LOCAL_TEST_ROOT}/tests/suites/odh/.cargo/config.toml"
exit 23
SH
chmod +x "${MOCK_BIN}/cp" "${MOCK_BIN}/hermeto"
set +e
build_local_output="$(
	BUILD_LOCAL_TEST_ROOT="${BUILD_LOCAL_FIXTURE}/repo" \
	PATH="${MOCK_BIN}:${PATH}" \
	bash "${BUILD_LOCAL_FIXTURE}/repo/deploy/konflux/build-local.sh" e2e-odh 2>&1
)"
build_local_status=$?
set -e
if [[ "${build_local_status}" -ne 23 ]]; then
	echo "FAIL: build-local returned ${build_local_status}, expected original Hermeto status 23" >&2
	printf '%s\n' "${build_local_output}" >&2
	exit 1
fi
if [[ "$(cat "${BUILD_LOCAL_FIXTURE}/repo/.cargo/config.toml")" != "original root config" ]]; then
	echo "FAIL: build-local did not restore root Cargo config after the ODH restore failed" >&2
	exit 1
fi
if [[ "$(cat "${BUILD_LOCAL_FIXTURE}/repo/tests/suites/drivers/kubernetes/.cargo/config.toml")" != "untouched Kubernetes config" ]]; then
	echo "FAIL: build-local altered the Kubernetes workspace Cargo config" >&2
	exit 1
fi
config_backup_dir="$(printf '%s\n' "${build_local_output}" | sed -n 's/^WARNING: keeping Cargo config backups at //p')"
if [[ -z "${config_backup_dir}" || ! -f "${config_backup_dir}/root-config.toml" || ! -f "${config_backup_dir}/odh-config.toml" ]]; then
	echo "FAIL: build-local did not preserve both Cargo config backups after restoration failed" >&2
	printf '%s\n' "${build_local_output}" >&2
	exit 1
fi
rm -rf "${config_backup_dir}"
echo "ok: all config restores were attempted, backups survived, and the build status was preserved"

echo ">> the upstream managed-workspace package is selected only in managed mode"
sed '/^\[tier2\]$/,/^\[/ { s/runners = \["nextest", "conformance", "python"\]/runners = ["nextest", "workspace-managed"]/; }' \
	"${TIERS_FILE}" > "${WORKDIR}/workspace-managed-shared.toml"
if mode_error="$("${PYTHON_BIN}" "${PLAN_RESOLVER}" tier2 "${WORKDIR}/workspace-managed-shared.toml" 2>&1)"; then
	echo "FAIL: upstream workspace-managed runner accepted outside managed mode" >&2
	exit 1
fi
if [[ "${mode_error}" != *"outside managed mode"* ]]; then
	echo "FAIL: expected managed-mode validation, got: ${mode_error}" >&2
	exit 1
fi
echo "ok: upstream managed-workspace runner is mode-guarded"

sed 's/^runners = \["python"\]$/runners = ["pythn"]/' "${TIERS_FILE}" > "${WORKDIR}/bad-runner.toml"
if "${PYTHON_BIN}" "${PLAN_RESOLVER}" python "${WORKDIR}/bad-runner.toml" > /dev/null 2>&1; then
	echo "FAIL: unknown runner accepted" >&2
	exit 1
fi
echo "ok: unknown runner rejected"

cp "${TIERS_FILE}" "${WORKDIR}/dup-python.toml"
printf '\n[python.managed]\ndescription = "second python phase"\nrunners = ["python"]\n' >> "${WORKDIR}/dup-python.toml"
if ! duplicate_plan="$("${PYTHON_BIN}" "${PLAN_RESOLVER}" python "${WORKDIR}/dup-python.toml")"; then
	echo "FAIL: phase-scoped python runners were rejected" >&2
	exit 1
fi
if [[ "${duplicate_plan}" != *'"name": "managed"'* ]]; then
	echo "FAIL: second python phase did not resolve" >&2
	exit 1
fi
echo "ok: python runner may appear in multiple phases"

cp "${TIERS_FILE}" "${WORKDIR}/python-rust-selection.toml"
sed_in_place() {
	if sed --version > /dev/null 2>&1; then
		sed -i "$@"
	else
		sed -i '' "$@"
	fi
}
sed_in_place '/^runners = \["python"\]$/a\
odh_filter = "tier2::"' "${WORKDIR}/python-rust-selection.toml"
if selection_error="$("${PYTHON_BIN}" "${PLAN_RESOLVER}" python "${WORKDIR}/python-rust-selection.toml" 2>&1)"; then
	echo "FAIL: python-only phase accepted a nextest selection" >&2
	exit 1
fi
if [[ "${selection_error}" != *"runners omit nextest"* ]]; then
	echo "FAIL: expected python/nextest selection validation, got: ${selection_error}" >&2
	exit 1
fi
echo "ok: python-only phase rejects a nextest selection"

sed 's/^runners = \["python"\]$/runners = ["python", "python"]/' "${TIERS_FILE}" > "${WORKDIR}/same-phase-duplicate.toml"
if duplicate_phase_error="$("${PYTHON_BIN}" "${PLAN_RESOLVER}" python "${WORKDIR}/same-phase-duplicate.toml" 2>&1)"; then
	echo "FAIL: duplicate runner within one phase accepted" >&2
	exit 1
fi
if [[ "${duplicate_phase_error}" != *"duplicate runner"* ]]; then
	echo "FAIL: expected same-phase duplicate validation, got: ${duplicate_phase_error}" >&2
	exit 1
fi
echo "ok: duplicate runner within one phase rejected"

cp "${TIERS_FILE}" "${WORKDIR}/duplicate-report-path.toml"
cat >> "${WORKDIR}/duplicate-report-path.toml" <<'TOML'

[modes.shared-python]
expected_helm_values = { server = { drivers = { kubernetes = { workspaceMode = "shared" } } } }

[python.shared-python]
description = "report path collision"
mode = "shared-python"
runners = ["nextest"]
odh_filter = "tier2::"
TOML
if report_path_error="$("${PYTHON_BIN}" "${PLAN_RESOLVER}" python "${WORKDIR}/duplicate-report-path.toml" 2>&1)"; then
	echo "FAIL: duplicate derived report path accepted" >&2
	exit 1
fi
if [[ "${report_path_error}" != *"duplicate derived report path"* ]]; then
	echo "FAIL: expected report-path validation, got: ${report_path_error}" >&2
	exit 1
fi
echo "ok: duplicate derived report paths rejected"

echo ">> the upstream runner replays its archive with the managed cluster environment"
RUNNER_WORKDIR="${WORKDIR}/workspace-managed-runner"
mkdir -p "${RUNNER_WORKDIR}/bin" "${RUNNER_WORKDIR}/results"
printf 'apiVersion: v1\nkind: Config\n' > "${RUNNER_WORKDIR}/kubeconfig"
cat > "${RUNNER_WORKDIR}/bin/python3" <<'SH'
#!/usr/bin/env bash
echo "unexpected PATH python3 invocation" >&2
exit 99
SH
cat > "${RUNNER_WORKDIR}/bin/cargo" <<'SH'
#!/usr/bin/env bash
set -euo pipefail
config_file=""
original_args=("$@")
while [[ $# -gt 0 ]]; do
	case "$1" in
		--config-file) config_file="$2"; shift 2 ;;
		*) shift ;;
	esac
done
"${PYTHON_BIN:-python3}" - "${config_file}" "${OPENSHELL_E2E_WORKSPACE_MANAGED_CAPTURE}" "${original_args[@]}" <<'PY'
import json
import os
import sys
import tomllib
from pathlib import Path

config_path, capture_path = Path(sys.argv[1]), Path(sys.argv[2])
args = sys.argv[3:]
config = tomllib.loads(config_path.read_text())
profile = config["profile"]["e2e-odh-workspace-managed"]
assert profile["fail-fast"] is False, profile
report = Path(profile["junit"]["path"])
report.parent.mkdir(parents=True, exist_ok=True)
report.write_text('<testsuite tests="1"><testcase name="fake"/></testsuite>\n')
capture_path.write_text(json.dumps({
    "args": args,
    "kubeconfig": os.environ.get("OPENSHELL_TEST_KUBECONFIG"),
    "namespace": os.environ.get("OPENSHELL_TEST_KUBE_NAMESPACE"),
    "release": os.environ.get("OPENSHELL_TEST_KUBE_RELEASE"),
    "image_pull_secret": os.environ.get("OPENSHELL_TEST_KUBE_IMAGE_PULL_SECRET"),
}))
PY
SH
chmod +x "${RUNNER_WORKDIR}/bin/python3"
chmod +x "${RUNNER_WORKDIR}/bin/cargo"
export \
	OPENSHELL_TEST_KUBECONFIG=/inherited/invalid-kubeconfig \
	OPENSHELL_TEST_KUBE_NAMESPACE=inherited-namespace \
	OPENSHELL_TEST_KUBE_RELEASE=inherited-release \
	OPENSHELL_TEST_KUBE_IMAGE_PULL_SECRET=inherited-pull-secret
runner_output="$(
	OPENSHELL_E2E_RESULTS_DIR="${RUNNER_WORKDIR}/results" \
	OPENSHELL_E2E_WORKSPACE_MANAGED_NEXTEST_ARCHIVE="${RUNNER_WORKDIR}/workspace-managed.tar.zst" \
	OPENSHELL_E2E_WORKSPACE_MANAGED_CAPTURE="${RUNNER_WORKDIR}/capture.json" \
	OPENSHELL_TEST_KUBECONFIG= \
	OPENSHELL_TEST_KUBE_NAMESPACE= \
	OPENSHELL_TEST_KUBE_RELEASE= \
	OPENSHELL_TEST_KUBE_IMAGE_PULL_SECRET= \
	KUBECONFIG="${RUNNER_WORKDIR}/kubeconfig" \
	NAMESPACE=managed-test RELEASE=managed-test \
	PYTHON_BIN="${PYTHON_BIN}" \
	PATH="${RUNNER_WORKDIR}/bin:${PATH}" \
		"${ROOT}/odh/scripts/run-workspace-managed-tests.sh" \
		"${RUNNER_WORKDIR}/results/e2e-odh-tier2-managed-workspace-managed.xml"
)"
unset \
	OPENSHELL_TEST_KUBECONFIG \
	OPENSHELL_TEST_KUBE_NAMESPACE \
	OPENSHELL_TEST_KUBE_RELEASE \
	OPENSHELL_TEST_KUBE_IMAGE_PULL_SECRET
if [[ "${runner_output}" != *"JUnit report: ${RUNNER_WORKDIR}/results/e2e-odh-tier2-managed-workspace-managed.xml"* ]]; then
	echo "FAIL: runner did not report the phase JUnit path: ${runner_output}" >&2
	exit 1
fi
"${PYTHON_BIN}" - "${RUNNER_WORKDIR}/capture.json" "${RUNNER_WORKDIR}/results/e2e-odh-tier2-managed-workspace-managed.xml" "${ROOT}" <<'PY'
import json
import sys
from pathlib import Path

capture = json.loads(Path(sys.argv[1]).read_text())
args = capture["args"]
root = Path(sys.argv[3])
assert capture["namespace"] == "managed-test", capture
assert capture["release"] == "managed-test", capture
assert capture["kubeconfig"] == str(Path(sys.argv[1]).parent / "kubeconfig"), capture
assert capture["image_pull_secret"] == "e2e-regcred", capture
assert (
    args[args.index("--archive-file") + 1]
    == str(Path(sys.argv[1]).parent / "workspace-managed.tar.zst")
), args
assert args[args.index("--workspace-remap") + 1] == str(root / "tests/suites/drivers/kubernetes"), args
assert args[args.index("--profile") + 1] == "e2e-odh-workspace-managed", args
assert args[args.index("-E") + 1] == (
    "binary(=kubernetes-workspace-managed) and (test(=managed_creates_namespace_with_labels) or test(=managed_isolates_workspaces_into_separate_namespaces) or test(=managed_supervisor_reads_client_tls_from_its_bootstrap_secret) or test(=managed_rejects_namespace_owned_by_different_gateway) or test(=managed_full_lifecycle_with_multiple_sandboxes))"
), args
assert "--test" not in args, args
assert Path(sys.argv[2]).is_file(), sys.argv[2]
PY
echo "ok: upstream archive, report path, and managed cluster variables"

echo ">> upstream SSH supervision runs on Linux and reports skips on macOS"
UPSTREAM_WORKDIR="${WORKDIR}/upstream-runner"
mkdir -p "${UPSTREAM_WORKDIR}/bin"
cat > "${UPSTREAM_WORKDIR}/bin/uname" <<'SH'
#!/usr/bin/env bash
printf '%s\n' "${TEST_HOST_OS}"
SH
cat > "${UPSTREAM_WORKDIR}/bin/cargo" <<'SH'
#!/usr/bin/env bash
set -euo pipefail
printf '%s\n' "${OPENSHELL_BIN}" "$@" > "${TEST_REPORT}.cargo"
printf '%s\n' "${OPENSHELL_TEST_PYTHON_IMAGE:-}" > "${TEST_REPORT}.image"
if [[ "$2" == run ]]; then
	printf '<testsuite tests="1"><testcase name="fake"/></testsuite>\n' > "${TEST_REPORT}"
fi
SH
chmod +x "${UPSTREAM_WORKDIR}/bin/"{cargo,uname}

run_upstream() (
	export TEST_HOST_OS="$1" TEST_REPORT="$2" OPENSHELL_BIN="$3"
	export OPENSHELL_E2E_LIST_TESTS="${4:-0}" PYTHON_BIN
	export OPENSHELL_E2E_CONNECT_SSH_SUPERVISION_NEXTEST_ARCHIVE="${UPSTREAM_WORKDIR}/ssh.tar.zst"
	export PATH="${UPSTREAM_WORKDIR}/bin:${PATH}"
	cd "${UPSTREAM_WORKDIR}"
	"${ROOT}/odh/scripts/run-upstream-tests.sh" "${5:-connect-ssh-supervision}" tier1/shared "${TEST_REPORT}"
)

linux_report="${UPSTREAM_WORKDIR}/linux.xml"
run_upstream Linux "${linux_report}" ./target/debug/openshell
grep -Fxq "${ROOT}/./target/debug/openshell" "${linux_report}.cargo"
grep -Fxq 'fail' "${linux_report}.cargo"
grep -Fxq 'test(=connect_recovers_its_ssh_transport) or test(=connect_forwards_pid_targeted_termination_and_reaps_ssh)' "${linux_report}.cargo"

mac_report="${UPSTREAM_WORKDIR}/mac.xml"
mac_output="$(run_upstream Darwin "${mac_report}" openshell)"
[[ "${mac_output}" == *"Skipping tier1/shared/connect-ssh-supervision"* ]]
[[ ! -e "${mac_report}.cargo" ]]
OPENSHELL_E2E_RESULTS_DIR="${UPSTREAM_WORKDIR}" "${PYTHON_BIN}" \
	"${ROOT}/odh/scripts/merge-e2e-odh-reports.py" tier1 "${linux_report}" "${mac_report}"
"${PYTHON_BIN}" - "${UPSTREAM_WORKDIR}/agent-ops_xunit.xml" <<'PY'
import sys
import xml.etree.ElementTree as ET

root = ET.parse(sys.argv[1]).getroot()
assert root.attrib["skipped"] == "2", root.attrib
assert root.attrib["failures"] == "0", root.attrib
assert {
    case.attrib["name"] for case in root.findall("./testsuite/testcase[skipped]")
} == {
    "connect_recovers_its_ssh_transport",
    "connect_forwards_pid_targeted_termination_and_reaps_ssh",
}
PY

list_report="${UPSTREAM_WORKDIR}/list.xml"
run_upstream Darwin "${list_report}" openshell 1
[[ ! -e "${list_report}" ]]
[[ "$(head -n 1 "${list_report}.cargo")" == openshell ]]
grep -Fxq 'list' "${list_report}.cargo"
echo "ok: Linux requires both cases and the macOS skips survive report merging"

echo ">> the Tier 1 restart case receives the configured workload image"
restart_report="${UPSTREAM_WORKDIR}/restart.xml"
mirror="mirror.example.com/openshell/workload"
base_image="mirror.example.com/openshell/base:custom"
digest="sha256:$(printf '%064d' 1)"
WORKLOAD_IMAGE="${mirror}" WORKLOAD_IMAGE_TAG=custom WORKLOAD_IMAGE_DIGEST='' \
	OPENSHELL_TEST_PYTHON_IMAGE='' OPENSHELL_TEST_BASE_IMAGE="${base_image}" \
	run_upstream Darwin "${restart_report}" openshell 0 conformance
[[ "$(cat "${restart_report}.image")" == "${mirror}:custom" ]]

WORKLOAD_IMAGE="${mirror}" WORKLOAD_IMAGE_TAG=custom WORKLOAD_IMAGE_DIGEST="${digest}" \
	OPENSHELL_TEST_PYTHON_IMAGE='' \
	run_upstream Darwin "${restart_report}" openshell 0 conformance
[[ "$(cat "${restart_report}.image")" == "${mirror}@${digest}" ]]

WORKLOAD_IMAGE="${mirror}:custom" OPENSHELL_TEST_PYTHON_IMAGE="${base_image}" \
	run_upstream Darwin "${restart_report}" openshell 0 conformance
[[ "$(cat "${restart_report}.image")" == "${base_image}" ]]
echo "ok: the runner forwards mirrors and digest pins and honors explicit test overrides"

echo "tier plan runner checks passed"
