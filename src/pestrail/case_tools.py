"""Create NEW test cases (opt-in). Registered only in write mode with
TESTRAIL_ALLOW_CASE_CREATION=true, which also requires TESTRAIL_ALLOWED_PROJECT_IDS.

Only TestRail's add_case is called: existing cases are never edited, moved or deleted, and
runs are not touched. Every case is validated before the first one is sent.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Sequence
from typing import TYPE_CHECKING, Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr, ValidationError

from .client import TestRailError
from .ids import MAX_ID_DIGITS, parse_id, parse_optional_id
from .read_tools import OptSuiteId, ProjectId
from .scope import enforce_write_scope
from .serialize import to_json_text
from .write_tools import DRY_RUN_NOTE, DryRun, check_custom_keys, value_chars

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
#: Existing cases read from the section for the duplicate check.
MAX_DUPLICATE_SCAN = 5_000
#: Sections read to confirm the target section belongs to the project.
MAX_SECTIONS_SCAN = 10_000
#: Hard caps on what is sent (JSON characters), whatever the output budget allows: one
#: case, and all cases of one call.
MAX_CASE_CHARS = 50_000
MAX_CALL_CHARS = 100_000
#: How deeply a custom field value may nest (a Steps field is a list of objects: 2).
MAX_VALUE_DEPTH = 3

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
# Strict: true/false must not become the ID 1/0.
Template = Annotated[
    StrictInt | StrictStr | None, Field(description="Template ID or name (see get_templates).")
]
CaseType = Annotated[
    StrictInt | StrictStr | None,
    Field(description="Case type ID or name (see get_case_types)."),
]
Priority = Annotated[
    StrictInt | StrictStr | None,
    Field(description="Priority ID or name (see get_priorities)."),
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
    """The form titles are compared in for the duplicate check: compatibility characters
    folded (NFKC: full-width letters, ligatures), invisible format characters (zero-width
    space, joiners, direction marks) dropped, whitespace collapsed, case ignored."""
    text = unicodedata.normalize("NFKC", title)
    text = "".join(ch for ch in text if unicodedata.category(ch) != "Cf")
    return re.sub(r"\s+", " ", text).strip().casefold()


def _item_id(item: Any) -> int | None:
    value = item.get("id") if isinstance(item, dict) else None
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _resolve(value: int | str, items: Sequence[dict[str, Any]], what: str) -> int:
    """An ID or a (case-insensitive) name -> the ID of an item that really exists.

    A number, or text of plain digits 0-9, is matched as an ID first, so an item named
    "2" can't stand in for ID 2. A name that several items share is refused.
    """
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise TestRailError(f"Invalid {what} {value!r}: give its ID or name.")
    known_ids = {_item_id(item) for item in items} - {None}
    if isinstance(value, int):
        if value in known_ids:
            return value
        text = str(value)
    else:
        text = value.strip()
        plain_digits = text.isascii() and text.isdigit() and len(text) <= MAX_ID_DIGITS
        if plain_digits and int(text) in known_ids:
            return int(text)
        wanted = text.casefold()
        matches = sorted(
            {
                item_id
                for item in items
                if (item_id := _item_id(item)) is not None
                and str(item.get("name", "")).strip().casefold() == wanted
            }
        )
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            ids = ", ".join(str(i) for i in matches)
            raise TestRailError(
                f"The {what} name {text[:60]!r} is used by several entries (IDs {ids}): "
                "give the ID."
            )
    known = ", ".join(f"{i.get('id')}={i.get('name')}" for i in items if isinstance(i, dict))
    raise TestRailError(f"Unknown {what} {text[:60]!r}. Valid: {known or '(none)'}.")


def _applies(field: dict[str, Any], project_id: int, template_id: int) -> bool:
    """Whether an active case field is used in this project and template.

    include_all=false with a template_ids list means only those templates (an empty list:
    none). Only when TestRail sends neither is the field taken to apply to all templates.
    """
    if field.get("is_active") is False:
        return False
    templates = field.get("template_ids")
    if (
        isinstance(templates, list)
        and not field.get("include_all")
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


def _depth(value: Any) -> int:
    """How deeply lists/objects nest in ``value`` (a plain value: 0). Iterative, so a
    hostile value can't exhaust the recursion limit."""
    deepest = 0
    stack: list[tuple[Any, int]] = [(value, 0)]
    while stack:
        node, depth = stack.pop()
        if isinstance(node, (dict, list)):
            depth += 1
            deepest = max(deepest, depth)
            if deepest > MAX_VALUE_DEPTH:
                break
            children = node.values() if isinstance(node, dict) else node
            stack.extend((child, depth) for child in children)
    return deepest


def _check_step_count(count: int) -> None:
    if count > MAX_STEPS:
        raise TestRailError(f"At most {MAX_STEPS} steps per case ({count} given).")


def _step_dicts(steps: Sequence[Step]) -> list[dict[str, str]]:
    """Steps as TestRail takes them: {content} or {content, expected}."""
    return [
        {"content": s.content, **({"expected": s.expected} if s.expected else {})} for s in steps
    ]


def _steps(value: Any, label: str) -> list[dict[str, str]]:
    """A Steps field's value, checked like the steps parameter: 1-MAX_STEPS steps, each
    exactly {content, expected?} (no other keys, e.g. no shared step references)."""
    if not isinstance(value, list) or not value:
        raise TestRailError(f"{label} must be a list of steps, each {{content, expected}}.")
    _check_step_count(len(value))  # before validating each one
    steps: list[Step] = []
    for number, raw in enumerate(value, 1):
        try:
            steps.append(Step.model_validate(raw, strict=True))
        except ValidationError as exc:
            problem = exc.errors()[0]
            where = ".".join(str(part) for part in problem.get("loc", ())) or "step"
            raise TestRailError(
                f"{label}, step {number}: {where}: {problem.get('msg', 'invalid')}. A step "
                "is {content, expected} and nothing else."
            ) from None
    return _step_dicts(steps)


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
    if not _normalize_title(title):
        raise TestRailError("A test case needs a title (visible text).")
    body: dict[str, Any] = {"title": title}

    if case.template is not None and case.template != "":
        template_id = _resolve(case.template, templates, "template")
    else:
        defaults = [t for t in templates if isinstance(t, dict) and t.get("is_default")]
        default_id = _item_id(defaults[0]) if len(defaults) == 1 else None
        if default_id is None:
            raise TestRailError(
                "Could not tell this project's default template: pass template (see get_templates)."
            )
        template_id = default_id
    # Always sent: the fields were checked against this template, so TestRail must not
    # pick a different one.
    body["template_id"] = template_id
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
        _check_step_count(len(case.steps))
        if case.expected:
            raise TestRailError(
                "With a list of steps, put each expected result in its step ('expected')."
            )
        usable(STEPS_LIST, "Steps", STEPS_TYPE)
        body[STEPS_LIST] = _step_dicts(case.steps)
    elif isinstance(case.steps, str) and case.steps.strip():
        if len(case.steps) > MAX_TEXT_CHARS:
            raise TestRailError(f"steps exceeds {MAX_TEXT_CHARS} characters.")
        usable(STEPS_TEXT, "Steps", TEXT_TYPE)
        body[STEPS_TEXT] = case.steps
    if case.expected and case.expected.strip():
        usable(EXPECTED, "Expected Result", TEXT_TYPE)
        body[EXPECTED] = case.expected

    custom = case.custom_fields or {}
    check_custom_keys(custom, "case")
    for key, value in custom.items():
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
        if _depth(value) > MAX_VALUE_DEPTH:
            raise TestRailError(f"Custom field {key!r} is nested too deeply.")
        if field.get("type_id") == STEPS_TYPE:
            # Same rules as the steps parameter, whichever way the steps arrive.
            body[key] = _steps(value, f"Custom field {key!r}")
            continue
        if value_chars(value) > MAX_TEXT_CHARS:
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
    size = value_chars(body)
    if size > MAX_CASE_CHARS:
        raise TestRailError(
            f"Test case {title[:80]!r} is too large ({size} characters, at most "
            f"{MAX_CASE_CHARS}). Shorten its texts or steps."
        )
    return body


def _preview(sec: int, bodies: list[dict[str, Any]]) -> dict[str, Any]:
    """The dry-run reply: exactly the requests a real call would send."""
    return {
        "dry_run": True,
        "requests": [{"http": "POST", "endpoint": f"add_case/{sec}", "body": b} for b in bodies],
        "count": len(bodies),
        "note": DRY_RUN_NOTE,
    }


def _created(case: Any, sec: int) -> dict[str, Any]:
    """What the reply says about a case TestRail created."""
    data = case if isinstance(case, dict) else {}
    case_id = data.get("id")
    return {
        "case_id": f"C{case_id}" if isinstance(case_id, int) else case_id,
        "title": data.get("title"),
        "section_id": data.get("section_id", sec),
    }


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
        try:
            sections, _ = await client.get_all(
                "get_sections", pid, key="sections", params=params, max_items=MAX_SECTIONS_SCAN
            )
        except TestRailError as exc:
            # TestRail's own words ("suite_id is a required field", "... not a valid test
            # suite") don't say what to do; the request was refused either way.
            if exc.status_code == 400 and "suite" in exc.message.lower():
                raise TestRailError(
                    f"Project {pid} has several suites: pass the suite_id of the section's "
                    f"suite in project {pid} (see get_suites). Nothing was sent."
                    if sid is None
                    else f"Suite {sid} is not a suite of project {pid} (see get_suites). "
                    "Nothing was sent."
                ) from None
            raise
        section = next((s for s in sections if isinstance(s, dict) and s.get("id") == sec), None)
        if section is None:
            raise TestRailError(
                f"Section {sec} is not in project {pid}"
                + (f" (suite {sid})" if sid else "")
                + ". Use get_sections to find it (projects with several suites need suite_id)."
            )
        # Don't rely on TestRail alone to tie the suite to the project: confirm it.
        section_suite = section.get("suite_id")
        suite_id_of_section = (
            section_suite
            if isinstance(section_suite, int) and not isinstance(section_suite, bool)
            else sid
        )
        if suite_id_of_section is None or (sid is not None and suite_id_of_section != sid):
            raise TestRailError(
                f"Could not confirm which suite section {sec} belongs to; nothing was sent."
            )
        suite = await client.get("get_suite", suite_id_of_section)
        if not isinstance(suite, dict) or suite.get("project_id") != pid:
            raise TestRailError(
                f"Section {sec} is in suite {suite_id_of_section}, which is not part of "
                f"project {pid}; nothing was sent."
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
        total = sum(value_chars(body) for body in bodies)
        if total > MAX_CALL_CHARS:
            raise TestRailError(
                f"These test cases are too large together ({total} characters, at most "
                f"{MAX_CALL_CHARS} per call). Send fewer at a time; nothing was sent."
            )
        # The user must be able to see everything that would be created: if the preview
        # would be cut to fit the output budget, refuse (dry run and real call alike).
        preview_chars = len(to_json_text(_preview(sec, bodies)))
        if preview_chars > config.max_output_chars:
            raise TestRailError(
                f"These test cases are too large to show in full ({preview_chars} characters; "
                f"the output budget is {config.max_output_chars}), so they can't be reviewed "
                "before sending. Send fewer cases per call or shorten their texts; nothing "
                "was sent."
            )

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
                params={"suite_id": suite_id_of_section, "section_id": sec},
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

    # The limit is known now; naming it lets the model answer "where can you add cases?"
    # (clients such as Claude Desktop don't pass the server instructions on).
    allowed = ", ".join(f"P{i}" for i in sorted(config.allowed_project_ids))
    for name in ("add_case", "add_cases"):
        reg.add_to_description(name, f"Allowed projects: {allowed}.")
