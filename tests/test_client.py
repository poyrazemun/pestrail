from __future__ import annotations

import asyncio
import base64
import dataclasses
import json
import logging
import re
from pathlib import Path
from typing import Any

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from pestrail import client as client_module
from pestrail.client import (
    ALLOWED_METHODS,
    FORBIDDEN_PREFIXES,
    MAX_ERROR_MESSAGE_CHARS,
    OPT_IN_WRITE_METHODS,
    READ_METHODS,
    WRITE_METHODS,
    MethodNotAllowedError,
    TestRailClient,
    TestRailError,
    describe_network_error,
    extract_items,
    read_upload,
    redact_data,
)
from pestrail.config import REDACTED, Secret, secret_forms
from pestrail.serialize import to_json_text
from pestrail.server import create_server

from .conftest import API, FAKE_KEY, _no_sleep, make_config, run, text_of


def error_of(server: Any, tool: str, args: dict[str, Any]) -> str:
    """The message of a tool call that fails."""
    with pytest.raises(ToolError) as exc:
        asyncio.run(server.call_tool(tool, args))
    return str(exc.value)


# ----------------------------------------------------------------- allowlist safety


def test_no_allowlisted_method_is_destructive():
    for method in ALLOWED_METHODS:
        assert not method.startswith("delete_"), method
        assert not method.startswith(FORBIDDEN_PREFIXES), method


def test_no_case_suite_section_or_run_mutation_in_allowlist():
    # add_case (creating a NEW case) is the only creation allowed, and only behind an
    # explicit opt-in (see test_add_case_needs_the_opt_in). Nothing else may be created,
    # and nothing existing may be changed.
    assert {"add_case"} == OPT_IN_WRITE_METHODS
    assert OPT_IN_WRITE_METHODS <= WRITE_METHODS
    forbidden = {
        "update_case",
        "update_cases",
        "move_cases_to_section",
        "copy_cases_to_section",
        "add_suite",
        "update_suite",
        "add_section",
        "update_section",
        "move_section",
        "close_run",
        "close_plan",
        "add_run",
        "update_run",
        "add_plan",
        "update_plan",
        "add_plan_entry",
        "update_plan_entry",
        "add_milestone",
        "update_milestone",
    }
    assert not (ALLOWED_METHODS & forbidden)


def test_write_methods_only_add_results_or_attachments():
    for method in WRITE_METHODS - OPT_IN_WRITE_METHODS:
        assert method.startswith(("add_result", "add_attachment_to_")), method


def test_add_case_needs_the_opt_in(mock_api):
    """The client refuses add_case unless case creation is on, even in write mode."""
    route = mock_api.post(API + "add_case/5").mock(return_value=httpx.Response(200, json={}))
    off = TestRailClient(make_config(), sleep=_no_sleep)
    with pytest.raises(MethodNotAllowedError, match="TESTRAIL_ALLOW_CASE_CREATION"):
        run(off.post("add_case", 5, body={"title": "x"}))
    assert route.call_count == 0
    on = TestRailClient(
        dataclasses.replace(make_config(), allow_case_creation=True), sleep=_no_sleep
    )
    run(on.post("add_case", 5, body={"title": "x"}))
    assert route.call_count == 1


def test_read_methods_are_all_get():
    assert all(m.startswith("get_") for m in READ_METHODS)


def test_allowlists_are_frozen():
    assert isinstance(ALLOWED_METHODS, frozenset)
    assert isinstance(READ_METHODS, frozenset)
    assert isinstance(WRITE_METHODS, frozenset)


def test_client_module_has_no_delete_code():
    source = Path(client_module.__file__).read_text(encoding="utf-8")
    assert not re.search(r"[\"']delete_\w+[\"']", source)


@pytest.mark.parametrize(
    "method", ["delete_case", "delete_run", "close_run", "update_case", "add_case", "get_nope"]
)
def test_non_allowlisted_method_raises_before_request(client, mock_api, method):
    route = mock_api.route().mock(return_value=httpx.Response(200, json={}))
    with pytest.raises(MethodNotAllowedError):
        run(client._request(method, (1,)))
    with pytest.raises(MethodNotAllowedError):
        client.build_url(method)
    assert route.call_count == 0


def test_get_rejects_write_method_and_post_rejects_read(client, mock_api):
    route = mock_api.route().mock(return_value=httpx.Response(200, json={}))
    with pytest.raises(MethodNotAllowedError):
        run(client.get("add_result", 1))
    with pytest.raises(MethodNotAllowedError):
        run(client.post("get_case", 1))
    with pytest.raises(MethodNotAllowedError):
        run(client.upload("add_result", 1, file_path=Path("x"), reader=read_upload))
    assert route.call_count == 0


def test_read_only_blocks_writes_in_client(mock_api):
    route = mock_api.route().mock(return_value=httpx.Response(200, json={}))
    ro = TestRailClient(make_config(read_only=True), sleep=_no_sleep)
    with pytest.raises(MethodNotAllowedError, match="read-only"):
        run(ro.post("add_result", 1, body={"status_id": 1}))
    assert route.call_count == 0


# ----------------------------------------------------------------- URL building


def test_build_url_uses_ampersand_for_params(client):
    url = client.build_url("get_cases", (1,), {"suite_id": 2, "filter": "login & logout"})
    assert url == API + "get_cases/1&suite_id=2&filter=login%20%26%20logout"
    assert url.count("?") == 1


def test_build_url_formats_lists_and_bools_and_skips_none(client):
    url = client.build_url(
        "get_tests", (5,), {"status_id": [1, 5], "x": None, "is_completed": True}
    )
    assert url == API + "get_tests/5&status_id=1,5&is_completed=1"


def test_build_url_rejects_non_int_path_args(client):
    with pytest.raises(TestRailError):
        client.build_url("get_case", ("1/../delete_case",))
    with pytest.raises(TestRailError):
        client.build_url("get_case", (-1,))
    with pytest.raises(TestRailError):
        client.build_url("get_case", ("12",))  # numeric strings must be parsed to int first


def test_build_url_accepts_guid_for_plan_entry(client):
    guid = "3933d74b-4282-4c1f-be62-a641ab427063"
    url = client.build_url("add_attachment_to_plan_entry", (7, guid))
    assert url == API + f"add_attachment_to_plan_entry/7/{guid}"


def test_params_cannot_inject(client):
    url = client.build_url("get_cases", (1,), {"filter": "a&limit=1/../../delete_case/1"})
    assert "&limit=1" not in url
    assert "delete_case" in url  # present only as an encoded value of filter
    assert url.endswith("filter=a%26limit%3D1%2F..%2F..%2Fdelete_case%2F1")


def test_credentials_not_in_url(client):
    url = client.build_url("get_projects")
    assert FAKE_KEY not in url
    assert "@" not in url


# ----------------------------------------------------------------- requests


def test_get_sends_basic_auth_and_returns_json(client, mock_api):
    route = mock_api.get(API + "get_case/7").mock(
        return_value=httpx.Response(200, json={"id": 7, "title": "Login"})
    )
    assert run(client.get("get_case", 7)) == {"id": 7, "title": "Login"}
    request = route.calls.last.request
    expected = base64.b64encode(f"qa@example.invalid:{FAKE_KEY}".encode()).decode()
    assert request.headers["Authorization"] == f"Basic {expected}"
    assert FAKE_KEY not in str(request.url)


def test_post_sends_json_content_type(client, mock_api):
    route = mock_api.post(API + "add_result/9").mock(
        return_value=httpx.Response(200, json={"id": 100})
    )
    assert run(client.post("add_result", 9, body={"status_id": 1})) == {"id": 100}
    request = route.calls.last.request
    assert request.headers["Content-Type"] == "application/json"
    assert request.content == b'{"status_id":1}'


def test_upload_is_multipart_with_attachment_field(client, mock_api, tmp_path):
    f = tmp_path / "log.txt"
    f.write_text("hello", encoding="utf-8")
    route = mock_api.post(API + "add_attachment_to_result/5").mock(
        return_value=httpx.Response(200, json={"attachment_id": 42})
    )
    assert run(client.upload("add_attachment_to_result", 5, file_path=f, reader=read_upload)) == {
        "attachment_id": 42
    }
    request = route.calls.last.request
    assert request.headers["Content-Type"].startswith("multipart/form-data")
    assert b'name="attachment"; filename="log.txt"' in request.content
    assert b"hello" in request.content


@pytest.mark.parametrize(
    ("status", "error", "fragment"),
    [
        (400, "Field :case_id is not a valid test case.", "not a valid test case"),
        (401, "Authentication failed: invalid or missing user/password or session cookie.", "API"),
        (403, "You are not allowed to add results.", "Permission denied"),
        (404, None, "Not found"),
        (500, None, "Request failed"),
    ],
)
def test_errors_are_surfaced(client, mock_api, status, error, fragment):
    body = {"error": error} if error else {}
    mock_api.get(API + "get_case/1").mock(return_value=httpx.Response(status, json=body))
    with pytest.raises(TestRailError) as info:
        run(client.get("get_case", 1))
    assert info.value.status_code == status
    assert fragment in str(info.value)
    assert FAKE_KEY not in str(info.value)


def test_non_json_error_body(client, mock_api):
    mock_api.get(API + "get_case/1").mock(return_value=httpx.Response(502, text="<html>bad</html>"))
    with pytest.raises(TestRailError, match="502"):
        run(client.get("get_case", 1))


def test_redirect_not_followed(client, mock_api):
    mock_api.get(API + "get_projects").mock(
        return_value=httpx.Response(302, headers={"Location": "https://elsewhere.invalid/"})
    )
    with pytest.raises(TestRailError, match="redirect"):
        run(client.get("get_projects"))


def test_network_error_is_wrapped(client, mock_api):
    mock_api.get(API + "get_projects").mock(side_effect=httpx.ConnectError("boom"))
    with pytest.raises(TestRailError, match="Could not reach"):
        run(client.get("get_projects"))


def test_ssl_error_has_actionable_hint(client, mock_api):
    mock_api.get(API + "get_projects").mock(
        side_effect=httpx.ConnectError(
            "[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: unable to get local "
            "issuer certificate"
        )
    )
    with pytest.raises(TestRailError) as info:
        run(client.get("get_projects"))
    message = str(info.value)
    assert "CERTIFICATE_VERIFY_FAILED" in message
    assert "TESTRAIL_CA_BUNDLE" in message


def test_dns_error_hint(client, mock_api):
    mock_api.get(API + "get_projects").mock(
        side_effect=httpx.ConnectError("[Errno 11001] getaddrinfo failed")
    )
    with pytest.raises(TestRailError, match="could not be resolved"):
        run(client.get("get_projects"))


def test_proxy_error_hint(client, mock_api):
    mock_api.get(API + "get_projects").mock(side_effect=httpx.ProxyError("407 auth required"))
    with pytest.raises(TestRailError, match="HTTPS_PROXY"):
        run(client.get("get_projects"))


def test_network_error_redacts_secret_and_truncates(client, mock_api):
    mock_api.get(API + "get_projects").mock(
        side_effect=httpx.ConnectError(f"weird failure {FAKE_KEY} " + "x" * 1000)
    )
    with pytest.raises(TestRailError) as info:
        run(client.get("get_projects"))
    message = str(info.value)
    assert FAKE_KEY not in message
    assert "********" in message
    assert len(message) < 700


def test_ssl_context_uses_ca_bundle():
    import certifi

    from pestrail.client import build_ssl_context

    cfg = make_config()
    ctx = build_ssl_context(type(cfg)(**{**cfg.__dict__, "ca_bundle": Path(certifi.where())}))
    assert ctx.verify_mode.name == "CERT_REQUIRED"
    assert ctx.check_hostname is True
    assert len(ctx.get_ca_certs()) > 10


def test_ssl_context_default_verifies():
    from pestrail.client import build_ssl_context

    ctx = build_ssl_context(make_config())
    assert ctx.verify_mode.name == "CERT_REQUIRED"
    assert ctx.check_hostname is True


def test_timeout_is_wrapped(client, mock_api):
    mock_api.get(API + "get_projects").mock(side_effect=httpx.ReadTimeout("slow"))
    with pytest.raises(TestRailError, match="timed out"):
        run(client.get("get_projects"))


# ----------------------------------------------------------------- 429 retry


def test_retries_429_with_retry_after(mock_api):
    delays: list[float] = []

    async def fake_sleep(d: float) -> None:
        delays.append(d)

    c = TestRailClient(make_config(), sleep=fake_sleep)
    route = mock_api.get(API + "get_projects").mock(
        side_effect=[
            httpx.Response(429, headers={"Retry-After": "2"}),
            httpx.Response(429, headers={"Retry-After": "1"}),
            httpx.Response(200, json=[{"id": 1}]),
        ]
    )
    assert run(c.get("get_projects")) == [{"id": 1}]
    assert route.call_count == 3
    assert delays == [2.0, 1.0]


def test_429_gives_up_after_max_retries(mock_api):
    c = TestRailClient(make_config(), sleep=_no_sleep, max_retries=2)
    route = mock_api.get(API + "get_projects").mock(
        return_value=httpx.Response(429, headers={"Retry-After": "1"}, json={"error": "slow down"})
    )
    with pytest.raises(TestRailError) as info:
        run(c.get("get_projects"))
    assert info.value.status_code == 429
    assert route.call_count == 3


def test_429_fails_fast_when_retry_after_exceeds_budget(mock_api):
    delays: list[float] = []

    async def fake_sleep(d: float) -> None:
        delays.append(d)

    c = TestRailClient(make_config(), sleep=fake_sleep)
    route = mock_api.get(API + "get_projects").mock(
        return_value=httpx.Response(429, headers={"Retry-After": "120"}, json={"error": "slow"})
    )
    with pytest.raises(TestRailError, match="asked to wait 120s") as info:
        run(c.get("get_projects"))
    assert info.value.status_code == 429
    assert route.call_count == 1  # no pointless retry
    assert delays == []


def test_429_total_wait_is_budgeted(mock_api):
    delays: list[float] = []

    async def fake_sleep(d: float) -> None:
        delays.append(d)

    c = TestRailClient(make_config(), sleep=fake_sleep, max_retries=5, max_total_wait=30)
    route = mock_api.get(API + "get_projects").mock(
        return_value=httpx.Response(429, headers={"Retry-After": "20"})
    )
    with pytest.raises(TestRailError):
        run(c.get("get_projects"))
    assert delays == [20.0]  # a second 20s wait would exceed the 30s budget
    assert route.call_count == 2


def test_upload_uses_upload_timeout(mock_api, tmp_path):
    f = tmp_path / "big.log"
    f.write_text("x", encoding="utf-8")
    cfg = make_config()
    c = TestRailClient(type(cfg)(**{**cfg.__dict__, "upload_timeout": 600.0}), sleep=_no_sleep)
    route = mock_api.post(API + "add_attachment_to_run/1").mock(
        return_value=httpx.Response(200, json={"attachment_id": 1})
    )
    run(c.upload("add_attachment_to_run", 1, file_path=f, reader=read_upload))
    timeout = route.calls.last.request.extensions["timeout"]
    assert timeout["read"] == 600.0
    assert timeout["write"] == 600.0
    assert timeout["connect"] == cfg.timeout


def test_upload_timeout_message(client, mock_api, tmp_path):
    f = tmp_path / "big.log"
    f.write_text("x", encoding="utf-8")
    mock_api.post(API + "add_attachment_to_run/1").mock(side_effect=httpx.WriteTimeout("slow"))
    with pytest.raises(TestRailError, match="TESTRAIL_UPLOAD_TIMEOUT"):
        run(client.upload("add_attachment_to_run", 1, file_path=f, reader=read_upload))


def test_retry_after_is_capped():
    assert client_module._parse_retry_after("100000") == client_module.MAX_RETRY_DELAY
    assert client_module._parse_retry_after(None) == client_module.DEFAULT_RETRY_DELAY
    assert client_module._parse_retry_after("garbage") == client_module.DEFAULT_RETRY_DELAY
    assert client_module._parse_retry_after("-5") == 0.0


# ----------------------------------------------------------------- pagination


def test_extract_items_bare_list():
    items, meta = extract_items([{"id": 1}], "cases")
    assert items == [{"id": 1}]
    assert meta == {"paginated": False}


def test_extract_items_paginated_object():
    data = {
        "offset": 0,
        "limit": 250,
        "size": 1,
        "_links": {"next": "/api/v2/get_cases/1&offset=250", "prev": None},
        "cases": [{"id": 1}],
    }
    items, meta = extract_items(data, "cases")
    assert items == [{"id": 1}]
    assert meta["has_more"] is True
    assert meta["limit"] == 250


def test_get_all_follows_next(client, mock_api):
    page1 = {
        "offset": 0,
        "limit": 2,
        "size": 2,
        "_links": {"next": "/api/v2/get_cases/1&limit=2&offset=2", "prev": None},
        "cases": [{"id": 1}, {"id": 2}],
    }
    page2 = {
        "offset": 2,
        "limit": 2,
        "size": 1,
        "_links": {"next": None, "prev": "/api/v2/get_cases/1&limit=2&offset=0"},
        "cases": [{"id": 3}],
    }
    route = mock_api.get(url__startswith=API + "get_cases/1").mock(
        side_effect=[httpx.Response(200, json=page1), httpx.Response(200, json=page2)]
    )
    items, truncated = run(client.get_all("get_cases", 1, key="cases", params={"limit": 2}))
    assert [i["id"] for i in items] == [1, 2, 3]
    assert truncated is False
    assert str(route.calls[1].request.url).endswith("&limit=2&offset=2")


def test_get_all_ignores_malicious_next_link(client, mock_api):
    page1 = {
        "offset": 0,
        "limit": 1,
        "size": 1,
        "_links": {"next": "/api/v2/delete_project/1"},
        "cases": [{"id": 1}],
    }
    page2 = {"offset": 1, "limit": 1, "size": 0, "_links": {"next": None}, "cases": []}
    route = mock_api.get(url__startswith=API + "get_cases/1").mock(
        side_effect=[httpx.Response(200, json=page1), httpx.Response(200, json=page2)]
    )
    run(client.get_all("get_cases", 1, key="cases"))
    for call in route.calls:
        assert "delete_" not in str(call.request.url)


def test_get_all_respects_cap(client, mock_api):
    def page(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "offset": 0,
                "limit": 2,
                "size": 2,
                "_links": {"next": "/x"},
                "cases": [{"id": 1}, {"id": 2}],
            },
        )

    mock_api.get(url__startswith=API + "get_cases/1").mock(side_effect=page)
    items, truncated = run(client.get_all("get_cases", 1, key="cases", max_items=5))
    assert len(items) == 5
    assert truncated is True


def test_get_all_exact_boundary_is_not_truncated(client, mock_api):
    mock_api.get(url__startswith=API + "get_cases/1").mock(
        return_value=httpx.Response(
            200,
            json={
                "offset": 0,
                "limit": 3,
                "size": 3,
                "_links": {"next": None},
                "cases": [{"id": 1}, {"id": 2}, {"id": 3}],
            },
        )
    )
    items, truncated = run(client.get_all("get_cases", 1, key="cases", max_items=3))
    assert len(items) == 3
    assert truncated is False


def test_get_all_exact_boundary_with_more_is_truncated(client, mock_api):
    mock_api.get(url__startswith=API + "get_cases/1").mock(
        return_value=httpx.Response(
            200,
            json={
                "offset": 0,
                "limit": 3,
                "size": 3,
                "_links": {"next": "/api/v2/get_cases/1&offset=3"},
                "cases": [{"id": 1}, {"id": 2}, {"id": 3}],
            },
        )
    )
    items, truncated = run(client.get_all("get_cases", 1, key="cases", max_items=3))
    assert len(items) == 3
    assert truncated is True


def test_get_all_bare_list_applies_offset(client, mock_api):
    # TestRail < 6.7 ignores offset and returns everything as a bare list.
    mock_api.get(url__startswith=API + "get_projects").mock(
        return_value=httpx.Response(200, json=[{"id": i} for i in range(5)])
    )
    items, truncated = run(client.get_all("get_projects", key="projects", params={"offset": 2}))
    assert [i["id"] for i in items] == [2, 3, 4]
    assert truncated is False


def test_get_all_bare_list_single_request(client, mock_api):
    route = mock_api.get(API + "get_projects").mock(
        return_value=httpx.Response(200, json=[{"id": 1}, {"id": 2}])
    )
    items, truncated = run(client.get_all("get_projects", key="projects"))
    assert len(items) == 2
    assert truncated is False
    assert route.call_count == 1


def test_statuses_are_cached(client, mock_api):
    route = mock_api.get(API + "get_statuses").mock(
        return_value=httpx.Response(200, json=[{"id": 1, "name": "passed"}])
    )
    run(client.get_statuses())
    run(client.get_statuses())
    assert route.call_count == 1


def test_statuses_cache_expires(client, mock_api):
    route = mock_api.get(API + "get_statuses").mock(
        return_value=httpx.Response(200, json=[{"id": 1, "name": "passed"}])
    )
    run(client.get_statuses())
    client._status_cache_at -= client._status_ttl + 1
    run(client.get_statuses())
    assert route.call_count == 2


def test_response_body_too_large(client, mock_api):
    from pestrail.client import MAX_RESPONSE_BYTES

    huge = b"{" + b'"x":"' + (b"y" * (MAX_RESPONSE_BYTES + 10)) + b'"}'
    mock_api.get(API + "get_projects").mock(return_value=httpx.Response(200, content=huge))
    with pytest.raises(TestRailError, match="too large"):
        run(client.get("get_projects"))


class _CountingStream(httpx.AsyncByteStream):
    """Streams ``total`` bytes in chunks and records how much was actually consumed."""

    def __init__(self, total: int, chunk: int = 1024) -> None:
        self.total, self.chunk, self.sent = total, chunk, 0

    async def __aiter__(self):
        while self.sent < self.total:
            n = min(self.chunk, self.total - self.sent)
            self.sent += n
            yield b"y" * n


def test_oversized_stream_is_not_read_in_full(mock_api):
    # No Content-Length (chunked): reading must stop right after the cap is crossed.
    stream = _CountingStream(total=1_000_000)
    mock_api.get(API + "get_projects").mock(return_value=httpx.Response(200, stream=stream))
    c = TestRailClient(make_config(), sleep=_no_sleep, max_response_bytes=10_000)
    with pytest.raises(TestRailError, match="too large"):
        run(c.get("get_projects"))
    assert stream.sent <= 10_000 + 1024  # never more than one chunk past the cap


def test_declared_content_length_rejected_before_reading(mock_api):
    stream = _CountingStream(total=50_000)
    mock_api.get(API + "get_projects").mock(
        return_value=httpx.Response(200, headers={"Content-Length": "50000"}, stream=stream)
    )
    c = TestRailClient(make_config(), sleep=_no_sleep, max_response_bytes=10_000)
    with pytest.raises(TestRailError, match="too large"):
        run(c.get("get_projects"))
    assert stream.sent == 0


def test_gzip_response_is_decoded_once(client, mock_api):
    import gzip
    import json as _json

    body = gzip.compress(_json.dumps([{"id": 1, "name": "Ödeme"}]).encode())
    mock_api.get(API + "get_projects").mock(
        return_value=httpx.Response(200, headers={"Content-Encoding": "gzip"}, content=body)
    )
    assert run(client.get("get_projects")) == [{"id": 1, "name": "Ödeme"}]


def test_unknown_method_hint_is_not_about_ids(client, mock_api):
    mock_api.get(API + "get_case/1").mock(
        return_value=httpx.Response(404, json={"error": "Unknown method 'get_case'"})
    )
    with pytest.raises(TestRailError) as info:
        run(client.get("get_case", 1))
    message = str(info.value)
    assert "does not support this API method" in message
    assert "Check the ID" not in message


def test_get_result_is_not_allowlisted():
    # TestRail has no single-result endpoint (verified against a live instance:
    # "Unknown method 'get_result'"), so it must not be relied upon anywhere.
    assert "get_result" not in ALLOWED_METHODS


# ----------------------------------------------------------------- secrecy


def test_api_key_not_in_repr_or_logs(client, mock_api, caplog):
    caplog.set_level(logging.DEBUG)
    mock_api.get(API + "get_projects").mock(return_value=httpx.Response(200, json=[]))
    mock_api.get(API + "get_case/1").mock(return_value=httpx.Response(401, json={"error": "no"}))
    run(client.get("get_projects"))
    with pytest.raises(TestRailError):
        run(client.get("get_case", 1))
    assert FAKE_KEY not in repr(client)
    assert FAKE_KEY not in caplog.text
    encoded = base64.b64encode(f"qa@example.invalid:{FAKE_KEY}".encode()).decode()
    assert encoded not in caplog.text


# ----------------------------------------------------------------- 75: redaction first

ODD_KEY = 'odd"key\\with-quote-1234'


def _server_with_key(key: str):
    config = dataclasses.replace(make_config(), api_key=Secret(key))
    return create_server(config, TestRailClient(config, sleep=_no_sleep))


def test_a_key_with_json_special_characters_never_reaches_the_assistant(mock_api):
    mock_api.get(API + "get_project/1").mock(
        return_value=httpx.Response(200, json={"id": 1, "name": f"echo {ODD_KEY} echo"})
    )
    text = text_of(
        asyncio.run(_server_with_key(ODD_KEY).call_tool("get_project", {"project_id": 1}))
    )
    assert json.dumps(ODD_KEY)[1:-1] not in text and ODD_KEY not in text
    assert REDACTED in text


def test_cut_error_text_never_carries_part_of_the_key(mock_api):
    # The key straddles TestRail's error-text limit: cutting first would leave its start.
    error = "x" * (MAX_ERROR_MESSAGE_CHARS - 10) + FAKE_KEY
    mock_api.get(API + "get_project/1").mock(
        return_value=httpx.Response(400, json={"error": error})
    )
    message = error_of(create_server(make_config(), TestRailClient(make_config(), sleep=_no_sleep)),
                       "get_project", {"project_id": 1})  # fmt: skip
    assert FAKE_KEY[:8] not in message and REDACTED in message


def test_cut_network_error_never_carries_part_of_the_key():
    detail = "y" * 290 + FAKE_KEY
    message = describe_network_error("get_case", httpx.ConnectError(detail), [FAKE_KEY])
    assert FAKE_KEY[:8] not in message and REDACTED in message


def test_the_client_hands_out_responses_without_the_key(client, mock_api):
    mock_api.get(API + "get_project/1").mock(
        return_value=httpx.Response(200, json={"id": 1, "notes": [f"see {FAKE_KEY}"]})
    )
    data = run(client.get("get_project", 1))
    assert FAKE_KEY not in json.dumps(data) and REDACTED in data["notes"][0]


def test_a_cut_comment_never_carries_part_of_the_key(mock_api):
    # The default comment cut (2000 characters) falls inside the key.
    comment = "c" * 1_990 + FAKE_KEY + "d" * 100
    mock_api.get(API + "get_statuses").mock(return_value=httpx.Response(200, json=[]))
    mock_api.get(url__startswith=API + "get_results/7").mock(
        return_value=httpx.Response(200, json={"offset": 0, "limit": 250, "size": 1,
                                               "_links": {"next": None},
                                               "results": [{"id": 1, "test_id": 7,
                                                            "comment": comment}]})
    )  # fmt: skip
    server = create_server(make_config(), TestRailClient(make_config(), sleep=_no_sleep))
    text = text_of(asyncio.run(server.call_tool("get_results", {"test_id": 7})))
    assert "truncated" in text and FAKE_KEY[:8] not in text


def test_parsed_data_is_cleaned_everywhere():
    data = {"a": [{"b": f"x{FAKE_KEY}"}], FAKE_KEY: 1, "deep": [[[f"{FAKE_KEY}"]]]}
    cleaned = redact_data(data, [FAKE_KEY])
    assert FAKE_KEY not in to_json_text(cleaned)


def test_secret_forms_include_json_escaped_forms():
    config = dataclasses.replace(make_config(), api_key=Secret(ODD_KEY))
    assert json.dumps(ODD_KEY)[1:-1] in secret_forms(config)


def test_long_case_text_with_the_key_is_cleaned_before_any_cut(mock_api):
    case = {"id": 5, "title": "t", "custom_preconds": "z" * 39_990 + FAKE_KEY}
    mock_api.get(API + "get_case/5").mock(return_value=httpx.Response(200, json=case))
    text = text_of(asyncio.run(
        create_server(make_config(), TestRailClient(make_config(), sleep=_no_sleep)).call_tool(
            "get_case", {"case_id": 5})))  # fmt: skip
    assert FAKE_KEY[:8] not in text


# ----------------------------------------------------------------- 74, 79: timeouts, byte cap


def test_a_refused_connection_did_not_create_anything(client, mock_api):
    mock_api.post(url__startswith=API + "add_result/").mock(
        side_effect=httpx.ConnectError("refused")
    )
    with pytest.raises(TestRailError) as exc:
        run(client.post("add_result", 1, body={"status_id": 1}))
    assert "may still have" not in str(exc.value)


def test_get_all_stops_at_the_total_byte_cap(mock_api):
    page = {"offset": 0, "limit": 2, "size": 2, "_links": {"next": "/next"},
            "cases": [{"id": 1, "title": "x" * 500}, {"id": 2, "title": "y" * 500}]}  # fmt: skip
    route = mock_api.get(url__startswith=API + "get_cases/1").mock(
        return_value=httpx.Response(200, json=page)
    )
    client = TestRailClient(make_config(), sleep=_no_sleep, max_total_bytes=2_500)
    try:
        items, truncated = run(client.get_all("get_cases", 1, key="cases", max_items=1_000))
    finally:
        run(client.aclose())
    assert truncated is True and route.call_count == 3 and len(items) == 6
