"""Check built pyfskelec distributions against a release tag without extracting them."""

from __future__ import annotations

import argparse
from email.parser import BytesParser
from pathlib import Path
import sys
import tarfile
from zipfile import BadZipFile, ZipFile


def _wheel_metadata(path: Path) -> bytes:
    with ZipFile(path) as wheel:
        members = [
            name
            for name in wheel.namelist()
            if name.count("/") == 1 and name.endswith(".dist-info/METADATA")
        ]
        if len(members) != 1:
            raise ValueError(f"{path.name}: expected exactly one wheel METADATA file")
        return wheel.read(members[0])


def _source_metadata(path: Path) -> bytes:
    with tarfile.open(path, "r:gz") as source:
        members = [
            member
            for member in source.getmembers()
            if member.isfile()
            and member.name.count("/") == 1
            and member.name.endswith("/PKG-INFO")
        ]
        if len(members) != 1:
            raise ValueError(
                f"{path.name}: expected exactly one top-level PKG-INFO file"
            )
        metadata = source.extractfile(members[0])
        if metadata is None:
            raise ValueError(f"{path.name}: could not read PKG-INFO")
        with metadata:
            return metadata.read()


def verify_distributions(directory: Path, tag: str) -> None:
    """Require one wheel and one source distribution with the expected name and version."""
    wheels = list(directory.glob("*.whl"))
    sources = list(directory.glob("*.tar.gz"))
    if len(wheels) != 1 or len(sources) != 1:
        raise ValueError(
            "Expected exactly one wheel and one .tar.gz source distribution"
        )

    for path, read_metadata in (
        (wheels[0], _wheel_metadata),
        (sources[0], _source_metadata),
    ):
        metadata = BytesParser().parsebytes(read_metadata(path), headersonly=True)
        versions = metadata.get_all("Version", [])
        if (
            metadata.get_all("Name", []) != ["pyfskelec"]
            or len(versions) != 1
            or not versions[0]
        ):
            raise ValueError(
                f"{path.name}: expected one pyfskelec name and version in metadata"
            )
        if versions[0] != tag:
            raise ValueError(
                f"{path.name}: version {versions[0]!r} does not match release tag {tag!r}"
            )


def main() -> int:
    """Run the local release preflight."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "directory", type=Path, help="Directory containing the built distributions"
    )
    parser.add_argument(
        "--tag", required=True, help="Expected GitHub release tag (for example 0.1.4)"
    )
    args = parser.parse_args()

    try:
        verify_distributions(args.directory, args.tag)
    except (OSError, ValueError, BadZipFile, tarfile.TarError) as exc:
        print(f"Release check failed: {exc}", file=sys.stderr)
        return 1

    print(f"Release tag {args.tag!r} matches the wheel and source distribution.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
