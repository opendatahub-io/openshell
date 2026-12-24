# SPDX-FileCopyrightText: Copyright (c) 2026 Red Hat, Inc.
# SPDX-License-Identifier: Apache-2.0

"""ODH pytest configuration for the shared task scripts."""

from pathlib import Path

import pytest


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    workflows = Path(__file__).resolve().parents[2] / ".github" / "workflows"
    if (workflows / "release.yml").exists():
        return

    docs_tests = Path(__file__).with_name("sync_docs_website_test.py")
    stable_release_test = "test_stable_release_workflow_syncs_and_publishes_docs_once"
    for item in items:
        if item.path == docs_tests and item.name == stable_release_test:
            item.add_marker(pytest.mark.skip(reason="ODH releases through Konflux"))
