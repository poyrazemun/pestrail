"""The release workflow's checks (.github/scripts/release_check.py) and workflow hygiene.

Skipped when run from the sdist, which does not include .github/.
"""

from __future__ import annotations

import importlib.util
import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / ".github" / "scripts" / "release_check.py"
WORKFLOWS = ROOT / ".github" / "workflows"

if not SCRIPT.exists():  # pragma: no cover - sdist
    pytest.skip("release files are not in the sdist", allow_module_level=True)

_spec = importlib.util.spec_from_file_location("release_check", SCRIPT)
assert _spec and _spec.loader
rc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rc)

CHANGELOG = """# Changelog

## 0.3.0 (2026-12-01)

### Added

- Something new.

## 0.2.0 (2026-11-17)

- Older.
"""


def make_repo(
    tmp_path: Path,
    version: str = "0.3.0",
    changelog: str = CHANGELOG,
    *,
    bundle_version: str | None = None,
    pin: str | None = None,
    server: dict[str, object] | None = None,
    readme: str | None = None,
) -> Path:
    (tmp_path / "src" / "pestrail").mkdir(parents=True)
    (tmp_path / "src" / "pestrail" / "__init__.py").write_text(
        f'"""pestrail."""\n\n__version__ = "{version}"\n', encoding="utf-8"
    )
    (tmp_path / "CHANGELOG.md").write_text(changelog, encoding="utf-8")
    bundle = tmp_path / "mcpb"
    bundle.mkdir()
    bundle_version = bundle_version or version
    (bundle / "manifest.json").write_text(
        f'{{"name": "pestrail", "version": "{bundle_version}"}}', encoding="utf-8"
    )
    (bundle / "pyproject.toml").write_text(
        f'[project]\nname = "pestrail-mcpb"\nversion = "{bundle_version}"\n'
        f'dependencies = ["{pin or "pestrail==" + version}"]\n',
        encoding="utf-8",
    )
    (tmp_path / "server.json").write_text(json.dumps(server or _server(version)), "utf-8")
    marker = f"<!-- mcp-name: {rc.REGISTRY_NAME} -->"
    (tmp_path / "README.md").write_text(
        readme if readme is not None else f"# pestrail\n\n{marker}\n\nText.\n", "utf-8"
    )
    return tmp_path


def _server(version: str = "0.3.0", **changes: object) -> dict[str, object]:
    """A server.json for ``version``; package_<key>=... changes the package entry."""
    package: dict[str, object] = {"registryType": "pypi", "identifier": "pestrail"}
    package["version"] = version
    server: dict[str, object] = {"name": rc.REGISTRY_NAME, "version": version}
    server["packages"] = [package]
    for key, value in changes.items():
        if key.startswith("package_"):
            package[key.removeprefix("package_")] = value
        else:
            server[key] = value
    return server


def test_matching_tag_passes(tmp_path):
    assert rc.check("v0.3.0", make_repo(tmp_path)) == "0.3.0"


@pytest.mark.parametrize(
    ("tag", "version", "changelog", "message"),
    [
        ("v0.4.0", "0.3.0", CHANGELOG, "does not match __version__"),
        ("0.3.0", "0.3.0", CHANGELOG, "is not vX.Y.Z"),
        ("v0.3", "0.3", CHANGELOG, "is not vX.Y.Z"),
        ("v0.3.0-rc1", "0.3.0", CHANGELOG, "is not vX.Y.Z"),
        ("v0.3.0", "0.3.0", "# Changelog\n\n## 0.2.0 (2026-11-17)\n\n- x\n", "has no"),
        ("v0.3.0", "0.3.0", "# Changelog\n\n## 0.3.0\n\n- undated\n", "has no"),
        ("v0.3.0", "0.3.0", "## 0.3.0 (2026-12-01)\n\n## 0.2.0 (2026-11-17)\n", "is empty"),
    ],
)
def test_bad_release_is_refused(tmp_path, tag, version, changelog, message):
    with pytest.raises(rc.ReleaseError, match=message):
        rc.check(tag, make_repo(tmp_path, version, changelog))


@pytest.mark.parametrize(
    ("bundle_version", "pin", "message"),
    [
        ("0.2.0", None, "manifest.json version is '0.2.0'"),
        (None, "pestrail==0.2.0", "dependencies are"),
        (None, "pestrail>=0.3.0", "dependencies are"),  # must be an exact pin
    ],
)
def test_extension_bundle_must_match_the_version(tmp_path, bundle_version, pin, message):
    repo = make_repo(tmp_path, bundle_version=bundle_version, pin=pin)
    with pytest.raises(rc.ReleaseError, match=message):
        rc.check("v0.3.0", repo)


@pytest.mark.parametrize(
    ("server", "message"),
    [
        (_server(version="0.2.0"), "version is '0.2.0'"),
        (_server(package_version="0.2.0"), "package version is '0.2.0'"),
        (_server(name="io.github.someone-else/pestrail"), "name is"),
        (_server(package_identifier="other"), "exactly the pestrail package"),
        (_server(packages=[]), "exactly the pestrail package"),
    ],
)
def test_server_json_must_match_the_version(tmp_path, server, message):
    repo = make_repo(tmp_path, server=server)
    with pytest.raises(rc.ReleaseError, match=message):
        rc.check("v0.3.0", repo)


@pytest.mark.parametrize(
    "readme",
    [
        "# pestrail\n\nNo marker.\n",
        "# pestrail\n\n<!-- mcp-name: io.github.someone-else/pestrail -->\n",
        "# pestrail\n\nSee <!-- mcp-name: io.github.poyrazemun/pestrail -->.\n",  # not own line
    ],
)
def test_readme_must_prove_package_ownership(tmp_path, readme):
    with pytest.raises(rc.ReleaseError, match=r"README\.md has no"):
        rc.check("v0.3.0", make_repo(tmp_path, readme=readme))


def test_notes_are_the_section_plus_disclaimer(tmp_path):
    text = rc.notes("0.3.0", make_repo(tmp_path))
    assert text.startswith("### Added\n\n- Something new.")
    assert "Older" not in text and "## 0.3.0" not in text
    assert text.rstrip().endswith(rc.DISCLAIMER)
    assert "not affiliated with or endorsed by TestRail" in rc.DISCLAIMER


def test_cli_exit_codes(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(rc, "ROOT", make_repo(tmp_path))
    assert rc.main(["x", "check", "v0.3.0"]) == 0
    assert capsys.readouterr().out == "0.3.0\n"
    assert rc.main(["x", "check", "v9.9.9"]) == 1
    assert "release check failed" in capsys.readouterr().err
    assert rc.main(["x", "bogus"]) == 2


def test_this_repo_is_consistent():
    # __version__ always has a dated CHANGELOG section: bump both in the same commit.
    version = rc.package_version()
    assert rc.check(f"v{version}") == version


# ----------------------------------------------------------------- workflow hygiene


@pytest.mark.parametrize("workflow", sorted(WORKFLOWS.glob("*.yml")), ids=lambda p: p.name)
def test_actions_are_pinned_to_commit_shas(workflow):
    uses = re.findall(r"^\s*-?\s*uses:\s*(\S+)", workflow.read_text("utf-8"), re.MULTILINE)
    assert uses, workflow
    for ref in uses:
        assert re.fullmatch(r"[\w.-]+/[\w./-]+@[0-9a-f]{40}", ref), f"{workflow.name}: {ref}"


def _release_jobs() -> dict[str, str]:
    """Job name -> its block of release.yml (jobs are the 2-space-indented keys)."""
    text = (WORKFLOWS / "release.yml").read_text("utf-8").replace("\r\n", "\n")
    body = text.split("\njobs:\n", 1)[1]
    parts = re.split(r"^  ([\w-]+):[ \t]*$", body, flags=re.MULTILINE)
    return dict(zip(parts[1::2], parts[2::2], strict=True))


def test_release_permissions_are_minimal():
    text = (WORKFLOWS / "release.yml").read_text("utf-8").replace("\r\n", "\n")
    assert re.search(r"^permissions: \{\}$", text, re.MULTILINE)  # nothing by default
    jobs = _release_jobs()
    assert set(jobs) == {"build", "publish", "draft-release", "publish-registry"}
    # OIDC tokens only where something is published: PyPI and the MCP Registry.
    with_oidc = {name for name, block in jobs.items() if "id-token: write" in block}
    assert with_oidc == {"publish", "publish-registry"}
    assert {name for name, block in jobs.items() if "contents: write" in block} == {"draft-release"}
    assert "persist-credentials: false" in text
    assert "environment:\n      name: pypi" in jobs["publish"]


def test_registry_publish_runs_after_pypi_with_a_verified_publisher():
    job = _release_jobs()["publish-registry"]
    assert "needs: [build, publish]" in job  # the registry checks the README on PyPI
    assert re.search(r"MCP_PUBLISHER_VERSION: v\d+\.\d+\.\d+$", job, re.MULTILINE)
    assert re.search(r"MCP_PUBLISHER_SHA256: [0-9a-f]{64}$", job, re.MULTILINE)
    assert "releases/latest" not in job  # a pinned release, never the mutable "latest"
    assert "sha256sum --check --strict" in job
    assert "cosign verify-blob" in job
    assert "registry/.github/workflows/release.yml@refs/tags/${MCP_PUBLISHER_VERSION}" in job
    assert job.index("Wait until PyPI serves this version") < job.index("mcp-publisher publish")
    assert "./mcp-publisher login github-oidc" in job


def test_registry_validation_runs_before_anything_is_uploaded():
    assert "registry_validate.py server.json" in _release_jobs()["build"]
