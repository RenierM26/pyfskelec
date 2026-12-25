"""Offline tests for the release tag check used by the publish workflow."""

from __future__ import annotations

from io import BytesIO
from pathlib import Path
import subprocess
import sys
import tarfile
from zipfile import ZipFile

import pytest

_CHECKER = Path(__file__).resolve().parents[1] / "scripts" / "check_release.py"
_VERSION = "1.2.3"
_WHEEL = "pyfskelec-1.2.3-py3-none-any.whl"
_SOURCE = "pyfskelec-1.2.3.tar.gz"


def _metadata(version: str, *, name: str = "pyfskelec") -> bytes:
    return f"Metadata-Version: 2.4\nName: {name}\nVersion: {version}\n\n".encode()


def _write_wheel(directory: Path, version: str, *, name: str = "pyfskelec") -> None:
    with ZipFile(directory / _WHEEL, "w") as wheel:
        wheel.writestr(
            "pyfskelec-1.2.3.dist-info/METADATA", _metadata(version, name=name)
        )


def _write_source(directory: Path, version: str) -> None:
    with tarfile.open(directory / _SOURCE, "w:gz") as source:
        for entry, data in (
            ("PKG-INFO", _metadata(version)),
            ("pyfskelec.egg-info/PKG-INFO", _metadata("9.9.9")),
        ):
            member = tarfile.TarInfo(f"pyfskelec-1.2.3/{entry}")
            member.size = len(data)
            source.addfile(member, BytesIO(data))


@pytest.fixture
def distributions(tmp_path: Path) -> Path:
    """Create a matching wheel and source archive in a temporary directory."""
    _write_wheel(tmp_path, _VERSION)
    _write_source(tmp_path, _VERSION)
    return tmp_path


def _check(directory: Path, tag: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(_CHECKER), str(directory), f"--tag={tag}"],
        check=False,
        capture_output=True,
        text=True,
    )


def test_accepts_matching_distribution_metadata(distributions: Path) -> None:
    """Accept both archives when their project and version metadata match."""
    result = _check(distributions, _VERSION)

    assert result.returncode == 0, result.stderr
    assert "matches the wheel and source distribution" in result.stdout


@pytest.mark.parametrize("tag", ["1.2.4", ""], ids=["wrong-version", "empty-tag"])
def test_rejects_a_mismatched_or_empty_release_tag(
    distributions: Path, tag: str
) -> None:
    """Reject a blank tag or a tag that does not match the package version."""
    result = _check(distributions, tag)

    assert result.returncode == 1
    assert f"does not match release tag {tag!r}" in result.stderr


@pytest.mark.parametrize("artifact", [_WHEEL, _SOURCE], ids=["wheel", "source"])
def test_rejects_a_version_mismatch_in_either_archive(
    distributions: Path, artifact: str
) -> None:
    """Detect inconsistent versions in either distribution."""
    if artifact == _WHEEL:
        _write_wheel(distributions, "1.2.4")
    else:
        _write_source(distributions, "1.2.4")

    result = _check(distributions, _VERSION)

    assert result.returncode == 1
    assert (
        f"{artifact}: version '1.2.4' does not match release tag '1.2.3'"
        in result.stderr
    )


def test_rejects_a_missing_distribution(tmp_path: Path) -> None:
    """Require both a wheel and a source archive."""
    _write_wheel(tmp_path, _VERSION)

    result = _check(tmp_path, _VERSION)

    assert result.returncode == 1
    assert (
        "Expected exactly one wheel and one .tar.gz source distribution"
        in result.stderr
    )


def test_rejects_duplicate_distributions(distributions: Path) -> None:
    """Reject ambiguous directories containing duplicate distributions."""
    (distributions / "extra.whl").write_bytes((distributions / _WHEEL).read_bytes())

    result = _check(distributions, _VERSION)

    assert result.returncode == 1
    assert (
        "Expected exactly one wheel and one .tar.gz source distribution"
        in result.stderr
    )


def test_rejects_the_wrong_project_name(distributions: Path) -> None:
    """Verify the project name as well as the distribution version."""
    _write_wheel(distributions, _VERSION, name="different-project")

    result = _check(distributions, _VERSION)

    assert result.returncode == 1
    assert "expected one pyfskelec name and version" in result.stderr
