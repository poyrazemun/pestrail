"""Creating NEW test cases (opt-in): add_case and add_cases.

TestRail is faked with respx; shapes follow TestRail's API (case fields with configs,
context, template_ids, include_all), with neutral data. Nothing is ever sent for real.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from pestrail.case_tools import MAX_CASES_PER_CALL, NewCase, build_case_body
from pestrail.client import TestRailClient, TestRailError
from pestrail.config import ConfigError, load_config
from pestrail.server import CASE_CREATION_NOTE, create_server

from .conftest import API, _no_sleep, make_config, text_of

PROJECT, OTHER_PROJECT, SECTION, SUITE = 1, 99, 10, 3


def field(system_name: str, type_id: int, *, templates: list[int] | None = None,
          projects: list[int] | None = None, required: bool = False,
          active: bool = True) -> dict[str, Any]:  # fmt: skip
    context = {"is_global": projects is None, "project_ids": projects or []}
    return {
        "id": abs(hash(system_name)) % 1000, "name": system_name.removeprefix("custom_"),
        "system_name": system_name, "label": system_name.removeprefix("custom_").title(),
        "type_id": type_id, "template_ids": templates or [], "is_active": active,
        "include_all": templates is None, "description": None,
        "configs": [{"context": context, "options": {"is_required": required}}],
    }  # fmt: skip


FIELDS = [
    field("custom_preconds", 3, templates=[1, 2]),
    field("custom_steps", 3, templates=[1]),
    field("custom_expected", 3, templates=[1]),
    field("custom_steps_separated", 10, templates=[2]),
    field("custom_automated", 5, projects=[PROJECT]),
    field("custom_other_team", 6, projects=[OTHER_PROJECT]),
    field("custom_retired", 1, active=False),
]
TEMPLATES = [
    {"id": 1, "name": "Test Case (Text)", "is_default": True},
    {"id": 2, "name": "Test Case (Steps)", "is_default": False},
]
CASE_TYPES = [{"id": 1, "name": "Acceptance"}, {"id": 7, "name": "Functional"}]
PRIORITIES = [{"id": 2, "name": "Medium"}, {"id": 4, "name": "Critical"}]
SECTIONS = [
    {"id": SECTION, "suite_id": SUITE, "name": "Login", "parent_id": None, "depth": 0},
    {"id": 11, "suite_id": SUITE, "name": "Logout", "parent_id": None, "depth": 0},
]
EXISTING = [{"id": 500, "title": "Existing   login CASE", "section_id": SECTION}]


def paged(key: str, items: list[Any]) -> dict[str, Any]:
    return {"offset": 0, "limit": 250, "size": len(items),
            "_links": {"next": None, "prev": None}, key: items}  # fmt: skip


@pytest.fixture
def api(mock_api):
    mock_api.get(url__startswith=API + f"get_sections/{PROJECT}").mock(
        return_value=httpx.Response(200, json=paged("sections", SECTIONS))
    )
    mock_api.get(API + "get_case_fields").mock(return_value=httpx.Response(200, json=FIELDS))
    mock_api.get(API + f"get_templates/{PROJECT}").mock(
        return_value=httpx.Response(200, json=TEMPLATES)
    )
    mock_api.get(url__startswith=API + "get_case_types").mock(
        return_value=httpx.Response(200, json=CASE_TYPES)
    )
    mock_api.get(API + "get_priorities").mock(return_value=httpx.Response(200, json=PRIORITIES))
    mock_api.get(url__startswith=API + f"get_cases/{PROJECT}").mock(
        return_value=httpx.Response(200, json=paged("cases", EXISTING))
    )
    counter = iter(range(1000, 2000))

    def create(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        return httpx.Response(
            200, json={"id": next(counter), "title": body["title"], "section_id": SECTION}
        )

    mock_api.post(url__startswith=API + "add_case/").mock(side_effect=create)
    return mock_api


def build(**overrides: Any):
    base = make_config(allow_case_creation=True, allowed_project_ids=frozenset({PROJECT}))
    config = dataclasses.replace(base, **overrides)
    return create_server(config, TestRailClient(config, sleep=_no_sleep))


def call(server, tool: str, args: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = json.loads(text_of(asyncio.run(server.call_tool(tool, args))))
    return out


def error_of(server, tool: str, args: dict[str, Any]) -> str:
    with pytest.raises(ToolError) as exc:
        asyncio.run(server.call_tool(tool, args))
    return str(exc.value)


def posts(api) -> list[dict[str, Any]]:
    return [json.loads(c.request.content) for c in api.calls if c.request.method == "POST"]


BASE = {"project_id": "P1", "section_id": SECTION}


# ----------------------------------------------------------------- opt-in and configuration


def names(server) -> set[str]:
    return {t.name for t in asyncio.run(server.list_tools())}


def test_tools_exist_only_with_the_opt_in():
    assert {"add_case", "add_cases"} <= names(build())
    assert not {"add_case", "add_cases"} & names(build(allow_case_creation=False))
    # Read-only mode never has write tools, opt-in or not.
    assert not {"add_case", "add_cases"} & names(build(read_only=True))


def test_instructions_mention_case_creation_only_when_on():
    assert CASE_CREATION_NOTE.strip() in (build().instructions or "")
    assert "add_case" not in (build(allow_case_creation=False).instructions or "")
    assert "create a test case" in (build(allow_case_creation=False).instructions or "")


ENV = {
    "TESTRAIL_URL": "https://testrail.invalid",
    "TESTRAIL_USERNAME": "qa@example.invalid",
    "TESTRAIL_API_KEY": "secret-key",
    "TESTRAIL_READ_ONLY": "false",
    "TESTRAIL_ALLOW_ANY_ATTACHMENT_PATH": "true",
    "TESTRAIL_ALLOW_CASE_CREATION": "true",
}


def test_case_creation_needs_a_project_allowlist():
    with pytest.raises(ConfigError, match="needs TESTRAIL_ALLOWED_PROJECT_IDS"):
        load_config(ENV)
    assert load_config({**ENV, "TESTRAIL_ALLOWED_PROJECT_IDS": "1"}).allow_case_creation


def test_case_creation_and_a_run_allowlist_do_not_mix():
    env = {**ENV, "TESTRAIL_ALLOWED_PROJECT_IDS": "1", "TESTRAIL_ALLOWED_RUN_IDS": "R5"}
    with pytest.raises(ConfigError, match="can't be combined with TESTRAIL_ALLOWED_RUN_IDS"):
        load_config(env)


def test_case_creation_is_off_by_default_and_ignored_in_read_only_mode():
    env = {k: v for k, v in ENV.items() if k != "TESTRAIL_ALLOW_CASE_CREATION"}
    assert load_config(env).allow_case_creation is False
    read_only = {**ENV, "TESTRAIL_READ_ONLY": "true"}  # no allowlist needed: nothing to create
    assert load_config(read_only).allow_case_creation is False


# ----------------------------------------------------------------- dry run and creation


def test_dry_run_shows_the_exact_request_and_sends_nothing(api):
    out = call(build(), "add_case", {
        **BASE, "title": "  Login   with valid password ", "case_type": "functional",
        "priority": "Critical", "estimate": "2m", "refs": "QA-1",
        "preconditions": "A user exists", "steps": "1. Open login\n2. Sign in",
        "expected": "The dashboard opens", "custom_fields": {"custom_automated": True},
        "dry_run": True,
    })  # fmt: skip
    assert out["dry_run"] is True and out["count"] == 1
    assert out["requests"] == [{
        "http": "POST", "endpoint": f"add_case/{SECTION}",
        "body": {"title": "Login with valid password", "type_id": 7, "priority_id": 4,
                 "estimate": "2m", "refs": "QA-1", "custom_preconds": "A user exists",
                 "custom_steps": "1. Open login\n2. Sign in",
                 "custom_expected": "The dashboard opens", "custom_automated": True},
    }]  # fmt: skip
    assert posts(api) == []
    assert all(c.request.method == "GET" for c in api.calls)


def test_add_case_sends_what_the_dry_run_showed(api):
    args = {**BASE, "title": "Logout clears the session", "steps": "Click logout"}
    preview = call(build(), "add_case", {**args, "dry_run": True})
    out = call(build(), "add_case", args)
    assert posts(api) == [preview["requests"][0]["body"]]
    assert out["created"] == [
        {"case_id": "C1000", "title": "Logout clears the session", "section_id": SECTION}
    ]
    assert "never changed" in out["note"]


def test_steps_template_uses_separated_steps(api):
    call(build(), "add_case", {
        **BASE, "title": "Reset password", "template": "Test Case (Steps)",
        "steps": [{"content": "Open reset page", "expected": "Form shown"},
                  {"content": "Submit email"}],
    })  # fmt: skip
    assert posts(api) == [{
        "title": "Reset password", "template_id": 2,
        "custom_steps_separated": [{"content": "Open reset page", "expected": "Form shown"},
                                   {"content": "Submit email"}],
    }]  # fmt: skip


# ----------------------------------------------------------------- scope


def test_project_outside_the_allowlist_is_refused_before_any_request(api):
    message = error_of(build(), "add_case", {**BASE, "project_id": OTHER_PROJECT, "title": "x"})
    assert "outside TESTRAIL_ALLOWED_PROJECT_IDS" in message
    assert not api.calls


def test_section_must_belong_to_the_project(api):
    message = error_of(build(), "add_case", {**BASE, "section_id": 77, "title": "x"})
    assert "Section 77 is not in project 1" in message and posts(api) == []


def test_suite_id_is_passed_to_the_section_lookup(api):
    call(build(), "add_case", {**BASE, "suite_id": "S3", "title": "Suite case", "dry_run": True})
    lookup = next(c for c in api.calls if "get_sections" in str(c.request.url))
    assert parse_qs(str(lookup.request.url).split("&", 1)[1])["suite_id"] == ["3"]


# ----------------------------------------------------------------- field validation


def body_for(case: NewCase, project: int = PROJECT) -> dict[str, Any]:
    return build_case_body(case, project_id=project, fields=FIELDS, templates=TEMPLATES,
                           case_types=CASE_TYPES, priorities=PRIORITIES)  # fmt: skip


@pytest.mark.parametrize(
    ("custom", "message"),
    [
        ({"custom_unknown": 1}, "Unknown or unused case field 'custom_unknown'"),
        ({"custom_other_team": 1}, "Unknown or unused case field 'custom_other_team'"),
        ({"custom_retired": "x"}, "Unknown or unused case field 'custom_retired'"),
        ({"custom_steps_separated": []}, "Unknown or unused"),  # Steps field, Text template
        ({"title": "x"}, "must be a case field's system name"),
        ({"section_id": 5}, "must be a case field's system name"),
        ({"custom_automated": "x" * 10_001}, "exceeds 10000 characters"),
    ],
)
def test_only_real_fields_of_this_project_and_template(custom, message):
    with pytest.raises(TestRailError, match=message):
        body_for(NewCase(title="t", custom_fields=custom))


@pytest.mark.parametrize(
    ("case", "message"),
    [
        (NewCase(title="t", case_type="Exploratory"), "Unknown case type 'Exploratory'"),
        (NewCase(title="t", priority=99), "Unknown priority '99'"),
        (NewCase(title="t", template="Legacy"), "Unknown template 'Legacy'"),
        (NewCase(title="t", steps=[{"content": "a"}]), "no Steps field"),  # Text template
        (NewCase(title="t", template=2, steps="text"), "no Steps field"),  # Steps template
        (NewCase(title="t", template=2, steps=[{"content": "a"}], expected="x"),
         "put each expected result in its step"),
        (NewCase(title="   "), "needs a title"),
        (NewCase(title="t", preconditions="p", custom_fields={"custom_preconds": "p"}),
         "given twice"),
    ],
)  # fmt: skip
def test_case_values_are_checked(case, message):
    with pytest.raises(TestRailError, match=message):
        body_for(case)


def test_required_fields_must_be_given():
    required = [*FIELDS, field("custom_component", 1, projects=[PROJECT], required=True)]
    with pytest.raises(TestRailError, match=r"requires these fields.*custom_component"):
        build_case_body(NewCase(title="t"), project_id=PROJECT, fields=required,
                        templates=TEMPLATES, case_types=[], priorities=[])  # fmt: skip
    body = build_case_body(NewCase(title="t", custom_fields={"custom_component": "UI"}),
                           project_id=PROJECT, fields=required, templates=TEMPLATES,
                           case_types=[], priorities=[])  # fmt: skip
    assert body["custom_component"] == "UI"


def test_size_limits_are_enforced_by_the_schema(api):
    server = build()
    for args in ({**BASE, "title": "x" * 251}, {**BASE, "title": "t", "refs": "r" * 251},
                 {**BASE, "title": "t", "steps": [{"content": "s"}] * 101}):  # fmt: skip
        with pytest.raises(ToolError):
            asyncio.run(server.call_tool("add_case", args))
    assert posts(api) == []


# ----------------------------------------------------------------- duplicates


def test_existing_title_in_the_section_is_refused(api):
    # Compared case-insensitively with whitespace collapsed.
    message = error_of(build(), "add_case", {**BASE, "title": "existing LOGIN case"})
    assert "already has a case titled" in message and posts(api) == []
    call(build(), "add_case", {**BASE, "title": "existing LOGIN case", "allow_duplicate": True})
    assert len(posts(api)) == 1


def test_same_title_twice_in_one_batch_is_refused(api):
    cases = [{"title": "New flow"}, {"title": "new  FLOW"}]
    message = error_of(build(), "add_cases", {**BASE, "cases": cases})
    assert "same title" in message and posts(api) == []


def test_unverifiable_duplicates_are_refused(api, monkeypatch):
    from pestrail import case_tools

    monkeypatch.setattr(case_tools, "MAX_DUPLICATE_SCAN", 0)
    message = error_of(build(), "add_case", {**BASE, "title": "Brand new"})
    assert "duplicates can't be checked" in message and posts(api) == []


# ----------------------------------------------------------------- several cases


def test_add_cases_creates_up_to_five(api):
    cases = [{"title": f"Case {i}"} for i in range(MAX_CASES_PER_CALL)]
    out = call(build(), "add_cases", {**BASE, "cases": cases})
    assert [c["case_id"] for c in out["created"]] == [f"C{1000 + i}" for i in range(5)]
    assert out["count"] == 5


def test_more_than_five_is_refused_before_anything_is_sent(api):
    cases = [{"title": f"Case {i}"} for i in range(MAX_CASES_PER_CALL + 1)]
    with pytest.raises(ToolError):
        asyncio.run(build().call_tool("add_cases", {**BASE, "cases": cases}))
    assert not api.calls


def test_one_bad_case_stops_the_whole_batch_before_sending(api):
    cases = [{"title": "Good"}, {"title": "Bad", "custom_fields": {"custom_nope": 1}}]
    message = error_of(build(), "add_cases", {**BASE, "cases": cases})
    assert "custom_nope" in message and posts(api) == []


def test_partial_failure_reports_exactly_what_was_created(api):
    responses = iter([
        httpx.Response(200, json={"id": 1000, "title": "First", "section_id": SECTION}),
        httpx.Response(400, json={"error": "Field :title is too long."}),
    ])  # fmt: skip
    api.post(url__startswith=API + "add_case/").mock(side_effect=lambda r: next(responses))
    cases = [{"title": "First"}, {"title": "Second"}, {"title": "Third"}]
    out = call(build(), "add_cases", {**BASE, "cases": cases})
    assert out["created"] == [{"case_id": "C1000", "title": "First", "section_id": SECTION}]
    assert out["failed"]["title"] == "Second" and "too long" in out["failed"]["error"]
    assert out["not_sent"] == ["Third"]
    assert len(posts(api)) == 2  # nothing after the failure


def test_first_failure_is_a_plain_error(api):
    api.post(url__startswith=API + "add_case/").mock(
        return_value=httpx.Response(403, json={"error": "No permission."})
    )
    message = error_of(build(), "add_cases", {**BASE, "cases": [{"title": "Only"}]})
    assert "No permission" in message


def test_dry_run_for_several_cases(api):
    cases = [{"title": "A"}, {"title": "B", "priority": "Medium"}]
    out = call(build(), "add_cases", {**BASE, "cases": cases, "dry_run": True})
    assert [r["body"] for r in out["requests"]] == [{"title": "A"},
                                                     {"title": "B", "priority_id": 2}]  # fmt: skip
    assert posts(api) == []
