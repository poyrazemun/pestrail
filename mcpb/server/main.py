"""Claude Desktop extension entry point: map the extension's settings onto pestrail.

Claude Desktop starts this with ``uv run`` (see manifest.json), passing the settings form as
environment variables, and the "Attachment folders" as separate arguments after
``--attachment-roots`` (one per folder; the documented way to pass a multi-value setting).

Settings left empty may reach us as an unsubstituted ``${user_config.x}`` placeholder;
those are treated as not set, so pestrail never sees a bogus value. A missing read-only
setting means read-only. pestrail settings the form doesn't offer are ignored when they
could weaken it (see FORM_VARIABLES / OPERATIONAL_VARIABLES).
"""

from __future__ import annotations

import os
import sys
from collections.abc import MutableMapping

ROOTS_FLAG = "--attachment-roots"
PLACEHOLDER = "${"
_OFF = {"0", "false", "no", "off"}
_ON = {"1", "true", "yes", "on"}

#: Settings that come from the form (manifest.json "env"); a test keeps the two in sync.
FORM_VARIABLES = frozenset(
    {
        "TESTRAIL_URL",
        "TESTRAIL_USERNAME",
        "TESTRAIL_API_KEY",
        "TESTRAIL_READ_ONLY",
        "TESTRAIL_ALLOWED_PROJECT_IDS",
        "TESTRAIL_ALLOWED_RUN_IDS",
        "PESTRAIL_TOOLSETS",
        "PESTRAIL_ENV_FILE",
        "TESTRAIL_ALLOW_CASE_CREATION",
    }
)
#: Harmless settings a user may still set in their environment (timeouts, logging, a
#: company CA certificate). Nothing here can widen what Claude may upload or where the key
#: is sent.
OPERATIONAL_VARIABLES = frozenset(
    {
        "TESTRAIL_TIMEOUT",
        "TESTRAIL_UPLOAD_TIMEOUT",
        "TESTRAIL_CA_BUNDLE",
        "PESTRAIL_LOG_LEVEL",
        "PESTRAIL_MAX_OUTPUT_CHARS",
    }
)

#: pestrail's own message names environment variables the extension user never sees.
NO_FOLDERS_MESSAGE = (
    "pestrail extension: Read-only is off, but no Attachment folder is set. pestrail does not "
    "start in this state, so Claude cannot upload arbitrary files from your computer. In "
    "Claude Desktop open Settings > Extensions > pestrail and either add at least one "
    "Attachment folder or turn Read-only back on, then Save."
)
NO_PROJECTS_FOR_CASES_MESSAGE = (
    "pestrail extension: Allow creating test cases is on, but Allowed projects is empty. "
    "Test cases may only be created in projects you name. In Claude Desktop open Settings > "
    "Extensions > pestrail and fill in Allowed projects (or turn Allow creating test cases "
    "off), then Save."
)
RUNS_WITH_CASES_MESSAGE = (
    "pestrail extension: Allow creating test cases is on, but Allowed runs is set. Test cases "
    "don't belong to a run, so they could never be created. In Claude Desktop open Settings > "
    "Extensions > pestrail and either clear Allowed runs (keep Allowed projects) or turn "
    "Allow creating test cases off, then Save."
)
#: Form field titles (manifest.json), used in messages instead of environment variable names.
PROJECTS, RUNS, TOOL_GROUPS = "Allowed projects", "Allowed runs", "Tool groups"
FIX_IT = "In Claude Desktop open Settings > Extensions > pestrail, correct it, then Save."


def _is_set(value: str) -> bool:
    return bool(value.strip()) and PLACEHOLDER not in value


def prepare_environment(argv: list[str], env: MutableMapping[str, str]) -> str | None:
    """Keep only the form's settings (plus harmless operational ones), drop unsubstituted
    placeholders, and turn the folder arguments into an env var.

    Returns a problem message in the form's terms, or None.
    """
    for name in [k for k in env if k.startswith(("TESTRAIL_", "PESTRAIL_"))]:
        # Anything else (e.g. TESTRAIL_ALLOW_ANY_ATTACHMENT_PATH, TESTRAIL_ALLOW_HTTP or
        # TESTRAIL_ATTACHMENT_ROOTS set globally for another setup) must not quietly weaken
        # what the form promises: only the chosen folders, https only.
        if name not in FORM_VARIABLES | OPERATIONAL_VARIABLES or not _is_set(env[name]):
            del env[name]
    # The form's "Read-only" defaults to on; if its value is missing, stay read-only.
    env.setdefault("TESTRAIL_READ_ONLY", "true")
    if ROOTS_FLAG in argv:
        roots = [r for r in argv[argv.index(ROOTS_FLAG) + 1 :] if _is_set(r)]
        unusable = [r for r in roots if os.pathsep in r]
        if unusable:
            # The folders are joined with os.pathsep; such a name would be split in two.
            return (
                f"pestrail extension: the Attachment folder {unusable[0]!r} contains "
                f"{os.pathsep!r}, which pestrail cannot use in a folder name. Choose a folder "
                f"without it. {FIX_IT}"
            )
        if roots:
            env["TESTRAIL_ATTACHMENT_ROOTS"] = os.pathsep.join(roots)
    return None


def setup_problem(env: MutableMapping[str, str]) -> str | None:
    """A settings combination pestrail would refuse, explained in the form's terms."""
    write_mode = env.get("TESTRAIL_READ_ONLY", "true").strip().lower() in _OFF
    if write_mode and not env.get("TESTRAIL_ATTACHMENT_ROOTS"):
        return NO_FOLDERS_MESSAGE
    creating = env.get("TESTRAIL_ALLOW_CASE_CREATION", "").strip().lower() in _ON
    if write_mode and creating and not env.get("TESTRAIL_ALLOWED_PROJECT_IDS"):
        return NO_PROJECTS_FOR_CASES_MESSAGE
    if write_mode and creating and env.get("TESTRAIL_ALLOWED_RUN_IDS"):
        return RUNS_WITH_CASES_MESSAGE
    return invalid_setting(env)


def invalid_setting(env: MutableMapping[str, str]) -> str | None:
    """Check the free-text settings with pestrail's own rules, naming the form field."""
    from pestrail.config import ConfigError, parse_allowed_ids, parse_toolsets

    checks = (
        ("TESTRAIL_ALLOWED_PROJECT_IDS", lambda v: parse_allowed_ids(v, "project", PROJECTS)),
        ("TESTRAIL_ALLOWED_RUN_IDS", lambda v: parse_allowed_ids(v, "run", RUNS)),
        ("PESTRAIL_TOOLSETS", lambda v: parse_toolsets(v, TOOL_GROUPS)),
    )
    for name, check in checks:
        if name in env:
            try:
                check(env[name])
            except ConfigError as exc:
                return f"pestrail extension: {exc} {FIX_IT}"
    return None


def main() -> None:
    problem = prepare_environment(sys.argv[1:], os.environ) or setup_problem(os.environ)
    if problem:
        print(problem, file=sys.stderr)  # shown in Claude Desktop's extension log
        sys.exit(2)

    from pestrail.__main__ import main as run_pestrail

    run_pestrail([])


if __name__ == "__main__":
    main()
