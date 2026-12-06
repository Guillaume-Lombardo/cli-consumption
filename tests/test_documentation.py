from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path
from urllib.parse import quote

import pytest

from cli_consumption.models import (
    CURRENT_SNAPSHOT_SCHEMA,
    MIN_SUPPORTED_SNAPSHOT_SCHEMA,
)

PROJECT_ROOT = Path(__file__).parents[1]
GIT = shutil.which("git") or "git"


@pytest.mark.parametrize(
    ("document", "pattern", "expected"),
    [
        (
            "architecture.md",
            r"accepts snapshot schemas\s+(\d+)\s+to\s+(\d+)",
            (MIN_SUPPORTED_SNAPSHOT_SCHEMA, CURRENT_SNAPSHOT_SCHEMA),
        ),
        (
            "privacy.md",
            r"supported snapshot schema range\s*\((\d+)\s+to\s+(\d+)\)",
            (MIN_SUPPORTED_SNAPSHOT_SCHEMA, CURRENT_SNAPSHOT_SCHEMA),
        ),
        (
            "privacy.md",
            r"The snapshot schema is\s+(\d+)\.",
            (CURRENT_SNAPSHOT_SCHEMA,),
        ),
        (
            "usage.md",
            r"Clients send strict snapshot schema version\s+(\d+)\.\s+"
            r"Collectors accept versions\s+(\d+)\s+to\s+(\d+)",
            (
                CURRENT_SNAPSHOT_SCHEMA,
                MIN_SUPPORTED_SNAPSHOT_SCHEMA,
                CURRENT_SNAPSHOT_SCHEMA,
            ),
        ),
    ],
)
def test_documented_snapshot_schemas_match_code(
    document: str, pattern: str, expected: tuple[int, ...]
) -> None:
    contents = (PROJECT_ROOT / "docs" / document).read_text(encoding="utf-8")
    match = re.search(pattern, contents)
    assert match, f"Missing snapshot schema statement in {document}"
    assert tuple(map(int, match.groups())) == expected


def _has_repository_reference(image: Path) -> bool:
    paths = subprocess.run(  # noqa: S603 - Fixed Git arguments with literal filename patterns.
        [
            GIT,
            "grep",
            "--untracked",
            "-IlzF",
            "-e",
            image.name,
            "-e",
            quote(image.name),
            "--",
            ".",
        ],
        cwd=PROJECT_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    if paths.returncode == 1:
        return False
    paths.check_returncode()

    repository_path = image.relative_to(PROJECT_ROOT).as_posix()
    for path in filter(None, paths.stdout.split("\0")):
        reference = PROJECT_ROOT / path
        relative_path = Path(os.path.relpath(image, reference.parent)).as_posix()
        contents = reference.read_text(encoding="utf-8", errors="replace")
        for target in {
            repository_path,
            f"/{repository_path}",
            relative_path,
            f"./{relative_path}",
        }:
            for spelling in {target, quote(target)}:
                # The leading slash also allows repository paths in GitHub URLs.
                prefix = r"(?<![\w.%/-])" if not target.startswith("/") else ""
                if re.search(rf"{prefix}{re.escape(spelling)}(?![\w.%/-])", contents):
                    return True
    return False


def test_documentation_pngs_have_repository_references() -> None:
    orphans = [
        image.relative_to(PROJECT_ROOT).as_posix()
        for image in sorted((PROJECT_ROOT / "docs" / "images").rglob("*"))
        if image.is_file()
        and image.suffix.lower() == ".png"
        and not _has_repository_reference(image)
    ]
    assert not orphans, "Unreferenced documentation PNGs:\n" + "\n".join(orphans)
