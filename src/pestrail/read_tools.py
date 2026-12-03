"""Read-only MCP tools, registered in both modes (unless their tool group is turned off)."""

import asyncio
import re
from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Annotated, Any, Literal

from pydantic import Field

from . import shaping as sh
from .client import TestRailError
from .ids import parse_id, parse_id_list, parse_optional_id, resolve_status_filter
from .serialize import compact
from .toolsets import TOOLSETS

if TYPE_CHECKING:
    from .server import Registry

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
#: RFC 5321 limit. Checked *before* the regex, which backtracks quadratically on
#: long inputs (a 64 KB string took seconds and blocked the server).
MAX_EMAIL_CHARS = 254
#: Unix seconds: ASCII digits only (\d would accept Unicode digits int() rejects).
_TIMESTAMP_RE = re.compile(r"[0-9]{1,12}")

# --------------------------------------------------------------------------- parameter types

ProjectId = Annotated[int | str, Field(description="Project ID, e.g. 1 or 'P1'.")]
SuiteId = Annotated[int | str, Field(description="Suite ID, e.g. 3 or 'S3'.")]
OptSuiteId = Annotated[
    int | str | None,
    Field(description="Suite ID, e.g. 3 or 'S3'. Required only if the project has several."),
]
CaseId = Annotated[int | str, Field(description="Case ID, e.g. 1234 or 'C1234'.")]
RunId = Annotated[int | str, Field(description="Run ID, e.g. 56 or 'R56'.")]
TestId = Annotated[
    int | str,
    Field(description="Test ID (a case inside a run; not a case ID), e.g. 678 or 'T678'."),
]
PlanId = Annotated[int | str, Field(description="Plan ID, e.g. 9 or 'P9'.")]
MilestoneId = Annotated[int | str, Field(description="Milestone ID, e.g. 2 or 'M2'.")]
Limit = Annotated[int | None, Field(ge=1, le=250, description="Page size (TestRail default: 250).")]
Offset = Annotated[int, Field(ge=0, description="Items to skip, for paging.")]
FetchAll = Annotated[
    bool, Field(description="Follow pagination up to max_items. Prefer filters on big projects.")
]
MaxItems = Annotated[int, Field(ge=1, le=5000, description="Item cap for fetch_all.")]
IdList = Annotated[
    list[int | str] | int | str | None, Field(description="One ID or a list of IDs.")
]
StatusFilter = Annotated[
    list[int | str] | int | str | None,
    Field(description="Status IDs or names, e.g. ['Failed', 'Retest'] or 5."),
]
DateFilter = Annotated[
    int | str | None,
    Field(description="'YYYY-MM-DD', ISO-8601 datetime or unix timestamp (UTC)."),
]
OptBool = Annotated[bool | None, Field(description="Omit for no filter.")]
DefectsFilter = Annotated[
    str | None, Field(description="Only results linked to this defect, e.g. 'JIRA-123'.")
]
IncludeComments = Annotated[
    bool, Field(description="False leaves comments out: a compact overview.")
]
CommentMaxChars = Annotated[
    int,
    Field(
        ge=100,
        le=50_000,
        description="Cut each comment here; a '[truncated, N chars total]' marker is added.",
    ),
]
FullComment = Annotated[bool, Field(description="Return comments uncut.")]
TextFormatParam = Annotated[
    Literal["markdown", "raw"],
    Field(description="'markdown': rich-text HTML made readable. 'raw': as stored."),
]

AssignedTo = Annotated[
    list[int | str] | int | str | None,
    Field(description="Only tests assigned to these users: user IDs, 'me' or 'unassigned'."),
]
#: Most entries in an assigned_to filter (keeps the request URL small).
MAX_ASSIGNEES = 100

#: Most results scanned when looking up one result by id within a test (get_results).
RESULT_LOOKUP_MAX = 1000
RESULTS_BUDGET_HINT = (
    "To fit more per call, use include_comments=false or a smaller comment_max_chars."
)


#: get_run_summary: tests read per call (default and most) and what it shows.
SUMMARY_DEFAULT_TESTS = 5000
SUMMARY_MAX_TESTS = 20_000
#: Statuses listed by default, by their system names (labels can be renamed per instance)...
SUMMARY_DEFAULT_LIST = ("failed", "blocked")
#: ...and the IDs of TestRail's built-in Failed and Blocked, if statuses cannot be loaded.
SUMMARY_DEFAULT_IDS = (5, 2)
SUMMARY_RUN_FIELDS = (
    "id", "name", "project_id", "plan_id", "milestone_id", "config", "is_completed", "url",
)  # fmt: skip
SUMMARY_TEST_FIELDS = ("id", "case_id", "title", "status_id", "assignedto_id")
#: Status counters on a run object (built-in statuses plus up to 7 custom ones).
_RUN_COUNT_FIELDS = (
    "passed_count", "blocked_count", "untested_count", "retest_count", "failed_count",
    *(f"custom_status{i}_count" for i in range(1, 8)),
)  # fmt: skip


def run_test_count(run: dict[str, Any]) -> int:
    """Number of tests in a run according to its status counters (0 if unknown)."""
    return sum(v for k in _RUN_COUNT_FIELDS if isinstance(v := run.get(k), int))


def results_budget_hint(include_comments: bool) -> str:
    """Advice for a results page cut by the output budget (none if comments are already off)."""
    return RESULTS_BUDGET_HINT if include_comments else ""


FIELD_TYPES = {
    1: "String",
    2: "Integer",
    3: "Text",
    4: "URL",
    5: "Checkbox",
    6: "Dropdown",
    7: "User",
    8: "Date",
    9: "Milestone",
    10: "Steps",
    11: "Step Results",
    12: "Multi-select",
    13: "Scenario",
}


#: Reject timestamps beyond ~2100-01-01 UTC (and negatives).
_MAX_TIMESTAMP = 4_102_444_800


def to_timestamp(value: int | str | None) -> int | None:
    """Accept unix seconds, 'YYYY-MM-DD' or an ISO-8601 datetime; return unix seconds (UTC)."""
    if value is None or value == "":
        return None
    if isinstance(value, int) and not isinstance(value, bool):
        ts = value
    else:
        text = str(value).strip()
        if len(text) > 64:
            raise TestRailError(f"Invalid date {text[:20]!r}...: too long.")
        if _TIMESTAMP_RE.fullmatch(text):
            ts = int(text)
        else:
            try:
                # Python 3.11+ parses a trailing "Z" (UTC) natively.
                parsed = datetime.fromisoformat(text)
            except ValueError as exc:
                raise TestRailError(
                    f"Invalid date {value!r}: use 'YYYY-MM-DD', ISO-8601 or a unix timestamp."
                ) from exc
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=UTC)
            ts = int(parsed.timestamp())
    if ts < 0 or ts > _MAX_TIMESTAMP:
        raise TestRailError(f"Date out of range: {value!r}.")
    return ts


#: Characters reserved for the response envelope (key names, paging block, notes).
_ENVELOPE_CHARS = 600
#: Characters reserved for the note added to a single object that had to be cut.
_NOTE_RESERVE = 200


def fit_to_budget(items: list[dict[str, Any]], budget: int) -> int:
    """How many leading items fit in ``budget`` characters of serialized output.

    At least one item is always kept (a single oversized item is still returned), so
    paging can never get stuck.
    """
    used = _ENVELOPE_CHARS
    for count, item in enumerate(items):
        used += len(compact(item)) + 2  # item plus ",\n" separator
        if used > budget and count > 0:
            return count
    return len(items)


def _budget_note(kept: int, budget: int, next_offset: int, hint: str) -> str:
    note = (
        f"Response cut to {kept} items to stay within the output size budget "
        f"({budget} characters). Continue with offset={next_offset}."
    )
    return f"{note} {hint}" if hint else note


async def list_page(
    reg: "Registry",
    method: str,
    *path_args: int,
    key: str,
    shape: Callable[[dict[str, Any]], dict[str, Any]],
    params: dict[str, Any] | None = None,
    limit: int | None = None,
    offset: int = 0,
    fetch_all: bool = False,
    max_items: int = 1000,
    budget_hint: str = "",
) -> dict[str, Any]:
    """Fetch a list endpoint (one page or all pages) and return a compact, shaped payload.

    Every response is kept within ``config.max_output_chars``: items that would push it
    past the budget are left out and ``paging.next_offset`` points at the first one, so
    MCP clients never reject a result as too large and nothing is skipped.
    """
    params = dict(params or {})  # None values are left out by client.build_url
    client = reg.client
    budget = reg.config.max_output_chars
    if limit:
        params["limit"] = limit
    if offset:
        params["offset"] = offset

    if fetch_all:
        # Stop requesting pages once the shaped items already exceed the output budget:
        # anything beyond it would be fetched only to be discarded. Items are shaped once,
        # in a worker thread, and reused below.
        shaped_so_far: list[dict[str, Any]] = []
        used = _ENVELOPE_CHARS

        async def budget_full(collected: list[Any]) -> bool:
            nonlocal used
            new = await shape_all(shape, collected[len(shaped_so_far) :])
            used += sum(len(compact(s)) + 2 for s in new)
            shaped_so_far.extend(new)
            return used > budget

        items, truncated = await client.get_all(
            method, *path_args, key=key, params=params, max_items=max_items, stop=budget_full
        )
        shaped = shaped_so_far[: len(items)]
        shaped += await shape_all(shape, items[len(shaped) :])
        kept = fit_to_budget(shaped, budget)
        cut_by_budget = kept < len(shaped)
        shaped = shaped[:kept]
        more = truncated or cut_by_budget
        out: dict[str, Any] = {key: shaped, "count": len(shaped)}
        all_paging: dict[str, Any] = {"offset": offset, "returned": len(shaped), "has_more": more}
        if more:
            next_offset = offset + len(shaped)
            out["truncated"] = True
            all_paging["next_offset"] = next_offset
            if cut_by_budget:
                out["note"] = _budget_note(kept, budget, next_offset, budget_hint)
            else:
                out["note"] = (
                    f"Stopped at max_items={max_items}. Narrow the filters, raise max_items, "
                    f"or page with offset={next_offset}."
                )
        out["paging"] = all_paging
        return out

    items, meta = await client.get_page(method, *path_args, key=key, params=params)
    if not meta.get("paginated"):
        # TestRail < 6.7 returns bare lists and ignores limit/offset, so the whole list
        # came back; page it client-side.
        return await page_locally(
            reg, items, key=key, shape=shape, limit=limit, offset=offset, budget_hint=budget_hint
        )
    return await _page_out(
        reg, items, bool(meta.get("has_more")), key=key, shape=shape, offset=offset,
        budget_hint=budget_hint,
    )  # fmt: skip


async def shape_all(
    shape: Callable[[dict[str, Any]], dict[str, Any]], items: list[Any]
) -> list[dict[str, Any]]:
    """Shape items in a worker thread: turning large rich-text HTML into Markdown is CPU
    work that would otherwise stall every other request on the event loop."""
    if not items:
        return []
    return await asyncio.to_thread(lambda: [shape(i) for i in items])


async def page_locally(
    reg: "Registry",
    items: list[Any],
    *,
    key: str,
    shape: Callable[[dict[str, Any]], dict[str, Any]],
    limit: int | None,
    offset: int,
    budget_hint: str = "",
    fetch_all_hint: bool = True,
    reserve: int = 0,
) -> dict[str, Any]:
    """Page an already-complete list with offset/limit, within the output budget.

    ``reserve``: characters the caller adds to the response next to the list.
    """
    total = len(items)
    end = offset + limit if limit else total
    return await _page_out(
        reg, items[offset:end], end < total, key=key, shape=shape, offset=offset,
        budget_hint=budget_hint, fetch_all_hint=fetch_all_hint, reserve=reserve,
    )  # fmt: skip


async def _page_out(
    reg: "Registry",
    items: list[Any],
    has_more: bool,
    *,
    key: str,
    shape: Callable[[dict[str, Any]], dict[str, Any]],
    offset: int,
    budget_hint: str = "",
    fetch_all_hint: bool = True,
    reserve: int = 0,
) -> dict[str, Any]:
    """Shape one page, cut it to the output budget and describe how to continue."""
    budget = reg.config.max_output_chars
    shaped = await shape_all(shape, items)
    kept = fit_to_budget(shaped, budget - reserve)
    cut_by_budget = kept < len(shaped)
    if cut_by_budget:
        shaped = shaped[:kept]
        has_more = True

    paging: dict[str, Any] = {"offset": offset, "returned": len(shaped), "has_more": has_more}
    if has_more:
        paging["next_offset"] = offset + len(shaped)
        # fetch_all is held to the same output budget, so after a size cut only paging helps.
        paging["hint"] = (
            "Call again with offset=next_offset, or use fetch_all=true."
            if fetch_all_hint and not cut_by_budget
            else "Call again with offset=next_offset."
        )
    if cut_by_budget:
        paging["note"] = _budget_note(kept, budget, paging["next_offset"], budget_hint)
    return {key: shaped, "paging": paging}


def register(reg: "Registry") -> None:
    client = reg.client
    me: dict[str, int] = {}  # the logged-in user's ID, cached for the session

    async def load_current_user() -> Any:
        """get_current_user from TestRail; remembers the user's ID for 'me'."""
        user = await client.get("get_current_user")
        if isinstance(user, dict) and isinstance(user.get("id"), int):
            me["id"] = user["id"]
        return user

    async def current_user_id() -> int:
        if "id" not in me:
            await load_current_user()
        if "id" not in me:
            raise TestRailError("TestRail did not return the current user's ID.")
        return me["id"]

    async def status_filter(value: Any) -> list[int] | None:
        """A status filter (IDs or names) -> status IDs; the list is read only when needed."""
        statuses = await client.get_statuses() if value else []
        return resolve_status_filter(value, statuses)

    async def resolve_assignees(value: list[int | str] | int | str) -> set[int | None]:
        """User IDs / 'me' / 'unassigned' -> set of assignedto_id values (None = nobody)."""
        parts = value if isinstance(value, list) else str(value).split(",")
        parts = [p.strip() if isinstance(p, str) else p for p in parts]
        parts = [p for p in parts if p != ""]
        if not parts:
            raise TestRailError("assigned_to is empty: give user IDs, 'me' or 'unassigned'.")
        if len(parts) > MAX_ASSIGNEES:
            raise TestRailError(f"assigned_to accepts at most {MAX_ASSIGNEES} entries.")
        wanted: set[int | None] = set()
        for part in parts:
            word = part.lower() if isinstance(part, str) else None
            if word == "me":
                wanted.add(await current_user_id())
            elif word in ("unassigned", "none"):
                wanted.add(None)
            else:
                wanted.add(parse_id(part, "user"))
        return wanted

    def fit_single(obj: dict[str, Any], text_format: str) -> dict[str, Any]:
        """Keep a single-object response within the output budget (see sh.fit_object)."""
        budget = reg.config.max_output_chars
        fitted, cut = sh.fit_object(obj, budget - _NOTE_RESERVE)
        if cut:
            fitted["note"] = (
                f"Long text fields were cut to stay within the output size budget ({budget} "
                "characters)."
            )
            if text_format == "raw":
                fitted["note"] += " text_format='markdown' is usually much shorter."
        return fitted

    async def single_detail(
        obj: Any, text_format: sh.CommentFormat, labels: dict[int, str] | None = None
    ) -> dict[str, Any]:
        """One case or test made readable (sh.detail), with its status label if given, and
        fitted to the budget: CPU work for large rich text, so all in one worker thread."""

        def work() -> dict[str, Any]:
            detail = sh.detail(obj, fmt=text_format)
            if labels is not None:
                detail = sh.with_status(detail, labels)
            return fit_single(detail, text_format)

        return await asyncio.to_thread(work)

    # ------------------------------------------------------------------ projects / suites

    @reg.read
    async def get_projects(
        is_completed: OptBool = None, limit: Limit = None, offset: Offset = 0
    ) -> dict[str, Any]:
        """List TestRail projects. Start here to find a project_id.

        is_completed: true = only completed (archived) projects, false = only active ones.
        suite_mode in the output: 1 = single suite, 2 = single suite + baselines,
        3 = multiple suites (then most case/section tools need a suite_id).
        """
        return await list_page(
            reg,
            "get_projects",
            key="projects",
            shape=lambda p: sh.pick(p, sh.PROJECT_FIELDS),
            params={"is_completed": is_completed},
            limit=limit,
            offset=offset,
        )

    @reg.read
    async def get_project(project_id: ProjectId) -> dict[str, Any]:
        """Get one project's details by ID."""
        return sh.full(await client.get("get_project", parse_id(project_id, "project")))

    @reg.read
    async def get_suites(project_id: ProjectId) -> dict[str, Any]:
        """List the test suites in a project. Use the suite IDs with get_sections/get_cases."""
        data = await client.get("get_suites", parse_id(project_id, "project"))
        items = data.get("suites", []) if isinstance(data, dict) else data
        return {"suites": [sh.pick(s, sh.SUITE_FIELDS) for s in items or []]}

    @reg.read
    async def get_suite(suite_id: SuiteId) -> dict[str, Any]:
        """Get one test suite by ID."""
        return sh.full(await client.get("get_suite", parse_id(suite_id, "suite")))

    @reg.read
    async def get_sections(
        project_id: ProjectId,
        suite_id: OptSuiteId = None,
        limit: Limit = None,
        offset: Offset = 0,
        fetch_all: FetchAll = False,
        max_items: MaxItems = 1000,
    ) -> dict[str, Any]:
        """List sections (folders) of a suite. parent_id/depth describe the tree.

        Use section IDs to filter get_cases. suite_id is required for multi-suite projects.
        """
        return await list_page(
            reg,
            "get_sections",
            parse_id(project_id, "project"),
            key="sections",
            shape=lambda s: sh.pick(s, sh.SECTION_FIELDS),
            params={"suite_id": parse_optional_id(suite_id, "suite")},
            limit=limit,
            offset=offset,
            fetch_all=fetch_all,
            max_items=max_items,
        )

    # ------------------------------------------------------------------ cases

    @reg.read
    async def get_cases(
        project_id: ProjectId,
        suite_id: OptSuiteId = None,
        section_id: Annotated[
            int | str | None,
            Field(description="Only cases directly in this section (get_sections)."),
        ] = None,
        filter: Annotated[
            str | None, Field(description="Only cases whose title contains this text.")
        ] = None,
        priority_id: Annotated[
            IdList, Field(description="Priority ID(s); see get_priorities.")
        ] = None,
        type_id: Annotated[IdList, Field(description="Case type ID(s).")] = None,
        milestone_id: Annotated[
            IdList, Field(description="Milestone ID(s), e.g. 2 or ['M2', 'M3'].")
        ] = None,
        template_id: Annotated[IdList, Field(description="Template ID(s).")] = None,
        refs: Annotated[
            str | None, Field(description="Only cases with this reference, e.g. a Jira key.")
        ] = None,
        updated_after: DateFilter = None,
        updated_before: DateFilter = None,
        limit: Limit = None,
        offset: Offset = 0,
        fetch_all: FetchAll = False,
        max_items: MaxItems = 1000,
    ) -> dict[str, Any]:
        """List test cases in a project/suite with optional filters (compact fields only).

        Use get_case for a case's full details (steps, expected results, custom fields).
        For projects in multi-suite mode, suite_id is required (see get_suites).
        """
        params = {
            "suite_id": parse_optional_id(suite_id, "suite"),
            "section_id": parse_optional_id(section_id, "section"),
            "filter": filter,
            "priority_id": parse_id_list(priority_id, "priority"),
            "type_id": parse_id_list(type_id, "case_type"),
            "milestone_id": parse_id_list(milestone_id, "milestone"),
            "template_id": parse_id_list(template_id, "template"),
            "refs": refs,
            "updated_after": to_timestamp(updated_after),
            "updated_before": to_timestamp(updated_before),
        }
        return await list_page(
            reg,
            "get_cases",
            parse_id(project_id, "project"),
            key="cases",
            shape=lambda c: sh.pick(c, sh.CASE_FIELDS),
            params=params,
            limit=limit,
            offset=offset,
            fetch_all=fetch_all,
            max_items=max_items,
        )

    @reg.read
    async def get_case(
        case_id: CaseId, text_format: TextFormatParam = "markdown"
    ) -> dict[str, Any]:
        """Get the full details of a test case, including steps and custom fields.

        Rich-text fields (description, steps, expected, preconditions) are made readable.
        """
        case = await client.get("get_case", parse_id(case_id, "case"))
        return await single_detail(case, text_format)

    @reg.read
    async def get_history_for_case(
        case_id: CaseId,
        limit: Limit = None,
        offset: Offset = 0,
        text_format: TextFormatParam = "markdown",
    ) -> dict[str, Any]:
        """List a test case's change history: who changed which fields, when, from what to
        what. Rich-text values are made readable, as in get_case."""
        return await list_page(
            reg,
            "get_history_for_case",
            parse_id(case_id, "case"),
            key="history",
            shape=sh.history_entry(text_format),
            limit=limit,
            offset=offset,
        )

    # ------------------------------------------------------------------ metadata

    def _field(f: dict[str, Any]) -> dict[str, Any]:
        out = sh.pick(
            f,
            (
                "id",
                "system_name",
                "name",
                "label",
                "description",
                "type_id",
                "is_active",
                "include_all",
                "template_ids",
                "configs",
            ),
        )
        if f.get("type_id") in FIELD_TYPES:
            out["type"] = FIELD_TYPES[f["type_id"]]
        return out

    @reg.read
    async def get_case_fields() -> dict[str, Any]:
        """List the case fields (system and custom) configured on this TestRail instance."""
        return {"case_fields": [_field(f) for f in await client.get("get_case_fields") or []]}

    @reg.read
    async def get_result_fields() -> dict[str, Any]:
        """List the custom result fields available when adding results.

        Pass them to the add_result* tools in custom_fields, keyed by system_name
        (e.g. {"custom_environment": "staging"}). For Dropdown fields pass the numeric
        option ID from configs[].options.items ("1, Chrome" -> 1). configs[].context
        shows which projects a field applies to; options.is_required shows if it is mandatory.
        """
        return {"result_fields": [_field(f) for f in await client.get("get_result_fields") or []]}

    @reg.read
    async def get_statuses() -> dict[str, Any]:
        """List result statuses (IDs, names, labels), including custom statuses.

        Result tools accept either the ID or the name/label. 'Untested' (is_untested=true)
        cannot be set as a result.
        """
        statuses = await client.get_statuses(refresh=True)
        return {
            "statuses": [
                sh.pick(s, ("id", "name", "label", "is_system", "is_untested", "is_final"))
                for s in statuses
            ]
        }

    @reg.read
    async def get_priorities() -> dict[str, Any]:
        """List case priorities (IDs for the priority_id filter of get_cases)."""
        data = await client.get("get_priorities") or []
        return {
            "priorities": [
                sh.pick(p, ("id", "name", "short_name", "priority", "is_default")) for p in data
            ]
        }

    @reg.read
    async def get_case_types() -> dict[str, Any]:
        """List case types (IDs for the type_id filter of get_cases)."""
        items, _ = await client.get_page("get_case_types", key="case_types")
        return {"case_types": [sh.pick(t, sh.NAMED_FIELDS) for t in items]}

    @reg.read
    async def get_templates(project_id: ProjectId) -> dict[str, Any]:
        """List a project's case templates (IDs for the template_id filter of get_cases)."""
        pid = parse_id(project_id, "project")
        items, _ = await client.get_page("get_templates", pid, key="templates")
        return {"templates": [sh.pick(t, sh.NAMED_FIELDS) for t in items]}

    # ------------------------------------------------------------------ milestones

    @reg.read
    async def get_milestones(
        project_id: ProjectId,
        is_completed: OptBool = None,
        is_started: OptBool = None,
        limit: Limit = None,
        offset: Offset = 0,
    ) -> dict[str, Any]:
        """List milestones in a project."""
        return await list_page(
            reg,
            "get_milestones",
            parse_id(project_id, "project"),
            key="milestones",
            shape=lambda m: sh.pick(m, sh.MILESTONE_FIELDS),
            params={"is_completed": is_completed, "is_started": is_started},
            limit=limit,
            offset=offset,
        )

    @reg.read
    async def get_milestone(milestone_id: MilestoneId) -> dict[str, Any]:
        """Get one milestone by ID."""
        return sh.full(await client.get("get_milestone", parse_id(milestone_id, "milestone")))

    # ------------------------------------------------------------------ plans / runs

    @reg.read
    async def get_plans(
        project_id: ProjectId,
        is_completed: OptBool = None,
        milestone_id: Annotated[
            IdList, Field(description="Milestone ID(s), e.g. 2 or ['M2', 'M3'].")
        ] = None,
        created_after: DateFilter = None,
        created_before: DateFilter = None,
        created_by: Annotated[IdList, Field(description="Creator user ID(s).")] = None,
        limit: Limit = None,
        offset: Offset = 0,
        fetch_all: FetchAll = False,
        max_items: MaxItems = 1000,
    ) -> dict[str, Any]:
        """List test plans in a project. Use get_plan to see the runs inside a plan."""
        params = {
            "is_completed": is_completed,
            "milestone_id": parse_id_list(milestone_id, "milestone"),
            "created_after": to_timestamp(created_after),
            "created_before": to_timestamp(created_before),
            "created_by": parse_id_list(created_by, "user"),
        }
        return await list_page(
            reg,
            "get_plans",
            parse_id(project_id, "project"),
            key="plans",
            shape=lambda p: sh.pick(p, sh.PLAN_FIELDS),
            params=params,
            limit=limit,
            offset=offset,
            fetch_all=fetch_all,
            max_items=max_items,
        )

    @reg.read
    async def get_plan(plan_id: PlanId) -> dict[str, Any]:
        """Get a test plan with its entries and the runs inside each entry.

        Each entry has an id (a GUID, used by add_attachment_to_plan_entry) and runs;
        each run has its own run ID and config (e.g. browser/OS) for result tools.
        """
        plan = await client.get("get_plan", parse_id(plan_id, "plan"))
        out = sh.pick(plan, (*sh.PLAN_FIELDS, "description", "project_id"))
        run_fields = (*sh.RUN_FIELDS, "entry_id", "config_ids")
        out["entries"] = [
            {
                "id": e.get("id"),
                "name": e.get("name"),
                "suite_id": e.get("suite_id"),
                "runs": [sh.pick(r, run_fields) for r in e.get("runs") or []],
            }
            for e in plan.get("entries") or []
        ]
        return out

    @reg.read
    async def get_runs(
        project_id: ProjectId,
        is_completed: OptBool = None,
        milestone_id: Annotated[
            IdList, Field(description="Milestone ID(s), e.g. 2 or ['M2', 'M3'].")
        ] = None,
        suite_id: Annotated[
            IdList, Field(description="Suite ID(s), e.g. 3 or ['S3', 'S4'].")
        ] = None,
        created_after: DateFilter = None,
        created_before: DateFilter = None,
        created_by: Annotated[IdList, Field(description="Creator user ID(s).")] = None,
        limit: Limit = None,
        offset: Offset = 0,
        fetch_all: FetchAll = False,
        max_items: MaxItems = 1000,
    ) -> dict[str, Any]:
        """List test runs in a project (with pass/fail counts).

        Note: runs that are part of a test plan are NOT returned here; use get_plans + get_plan.
        Then use get_tests(run_id) to see the tests in a run.
        """
        params = {
            "is_completed": is_completed,
            "milestone_id": parse_id_list(milestone_id, "milestone"),
            "suite_id": parse_id_list(suite_id, "suite"),
            "created_after": to_timestamp(created_after),
            "created_before": to_timestamp(created_before),
            "created_by": parse_id_list(created_by, "user"),
        }
        return await list_page(
            reg,
            "get_runs",
            parse_id(project_id, "project"),
            key="runs",
            shape=lambda r: sh.pick(r, sh.RUN_FIELDS),
            params=params,
            limit=limit,
            offset=offset,
            fetch_all=fetch_all,
            max_items=max_items,
        )

    @reg.read
    async def get_run(run_id: RunId) -> dict[str, Any]:
        """Get one test run, including its status counts and whether it is completed (closed)."""
        return sh.full(await client.get("get_run", parse_id(run_id, "run")))

    # ------------------------------------------------------------------ tests

    @reg.read
    async def get_tests(
        run_id: RunId,
        status: StatusFilter = None,
        assigned_to: AssignedTo = None,
        limit: Limit = None,
        offset: Offset = 0,
        fetch_all: FetchAll = False,
        max_items: MaxItems = 1000,
    ) -> dict[str, Any]:
        """List the tests in a run (each test = one case in that run) with current status.

        Use the returned test IDs with add_result/get_results, or the case_id with
        add_result_for_case. Filter by status, e.g. status=['Untested', 'Retest'], and by
        assignee, e.g. assigned_to='me'.
        """
        rid = parse_id(run_id, "run")
        # Check the filters before listing anything (a bad assignee fails fast).
        wanted: set[int | None] = set()  # never empty once resolved
        if assigned_to is not None and assigned_to != []:
            wanted = await resolve_assignees(assigned_to)
        labels = await reg.status_labels()
        params: dict[str, Any] = {"status_id": await status_filter(status)}

        def shape(t: dict[str, Any]) -> dict[str, Any]:
            return sh.with_status(sh.pick(t, sh.TEST_FIELDS), labels)

        if not wanted:
            return await list_page(
                reg, "get_tests", rid, key="tests", shape=shape, params=params, limit=limit,
                offset=offset, fetch_all=fetch_all, max_items=max_items,
            )  # fmt: skip

        if None not in wanted:
            # Undocumented in TestRail's API reference but honored by current versions; it
            # saves fetching everyone's tests. Older versions may ignore it, so every test
            # is still checked below and paging is done here, on the filtered list.
            params["assignedto_id"] = sorted(i for i in wanted if i is not None)
        items, truncated = await client.get_all(
            "get_tests", rid, key="tests", params=params, max_items=max_items
        )
        mine = [t for t in items if isinstance(t, dict) and t.get("assignedto_id") in wanted]
        out = await page_locally(
            reg, mine, key="tests", shape=shape, limit=limit, offset=offset,
            fetch_all_hint=False,
        )  # fmt: skip
        if truncated:
            out["note"] = (
                f"Stopped after {max_items} tests from TestRail; there may be more matching "
                "tests. Raise max_items (up to 5000) or add a status filter."
            )
        return out

    @reg.read
    async def get_run_summary(
        run_id: RunId,
        list_status: Annotated[
            StatusFilter, Field(description="Statuses to list tests for. Default: Failed, Blocked.")
        ] = None,
        offset: Annotated[int, Field(ge=0, description="Listed tests to skip, for paging.")] = 0,
        max_items: Annotated[
            int, Field(ge=1, le=SUMMARY_MAX_TESTS, description="Most tests read from TestRail.")
        ] = SUMMARY_DEFAULT_TESTS,
    ) -> dict[str, Any]:
        """Run overview in one call: test counts per status and per assignee (user IDs; null =
        unassigned), plus the tests needing attention (default: Failed, Blocked).

        Use it for "how is this run doing / who has failures" instead of paging get_tests.
        """
        rid = parse_id(run_id, "run")
        if list_status is not None and list_status != "" and list_status != []:
            listed = set(await status_filter(list_status) or [])
        else:
            listed = await default_attention_statuses()
        labels = await reg.status_labels()
        run = await client.get("get_run", rid)
        items, truncated = await client.get_all("get_tests", rid, key="tests", max_items=max_items)
        tests = [t for t in items if isinstance(t, dict)]

        def label(status_id: Any) -> str:
            return labels.get(status_id) or f"status {status_id}"

        by_status = Counter(t.get("status_id") for t in tests)
        per_person: dict[Any, Counter[str]] = {}
        for t in tests:
            per_person.setdefault(t.get("assignedto_id"), Counter())[label(t.get("status_id"))] += 1
        summary: dict[str, Any] = {
            "run": sh.pick(run, SUMMARY_RUN_FIELDS),
            "total_tests": len(tests),
            "by_status": [
                {"status_id": sid, "status": label(sid), "count": n}
                for sid, n in by_status.most_common()
            ],
            "by_assignee": [
                {"assignedto_id": who, "count": sum(counts.values()), "statuses": dict(counts)}
                for who, counts in sorted(per_person.items(), key=lambda kv: -sum(kv[1].values()))
            ],
            "listed_statuses": [label(s) for s in sorted(listed)],
        }
        if truncated:
            in_run = run_test_count(run)
            summary["note"] = (
                f"Only the first {len(tests)} tests were read"
                + (f" of {in_run} in this run" if in_run else "")
                + f"; all counts cover those tests. Raise max_items (up to {SUMMARY_MAX_TESTS}) "
                "for the whole run."
            )
        attention = [t for t in tests if t.get("status_id") in listed]

        def shape(t: dict[str, Any]) -> dict[str, Any]:
            return sh.with_status(sh.pick(t, SUMMARY_TEST_FIELDS), labels)

        page = await page_locally(
            reg, attention, key="tests", shape=shape, limit=None, offset=offset,
            fetch_all_hint=False, reserve=len(compact(summary)),
        )  # fmt: skip
        return {**summary, **page}

    async def default_attention_statuses() -> set[int]:
        """Failed and Blocked, found by their system names (labels can be renamed)."""
        try:
            statuses = await client.get_statuses()
        except TestRailError:
            statuses = []
        found = {
            int(s["id"])
            for s in statuses
            if "id" in s and str(s.get("name", "")).lower() in SUMMARY_DEFAULT_LIST
        }
        return found or set(SUMMARY_DEFAULT_IDS)

    @reg.read
    async def get_test(
        test_id: TestId, text_format: TextFormatParam = "markdown"
    ) -> dict[str, Any]:
        """Get one test (a case inside a run) with its current status and case details.

        Rich-text fields are made readable, as in get_case.
        """
        labels = await reg.status_labels()
        test = await client.get("get_test", parse_id(test_id, "test"))
        return await single_detail(test, text_format, labels)

    # ------------------------------------------------------------------ results

    @reg.read
    async def get_results(
        test_id: TestId,
        status: StatusFilter = None,
        defects_filter: DefectsFilter = None,
        limit: Limit = None,
        offset: Offset = 0,
        include_comments: IncludeComments = True,
        comment_max_chars: CommentMaxChars = sh.DEFAULT_COMMENT_CHARS,
        full_comment: FullComment = False,
        comment_format: TextFormatParam = "markdown",
        result_id: Annotated[
            int | str | None,
            Field(
                description="Return only this result (looked up in this test's results). "
                "With full_comment=true, reads one comment in full."
            ),
        ] = None,
    ) -> dict[str, Any]:
        """List results (newest first) for a test in a run.

        Comments are rich-text HTML made readable and cut at comment_max_chars (default
        2000); full_comment=true returns them whole, include_comments=false leaves them out.
        """
        tid = parse_id(test_id, "test")
        status_ids = await status_filter(status)
        labels = await reg.status_labels()
        shape = sh.result_shape(
            labels,
            include_comments=include_comments,
            comment_max_chars=comment_max_chars,
            full_comment=full_comment,
            comment_format=comment_format,
        )
        params = {"status_id": status_ids, "defects_filter": defects_filter}
        if result_id is not None and result_id != "":
            rid = parse_id(result_id, "result")

            def is_match(r: Any) -> bool:
                return isinstance(r, dict) and r.get("id") == rid

            found, truncated = await client.get_all(
                "get_results",
                tid,
                key="results",
                params=params,
                max_items=RESULT_LOOKUP_MAX,
                stop=lambda collected: any(is_match(r) for r in collected),  # stop once found
            )
            match = await shape_all(shape, [r for r in found if is_match(r)])
            out: dict[str, Any] = {
                "results": match,
                "paging": {"offset": 0, "returned": len(match), "has_more": False},
            }
            if not match and truncated:
                out["note"] = (
                    f"Result {rid} was not found among the newest {RESULT_LOOKUP_MAX} results "
                    f"of test {tid}; older results were not searched. Use get_results with "
                    "offset to page further back."
                )
            elif not match:
                out["note"] = (
                    f"Result {rid} was not found among the results of test {tid}. "
                    "Check the IDs with get_results_for_run or get_results(test_id)."
                )
            return out
        return await list_page(
            reg,
            "get_results",
            tid,
            key="results",
            shape=shape,
            params=params,
            limit=limit,
            offset=offset,
            budget_hint=results_budget_hint(include_comments),
        )

    @reg.read
    async def get_results_for_case(
        run_id: RunId,
        case_id: CaseId,
        status: StatusFilter = None,
        defects_filter: DefectsFilter = None,
        limit: Limit = None,
        offset: Offset = 0,
        include_comments: IncludeComments = True,
        comment_max_chars: CommentMaxChars = sh.DEFAULT_COMMENT_CHARS,
        full_comment: FullComment = False,
        comment_format: TextFormatParam = "markdown",
    ) -> dict[str, Any]:
        """List results (newest first) for a case within a run. Comment options as in
        get_results."""
        status_ids = await status_filter(status)
        labels = await reg.status_labels()
        return await list_page(
            reg,
            "get_results_for_case",
            parse_id(run_id, "run"),
            parse_id(case_id, "case"),
            key="results",
            shape=sh.result_shape(
                labels,
                include_comments=include_comments,
                comment_max_chars=comment_max_chars,
                full_comment=full_comment,
                comment_format=comment_format,
            ),
            params={"status_id": status_ids, "defects_filter": defects_filter},
            limit=limit,
            offset=offset,
            budget_hint=results_budget_hint(include_comments),
        )

    @reg.read
    async def get_results_for_run(
        run_id: RunId,
        status: StatusFilter = None,
        created_after: DateFilter = None,
        created_before: DateFilter = None,
        created_by: Annotated[IdList, Field(description="Creator user ID(s).")] = None,
        defects_filter: DefectsFilter = None,
        limit: Limit = None,
        offset: Offset = 0,
        fetch_all: FetchAll = False,
        max_items: MaxItems = 1000,
        include_comments: IncludeComments = True,
        comment_max_chars: CommentMaxChars = sh.DEFAULT_COMMENT_CHARS,
        full_comment: FullComment = False,
        comment_format: TextFormatParam = "markdown",
    ) -> dict[str, Any]:
        """List all results added in a run (newest first). Comments as in get_results.

        Large responses are cut to the output size budget; continue with paging.next_offset.
        For a big run use include_comments=false; read one comment in full with
        get_results(test_id, result_id=..., full_comment=true).
        """
        status_ids = await status_filter(status)
        labels = await reg.status_labels()
        params = {
            "status_id": status_ids,
            "created_after": to_timestamp(created_after),
            "created_before": to_timestamp(created_before),
            "created_by": parse_id_list(created_by, "user"),
            "defects_filter": defects_filter,
        }
        return await list_page(
            reg,
            "get_results_for_run",
            parse_id(run_id, "run"),
            key="results",
            shape=sh.result_shape(
                labels,
                include_comments=include_comments,
                comment_max_chars=comment_max_chars,
                full_comment=full_comment,
                comment_format=comment_format,
            ),
            params=params,
            limit=limit,
            offset=offset,
            fetch_all=fetch_all,
            max_items=max_items,
            budget_hint=results_budget_hint(include_comments),
        )

    # ------------------------------------------------------------------ attachments

    @reg.read
    async def get_attachments_for_case(
        case_id: CaseId, limit: Limit = None, offset: Offset = 0
    ) -> dict[str, Any]:
        """List attachments on a test case (metadata only, not file contents)."""
        return await list_page(
            reg,
            "get_attachments_for_case",
            parse_id(case_id, "case"),
            key="attachments",
            shape=sh.attachment,
            limit=limit,
            offset=offset,
        )

    @reg.read
    async def get_attachments_for_test(test_id: TestId) -> dict[str, Any]:
        """List attachments on a test's results (metadata only). Use get_tests to find test IDs."""
        return await list_page(
            reg,
            "get_attachments_for_test",
            parse_id(test_id, "test"),
            key="attachments",
            shape=sh.attachment,
        )

    @reg.read
    async def get_attachments_for_run(
        run_id: RunId, limit: Limit = None, offset: Offset = 0
    ) -> dict[str, Any]:
        """List attachments on a test run (metadata only)."""
        return await list_page(
            reg,
            "get_attachments_for_run",
            parse_id(run_id, "run"),
            key="attachments",
            shape=sh.attachment,
            limit=limit,
            offset=offset,
        )

    @reg.read
    async def get_attachments_for_plan(
        plan_id: PlanId, limit: Limit = None, offset: Offset = 0
    ) -> dict[str, Any]:
        """List attachments on a test plan (metadata only)."""
        return await list_page(
            reg,
            "get_attachments_for_plan",
            parse_id(plan_id, "plan"),
            key="attachments",
            shape=sh.attachment,
            limit=limit,
            offset=offset,
        )

    # ------------------------------------------------------------------ users / configs

    @reg.read
    async def get_users(
        project_id: Annotated[
            int | str | None,
            Field(description="Optional project ID; required on TestRail Cloud for non-admins."),
        ] = None,
        limit: Limit = None,
        offset: Offset = 0,
        fetch_all: Annotated[
            bool,
            Field(
                description="Follow pagination up to max_items. For one person, use "
                "get_user_by_email."
            ),
        ] = False,
        max_items: MaxItems = 1000,
    ) -> dict[str, Any]:
        """List users (id, name, email). Use a user's id as assigned_to_id in result tools.

        To find one person, get_user_by_email is cheaper.
        """
        pid = parse_optional_id(project_id, "project")
        return await list_page(
            reg,
            "get_users",
            *([pid] if pid else []),
            key="users",
            shape=lambda u: sh.pick(u, sh.USER_FIELDS),
            limit=limit,
            offset=offset,
            fetch_all=fetch_all,
            max_items=max_items,
        )

    @reg.read
    async def get_user_by_email(
        email: Annotated[
            str, Field(max_length=MAX_EMAIL_CHARS, description="The user's email address.")
        ],
    ) -> dict[str, Any]:
        """Look up a single user by email address (to get the ID for assigned_to_id)."""
        cleaned = email.strip()
        if len(cleaned) > MAX_EMAIL_CHARS or not _EMAIL_RE.fullmatch(cleaned):
            raise TestRailError(f"{email!r} is not an email address.")
        return sh.pick(
            await client.get("get_user_by_email", params={"email": cleaned}), sh.USER_FIELDS
        )

    @reg.read
    async def get_current_user() -> dict[str, Any]:
        """The TestRail user this server is logged in as ('me' in get_tests assigned_to)."""
        user = await load_current_user()
        return sh.pick(user, (*sh.USER_FIELDS, "is_admin"))

    @reg.read
    async def get_pestrail_info() -> dict[str, Any]:
        """pestrail's version, mode, write limits and rules (no TestRail request)."""
        from . import __version__
        from .server import RULES  # here, not at the top: server imports this module

        config = reg.config
        out: dict[str, Any] = {
            "version": __version__,
            "mode": "read-only" if config.read_only else "read-write",
        }
        if not config.read_only:
            projects = [f"P{i}" for i in sorted(config.allowed_project_ids)]
            runs = [f"R{i}" for i in sorted(config.allowed_run_ids)]
            # Spelled out: "runs: any" next to a project list was read as "any run anywhere",
            # but every write must satisfy both limits.
            out["writes_limited_to"] = {
                "projects": projects or "any project the TestRail user can write to",
                "runs": runs or ("any run in those projects" if projects else "any run"),
            }
            out["test_case_creation"] = "on" if config.allow_case_creation else "off"
            roots = len(config.attachment_roots)
            out["attachment_uploads"] = (
                f"only from {roots} folder(s) set by the user"
                if roots
                else "any readable file (TESTRAIL_ALLOW_ANY_ATTACHMENT_PATH)"
            )
        hidden = [group for group in TOOLSETS if group not in config.toolsets]
        if hidden:
            out["hidden_tool_groups"] = hidden
        out["rules"] = list(RULES)
        return out

    @reg.read
    async def get_configs(project_id: ProjectId) -> dict[str, Any]:
        """List configuration groups and options (e.g. Browsers: Chrome, Firefox) of a project.

        Runs inside test plans can be per-configuration; get_plan shows each run's config.
        """
        data = await client.get("get_configs", parse_id(project_id, "project")) or []
        return {
            "config_groups": [
                {
                    "id": g.get("id"),
                    "name": g.get("name"),
                    "configs": [
                        {"id": c.get("id"), "name": c.get("name")} for c in g.get("configs") or []
                    ],
                }
                for g in data
            ]
        }
