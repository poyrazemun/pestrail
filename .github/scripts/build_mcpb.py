"""Build the Claude Desktop extension (MCP Bundle) from mcpb/ (stdlib only).

    python .github/scripts/build_mcpb.py OUT_DIR [--exclude-newer YYYY-MM-DDTHH:MM:SSZ]
        -> writes OUT_DIR/pestrail-X.Y.Z.mcpb

An .mcpb file is a zip with manifest.json at its root. The bundle carries no pestrail code:
Claude Desktop runs server/main.py with uv, which installs the pinned release from PyPI.

--exclude-newer (used by the release workflow, right after the PyPI upload) writes
[tool.uv] exclude-newer into the bundled pyproject.toml: uv then installs pestrail's
dependencies as they were at release time, never a version published later, so a
dependency hijacked after the release cannot reach extension users.

Entries are written in a fixed order with a fixed timestamp and LF line endings, so the
same commit (and the same --exclude-newer value) gives a byte-identical bundle on any OS.
"""

from __future__ import annotations

import re
import sys
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import release_check

#: Path inside the bundle -> path in the repository (relative to its root).
FILES = {
    "manifest.json": "mcpb/manifest.json",
    "pyproject.toml": "mcpb/pyproject.toml",
    "server/main.py": "mcpb/server/main.py",
    "LICENSE": "LICENSE",
}
_FIXED_TIME = (1980, 1, 1, 0, 0, 0)
_TIMESTAMP_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")


def build(out_dir: Path, root: Path | None = None, *, exclude_newer: str | None = None) -> Path:
    root = root or release_check.ROOT
    version = release_check.package_version(root)
    release_check.check_bundle(version, root)
    if exclude_newer is not None and not _TIMESTAMP_RE.fullmatch(exclude_newer):
        raise ValueError(f"--exclude-newer must look like 2026-12-01T10:00:00Z: {exclude_newer!r}")
    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / f"pestrail-{version}.mcpb"
    with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED) as bundle:
        for name, source in FILES.items():
            data = (root / source).read_bytes().replace(b"\r\n", b"\n")
            if name == "pyproject.toml" and exclude_newer is not None:
                data = data.rstrip(b"\n") + (
                    b"\n\n# Added at release time (build_mcpb.py --exclude-newer): dependencies\n"
                    b"# are installed as they were when this release was published.\n"
                    b'[tool.uv]\nexclude-newer = "' + exclude_newer.encode("ascii") + b'"\n'
                )
            info = zipfile.ZipInfo(name, date_time=_FIXED_TIME)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            bundle.writestr(info, data)
    return target


def main(argv: list[str]) -> int:
    args = argv[1:]
    exclude_newer = None
    if len(args) == 3 and args[1] == "--exclude-newer":
        exclude_newer = args[2]
    elif len(args) != 1:
        print(__doc__, file=sys.stderr)
        return 2
    try:
        print(build(Path(args[0]), exclude_newer=exclude_newer))
    except (release_check.ReleaseError, OSError, KeyError, ValueError) as exc:
        print(f"bundle build failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
