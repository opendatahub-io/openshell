#!/usr/bin/env bash
# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
#
# The merger must write results/agent-ops_xunit.xml with one agent-ops suite
# so Jenkins testReport/junit can publish Shift-Left results.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "${SCRIPT_DIR}/../../.." && pwd)"
MERGER="${ROOT}/odh/scripts/merge-e2e-odh-reports.py"
PYTHON_BIN="${PYTHON_BIN:-python3}"
WORKDIR="$(mktemp -d)"
cleanup() {
	rm -rf "${WORKDIR}"
}
trap cleanup EXIT

assert_agent_ops_suite() {
	"${PYTHON_BIN}" - "$1" <<'PY'
import sys
import xml.etree.ElementTree as ET

root = ET.parse(sys.argv[1]).getroot()
assert root.tag == "testsuites"
suites = root.findall("testsuite")
assert len(suites) == 1, suites
assert suites[0].get("name") == "agent-ops"
PY
}

cat > "${WORKDIR}/rust.xml" <<'XML'
<testsuites>
  <testsuite name="odh">
    <testcase classname="odh.smoke" name="passes" time="1.0"/>
  </testsuite>
  <testsuite name="sandbox_lifecycle">
    <testcase classname="rust.lifecycle" name="fails" time="0.5">
      <failure message="failed"/>
    </testcase>
  </testsuite>
</testsuites>
XML
cat > "${WORKDIR}/pytest.xml" <<'XML'
<testsuites>
  <testsuite name="pytest">
    <testcase classname="python" name="errors" time="0.25">
      <error message="error"/>
    </testcase>
  </testsuite>
</testsuites>
XML

OPENSHELL_E2E_RESULTS_DIR="${WORKDIR}" "${PYTHON_BIN}" "${MERGER}" smoke \
	"${WORKDIR}/rust.xml" "${WORKDIR}/pytest.xml" > /dev/null
assert_agent_ops_suite "${WORKDIR}/agent-ops_xunit.xml"
"${PYTHON_BIN}" - "${WORKDIR}/agent-ops_xunit.xml" <<'PY'
import sys
import xml.etree.ElementTree as ET

root = ET.parse(sys.argv[1]).getroot()
suite = root.find("testsuite")
assert suite is not None
for element in (root, suite):
    assert (element.get("tests"), element.get("failures"), element.get("errors")) == (
        "3",
        "1",
        "1",
    )
assert [(case.get("classname"), case.get("name")) for case in suite.findall("testcase")] == [
    ("odh.smoke", "passes"),
    ("rust.lifecycle", "fails"),
    ("python", "errors"),
]
PY
echo "ok: merged report has one agent-ops suite with Rust and Python results"

cat > "${WORKDIR}/empty.xml" <<'XML'
<testsuites/>
XML
OPENSHELL_E2E_RESULTS_DIR="${WORKDIR}" "${PYTHON_BIN}" "${MERGER}" smoke \
	"${WORKDIR}/rust.xml" "${WORKDIR}/empty.xml" > /dev/null
"${PYTHON_BIN}" - "${WORKDIR}/agent-ops_xunit.xml" <<'PY'
import sys
import xml.etree.ElementTree as ET

suite = ET.parse(sys.argv[1]).getroot().find("testsuite")
assert suite is not None
assert suite.get("name") == "agent-ops"
assert (suite.get("tests"), suite.get("failures")) == ("3", "2")
assert [case.get("name") for case in suite.findall("testcase")] == [
    "passes",
    "fails",
    "empty",
]
failure = suite.findall("testcase")[-1].find("failure")
assert failure is not None
assert failure.get("message") == "JUnit report contained no testcases"
PY
echo "ok: empty phase report is recorded beside completed testcases"

OPENSHELL_E2E_RESULTS_DIR="${WORKDIR}" "${PYTHON_BIN}" "${MERGER}" smoke \
	"${WORKDIR}/rust.xml" "${WORKDIR}/missing-python.xml" > /dev/null 2>&1
"${PYTHON_BIN}" - "${WORKDIR}/agent-ops_xunit.xml" <<'PY'
import sys
import xml.etree.ElementTree as ET

suite = ET.parse(sys.argv[1]).getroot().find("testsuite")
assert suite is not None
assert suite.get("name") == "agent-ops"
assert (suite.get("tests"), suite.get("failures")) == ("3", "2")
assert [case.get("name") for case in suite.findall("testcase")] == [
    "passes",
    "fails",
    "missing-python",
]
assert suite.findall("testcase")[-1].find("failure") is not None
PY
echo "ok: missing phase report is recorded beside completed testcases"

cat > "${WORKDIR}/nonnumeric.xml" <<'XML'
<testsuites>
  <testsuite name="odh">
    <testcase classname="odh.smoke" name="passes" time="not-a-number"/>
  </testsuite>
</testsuites>
XML
OPENSHELL_E2E_RESULTS_DIR="${WORKDIR}" "${PYTHON_BIN}" "${MERGER}" smoke \
	"${WORKDIR}/nonnumeric.xml" > /dev/null
grep -q 'time="0.000000"' "${WORKDIR}/agent-ops_xunit.xml" || {
	echo "FAIL: merger did not normalize a nonnumeric testcase time" >&2
	exit 1
}
echo "ok: merger tolerates nonnumeric testcase times"

echo "merge-e2e-odh-reports checks passed"
