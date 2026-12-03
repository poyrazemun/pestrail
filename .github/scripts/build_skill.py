"""Build the "testrail-qa" agent skill zip from skills/testrail-qa/ (stdlib only).

    python .github/scripts/build_skill.py OUT_DIR   -> writes OUT_DIR/pestrail-skill-X.Y.Z.zip

The zip holds one folder named like the skill (testrail-qa/) with SKILL.md at its top, the
layout the Claude apps expect when a skill is uploaded. Entries are written in a fixed order
with a fixed timestamp and LF line endings, so the same commit gives a zip with identical
contents on any operating system (the compressed bytes may differ with the zlib version).
"""

from __future__ import annotations

import sys
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import release_check

SKILL = "testrail-qa"
#: Path inside the zip -> path in the repository (relative to its root).
FILES = {
    f"{SKILL}/SKILL.md": f"skills/{SKILL}/SKILL.md",
    f"{SKILL}/LICENSE": "LICENSE",
}


def build(out_dir: Path, root: Path | None = None) -> Path:
    root = root or release_check.ROOT
    version = release_check.package_version(root)
    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / f"pestrail-skill-{version}.zip"
    with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, source in FILES.items():
            release_check.write_zip_entry(archive, name, (root / source).read_bytes())
    return target


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(__doc__, file=sys.stderr)
        return 2
    try:
        print(build(Path(argv[1])))
    except (release_check.ReleaseError, OSError) as exc:
        print(f"skill build failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
