"""Shaping helpers: no mutation of caller-owned data, and the output budget is bounded."""

from __future__ import annotations

import asyncio
import threading
from typing import Any

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from pestrail import shaping
from pestrail import shaping as sh
from pestrail.serialize import to_json_text
from pestrail.server import create_server
from pestrail.shaping import bound_output

from .conftest import API, FAKE_KEY, make_config


def test_with_status_does_not_mutate_input():
    original = {"status_id": 5, "title": "t"}
    out = sh.with_status(original, {5: "Failed"})
    assert out["status"] == "Failed"
    assert "status" not in original
    assert out is not original


def test_result_shape_does_not_mutate_input():
    original = {"id": 1, "status_id": 5, "comment": "<p>" + "x" * 50 + "</p>"}
    shape = sh.result_shape({5: "Failed"}, comment_max_chars=10)
    out = shape(original)
    assert out["comment"] == "x" * 10 + "... [truncated, 50 chars total]"
    assert original["comment"] == "<p>" + "x" * 50 + "</p>"
    assert "status" not in original


# ----------------------------------------------------------------- 76: output bounding


def test_results_are_bounded_off_the_event_loop(mock_api, monkeypatch):
    seen: list[int] = []

    def spy(result: Any, budget: int) -> Any:
        seen.append(threading.get_ident())
        return bound_output(result, budget)

    monkeypatch.setattr("pestrail.server.bound_output", spy)
    mock_api.get(API + "get_project/1").mock(return_value=httpx.Response(200, json={"id": 1}))
    loop_thread = threading.get_ident()
    asyncio.run(create_server(make_config()).call_tool("get_project", {"project_id": 1}))
    assert seen and loop_thread not in seen


def test_a_failure_while_bounding_is_redacted(mock_api, monkeypatch):
    def boom(result: Any, budget: int) -> Any:
        raise RuntimeError(f"broke near {FAKE_KEY}")

    monkeypatch.setattr("pestrail.server.bound_output", boom)
    mock_api.get(API + "get_project/1").mock(return_value=httpx.Response(200, json={"id": 1}))
    with pytest.raises(ToolError) as exc:
        asyncio.run(create_server(make_config()).call_tool("get_project", {"project_id": 1}))
    assert FAKE_KEY not in str(exc.value) and "RuntimeError" in str(exc.value)


def test_data_too_deep_to_walk_keeps_its_top_level_values():
    deep: Any = "bottom"
    for _ in range(100_000):
        deep = [deep]
    out = bound_output({"id": 7, "name": "plan", "entries": deep}, 10_000)
    assert out["id"] == 7 and out["name"] == "plan" and "entries" not in out
    assert "too deep" in out["note"]


def test_many_lists_take_a_bounded_number_of_rounds(monkeypatch):
    rounds: list[int] = []
    original = shaping._fitting_prefix

    def counting(*args: Any) -> int:
        rounds.append(1)
        return original(*args)

    monkeypatch.setattr(shaping, "_fitting_prefix", counting)
    many = {f"group{i}": [{"id": j, "name": "n" * 20} for j in range(3)] for i in range(2_000)}
    out = bound_output(many, 10_000)
    assert len(rounds) <= shaping.MAX_CUT_ROUNDS
    assert len(to_json_text(out)) <= 10_000


def test_thousands_of_plain_fields_still_fit():
    wide = {f"field_{i}": "v" * 300 for i in range(5_000)}
    out = bound_output(wide, 10_000)
    assert len(to_json_text(out)) <= 10_000 and "fields shown" in out["note"]


def test_single_objects_are_cut_off_the_event_loop(mock_api, monkeypatch):
    seen: list[int] = []
    original = shaping.fit_object

    def spy(obj: Any, budget: int) -> Any:
        seen.append(threading.get_ident())
        return original(obj, budget)

    monkeypatch.setattr(shaping, "fit_object", spy)
    mock_api.get(API + "get_case/5").mock(return_value=httpx.Response(200, json={"id": 5}))
    loop_thread = threading.get_ident()
    asyncio.run(create_server(make_config()).call_tool("get_case", {"case_id": 5}))
    assert seen and loop_thread not in seen
