"""Claude Desktop extension (mcpb/): launcher, manifest rules and bundle build.

Skipped when run from the sdist, which does not include mcpb/ or .github/.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import zipfile
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[1]
BUNDLE = ROOT / "mcpb"
BUILD_SCRIPT = ROOT / ".github" / "scripts" / "build_mcpb.py"

if not (BUNDLE / "manifest.json").exists() or not BUILD_SCRIPT.exists():  # pragma: no cover
    pytest.skip("extension files are not in the sdist", allow_module_level=True)


def _load(name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


launcher = _load("mcpb_launcher", BUNDLE / "server" / "main.py")
build_mcpb = _load("build_mcpb", BUILD_SCRIPT)
MANIFEST = json.loads((BUNDLE / "manifest.json").read_text("utf-8"))


# ----------------------------------------------------------------- launcher


def test_settings_from_the_form_are_kept():
    env = {"TESTRAIL_URL": "https://x.invalid", "TESTRAIL_READ_ONLY": "false", "PATH": "p"}
    launcher.prepare_environment(["--attachment-roots", "/a", "/b"], env)
    assert env == {
        "TESTRAIL_URL": "https://x.invalid",
        "TESTRAIL_READ_ONLY": "false",
        "PATH": "p",
        "TESTRAIL_ATTACHMENT_ROOTS": os.pathsep.join(["/a", "/b"]),
    }


def test_unsubstituted_or_empty_settings_count_as_unset():
    env = {
        "TESTRAIL_URL": "https://x.invalid",
        "TESTRAIL_ALLOWED_RUN_IDS": "${user_config.allowed_run_ids}",
        "PESTRAIL_LOG_LEVEL": "  ",
        "OTHER": "${keep_me}",  # not ours: left alone
    }
    launcher.prepare_environment(["--attachment-roots", "${user_config.attachment_roots}"], env)
    assert "TESTRAIL_ALLOWED_RUN_IDS" not in env and "PESTRAIL_LOG_LEVEL" not in env
    assert "TESTRAIL_ATTACHMENT_ROOTS" not in env
    assert env["OTHER"] == "${keep_me}"


@pytest.mark.parametrize("value", [None, "", "${user_config.read_only}"])
def test_missing_read_only_setting_means_read_only(value):
    # pestrail alone would default to read-write when the variable is unset.
    env = {} if value is None else {"TESTRAIL_READ_ONLY": value}
    launcher.prepare_environment([], env)
    assert env["TESTRAIL_READ_ONLY"] == "true"


def test_no_folder_arguments():
    env: dict[str, str] = {}
    launcher.prepare_environment(["--attachment-roots"], env)
    assert "TESTRAIL_ATTACHMENT_ROOTS" not in env


@pytest.mark.parametrize(
    ("read_only", "roots", "problem"),
    [
        ("false", [], True),  # seen live: Read-only off, no folder added
        ("off", [], True),
        ("false", ["/logs"], False),
        ("true", [], False),
        (None, [], False),  # missing = read-only
    ],
)
def test_write_mode_without_folders_is_explained_in_form_terms(read_only, roots, problem):
    env = {} if read_only is None else {"TESTRAIL_READ_ONLY": read_only}
    launcher.prepare_environment(["--attachment-roots", *roots], env)
    message = launcher.setup_problem(env)
    assert (message is not None) == problem
    if message:
        assert "Attachment folder" in message and "Read-only" in message
        assert "TESTRAIL_" not in message  # no environment-variable jargon


def test_settings_the_form_does_not_offer_are_ignored():
    # Set globally for another pestrail setup: must not weaken the extension's promises.
    env = {
        "TESTRAIL_READ_ONLY": "false",
        "TESTRAIL_ALLOW_ANY_ATTACHMENT_PATH": "true",
        "TESTRAIL_ALLOW_HTTP": "true",
        "TESTRAIL_ATTACHMENT_ROOTS": "/home/me",
        "PESTRAIL_SOMETHING_NEW": "x",
        "TESTRAIL_TIMEOUT": "60",  # harmless: kept
        "TESTRAIL_CA_BUNDLE": "/etc/company-ca.pem",  # harmless: kept
        "HTTPS_PROXY": "http://proxy.invalid:3128",  # not ours: left alone
    }
    assert launcher.prepare_environment(["--attachment-roots", "/logs"], env) is None
    assert env == {
        "TESTRAIL_READ_ONLY": "false",
        "TESTRAIL_TIMEOUT": "60",
        "TESTRAIL_CA_BUNDLE": "/etc/company-ca.pem",
        "HTTPS_PROXY": "http://proxy.invalid:3128",
        "TESTRAIL_ATTACHMENT_ROOTS": "/logs",  # only the folder chosen in the form
    }


def test_any_path_escape_hatch_cannot_replace_the_folders():
    env = {"TESTRAIL_READ_ONLY": "false", "TESTRAIL_ALLOW_ANY_ATTACHMENT_PATH": "true"}
    assert launcher.prepare_environment(["--attachment-roots"], env) is None
    assert launcher.setup_problem(env) == launcher.NO_FOLDERS_MESSAGE


def test_case_creation_toggle_is_off_by_default():
    field = MANIFEST["user_config"]["allow_case_creation"]
    assert field["type"] == "boolean" and field["default"] is False
    env = MANIFEST["server"]["mcp_config"]["env"]
    assert env["TESTRAIL_ALLOW_CASE_CREATION"] == "${user_config.allow_case_creation}"


@pytest.mark.parametrize(
    ("extra", "expected"),
    [
        ({}, "NO_PROJECTS_FOR_CASES_MESSAGE"),
        ({"TESTRAIL_ALLOWED_PROJECT_IDS": "3", "TESTRAIL_ALLOWED_RUN_IDS": "R5"},
         "RUNS_WITH_CASES_MESSAGE"),
        ({"TESTRAIL_ALLOWED_PROJECT_IDS": "3"}, None),
    ],
)  # fmt: skip
def test_case_creation_requirements_in_form_terms(extra, expected):
    env = {"TESTRAIL_READ_ONLY": "false", "TESTRAIL_ALLOW_CASE_CREATION": "true", **extra}
    assert launcher.prepare_environment(["--attachment-roots", "/logs"], env) is None
    message = launcher.setup_problem(env)
    assert message == (getattr(launcher, expected) if expected else None)
    if message:
        assert "Allow creating test cases" in message and "TESTRAIL_" not in message


def test_case_creation_toggle_is_harmless_in_read_only_mode():
    env = {"TESTRAIL_READ_ONLY": "true", "TESTRAIL_ALLOW_CASE_CREATION": "true"}
    launcher.prepare_environment([], env)
    assert launcher.setup_problem(env) is None


def test_form_variables_match_the_manifest():
    assert set(MANIFEST["server"]["mcp_config"]["env"]) == launcher.FORM_VARIABLES
    risky = {
        "TESTRAIL_ALLOW_ANY_ATTACHMENT_PATH",
        "TESTRAIL_ALLOW_HTTP",
        "TESTRAIL_ATTACHMENT_ROOTS",
    }
    assert not risky & (launcher.FORM_VARIABLES | launcher.OPERATIONAL_VARIABLES)


def test_folder_name_with_the_path_separator_is_refused():
    env: dict[str, str] = {"TESTRAIL_READ_ONLY": "false"}
    bad = f"/data/a{os.pathsep}b"
    message = launcher.prepare_environment(["--attachment-roots", "/logs", bad], env)
    assert message is not None and "Attachment folder" in message and "TESTRAIL_" not in message
    assert "TESTRAIL_ATTACHMENT_ROOTS" not in env  # nothing half-applied


@pytest.mark.parametrize(
    ("name", "value", "field"),
    [
        ("TESTRAIL_ALLOWED_PROJECT_IDS", "3, abc", "Allowed projects"),
        ("TESTRAIL_ALLOWED_PROJECT_IDS", "R56", "Allowed projects"),  # a run, not a project
        ("TESTRAIL_ALLOWED_RUN_IDS", "C12", "Allowed runs"),  # a case, not a run
        ("TESTRAIL_ALLOWED_RUN_IDS", "0", "Allowed runs"),
        ("PESTRAIL_TOOLSETS", "attachments, everything", "Tool groups"),
    ],
)
def test_invalid_text_settings_are_explained_in_form_terms(name, value, field):
    env = {"TESTRAIL_READ_ONLY": "true", name: value}
    launcher.prepare_environment([], env)
    message = launcher.setup_problem(env)
    assert message is not None
    assert message.startswith(f"pestrail extension: {field}")
    assert "Settings > Extensions > pestrail" in message
    assert "TESTRAIL_" not in message and "PESTRAIL_" not in message


def test_valid_text_settings_start_normally():
    env = {
        "TESTRAIL_READ_ONLY": "false",
        "TESTRAIL_ALLOWED_PROJECT_IDS": "3, P7",
        "TESTRAIL_ALLOWED_RUN_IDS": "R56,78",
        "PESTRAIL_TOOLSETS": "core, history",
        "PESTRAIL_LOG_LEVEL": "${user_config.unused}",
    }
    launcher.prepare_environment(["--attachment-roots", "/logs"], env)
    assert launcher.setup_problem(env) is None
    assert env["TESTRAIL_ALLOWED_PROJECT_IDS"] == "3, P7"  # passed on unchanged


def test_empty_text_settings_are_not_checked():
    env = {
        "TESTRAIL_ALLOWED_PROJECT_IDS": "${user_config.allowed_project_ids}",
        "TESTRAIL_ALLOWED_RUN_IDS": "",
        "PESTRAIL_TOOLSETS": "${user_config.toolsets}",
    }
    launcher.prepare_environment([], env)
    assert env == {"TESTRAIL_READ_ONLY": "true"}
    assert launcher.setup_problem(env) is None


# ----------------------------------------------------------------- manifest


def test_manifest_basics():
    assert MANIFEST["manifest_version"] == "0.4"
    assert MANIFEST["name"] == "pestrail"
    server = MANIFEST["server"]
    assert server["type"] == "uv"
    assert server["entry_point"] in build_mcpb.FILES
    assert server["mcp_config"]["command"] == "uv"
    assert set(MANIFEST["compatibility"]["platforms"]) == {"darwin", "win32", "linux"}


def test_every_placeholder_refers_to_a_setting():
    config = MANIFEST["user_config"]
    text = json.dumps(MANIFEST["server"])
    used = set(re.findall(r"\$\{user_config\.(\w+)\}", text))
    assert used == set(config)  # nothing undefined, nothing unused


def test_settings_form_is_safe_by_default():
    config = MANIFEST["user_config"]
    assert config["testrail_api_key"]["sensitive"] is True  # masked, stored securely
    for key in ("testrail_url", "testrail_username", "testrail_api_key"):
        assert config[key]["required"] is True
    assert config["read_only"] == {**config["read_only"], "type": "boolean", "default": True}
    roots = config["attachment_roots"]
    assert roots["type"] == "directory" and roots["multiple"] is True
    # Folders go through args (documented: one argument per folder), not an env var.
    args = MANIFEST["server"]["mcp_config"]["args"]
    assert args[-2:] == ["--attachment-roots", "${user_config.attachment_roots}"]
    assert "TESTRAIL_ATTACHMENT_ROOTS" not in MANIFEST["server"]["mcp_config"]["env"]
    # Only the form counts: a personal .env file must not add settings the form hides.
    assert MANIFEST["server"]["mcp_config"]["env"]["PESTRAIL_ENV_FILE"] == "none"


@pytest.mark.parametrize(
    ("setting", "variable", "title"),
    [
        ("allowed_project_ids", "TESTRAIL_ALLOWED_PROJECT_IDS", launcher.PROJECTS),
        ("allowed_run_ids", "TESTRAIL_ALLOWED_RUN_IDS", launcher.RUNS),
        ("toolsets", "PESTRAIL_TOOLSETS", launcher.TOOL_GROUPS),
    ],
)
def test_optional_text_settings(setting, variable, title):
    field = MANIFEST["user_config"][setting]
    assert field["type"] == "string" and field["required"] is False and "default" not in field
    # The launcher's messages use the title the user sees in the form.
    assert field["title"] == title
    env = MANIFEST["server"]["mcp_config"]["env"]
    assert env[variable] == f"${{user_config.{setting}}}"


def test_manifest_has_only_known_top_level_fields():
    # The v0.4 schema rejects unknown top-level keys (additionalProperties: false).
    known = {
        "$schema", "manifest_version", "name", "display_name", "version", "description",
        "long_description", "author", "repository", "homepage", "documentation", "support",
        "icon", "icons", "screenshots", "localization", "server", "tools", "tools_generated",
        "prompts", "prompts_generated", "keywords", "license", "privacy_policies",
        "compatibility", "user_config", "_meta",
    }  # fmt: skip
    assert set(MANIFEST) <= known


# ----------------------------------------------------------------- build


def test_release_bundle_freezes_dependencies_at_release_time(tmp_path):
    stamp = "2026-12-01T10:00:00Z"
    bundle = build_mcpb.build(tmp_path, exclude_newer=stamp)
    with zipfile.ZipFile(bundle) as archive:
        pyproject = archive.read("pyproject.toml").decode("utf-8")
    assert f'[tool.uv]\nexclude-newer = "{stamp}"\n' in pyproject
    original = (BUNDLE / "pyproject.toml").read_text("utf-8").replace("\r\n", "\n")
    assert pyproject.startswith(original.rstrip("\n"))  # the repo file, plus the addition
    # Same commit + same stamp = same bytes.
    assert (
        build_mcpb.build(tmp_path / "again", exclude_newer=stamp).read_bytes()
        == bundle.read_bytes()
    )


@pytest.mark.parametrize("stamp", ["2026-12-01", "now", "2026-12-01T10:00:00+02:00", '"; x="1'])
def test_exclude_newer_must_be_a_utc_timestamp(tmp_path, stamp):
    with pytest.raises(ValueError, match="exclude-newer"):
        build_mcpb.build(tmp_path, exclude_newer=stamp)


def test_release_workflow_freezes_the_extension_dependencies():
    workflow = (ROOT / ".github" / "workflows" / "release.yml").read_text("utf-8")
    assert '--exclude-newer "$(date -u +%Y-%m-%dT%H:%M:%SZ)"' in workflow


def test_bundle_has_lf_line_endings_on_every_os(tmp_path):
    with zipfile.ZipFile(build_mcpb.build(tmp_path)) as archive:
        for name in archive.namelist():
            assert b"\r\n" not in archive.read(name), name


def test_bundle_contents_and_reproducibility(tmp_path):
    first = build_mcpb.build(tmp_path / "a")
    second = build_mcpb.build(tmp_path / "b")
    assert first.name == f"pestrail-{MANIFEST['version']}.mcpb"
    assert first.read_bytes() == second.read_bytes()  # same commit, same bytes
    with zipfile.ZipFile(first) as bundle:
        assert bundle.namelist() == list(build_mcpb.FILES)
        assert json.loads(bundle.read("manifest.json")) == MANIFEST
        assert b"pestrail==" in bundle.read("pyproject.toml")
        # No code or secrets from the repository ride along.
        assert not any(n.startswith(("src/", "tests/", ".")) for n in bundle.namelist())
