"""MCP Registry metadata (server.json) and the pre-publish validation script.

No network: the registry's validate endpoint is replaced by fakes. Skipped in the sdist,
which has neither server.json nor .github/.
"""

from __future__ import annotations

import importlib.util
import io
import json
import re
import urllib.error
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from pestrail import __version__
from pestrail.config import load_config

ROOT = Path(__file__).resolve().parents[1]
SERVER_JSON = ROOT / "server.json"
SCRIPT = ROOT / ".github" / "scripts" / "registry_validate.py"

if not SERVER_JSON.exists() or not SCRIPT.exists():  # pragma: no cover - sdist
    pytest.skip("registry files are not in the sdist", allow_module_level=True)

SERVER = json.loads(SERVER_JSON.read_text("utf-8"))
PACKAGE = SERVER["packages"][0]
ENV = {item["name"]: item for item in PACKAGE["environmentVariables"]}


def _load_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("registry_validate", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


rv = _load_script()


# ----------------------------------------------------------------- server.json


def test_describes_this_pypi_release():
    assert SERVER["$schema"].endswith("/2025-12-11/server.schema.json")
    assert SERVER["name"] == "io.github.poyrazemun/pestrail"
    assert SERVER["version"] == PACKAGE["version"] == __version__
    assert len(SERVER["packages"]) == 1
    assert PACKAGE["registryType"] == "pypi" and PACKAGE["identifier"] == "pestrail"
    assert PACKAGE["runtimeHint"] == "uvx" and PACKAGE["transport"] == {"type": "stdio"}
    assert len(SERVER["description"]) <= 100  # registry limit
    assert SERVER["repository"] == {
        "url": "https://github.com/poyrazemun/pestrail",
        "source": "github",
    }


def test_readme_proves_package_ownership():
    readme = (ROOT / "README.md").read_text("utf-8")
    assert re.search(rf"^<!-- mcp-name: {re.escape(SERVER['name'])} -->$", readme, re.MULTILINE)


def test_only_real_settings_are_listed():
    documented = set(
        re.findall(
            r"^\| `([A-Z_]+)` \|",
            (ROOT / "docs" / "configuration.md").read_text("utf-8"),
            re.MULTILINE,
        )
    )
    assert set(ENV) <= documented, set(ENV) - documented


def test_safe_by_default():
    assert {n for n, e in ENV.items() if e.get("isRequired")} == {
        "TESTRAIL_URL", "TESTRAIL_USERNAME", "TESTRAIL_API_KEY",
    }  # fmt: skip
    assert {n for n, e in ENV.items() if e.get("isSecret")} == {"TESTRAIL_API_KEY"}
    assert ENV["TESTRAIL_READ_ONLY"]["default"] == "true"  # clients start read-only
    assert ENV["PESTRAIL_ENV_FILE"]["value"] == "none"  # only the client's settings count


def test_defaults_give_a_working_read_only_server():
    # What a registry client passes when the user fills in only the required values.
    env = {name: item.get("value") or item.get("default") or "" for name, item in ENV.items()}
    env.update(TESTRAIL_URL="https://testrail.invalid", TESTRAIL_USERNAME="qa@example.invalid",
               TESTRAIL_API_KEY="dummy")  # fmt: skip
    config = load_config({k: v for k, v in env.items() if v})
    assert config.read_only is True


# ----------------------------------------------------------------- registry_validate.py


class _Response(io.BytesIO):
    def __enter__(self) -> _Response:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def _fake(result: Any) -> Any:
    def urlopen(request: Any, timeout: float) -> Any:
        assert request.full_url == rv.VALIDATE_URL and request.get_method() == "POST"
        assert timeout == rv.TIMEOUT
        if isinstance(result, Exception):
            raise result
        return _Response(json.dumps(result).encode())

    return urlopen


def _http_error(code: int, body: str) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(rv.VALIDATE_URL, code, "x", {}, io.BytesIO(body.encode()))  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("result", "exit_code", "marker"),
    [
        ({"valid": True, "issues": []}, 0, "server.json is valid"),
        ({"valid": False, "issues": [{"message": "version must be a specific version"}]}, 1,
         "::error::server.json rejected by the MCP Registry"),
        (_http_error(422, '{"detail": "validation failed"}'), 1, "HTTP 422"),
        (_http_error(503, "down"), 0, "::warning::MCP Registry validation unavailable"),
        (urllib.error.URLError("no route"), 0, "::warning::"),
        (TimeoutError("slow"), 0, "::warning::"),
    ],
)  # fmt: skip
def test_validation_outcomes(monkeypatch, tmp_path, capsys, result, exit_code, marker):
    monkeypatch.setattr(rv.urllib.request, "urlopen", _fake(result))
    path = tmp_path / "server.json"
    path.write_text("{}", encoding="utf-8")
    assert rv.main(["registry_validate.py", str(path)]) == exit_code
    assert marker in capsys.readouterr().out


def test_sends_the_file_unchanged(monkeypatch, tmp_path):
    sent: list[bytes] = []

    def urlopen(request: Any, timeout: float) -> Any:
        sent.append(request.data)
        return _Response(b'{"valid": true}')

    monkeypatch.setattr(rv.urllib.request, "urlopen", urlopen)
    assert rv.main(["registry_validate.py", str(SERVER_JSON)]) == 0
    assert sent == [SERVER_JSON.read_bytes()]
