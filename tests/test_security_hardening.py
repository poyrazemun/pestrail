"""Security hardening from the 2026-12-01 deep check (AUDIT items 54-63).

No network: TestRail is faked with respx, and network paths are never opened (the tests
make any filesystem access to them fail loudly).
"""

from __future__ import annotations

import asyncio
import base64
import dataclasses
import json
import logging
import os
import threading
from pathlib import Path
from typing import Any

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from pestrail import __main__ as entry
from pestrail import attachments
from pestrail.attachments import AttachmentError, validate_attachment_path
from pestrail.client import MAX_ERROR_MESSAGE_CHARS, TestRailClient
from pestrail.config import REDACTED, Config, Secret, secret_forms
from pestrail.serialize import to_json_text
from pestrail.server import create_server
from pestrail.shaping import bound_output

from .conftest import API, FAKE_KEY, _no_sleep, make_config, text_of

WINDOWS = os.name == "nt"
NETWORK_PATHS = [
    r"\\attacker.invalid\share\log.txt",
    "//attacker.invalid/share/log.txt",
    r"\\?\UNC\attacker.invalid\share\log.txt",
    r"\\.\pipe\something",
]


def build(roots: tuple[Path, ...] = (), **overrides: Any):
    config = dataclasses.replace(make_config(roots=roots), **overrides)
    return create_server(config, TestRailClient(config, sleep=_no_sleep))


def error_of(server, tool: str, args: dict[str, Any]) -> str:
    with pytest.raises(ToolError) as exc:
        asyncio.run(server.call_tool(tool, args))
    return str(exc.value)


@pytest.fixture
def root(tmp_path: Path) -> Path:
    folder = tmp_path / "allowed"
    folder.mkdir()
    (folder / "ok.log").write_text("fine", encoding="utf-8")
    return folder


@pytest.fixture
def no_network_access(monkeypatch):
    """Fail the test if anything touches a network path on disk."""
    touched: list[str] = []

    def guard(name: str, original: Any) -> Any:
        def wrapper(self: Path, *args: Any, **kwargs: Any) -> Any:
            if str(self).startswith(("\\\\", "//")):
                touched.append(f"{name}({self})")
                raise AssertionError(f"network path touched: {name}({self})")
            return original(self, *args, **kwargs)

        return wrapper

    for name in ("resolve", "exists", "stat", "is_file", "is_dir", "open"):
        monkeypatch.setattr(Path, name, guard(name, getattr(Path, name)))
    return touched


# ----------------------------------------------------------------- 54: attachment paths


@pytest.mark.skipif(not WINDOWS, reason="UNC paths exist only on Windows")
@pytest.mark.parametrize("raw", NETWORK_PATHS)
def test_network_paths_are_refused_without_being_opened(root, no_network_access, raw):
    with pytest.raises(AttachmentError, match="outside the allowed attachment directories"):
        validate_attachment_path(raw, [root.resolve()])
    assert no_network_access == []


@pytest.mark.skipif(not WINDOWS, reason="UNC paths exist only on Windows")
def test_dry_run_with_a_network_path_contacts_nothing(root, no_network_access, mock_api):
    server = build(roots=(root.resolve(),))
    message = error_of(
        server,
        "add_attachment_to_run",
        {"run_id": 1, "file_path": NETWORK_PATHS[0], "dry_run": True},
    )
    assert "outside the allowed attachment directories" in message
    assert no_network_access == [] and not mock_api.calls


@pytest.mark.skipif(not WINDOWS, reason="UNC paths exist only on Windows")
def test_network_paths_are_refused_even_with_the_any_path_opt_in(no_network_access):
    with pytest.raises(AttachmentError, match="network share"):
        validate_attachment_path(NETWORK_PATHS[0], [], allow_any_path=True)


@pytest.mark.skipif(not WINDOWS, reason="UNC paths exist only on Windows")
def test_a_root_on_a_share_allows_that_share_only(no_network_access):
    share = Path(r"\\fileserver.invalid\qa\logs")
    inside = Path(r"\\fileserver.invalid\qa\logs\run1\a.log")
    assert attachments._inside_roots(inside, [share])  # decided from the text alone
    assert not attachments._inside_roots(Path(r"\\attacker.invalid\qa\logs\a.log"), [share])
    assert not attachments._inside_roots(Path(r"\\fileserver.invalid\qa\other\a.log"), [share])


def _refusal(raw: str, roots: list[Path]) -> str:
    with pytest.raises(AttachmentError) as exc:
        validate_attachment_path(raw, roots)
    return str(exc.value).replace(raw, "<path>")


def test_outside_files_get_one_answer_whether_they_exist_or_not(tmp_path, root):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("x", encoding="utf-8")
    roots = [root.resolve()]
    existing = _refusal(str(outside / "secret.txt"), roots)
    missing = _refusal(str(outside / "missing.txt"), roots)
    rel_existing = _refusal(os.path.join("..", "outside", "secret.txt"), roots)
    rel_missing = _refusal(os.path.join("..", "outside", "missing.txt"), roots)
    assert existing == missing == rel_existing == rel_missing
    assert "outside the allowed attachment directories" in existing


def test_missing_file_inside_a_root_still_says_not_found(root):
    with pytest.raises(AttachmentError, match="File not found"):
        validate_attachment_path(str(root / "nope.log"), [root.resolve()])


@pytest.mark.skipif(not WINDOWS, reason="8.3 short names exist only on Windows")
def test_short_names_inside_a_root_still_work(root):
    import ctypes

    buffer = ctypes.create_unicode_buffer(1024)
    # getattr: ctypes.windll exists only on Windows, and mypy also checks this on Linux (CI).
    kernel32 = getattr(ctypes, "windll").kernel32  # noqa: B009
    kernel32.GetShortPathNameW(str(root / "ok.log"), buffer, 1024)
    short = buffer.value
    if not short or short == str(root / "ok.log"):
        pytest.skip("8.3 names are disabled on this volume")
    assert validate_attachment_path(short, [root.resolve()]) == (root / "ok.log").resolve()


# ----------------------------------------------------------------- 55: no key in output


def test_secret_forms_cover_every_way_the_key_travels():
    config = make_config()
    basic = base64.b64encode(f"{config.username}:{FAKE_KEY}".encode()).decode()
    assert {FAKE_KEY, basic} <= set(secret_forms(config))
    short = dataclasses.replace(config, api_key=Secret("abc"))
    forms = secret_forms(short)
    assert "abc" not in forms  # too short to redact as plain text without garbling output
    assert base64.b64encode(f"{config.username}:abc".encode()).decode() in forms


def test_echoed_authorization_header_never_reaches_the_assistant(mock_api):
    def echo(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": "headers: " + request.headers["authorization"]})

    mock_api.get(API + "get_project/1").mock(side_effect=echo)
    message = error_of(build(), "get_project", {"project_id": 1})
    assert "Basic " + REDACTED in message
    for form in secret_forms(make_config()):
        assert form not in message


def test_key_in_a_successful_result_is_redacted(mock_api):
    mock_api.get(API + "get_project/1").mock(
        return_value=httpx.Response(200, json={"id": 1, "name": f"pasted {FAKE_KEY} here"})
    )
    text = text_of(asyncio.run(build().call_tool("get_project", {"project_id": 1})))
    assert FAKE_KEY not in text and REDACTED in text


def test_unexpected_errors_are_redacted_too(mock_api, monkeypatch):
    async def boom(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError(f"internal failure near {FAKE_KEY}")

    server = build()
    monkeypatch.setattr(TestRailClient, "get", boom)
    message = error_of(server, "get_project", {"project_id": 1})
    assert FAKE_KEY not in message and "RuntimeError" in message


def test_testrail_error_text_is_capped(mock_api):
    mock_api.get(API + "get_project/1").mock(
        return_value=httpx.Response(400, json={"error": "x" * 100_000})
    )
    message = error_of(build(), "get_project", {"project_id": 1})
    assert len(message) < MAX_ERROR_MESSAGE_CHARS + 400


# ----------------------------------------------------------------- 56: output budget


def test_every_tool_result_stays_within_the_budget(mock_api):
    plan = {"id": 9, "name": "Plan", "description": "d" * 50_000,
            "entries": [{"id": f"e{i}", "name": f"entry {i}",
                         "runs": [{"id": i * 10 + j, "name": "run " * 30} for j in range(5)]}
                        for i in range(500)]}  # fmt: skip
    milestone = {"id": 2, "name": "M", "description": "m" * 300_000}
    mock_api.get(API + "get_plan/9").mock(return_value=httpx.Response(200, json=plan))
    mock_api.get(API + "get_milestone/2").mock(return_value=httpx.Response(200, json=milestone))
    server = build(max_output_chars=20_000)
    for tool, args in (("get_plan", {"plan_id": 9}), ("get_milestone", {"milestone_id": 2})):
        text = text_of(asyncio.run(server.call_tool(tool, args)))
        assert len(text) <= 20_000, tool
        assert "Output cut to stay within the output size budget" in text or "truncated" in text


def test_bound_output_never_changes_the_original(monkeypatch):
    from pestrail import shaping

    # Without text shortening (which happens to copy), the guard must still work on a copy.
    monkeypatch.setattr(shaping, "fit_object", lambda obj, budget: (obj, False))
    shared = [{"id": i, "label": "x" * 40} for i in range(2_000)]
    out = bound_output({"statuses": shared}, 10_000)
    assert len(shared) == 2_000  # e.g. the client's status cache
    assert len(to_json_text(out)) <= 10_000 and "statuses:" in out["note"]
    assert bound_output({"id": 1}, 10_000) == {"id": 1}


# ----------------------------------------------------------------- 57: proxies


@pytest.mark.parametrize(
    ("url", "uses_env"),
    [
        ("http://localhost:8080", False),
        ("http://127.0.0.1", False),
        ("https://testrail.invalid", True),
    ],
)
def test_local_testrail_is_reached_without_a_proxy(url, uses_env):
    config = Config(url=url, username="u@example.invalid", api_key=Secret(FAKE_KEY))
    client = TestRailClient(config)
    try:
        assert client._http.trust_env is uses_env  # HTTP_PROXY would see the key in clear
    finally:
        asyncio.run(client.aclose())


# ----------------------------------------------------------------- 58: plan entries

ENTRY = "3933d74b-4282-4c1f-be62-a641ab427063"
OTHER = "11111111-2222-3333-4444-555555555555"


@pytest.mark.parametrize("dry_run", [True, False])
def test_plan_entry_must_belong_to_the_plan(mock_api, root, dry_run):
    mock_api.get(API + "get_plan/9").mock(
        return_value=httpx.Response(200, json={"id": 9, "entries": [{"id": ENTRY}]})
    )
    posts = mock_api.post(url__startswith=API).mock(return_value=httpx.Response(200, json={}))
    message = error_of(
        build(roots=(root.resolve(),)),
        "add_attachment_to_plan_entry",
        {"plan_id": 9, "entry_id": OTHER, "file_path": "ok.log", "dry_run": dry_run},
    )
    assert f"Entry '{OTHER}' is not part of plan 9" in message
    assert posts.call_count == 0


# ----------------------------------------------------------------- 59: logs and .env


def test_http_libraries_stay_quiet_even_at_debug():
    root = logging.getLogger()
    saved = root.level, {n: logging.getLogger(n).level for n in ("httpx", "httpcore")}
    try:
        root.setLevel(logging.DEBUG)  # as with PESTRAIL_LOG_LEVEL=DEBUG
        for name in ("httpx", "httpcore"):
            logging.getLogger(name).setLevel(logging.NOTSET)
        entry.configure_logging("DEBUG")
        # Named explicitly (not via QUIET_LOGGERS), so dropping one from the list fails here.
        for name in ("httpx", "httpcore"):
            assert logging.getLogger(name).getEffectiveLevel() >= logging.WARNING, name
    finally:
        root.setLevel(saved[0])
        for name, level in saved[1].items():
            logging.getLogger(name).setLevel(level)


def test_env_file_values_are_not_interpolated(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text("TESTRAIL_TIMEOUT=${TESTRAIL_API_KEY}\n", encoding="utf-8")
    for key in [k for k in os.environ if k.startswith(("TESTRAIL_", "PESTRAIL_"))]:
        monkeypatch.delenv(key)
    monkeypatch.setenv("PESTRAIL_ENV_FILE", str(env_file))
    monkeypatch.setenv("TESTRAIL_API_KEY", FAKE_KEY)
    entry._load_dotenv()
    assert os.environ["TESTRAIL_TIMEOUT"] == "${TESTRAIL_API_KEY}"  # literal, key not copied


# ----------------------------------------------------------------- 63: HTML off the loop


def test_rich_text_is_shaped_off_the_event_loop(mock_api):
    seen: set[int] = set()
    results = [{"id": i, "test_id": 7, "status_id": 1, "comment": "<p><b>bold</b></p>"}
               for i in range(3)]  # fmt: skip
    mock_api.get(API + "get_statuses").mock(return_value=httpx.Response(200, json=[]))
    mock_api.get(url__startswith=API + "get_results/7").mock(
        return_value=httpx.Response(200, json={"offset": 0, "limit": 250, "size": 3,
                                               "_links": {"next": None}, "results": results})
    )  # fmt: skip
    from pestrail import shaping

    original = shaping.clean_text

    def spy(value: Any) -> Any:
        seen.add(threading.get_ident())
        return original(value)

    loop_thread = threading.get_ident()
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(shaping, "clean_text", spy)
        out = json.loads(text_of(asyncio.run(build().call_tool("get_results", {"test_id": 7}))))
    assert out["results"][0]["comment"] == "**bold**"
    assert seen and loop_thread not in seen  # converted in a worker thread
