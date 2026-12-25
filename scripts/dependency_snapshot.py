"""Convert a clean wheel install report to a GitHub dependency snapshot."""

from __future__ import annotations

import argparse
from datetime import UTC, datetime
import json
from pathlib import Path
from typing import Any
from urllib.parse import quote

from packaging.requirements import Requirement
from packaging.utils import NormalizedName, canonicalize_name
from packaging.version import Version


def _requirements(
    metadata: dict[str, Any], environment: dict[str, str]
) -> set[NormalizedName]:
    names: set[NormalizedName] = set()
    for entry in metadata.get("requires_dist", []):
        requirement = Requirement(entry)
        if requirement.marker is None or requirement.marker.evaluate(environment):
            names.add(canonicalize_name(requirement.name))
    return names


def build_snapshot(
    report: dict[str, Any], *, sha: str, ref: str, run_id: str
) -> dict[str, Any]:
    """Report the resolved runtime packages, not the wheel or build tools."""
    if report.get("version") != "1":
        raise ValueError("Unsupported pip install report version")

    installs = report["install"]
    roots = [item for item in installs if item["requested"]]
    if (
        len(roots) != 1
        or canonicalize_name(roots[0]["metadata"]["name"]) != "pyfskelec"
    ):
        raise ValueError("Expected a clean install of just the pyfskelec wheel")
    if roots[0].get("requested_extras"):
        raise ValueError("Expected the wheel to be installed without extras")

    environment = {**report["environment"], "extra": ""}
    direct = _requirements(roots[0]["metadata"], environment)
    packages = {
        canonicalize_name(item["metadata"]["name"], validate=True): item["metadata"]
        for item in installs
        if not item["requested"]
    }
    if direct - packages.keys():
        raise ValueError("pip install report is missing a declared runtime dependency")

    purls = {
        name: f"pkg:pypi/{name}@{quote(str(Version(metadata['version'])), safe='')}"
        for name, metadata in packages.items()
    }
    resolved = {}
    for name, metadata in sorted(packages.items()):
        purl = purls[name]
        children = _requirements(metadata, environment) & packages.keys()
        resolved[purl] = {
            "package_url": purl,
            "relationship": "direct" if name in direct else "indirect",
            "scope": "runtime",
            "dependencies": sorted(purls[child] for child in children),
        }

    return {
        "version": 0,
        "sha": sha,
        "ref": ref,
        "job": {"correlator": "pyfskelec-wheel-runtime", "id": run_id},
        "detector": {
            "name": "pyfskelec wheel install",
            "version": "1",
            "url": "https://github.com/RenierM26/pyfskelec",
        },
        "scanned": datetime.now(UTC).isoformat(timespec="seconds"),
        # Use a logical manifest to supplement, not replace, manifest-based detection.
        "manifests": {
            "pyfskelec-wheel": {"name": "pyfskelec wheel runtime", "resolved": resolved}
        },
    }


def main() -> None:
    """Write the API payload without copying download URLs out of the pip report."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("install_report", type=Path)
    parser.add_argument("snapshot", type=Path)
    parser.add_argument("--sha", required=True)
    parser.add_argument("--ref", required=True)
    parser.add_argument("--run-id", required=True)
    args = parser.parse_args()
    try:
        report = json.loads(args.install_report.read_text(encoding="utf-8"))
        snapshot = build_snapshot(
            report, sha=args.sha, ref=args.ref, run_id=args.run_id
        )
    except (TypeError, ValueError, KeyError) as exc:
        parser.error(f"Invalid pip install report: {exc}")
    args.snapshot.write_text(json.dumps(snapshot, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
