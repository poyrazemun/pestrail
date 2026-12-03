"""Create NEW test cases (opt-in). Registered only in write mode with
TESTRAIL_ALLOW_CASE_CREATION=true, which also requires TESTRAIL_ALLOWED_PROJECT_IDS.

Only TestRail's add_case is called: existing cases are never edited, moved or deleted, and
runs are not touched. Every case is validated before the first one is sent.
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from typing import TYPE_CHECKING, Annotated, Any

from pydantic import BaseModel, ConfigDict, Field

from .client import TestRailError
from .ids import parse_id, parse_optional_id
from .read_tools import OptSuiteId, ProjectId
from .scope import enforce_write_scope

if TYPE_CHECKING:
    from .server import Registry

#: Most cases per add_cases call (the user's limit: small, reviewable batches).
MAX_CASES_PER_CALL = 5
#: TestRail's limit for String fields (title, refs).
MAX_TITLE_CHARS = 250
MAX_REFS_CHARS = 250
MAX_ESTIMATE_CHARS = 64
#: Text fields have no TestRail limit; pestrail caps them like custom result fields.
MAX_TEXT_CHARS = 10_000
MAX_STEPS = 100
MAX_CUSTOM_FIELDS = 50
MAX_CUSTOM_KEY_CHARS = 64
#: Existing cases read from the section for the duplicate check.
MAX_DUPLICATE_SCAN = 5_000
#: Sections read to confirm the target section belongs to the project.
MAX_SECTIONS_SCAN = 10_000

#: Named parameters -> TestRail's standard field system names and field type IDs
#: (3 = Text, 10 = Steps).
PRECONDITIONS, STEPS_TEXT, EXPECTED, STEPS_LIST = (
    "custom_preconds",
    "custom_steps",
    "custom_expected",
    "custom_steps_separated",
)
TEXT_TYPE, STEPS_TYPE = 3, 10
_NAMED_FIELDS = frozenset({PRECONDITIONS, STEPS_TEXT, EXPECTED, STEPS_LIST})

CREATION_NOTE = (
    "Creates new test cases only; existing cases are never changed. Cases cannot be deleted "
    "through pestrail: remove a mistake in TestRail itself."
)


class Step(BaseModel):
    """One step of a case using the Steps template."""

    model_config = ConfigDict(extra="forbid")

    content: Annotated[str, Field(min_length=1, max_length=MAX_TEXT_CHARS)]
    expected: Annotated[str | None, Field(max_length=MAX_TEXT_CHARS)] = None


Title = Annotated[str, Field(min_length=1, max_length=MAX_TITLE_CHARS)]
Template = Annotated[
    int | str | None, Field(description="Template ID or name (see get_templates).")
]
CaseType = Annotated[
    int | str | None, Field(description="Case type ID or name (see get_case_types).")
]
Priority = Annotated[
    int | str | None, Field(description="Priority ID or name (see get_priorities).")
]
Estimate = Annotated[
    str | None, Field(max_length=MAX_ESTIMATE_CHARS, description="e.g. '30s', '1m 45s'.")
]
Refs = Annotated[
    str | None, Field(max_length=MAX_REFS_CHARS, description="References, e.g. 'JIRA-12'.")
]
Preconditions = Annotated[str | None, Field(max_length=MAX_TEXT_CHARS)]
Steps = Annotated[
    list[Step] | str | None,
    Field(description="A list of {content, expected} (Steps template) or one text."),
]
Expected = Annotated[
    str | None, Field(max_length=MAX_TEXT_CHARS, description="Expected result (text steps).")
]
SectionId = Annotated[int | str, Field(description="Section the case goes into.")]
AllowDuplicate = Annotated[
    bool, Field(description="Create even if the section already has a case with this title.")
]
DryRun = Annotated[
    bool, Field(description="Run every check and return the exact request, send nothing.")
]
CaseCustomFields = Annotated[
    dict[str, Any] | None,
    Field(description="Other case fields by system name (see get_case_fields)."),
]


class NewCase(BaseModel):
    """One new test case."""

    model_config = ConfigDict(extra="forbid")

    title: Title
    template: Template = None
    case_type: CaseType = None
    priority: Priority = None
    estimate: Estimate = None
    refs: Refs = None
    preconditions: Preconditions = None
    steps: Steps = None
    expected: Expected = None
    custom_fields: CaseCustomFields = None


# --------------------------------------------------------------------------- validation


def _normalize_title(title: str) -> str:
    return re.sub(r"\s+", " ", title).strip().casefold()


def _resolve(value: int | str, items: Sequence[dict[str, Any]], what: str) -> int:
    """An ID or a (case-insensitive) name -> the ID of an item that really exists."""
    if isinstance(value, bool):
        raise TestRailError(f"Invalid {what} {value!r}.")
    text = str(value).strip()
    for item in items:
        if not isinstance(item, dict) or "id" not in item:
            continue
        if text.isdigit() and int(text) == item["id"]:
            return int(item["id"])
        if str(item.get("name", "")).strip().casefold() == text.casefold():
            return int(item["id"])
    known = ", ".join(f"{i.get('id')}={i.get('name')}" for i in items if isinstance(i, dict))
    raise TestRailError(f"Unknown {what} {text[:60]!r}. Valid: {known or '(none)'}.")


def _applies(field: dict[str, Any], project_id: int, template_id: int | None) -> bool:
    """Whether an active case field is used in this project and template."""
    if field.get("is_active") is False:
        return False
    templates = field.get("template_ids")
    if (
        template_id is not None
        and not field.get("include_all")
        and isinstance(templates, list)
        and templates
        and template_id not in templates
    ):
        return False
    return _config_for(field, project_id) is not None


def _config_for(field: dict[str, Any], project_id: int) -> dict[str, Any] | None:
    """The field's configuration for this project (a project-specific one wins)."""
    configs = [c for c in field.get("configs") or [] if isinstance(c, dict)]
    for config in configs:
        context = config.get("context") or {}
        if project_id in (context.get("project_ids") or []):
            return config
    for config in configs:
        if (config.get("context") or {}).get("is_global"):
            return config
    return None


def _value_chars(value: Any) -> int:
    if isinstance(value, str):
        return len(value)
    try:
        return len(json.dumps(value, ensure_ascii=False, default=str))
    except (TypeError, ValueError) as exc:
        raise TestRailError(f"Field value could not be measured: {type(value).__name__}.") from exc


def build_case_body(
    case: NewCase,
    *,
    project_id: int,
    fields: Sequence[dict[str, Any]],
    templates: Sequence[dict[str, Any]],
    case_types: Sequence[dict[str, Any]],
    priorities: Sequence[dict[str, Any]],
) -> dict[str, Any]:
    """Validate one new case against this instance's real fields and build the add_case body.

    Every key must be a field that exists, is active and applies to the project and
    template; required fields must be present; sizes are capped. Nothing is sent here.
    """
    title = re.sub(r"\s+", " ", case.title).strip()
    if not title:
        raise TestRailError("A test case needs a title.")
    body: dict[str, Any] = {"title": title}

    template_id = None
    if case.template is not None and case.template != "":
        template_id = _resolve(case.template, templates, "template")
        body["template_id"] = template_id
    else:  # TestRail uses the project's default template
        default = next((t for t in templates if isinstance(t, dict) and t.get("is_default")), None)
        template_id = int(default["id"]) if default and "id" in default else None
    if case.case_type is not None and case.case_type != "":
        body["type_id"] = _resolve(case.case_type, case_types, "case type")
    if case.priority is not None and case.priority != "":
        body["priority_id"] = _resolve(case.priority, priorities, "priority")
    if case.estimate and case.estimate.strip():
        body["estimate"] = case.estimate.strip()
    if case.refs and case.refs.strip():
        body["refs"] = case.refs.strip()

    by_name = {
        str(f.get("system_name")): f for f in fields if isinstance(f, dict) and f.get("system_name")
    }

    def usable(system_name: str, label: str, type_id: int) -> None:
        field = by_name.get(system_name)
        if field is None or not _applies(field, project_id, template_id):
            raise TestRailError(
                f"This project/template has no {label} field ({system_name}). Check "
                "get_case_fields and get_templates, or choose another template."
            )
        if field.get("type_id") not in (None, type_id):
            raise TestRailError(
                f"{label} ({system_name}) has a different field type on this instance; pass "
                "it in custom_fields instead."
            )

    if case.preconditions and case.preconditions.strip():
        usable(PRECONDITIONS, "Preconditions", TEXT_TYPE)
        body[PRECONDITIONS] = case.preconditions
    if isinstance(case.steps, list):
        if not case.steps:
            raise TestRailError("steps is empty: give at least one step or leave it out.")
        if len(case.steps) > MAX_STEPS:
            raise TestRailError(f"At most {MAX_STEPS} steps per case ({len(case.steps)} given).")
        if case.expected:
            raise TestRailError(
                "With a list of steps, put each expected result in its step ('expected')."
            )
        usable(STEPS_LIST, "Steps", STEPS_TYPE)
        body[STEPS_LIST] = [
            {"content": s.content, **({"expected": s.expected} if s.expected else {})}
            for s in case.steps
        ]
    elif isinstance(case.steps, str) and case.steps.strip():
        if len(case.steps) > MAX_TEXT_CHARS:
            raise TestRailError(f"steps exceeds {MAX_TEXT_CHARS} characters.")
        usable(STEPS_TEXT, "Steps", TEXT_TYPE)
        body[STEPS_TEXT] = case.steps
    if case.expected and case.expected.strip():
        usable(EXPECTED, "Expected Result", TEXT_TYPE)
        body[EXPECTED] = case.expected

    custom = case.custom_fields or {}
    if len(custom) > MAX_CUSTOM_FIELDS:
        raise TestRailError(f"At most {MAX_CUSTOM_FIELDS} custom fields are allowed.")
    for key, value in custom.items():
        if len(key) > MAX_CUSTOM_KEY_CHARS or not key.startswith("custom_") or key == "custom_":
            raise TestRailError(
                f"Custom field key {key[:70]!r} must be a case field's system name starting "
                "with 'custom_' (see get_case_fields)."
            )
        if key in _NAMED_FIELDS and key in body:
            raise TestRailError(
                f"{key} is given twice (as a named parameter and in custom_fields)."
            )
        field = by_name.get(key)
        if field is None or not _applies(field, project_id, template_id):
            raise TestRailError(
                f"Unknown or unused case field {key!r} for this project/template (see "
                "get_case_fields)."
            )
        if _value_chars(value) > MAX_TEXT_CHARS:
            raise TestRailError(f"Custom field {key!r} exceeds {MAX_TEXT_CHARS} characters.")
        body[key] = value

    missing = [
        f"{f.get('label') or name} ({name})"
        for name, f in by_name.items()
        if name.startswith("custom_")
        and name not in body
        and _applies(f, project_id, template_id)
        and ((_config_for(f, project_id) or {}).get("options") or {}).get("is_required")
    ]
    if missing:
        raise TestRailError(
            "TestRail requires these fields for this project/template: "
            + ", ".join(sorted(missing))
            + ". Pass them in custom_fields (or the named parameters)."
        )
    return body


# --------------------------------------------------------------------------- tools


def register(reg: Registry) -> None:
    client = reg.client
    config = reg.config

    async def _prepare(
        project_id: int | str,
        section_id: int | str,
        suite_id: int | str | None,
        cases: Sequence[NewCase],
        allow_duplicate: bool,
    ) -> tuple[int, list[dict[str, Any]]]:
        pid = parse_id(project_id, "project")
        sec = parse_id(section_id, "section")
        sid = parse_optional_id(suite_id, "suite")
        if not cases:
            raise TestRailError("No test case given.")
        if len(cases) > MAX_CASES_PER_CALL:
            raise TestRailError(f"At most {MAX_CASES_PER_CALL} test cases per call.")
        # Write scope: project allowlist (required for case creation) and no run allowlist.
        if pid not in config.allowed_project_ids:
            allowed = ", ".join(str(i) for i in sorted(config.allowed_project_ids))
            raise TestRailError(
                f"Project {pid} is outside TESTRAIL_ALLOWED_PROJECT_IDS ({allowed or 'none'})."
            )
        await enforce_write_scope(client, config, project_id=pid)
        client.build_url("add_case", (sec,))  # method gate and ID checks, no request

        params = {"suite_id": sid} if sid else None
        sections, _ = await client.get_all(
            "get_sections", pid, key="sections", params=params, max_items=MAX_SECTIONS_SCAN
        )
        section = next((s for s in sections if isinstance(s, dict) and s.get("id") == sec), None)
        if section is None:
            raise TestRailError(
                f"Section {sec} is not in project {pid}"
                + (f" (suite {sid})" if sid else "")
                + ". Use get_sections to find it (projects with several suites need suite_id)."
            )

        fields = await client.get("get_case_fields") or []
        templates, _ = await client.get_page("get_templates", pid, key="templates")
        needs_types = any(c.case_type not in (None, "") for c in cases)
        needs_priorities = any(c.priority not in (None, "") for c in cases)
        case_types: list[Any] = []
        if needs_types:
            case_types, _ = await client.get_page("get_case_types", key="case_types")
        priorities = await client.get("get_priorities") if needs_priorities else []
        bodies = [
            build_case_body(
                case,
                project_id=pid,
                fields=fields,
                templates=templates,
                case_types=case_types or [],
                priorities=priorities or [],
            )
            for case in cases
        ]

        if not allow_duplicate:
            seen: set[str] = set()
            for body in bodies:
                key = _normalize_title(body["title"])
                if key in seen:
                    raise TestRailError(
                        f"Two new cases have the same title {body['title'][:80]!r}. Pass "
                        "allow_duplicate=true if that is intended."
                    )
                seen.add(key)
            existing, truncated = await client.get_all(
                "get_cases",
                pid,
                key="cases",
                params={"suite_id": section.get("suite_id") or sid, "section_id": sec},
                max_items=MAX_DUPLICATE_SCAN,
            )
            if truncated:
                raise TestRailError(
                    f"Section {sec} has more than {MAX_DUPLICATE_SCAN} cases, so duplicates "
                    "can't be checked. Pass allow_duplicate=true to create anyway."
                )
            titles = {
                _normalize_title(str(c.get("title", ""))) for c in existing if isinstance(c, dict)
            }
            clash = [b["title"] for b in bodies if _normalize_title(b["title"]) in titles]
            if clash:
                raise TestRailError(
                    f"Section {sec} already has a case titled {clash[0][:80]!r}. Pass "
                    "allow_duplicate=true if a second one is intended."
                )
        return sec, bodies

    def _preview(sec: int, bodies: list[dict[str, Any]]) -> dict[str, Any]:
        return {
            "dry_run": True,
            "requests": [
                {"http": "POST", "endpoint": f"add_case/{sec}", "body": b} for b in bodies
            ],
            "count": len(bodies),
            "note": "Dry run: nothing was sent to TestRail. Call again without dry_run to do it.",
        }

    def _created(case: Any, sec: int) -> dict[str, Any]:
        data = case if isinstance(case, dict) else {}
        case_id = data.get("id")
        return {
            "case_id": f"C{case_id}" if isinstance(case_id, int) else case_id,
            "title": data.get("title"),
            "section_id": data.get("section_id", sec),
        }

    @reg.write
    async def add_case(
        project_id: ProjectId,
        section_id: SectionId,
        title: Title,
        suite_id: OptSuiteId = None,
        template: Template = None,
        case_type: CaseType = None,
        priority: Priority = None,
        estimate: Estimate = None,
        refs: Refs = None,
        preconditions: Preconditions = None,
        steps: Steps = None,
        expected: Expected = None,
        custom_fields: CaseCustomFields = None,
        allow_duplicate: AllowDuplicate = False,
        dry_run: DryRun = False,
    ) -> dict[str, Any]:
        """Create ONE new test case in a section (existing cases are never changed).

        Only in projects allowed by TESTRAIL_ALLOWED_PROJECT_IDS. Fields are checked against
        this instance (get_case_fields); a title already in the section is refused unless
        allow_duplicate=true. Show the user a dry_run first and wait for their OK.
        """
        case = NewCase(
            title=title, template=template, case_type=case_type, priority=priority,
            estimate=estimate, refs=refs, preconditions=preconditions, steps=steps,
            expected=expected, custom_fields=custom_fields,
        )  # fmt: skip
        sec, bodies = await _prepare(project_id, section_id, suite_id, [case], allow_duplicate)
        if dry_run:
            return _preview(sec, bodies)
        created = await client.post("add_case", sec, body=bodies[0])
        return {"created": [_created(created, sec)], "note": CREATION_NOTE}

    @reg.write
    async def add_cases(
        project_id: ProjectId,
        section_id: SectionId,
        cases: Annotated[list[NewCase], Field(min_length=1, max_length=MAX_CASES_PER_CALL)],
        suite_id: OptSuiteId = None,
        allow_duplicate: AllowDuplicate = False,
        dry_run: DryRun = False,
    ) -> dict[str, Any]:
        """Create up to 5 new test cases in one section (existing cases are never changed).

        All cases are checked before the first is sent. If TestRail refuses one, the reply
        lists exactly which were created. Show the user a dry_run first and wait for their OK.
        """
        sec, bodies = await _prepare(project_id, section_id, suite_id, cases, allow_duplicate)
        if dry_run:
            return _preview(sec, bodies)
        created: list[dict[str, Any]] = []
        for index, body in enumerate(bodies):
            try:
                created.append(_created(await client.post("add_case", sec, body=body), sec))
            except TestRailError as exc:
                if not created:
                    raise
                return {
                    "created": created,
                    "failed": {"title": body["title"], "error": str(exc)},
                    "not_sent": [b["title"] for b in bodies[index + 1 :]],
                    "note": f"Stopped at case {index + 1} of {len(bodies)}. " + CREATION_NOTE,
                }
        return {"created": created, "count": len(created), "note": CREATION_NOTE}
