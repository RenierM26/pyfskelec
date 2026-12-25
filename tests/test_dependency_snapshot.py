"""Validate the runtime dependency snapshot without contacting GitHub."""

from __future__ import annotations

import json
from typing import Any

import pytest

from scripts.dependency_snapshot import build_snapshot

_SHA = "1" * 40
_REF = "refs/heads/main"
_RUN_ID = "12345"


@pytest.fixture
def install_report() -> dict[str, Any]:
    """Build a synthetic pip report for a clean wheel installation."""
    return {
        "version": "1",
        "environment": {"python_version": "3.14", "sys_platform": "linux"},
        "install": [
            {
                "requested": True,
                "metadata": {
                    "name": "pyfskelec",
                    "version": "0.1.4",
                    "requires_dist": [
                        "Requests",
                        "pytest>=8; extra == 'test'",
                        "importlib-metadata; python_version < '3.11'",
                    ],
                },
                "download_info": {"url": "file:///tmp/offline-wheel.whl"},
            },
            {
                "requested": False,
                "metadata": {
                    "name": "Requests",
                    "version": "2.34.0",
                    "requires_dist": ["certifi", "win-inet; sys_platform == 'win32'"],
                },
                "download_info": {"url": "https://example.invalid/private-repository"},
            },
            {
                "requested": False,
                "metadata": {"name": "certifi", "version": "2026.11.1"},
            },
        ],
    }


def test_snapshot_reports_only_resolved_runtime_dependencies(
    install_report: dict[str, Any],
) -> None:
    """Include only resolved runtime packages and their dependency edges."""
    snapshot = build_snapshot(install_report, sha=_SHA, ref=_REF, run_id=_RUN_ID)

    assert (snapshot["sha"], snapshot["ref"], snapshot["job"]["id"]) == (
        _SHA,
        _REF,
        _RUN_ID,
    )
    manifest = snapshot["manifests"]["pyfskelec-wheel"]
    assert "file" not in manifest
    requests = "pkg:pypi/requests@2.34.0"
    certifi = "pkg:pypi/certifi@2026.11.1"
    assert manifest["resolved"] == {
        requests: {
            "package_url": requests,
            "relationship": "direct",
            "scope": "runtime",
            "dependencies": [certifi],
        },
        certifi: {
            "package_url": certifi,
            "relationship": "indirect",
            "scope": "runtime",
            "dependencies": [],
        },
    }
    assert "download_info" not in json.dumps(snapshot)
    assert "private-repository" not in json.dumps(snapshot)


def test_incomplete_install_report_is_rejected(install_report: dict[str, Any]) -> None:
    """Reject a report missing a required dependency."""
    del install_report["install"][1]

    with pytest.raises(ValueError, match="missing a declared runtime dependency"):
        build_snapshot(install_report, sha=_SHA, ref=_REF, run_id=_RUN_ID)


def test_install_report_with_extras_is_rejected(install_report: dict[str, Any]) -> None:
    """Refuse to report optional extras as default runtime dependencies."""
    install_report["install"][0]["requested_extras"] = ["test"]

    with pytest.raises(ValueError, match="installed without extras"):
        build_snapshot(install_report, sha=_SHA, ref=_REF, run_id=_RUN_ID)


def test_wrong_install_report_schema_is_rejected(
    install_report: dict[str, Any],
) -> None:
    """Reject unknown pip report versions before reading package metadata."""
    install_report["version"] = "2"

    with pytest.raises(ValueError, match="Unsupported pip install report version"):
        build_snapshot(install_report, sha=_SHA, ref=_REF, run_id=_RUN_ID)
