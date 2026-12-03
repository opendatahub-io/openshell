#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Merge ordered phase JUnit files into the agent-ops report."""

from __future__ import annotations

import contextlib
import os
import sys
import tempfile
import xml.etree.ElementTree as ET
from copy import deepcopy
from pathlib import Path


def missing_report_case(path: Path, reason: str) -> ET.Element:
    case = ET.Element("testcase", {"classname": "agent-ops.report", "name": path.stem})
    ET.SubElement(case, "failure", {"message": reason}).text = path.name
    return case


def merge(paths: list[Path], results_dir: Path) -> Path:
    if not paths:
        raise ValueError("at least one phase report is required")
    cases: list[ET.Element] = []
    for path in paths:
        if not path.is_file():
            print(f"WARNING: missing phase report: {path}", file=sys.stderr)
            cases.append(missing_report_case(path, "JUnit report was not produced"))
            continue
        root = ET.parse(path).getroot()
        if root.tag == "testsuite":
            suites = [root]
        elif root.tag == "testsuites":
            suites = [child for child in root if child.tag == "testsuite"]
            if not suites:
                raise ValueError(f"JUnit report has no testsuite elements: {path}")
        else:
            raise ValueError(f"unsupported JUnit root {root.tag!r}: {path}")
        report_cases = [
            deepcopy(case) for suite in suites for case in suite.iter("testcase")
        ]
        if report_cases:
            cases.extend(report_cases)
        else:
            cases.append(
                missing_report_case(path, "JUnit report contained no testcases")
            )

    def case_time(case: ET.Element) -> float:
        try:
            return float(case.get("time", "0"))
        except ValueError:
            return 0.0

    totals = {
        "tests": len(cases),
        "failures": sum(
            1 for case in cases for child in case if child.tag == "failure"
        ),
        "errors": sum(1 for case in cases for child in case if child.tag == "error"),
        "skipped": sum(1 for case in cases for child in case if child.tag == "skipped"),
        "time": f"{sum(case_time(case) for case in cases):.6f}",
    }
    root = ET.Element("testsuites", {key: str(value) for key, value in totals.items()})
    combined = ET.SubElement(
        root,
        "testsuite",
        {"name": "agent-ops", **{key: str(value) for key, value in totals.items()}},
    )
    combined.extend(cases)
    ET.indent(root, space="    ")
    xml_bytes = ET.tostring(root, encoding="utf-8", xml_declaration=True)
    results_dir.mkdir(parents=True, exist_ok=True)
    xml_path = results_dir / "agent-ops_xunit.xml"
    fd, temporary = tempfile.mkstemp(prefix=f".{xml_path.name}.", dir=results_dir)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(xml_bytes)
        Path(temporary).replace(xml_path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            Path(temporary).unlink()
        raise
    return xml_path


def main(argv: list[str]) -> int:
    if len(argv) < 3:
        print(
            "Usage: merge-e2e-odh-reports.py <tier> <phase-report.xml>...",
            file=sys.stderr,
        )
        return 2
    tier = argv[1]
    if not tier.replace("-", "").replace("_", "").isalnum():
        print(f"invalid tier name: {tier!r}", file=sys.stderr)
        return 2
    results_dir = Path(
        os.environ.get(
            "OPENSHELL_E2E_RESULTS_DIR", Path(__file__).resolve().parents[2] / "results"
        )
    )
    try:
        xml_path = merge([Path(arg) for arg in argv[2:]], results_dir)
    except (OSError, ET.ParseError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    print(f"JUnit report: {xml_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
