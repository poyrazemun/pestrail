"""Validate server.json with the MCP Registry before anything is published (stdlib only).

    python .github/scripts/registry_validate.py [server.json]

Sends the file to the registry's public validate endpoint (no login; the same check
`mcp-publisher validate` makes). It only checks the metadata, not whether the PyPI release
exists yet, so the release workflow runs it before the PyPI upload.

Exit codes: 0 valid, 1 rejected (fix server.json; nothing was published), 0 with a warning
if the registry cannot be reached (the publish step validates again later).
"""

from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

VALIDATE_URL = "https://registry.modelcontextprotocol.io/v0/validate"
TIMEOUT = 30


def validate(data: bytes) -> tuple[bool | None, str]:
    """(True, ...) valid, (False, why) rejected, (None, why) registry unavailable."""
    request = urllib.request.Request(
        VALIDATE_URL, data=data, method="POST", headers={"Content-Type": "application/json"}
    )
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT) as response:  # noqa: S310
            body: Any = json.loads(response.read())
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:2000]
        if 400 <= exc.code < 500:
            return False, f"HTTP {exc.code}: {detail}"
        return None, f"HTTP {exc.code}: {detail}"
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        return None, str(exc)
    if isinstance(body, dict) and body.get("valid") is True:
        return True, "server.json is valid"
    issues = body.get("issues") if isinstance(body, dict) else body
    return False, json.dumps(issues, ensure_ascii=False)[:2000]


def main(argv: list[str]) -> int:
    path = Path(argv[1] if len(argv) > 1 else "server.json")
    valid, message = validate(path.read_bytes())
    if valid:
        print(message)
        return 0
    if valid is None:
        print(f"::warning::MCP Registry validation unavailable ({message}); continuing.")
        return 0
    print(f"::error::server.json rejected by the MCP Registry: {message}")
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
