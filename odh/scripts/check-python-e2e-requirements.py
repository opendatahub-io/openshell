#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Verify odh/requirements.in mirrors the root dev group's pytest plugins.

The Konflux e2e image installs odh/requirements.txt (compiled from
requirements.in) with no network at test time, so a pytest plugin that
exists in the dev environment but not in the image surfaces only as an
import error during collection inside the image. This check compares the
pytest-* entries of both files — names and version constraints — so the
drift fails locally instead.

The root dev group is upstream's tooling-only set since the Python SDK
moved out of core, so the e2e image legitimately carries extra pytest
runners; only allowlisted plugins may differ between the two files.
"""

from __future__ import annotations

import re
import sys
import tomllib
from pathlib import Path
from typing import TypeAlias

from packaging.requirements import InvalidRequirement, Requirement
from packaging.version import InvalidVersion, Version

ROOT = Path(__file__).resolve().parents[2]
# The e2e image's marker environment: UBI9 linux at Python 3.11. Explicit
# platform keys keep marker evaluation off the host running the check; the
# micro version mirrors the python3.11 RPM locked in
# deploy/konflux/e2e-odh/rpms.lock.yaml.
IMAGE_MARKER_ENVIRONMENT = {
    "python_version": "3.11",
    "python_full_version": "3.11.13",
    "os_name": "posix",
    "sys_platform": "linux",
    "platform_system": "Linux",
}
# The e2e image is built for both linux architectures; a requirement whose
# markers exclude one of them would fail only inside that image.
IMAGE_ARCHITECTURES = ("x86_64", "aarch64")


def normalize_name(name: str) -> str:
    """Return a distribution name in its PEP 503 canonical form."""
    return re.sub(r"[-_.]+", "-", name).lower()


def image_marker_environment(platform_machine: str) -> dict[str, str]:
    """Return the marker environment of one e2e image architecture."""
    return {**IMAGE_MARKER_ENVIRONMENT, "platform_machine": platform_machine}


# pytest plugins that intentionally differ between the root dev group and
# the e2e image, each with the reason. Keys use the same canonical form as
# parsed requirements so alternate valid spellings do not create false drift.
ALLOWED_MISSING: dict[str, str] = {
    normalize_name("pytest-cov"): "coverage is not collected in the e2e image",
    normalize_name("pytest-asyncio"): (
        "the e2e image runs async gateway suites the tooling-only dev group does not"
    ),
    normalize_name("pytest-xdist"): (
        "the e2e image parallelizes suites the tooling-only dev group does not"
    ),
}
PluginMap: TypeAlias = dict[str, list[Requirement]]

# pytest plugins the Python e2e runner hard-requires regardless of the
# dev-group mirror: run-python-e2e.sh passes -n ${E2E_PARALLEL} in run mode,
# so a runner missing pytest-xdist fails only inside the image, after the
# gateway deployment. These must stay in odh/requirements.in even though the
# allowlist above exempts them from the dev-group membership mirror.
REQUIRED_IMAGE_PLUGINS = {normalize_name("pytest-xdist")}


def parse_pytest_requirement(raw: str, source: str) -> tuple[str, Requirement] | None:
    """Parse a pytest PEP 508 requirement and return its canonical name."""
    raw = re.sub(r"\s+#.*$", "", raw.removesuffix("\\")).strip()
    try:
        requirement = Requirement(raw)
    except InvalidRequirement as error:
        if raw.lower().startswith("pytest"):
            raise SystemExit(
                f"{source}: invalid pytest requirement {raw!r}: {error}"
            ) from error
        return None

    name = normalize_name(requirement.name)
    if not name.startswith("pytest"):
        return None
    return name, requirement


def add_plugin(
    plugins: PluginMap, plugin: tuple[str, Requirement], source: str
) -> None:
    name, requirement = plugin
    del source
    plugins.setdefault(name, []).append(requirement)


def dev_pytest_plugins(root: Path) -> PluginMap:
    with (root / "pyproject.toml").open("rb") as stream:
        pyproject = tomllib.load(stream)
    dev = pyproject.get("dependency-groups", {}).get("dev", [])
    if not isinstance(dev, list):
        raise SystemExit("pyproject.toml: [dependency-groups].dev must be an array")
    plugins: PluginMap = {}
    for requirement in dev:
        if not isinstance(requirement, str):
            continue
        plugin = parse_pytest_requirement(
            requirement, "pyproject.toml dependency-groups.dev"
        )
        if plugin is not None:
            add_plugin(plugins, plugin, "pyproject.toml dependency-groups.dev")
    return plugins


def pytest_plugins_from_file(path: Path) -> PluginMap:
    plugins: PluginMap = {}
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        plugin = parse_pytest_requirement(line, str(path))
        if plugin is not None:
            add_plugin(plugins, plugin, str(path))
    return plugins


def image_pytest_plugins(root: Path) -> PluginMap:
    return pytest_plugins_from_file(root / "odh" / "requirements.in")


def compiled_image_pytest_plugins(root: Path) -> PluginMap:
    return pytest_plugins_from_file(root / "odh" / "requirements.txt")


def locked_version(requirement: Requirement) -> Version | None:
    """Extract the single concrete version from a compiled requirement."""
    versions = [
        specifier.version
        for specifier in requirement.specifier
        if specifier.operator in {"==", "==="} and "*" not in specifier.version
    ]
    if len(versions) != 1:
        return None
    try:
        return Version(versions[0])
    except InvalidVersion:
        return None


def compiled_requirement_satisfies(
    required: Requirement,
    compiled: Requirement,
    environment: dict[str, str],
) -> bool:
    """Return whether the locked package can satisfy the image requirement."""
    if compiled.marker is not None and not compiled.marker.evaluate(environment):
        return False
    if required.url is not None:
        return compiled.url == required.url
    if compiled.url is not None:
        return False
    version = locked_version(compiled)
    return version is not None and version in required.specifier


def requirement_keys(requirements: list[Requirement]) -> set[tuple[object, ...]]:
    """Return normalized PEP 508 fields for possibly marker-split entries."""
    return {
        (
            normalize_name(requirement.name),
            tuple(sorted(requirement.extras)),
            str(requirement.specifier),
            requirement.url,
            str(requirement.marker) if requirement.marker is not None else "",
        )
        for requirement in requirements
    }


def main(argv: list[str]) -> int:
    root = Path(argv[1]).resolve() if len(argv) > 1 else ROOT
    dev = dev_pytest_plugins(root)
    image = image_pytest_plugins(root)
    compiled = compiled_image_pytest_plugins(root)
    errors: list[str] = []
    image_arch_environments = [
        image_marker_environment(machine) for machine in IMAGE_ARCHITECTURES
    ]
    for name in sorted(REQUIRED_IMAGE_PLUGINS):
        if name not in image:
            errors.append(
                f"{name} is required by the Python e2e runner but missing from"
                " odh/requirements.in"
            )
            continue
        for machine in IMAGE_ARCHITECTURES:
            environment = image_marker_environment(machine)
            active = [
                requirement
                for requirement in image[name]
                if requirement.marker is None
                or requirement.marker.evaluate(environment)
            ]
            if not active:
                errors.append(
                    f"{name}: odh/requirements.in has no requirement active on"
                    f" the {machine} e2e image"
                )
            elif not all(
                any(
                    compiled_requirement_satisfies(requirement, candidate, environment)
                    for candidate in compiled.get(name, [])
                )
                for requirement in active
            ):
                errors.append(
                    f"{name}: compiled odh/requirements.txt has no pin that"
                    f" satisfies odh/requirements.in on the {machine} e2e image"
                )
    for name, requirements in dev.items():
        if name not in image:
            if name in ALLOWED_MISSING:
                continue
            errors.append(
                f"{name} ({', '.join(map(str, requirements))}) is in the dev group"
                " but not in odh/requirements.in"
            )
        elif requirement_keys(image[name]) != requirement_keys(requirements):
            errors.append(
                f"{name}: dev group requires {', '.join(map(str, requirements))},"
                f" odh/requirements.in requires {', '.join(map(str, image[name]))}"
            )
    for name in image:
        if name not in dev and name not in ALLOWED_MISSING:
            errors.append(f"{name} is in odh/requirements.in but not in the dev group")
        # Verify every image plugin against the compiled lock, including the
        # allowlisted image-only runners: a stale or dropped pin must fail
        # here, not as an import error during collection inside the image.
        if name not in compiled:
            errors.append(
                f"{name} is required by odh/requirements.in but absent from"
                " compiled odh/requirements.txt"
            )
        else:
            # A universal lock may split a pin per architecture, so accept a
            # pin that satisfies the requirement on any image architecture —
            # never against the host running the check. Per-architecture
            # enforcement for the runner-required plugins happens above.
            for requirement in image[name]:
                if not any(
                    compiled_requirement_satisfies(requirement, candidate, environment)
                    for candidate in compiled[name]
                    for environment in image_arch_environments
                ):
                    errors.append(
                        f"{name}: compiled odh/requirements.txt has"
                        f" {', '.join(map(str, compiled[name]))}, which does not satisfy"
                        f" odh/requirements.in {requirement}"
                    )
    for name in compiled:
        if name not in image:
            errors.append(
                f"{name} is in compiled odh/requirements.txt but not in odh/requirements.in"
            )
    if errors:
        print(
            "ERROR: pytest plugin drift between pyproject.toml [dependency-groups].dev"
            " and odh/requirements.in:",
            file=sys.stderr,
        )
        for error in errors:
            print(f"  - {error}", file=sys.stderr)
        print(
            "Mirror the change in odh/requirements.in (and recompile requirements.txt)"
            " or extend ALLOWED_MISSING with a reason.",
            file=sys.stderr,
        )
        return 1
    print(
        f"ok: {len(image)} pytest plugin(s) mirrored"
        " between the dev group and odh/requirements.in"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
