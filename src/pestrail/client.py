"""TestRail API v2 HTTP client.

Safety model
------------
Every request goes through :meth:`TestRailClient._request`, which refuses any
API method that is not in :data:`ALLOWED_METHODS` *before* a request is built.
There are deliberately no ``delete_*``, ``close_*``, ``update_*``, ``move_*`` or
``copy_*`` methods, and no suite/section/run/plan ``add_*`` methods, in the allowlist.
The only ``add_*`` methods add results and attachments, plus ``add_case`` (a NEW case;
only with TESTRAIL_ALLOW_CASE_CREATION=true, see :data:`OPT_IN_WRITE_METHODS`). Adding a
method requires editing this file, and ``tests/test_client.py`` fails if anything
destructive appears here.

Every response is cleaned of the API key (in any form it travels in) right after it is
parsed, before anything can shorten or reshape it.
"""

from __future__ import annotations

import asyncio
import email.utils
import inspect
import logging
import re
import ssl
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, BinaryIO
from urllib.parse import quote, urlsplit

import httpx

from . import __version__
from .config import REDACTED, Config, is_loopback, secret_forms

logger = logging.getLogger(__name__)

#: API methods that only read data.
READ_METHODS: frozenset[str] = frozenset(
    {
        "get_projects",
        "get_project",
        "get_suites",
        "get_suite",
        "get_sections",
        "get_cases",
        "get_case",
        "get_case_fields",
        "get_result_fields",
        "get_statuses",
        "get_priorities",
        "get_milestones",
        "get_milestone",
        "get_plans",
        "get_plan",
        "get_runs",
        "get_run",
        "get_tests",
        "get_test",
        "get_results",
        "get_results_for_case",
        "get_results_for_run",
        "get_attachments_for_case",
        "get_attachments_for_test",
        "get_attachments_for_run",
        "get_attachments_for_plan",
        "get_users",
        "get_user_by_email",
        "get_current_user",
        "get_configs",
        "get_case_types",
        "get_templates",
        "get_history_for_case",
    }
)

#: API methods that add data. None of them can remove or overwrite anything.
WRITE_METHODS: frozenset[str] = frozenset(
    {
        "add_result",
        "add_result_for_case",
        "add_results_for_cases",
        "add_attachment_to_result",
        "add_attachment_to_run",
        "add_attachment_to_case",
        "add_attachment_to_plan",
        "add_attachment_to_plan_entry",
        # Creates a NEW case only (no update_case: existing cases are never changed).
        "add_case",
    }
)
#: Write methods that additionally need an explicit opt-in (TESTRAIL_ALLOW_CASE_CREATION).
OPT_IN_WRITE_METHODS: frozenset[str] = frozenset({"add_case"})

ALLOWED_METHODS: frozenset[str] = READ_METHODS | WRITE_METHODS

#: Prefixes that must never appear in the allowlist (checked at import time and in tests).
FORBIDDEN_PREFIXES: tuple[str, ...] = ("delete_", "close_", "update_", "move_", "copy_")

if any(m.startswith(FORBIDDEN_PREFIXES) for m in ALLOWED_METHODS):  # pragma: no cover
    raise RuntimeError("Destructive TestRail method found in allowlist; refusing to load.")

MAX_RETRIES_429 = 3
#: Upper bound for a single parsed Retry-After value (sanity clamp for absurd headers).
MAX_RETRY_DELAY = 3600.0
#: Total time we are willing to sleep on 429s for one tool call. MCP clients time out
#: requests (often after ~60s), so waiting longer would just turn into a client timeout.
MAX_TOTAL_RETRY_WAIT = 30.0
DEFAULT_RETRY_DELAY = 5.0
#: Safety cap for helpers that walk through all pages.
DEFAULT_MAX_ITEMS = 1000
#: How long get_statuses() may reuse a cached list before refetching.
STATUS_CACHE_TTL = 300.0
#: TestRail's maximum attachment size. Enforced again while reading the file, because
#: a file (e.g. a log still being written) can grow after it was validated.
MAX_UPLOAD_BYTES = 256 * 1024 * 1024
#: Refuse to parse JSON bodies larger than this (protects memory / MCP context).
MAX_RESPONSE_BYTES = 20 * 1024 * 1024
#: Most bytes get_all reads across all pages of one walk; it stops (as truncated) there.
MAX_TOTAL_RESPONSE_BYTES = 64 * 1024 * 1024
#: Bodies at least this large are parsed (and cleaned of the key) in a worker thread.
_THREAD_PARSE_BYTES = 256 * 1024

PathArg = int | str
Params = Mapping[str, Any]
#: Reads a file for upload: (path, byte limit) -> its content.
Reader = Callable[[Path, int], bytes]
_GUID_RE = re.compile(
    r"[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}"
)


class TestRailError(Exception):
    """An error reported by TestRail, or a refusal by this client."""

    __test__ = False  # keep pytest from collecting this class

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code

    def __str__(self) -> str:
        if self.status_code:
            return f"TestRail API error {self.status_code}: {self.message}"
        return self.message


class MethodNotAllowedError(TestRailError):
    """Raised when code attempts to call a TestRail method outside the allowlist."""


_STATUS_HINTS = {
    401: "Authentication failed. Check TESTRAIL_USERNAME and TESTRAIL_API_KEY, "
    "and that the API is enabled (Administration > Site Settings > API).",
    403: "Permission denied. The TestRail user lacks permission for this action or project.",
    404: "Not found. Check the ID; use the corresponding get_* list tool to find valid IDs.",
    429: "Rate limited by TestRail and retries were exhausted. Try again later.",
}


def _format_param(value: Any) -> str:
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, (list, tuple, set, frozenset)):
        return ",".join(str(v) for v in value)
    return str(value)


def _parse_retry_after(value: str | None) -> float:
    if not value:
        return DEFAULT_RETRY_DELAY
    value = value.strip()
    try:
        delay = float(value)
    except ValueError:
        try:
            when = email.utils.parsedate_to_datetime(value)
            delay = when.timestamp() - time.time()
        except (TypeError, ValueError):
            delay = DEFAULT_RETRY_DELAY
    return max(0.0, min(delay, MAX_RETRY_DELAY))


def read_limited(fh: BinaryIO, limit: int, name: str) -> bytes:
    """Read an open file, never holding more than ``limit`` + 1 bytes in memory."""
    data = fh.read(limit + 1)
    if len(data) > limit:
        raise TestRailError(
            f"File {name} is larger than TestRail's {limit // (1024 * 1024)} MB limit "
            "(it may have grown since it was checked)."
        )
    return data


def read_upload(path: Path, limit: int) -> bytes:
    """A plain upload reader (no attachment-root re-check; see attachments.read_attachment)."""
    with path.open("rb") as fh:
        return read_limited(fh, limit, path.name)


def build_ssl_context(config: Config) -> ssl.SSLContext:
    """TLS context for TestRail requests.

    TESTRAIL_CA_BUNDLE wins if set. Otherwise the operating system's trust store is used
    (via truststore), so corporate CAs installed on the machine are trusted, which is what
    users behind TLS-inspecting proxies need. Falls back to certifi if truststore is missing.
    """
    if config.ca_bundle is not None:
        return ssl.create_default_context(cafile=str(config.ca_bundle))
    try:
        import truststore
    except ImportError:  # pragma: no cover - truststore not installed
        import certifi

        return ssl.create_default_context(cafile=certifi.where())
    return truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)


_MAX_ERROR_DETAIL = 300
#: Longest error text taken from a TestRail response (a hostile or broken server could send
#: megabytes, which would bypass the output budget).
MAX_ERROR_MESSAGE_CHARS = 500


def redact_text(text: str, secrets: Sequence[str]) -> str:
    """Replace every secret form in ``text``. Call it before any cut: a cut can split a
    secret so that the rest no longer matches."""
    for secret in secrets:
        if secret and secret in text:
            text = text.replace(secret, REDACTED)
    return text


def redact_data(data: Any, secrets: Sequence[str]) -> Any:
    """Replace every secret form in all strings (keys and values) of parsed JSON, in place.

    Parsing has already undone JSON escaping, so a key sent back as "a\\u0062c" is caught
    here too. Iterative, so deeply nested data can't exhaust the recursion limit.
    """
    if not secrets:
        return data
    if isinstance(data, str):
        return redact_text(data, secrets)
    stack: list[Any] = [data] if isinstance(data, (dict, list)) else []
    while stack:
        node = stack.pop()
        if isinstance(node, list):
            for index, value in enumerate(node):
                if isinstance(value, str):
                    node[index] = redact_text(value, secrets)
                elif isinstance(value, (dict, list)):
                    stack.append(value)
            continue
        for key, value in list(node.items()):
            if isinstance(value, str):
                value = redact_text(value, secrets)
            elif isinstance(value, (dict, list)):
                stack.append(value)
            clean_key = redact_text(key, secrets) if isinstance(key, str) else key
            if clean_key != key:
                del node[key]
            node[clean_key] = value
    return data


def describe_network_error(method: str, exc: httpx.HTTPError, secrets: Sequence[str]) -> str:
    """Turn an httpx transport error into an actionable message without leaking secrets."""
    detail = redact_text((str(exc) or type(exc).__name__).strip(), secrets)
    if len(detail) > _MAX_ERROR_DETAIL:
        detail = detail[:_MAX_ERROR_DETAIL] + "..."
    lowered = detail.lower()
    if isinstance(exc, httpx.ProxyError):
        hint = "Check your proxy settings (HTTPS_PROXY / HTTP_PROXY / NO_PROXY)."
    elif "certificate" in lowered or "ssl" in lowered or "tls" in lowered:
        hint = (
            "TLS certificate verification failed. If your network inspects TLS traffic or "
            "TestRail uses a private CA, install that CA in the OS certificate store or set "
            "TESTRAIL_CA_BUNDLE to the CA certificate file (PEM)."
        )
    elif "getaddrinfo" in lowered or "name or service" in lowered or "nodename" in lowered:
        hint = "The host name could not be resolved. Check TESTRAIL_URL and your network/VPN."
    elif isinstance(exc, httpx.ConnectError):
        hint = "Check TESTRAIL_URL, your network/VPN and proxy settings."
    else:
        hint = "Check your network connection and TESTRAIL_URL."
    return f"Could not reach TestRail ({method}): {type(exc).__name__}: {detail}. {hint}"


def _maybe_processed(http_method: str, exc: httpx.HTTPError) -> str:
    """For a write that failed after the connection was made: TestRail may have done it
    anyway, so a blind retry could add it twice."""
    if http_method != "POST" or isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout)):
        return ""
    return (
        " TestRail may still have received and saved it: check first (e.g. get_cases or "
        "get_results) before sending it again."
    )


def extract_items(data: Any, key: str) -> tuple[list[Any], dict[str, Any]]:
    """Return (items, paging_meta) for both paginated-object and bare-list responses."""
    if isinstance(data, list):
        return data, {"paginated": False}
    if isinstance(data, dict):
        items = data.get(key)
        if items is None:
            items = []
        links = data.get("_links") or {}
        return list(items), {
            "paginated": True,
            "offset": data.get("offset"),
            "limit": data.get("limit"),
            "size": data.get("size"),
            "has_more": bool(links.get("next")),
        }
    raise TestRailError(f"Unexpected response shape for {key!r}: {type(data).__name__}")


class TestRailClient:
    """Async client for the TestRail API v2 that only calls allowlisted methods."""

    __test__ = False

    def __init__(
        self,
        config: Config,
        *,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        max_retries: int = MAX_RETRIES_429,
        max_total_wait: float = MAX_TOTAL_RETRY_WAIT,
        max_response_bytes: int = MAX_RESPONSE_BYTES,
        max_total_bytes: int = MAX_TOTAL_RESPONSE_BYTES,
    ) -> None:
        self._config = config
        self._base = f"{config.url}/index.php?/api/v2/"
        self._sleep = sleep
        self._max_retries = max_retries
        self._max_total_wait = max_total_wait
        self._max_response_bytes = max_response_bytes
        self._max_total_bytes = max_total_bytes
        #: Forms of the API key removed from every response (see config.secret_forms).
        self._secrets = secret_forms(config)
        # Uploads of large files need more time to send and for TestRail to process,
        # but connecting should fail as fast as any other request.
        self._upload_timeout = httpx.Timeout(config.upload_timeout, connect=config.timeout)
        self._http = httpx.AsyncClient(
            auth=httpx.BasicAuth(config.username, config.api_key.get()),
            timeout=config.timeout,
            headers={"Accept": "application/json", "User-Agent": f"pestrail/{__version__}"},
            follow_redirects=False,
            verify=build_ssl_context(config),
            # A TestRail on this machine (http allowed only here) is reached directly: an
            # HTTP_PROXY from the environment would otherwise receive the API key in clear.
            trust_env=not is_loopback(urlsplit(config.url).hostname),
        )
        self._status_cache: list[dict[str, Any]] | None = None
        self._status_cache_at: float = 0.0
        self._status_ttl = STATUS_CACHE_TTL

    def __repr__(self) -> str:
        return f"TestRailClient(url={self._config.url!r}, read_only={self._config.read_only})"

    async def aclose(self) -> None:
        await self._http.aclose()

    # ------------------------------------------------------------------ core

    def build_url(
        self, method: str, path_args: tuple[PathArg, ...] = (), params: Params | None = None
    ) -> str:
        """Build ``{base}/index.php?/api/v2/{method}/{args}&k=v``.

        The ``?`` is already part of the base path, so query params are joined with ``&``.
        """
        self._check_method(method)
        segments = [method]
        for arg in path_args:
            if isinstance(arg, bool):
                raise TestRailError(f"Invalid ID {arg!r}.")
            if isinstance(arg, int):
                if arg < 0:
                    raise TestRailError(f"Invalid ID {arg!r}: IDs must be non-negative.")
            elif not (isinstance(arg, str) and _GUID_RE.fullmatch(arg)):
                # Strings are only allowed for GUID-style IDs (plan entry IDs).
                raise TestRailError(f"Invalid ID {arg!r}: expected an integer or GUID.")
            segments.append(str(arg))
        url = self._base + "/".join(segments)
        if params:
            for key, value in params.items():
                if value is None:
                    continue
                url += f"&{quote(str(key), safe='_')}={quote(_format_param(value), safe=',')}"
        return url

    def _check_method(self, method: str) -> None:
        if method not in ALLOWED_METHODS:
            raise MethodNotAllowedError(
                f"TestRail API method {method!r} is not allowed by pestrail. "
                "This server never deletes, closes or edits cases/suites/sections."
            )
        if method in OPT_IN_WRITE_METHODS and not self._config.allow_case_creation:
            # A second, independent gate: even a wrongly registered tool can't create cases.
            raise MethodNotAllowedError(
                f"{method!r} needs TESTRAIL_ALLOW_CASE_CREATION=true (creating test cases is "
                "off by default)."
            )
        if self._config.read_only and method in WRITE_METHODS:
            raise MethodNotAllowedError(
                f"TestRail API method {method!r} is a write method and pestrail is in "
                "read-only mode (TESTRAIL_READ_ONLY=true)."
            )

    async def _request(
        self,
        method: str,
        path_args: tuple[PathArg, ...] = (),
        *,
        params: Params | None = None,
        json_body: Any = None,
        upload: tuple[Path, Reader] | None = None,
    ) -> Any:
        data, _ = await self._request_sized(
            method, path_args, params=params, json_body=json_body, upload=upload
        )
        return data

    async def _request_sized(
        self,
        method: str,
        path_args: tuple[PathArg, ...] = (),
        *,
        params: Params | None = None,
        json_body: Any = None,
        upload: tuple[Path, Reader] | None = None,
    ) -> tuple[Any, int]:
        """Send one request; returns (parsed and key-cleaned data, body size in bytes).

        ``upload``: (file, reader) for an attachment; the reader returns the file's bytes.
        """
        url = self.build_url(method, path_args, params)  # validates allowlist first
        http_method = "GET" if method in READ_METHODS else "POST"

        attempt = 0
        waited = 0.0
        upload_parts: tuple[str, bytes] | None = None
        file_path = upload[0] if upload is not None else None
        if upload is not None:
            path, reader = upload
            # Read off the event loop so large/slow disks do not stall other tool calls.
            data = await asyncio.to_thread(reader, path, MAX_UPLOAD_BYTES)
            upload_parts = (path.name, data)
        while True:
            if upload_parts is not None:
                name, data = upload_parts
                request = self._http.build_request(
                    "POST",
                    url,
                    files={"attachment": (name, data)},
                    timeout=self._upload_timeout,
                )
            elif http_method == "POST":
                request = self._http.build_request(
                    "POST",
                    url,
                    json=json_body if json_body is not None else {},
                    headers={"Content-Type": "application/json"},
                )
            else:
                request = self._http.build_request("GET", url)
            try:
                response = await self._send_capped(method, request)
            except httpx.TimeoutException as exc:
                if file_path is not None:
                    raise TestRailError(
                        f"Upload of {file_path.name} timed out ({method}). For large files, "
                        f"raise TESTRAIL_UPLOAD_TIMEOUT (now {self._config.upload_timeout:.0f}s)."
                        + _maybe_processed(http_method, exc)
                    ) from exc
                raise TestRailError(
                    f"Request to TestRail timed out after {self._config.timeout}s ({method})."
                    + _maybe_processed(http_method, exc)
                ) from exc
            except httpx.HTTPError as exc:
                # The raw key too, even when too short for the general redaction.
                secrets = (*self._secrets, self._config.api_key.get())
                raise TestRailError(
                    describe_network_error(method, exc, secrets)
                    + _maybe_processed(http_method, exc)
                ) from exc

            if response.status_code == 429 and attempt < self._max_retries:
                delay = _parse_retry_after(response.headers.get("Retry-After"))
                if waited + delay > self._max_total_wait:
                    # Waiting would outlast the MCP client's patience: fail now with a
                    # message that says how long TestRail wants us to wait.
                    break
                attempt += 1
                waited += delay
                logger.warning(
                    "TestRail rate limit hit on %s; retry %d/%d in %.1fs",
                    method,
                    attempt,
                    self._max_retries,
                    delay,
                )
                await self._sleep(delay)
                continue
            break

        logger.debug("%s %s -> %d", http_method, method, response.status_code)
        size = len(response.content)
        if size >= _THREAD_PARSE_BYTES:
            # Parsing and cleaning megabytes of JSON would stall other tool calls.
            return await asyncio.to_thread(self._handle_response, method, response), size
        return self._handle_response(method, response), size

    async def _send_capped(self, method: str, request: httpx.Request) -> httpx.Response:
        """Send ``request`` and read the body with a hard byte limit.

        The body is streamed and reading stops as soon as MAX_RESPONSE_BYTES is exceeded,
        so an oversized (or hostile) response never sits in memory in full. A declared
        Content-Length over the limit is rejected before any body is read.
        """
        response = await self._http.send(request, stream=True)
        try:
            declared = response.headers.get("Content-Length", "")
            # ASCII digits only; more than 15 digits is over any limit (and int() of
            # thousands of digits would raise instead of failing cleanly).
            if declared.isascii() and declared.isdigit():
                size = int(declared) if len(declared) <= 15 else 10**15
                if size > self._max_response_bytes:
                    raise self._too_large(method, response.status_code, size)
            chunks: list[bytes] = []
            size = 0
            async for chunk in response.aiter_bytes():
                size += len(chunk)
                if size > self._max_response_bytes:
                    raise self._too_large(method, response.status_code, size)
                chunks.append(chunk)
        finally:
            await response.aclose()
        # Rebuild a plain, fully-read response. aiter_bytes() already decoded any
        # Content-Encoding, so drop the encoding/length headers to avoid decoding twice.
        headers = [
            (k, v)
            for k, v in response.headers.multi_items()
            if k.lower() not in ("content-encoding", "content-length", "transfer-encoding")
        ]
        return httpx.Response(
            response.status_code, headers=headers, content=b"".join(chunks), request=request
        )

    def _too_large(self, method: str, status: int, size: int) -> TestRailError:
        return TestRailError(
            f"TestRail response for {method} is too large (over {self._max_response_bytes} "
            f"bytes, got at least {size}). Narrow the filters or lower limit/max_items.",
            status,
        )

    def _handle_response(self, method: str, response: httpx.Response) -> Any:
        status = response.status_code
        content = response.content
        if 200 <= status < 300:
            if not content:
                return None
            try:
                data = response.json()
            except ValueError as exc:
                raise TestRailError(
                    f"TestRail returned a non-JSON response for {method}.", status
                ) from exc
            # Before anything shortens or reshapes it: a cut could split the key so that
            # the redaction on the way out no longer recognizes it.
            return redact_data(data, self._secrets)

        if 300 <= status < 400:
            raise TestRailError(
                "TestRail redirected the request. Check TESTRAIL_URL "
                "(use the exact https:// address of your instance).",
                status,
            )
        message = ""
        try:
            body = response.json()
            if isinstance(body, dict):
                message = redact_text(str(body.get("error") or ""), self._secrets)
        except ValueError:
            pass
        if len(message) > MAX_ERROR_MESSAGE_CHARS:  # TestRail's text, kept short
            message = message[:MAX_ERROR_MESSAGE_CHARS] + "..."
        hint = _STATUS_HINTS.get(status, "")
        if status in (400, 404) and "unknown method" in message.lower():
            # Not a bad ID: this TestRail version simply lacks the API method.
            hint = "This TestRail version does not support this API method."
        retry_after = response.headers.get("Retry-After")
        if status == 429 and retry_after:
            wait = _parse_retry_after(retry_after)
            hint = f"{hint} TestRail asked to wait {wait:.0f}s before retrying."
        if message and hint:
            message = f"{message} ({hint})"
        raise TestRailError(message or hint or f"Request failed for {method}.", status)

    # --------------------------------------------------------------- helpers

    async def get(self, method: str, *path_args: PathArg, params: Params | None = None) -> Any:
        if method not in READ_METHODS:
            raise MethodNotAllowedError(f"{method!r} is not a read method.")
        return await self._request(method, path_args, params=params)

    async def post(self, method: str, *path_args: PathArg, body: Any = None) -> Any:
        if method not in WRITE_METHODS:
            raise MethodNotAllowedError(f"{method!r} is not an allowed write method.")
        return await self._request(method, path_args, json_body=body)

    async def upload(
        self,
        method: str,
        *path_args: PathArg,
        file_path: Path,
        reader: Reader,
    ) -> Any:
        """Upload a file. ``reader(path, limit)`` returns its bytes (in a worker thread).

        Required on purpose: the attachment tools pass attachments.read_attachment, which
        re-checks the opened file against the attachment roots; no call silently skips that.
        """
        if not method.startswith("add_attachment_to_"):
            raise MethodNotAllowedError(f"{method!r} is not an attachment upload method.")
        if method not in WRITE_METHODS:
            raise MethodNotAllowedError(f"{method!r} is not an allowed write method.")
        return await self._request(method, path_args, upload=(file_path, reader))

    async def get_page(
        self,
        method: str,
        *path_args: PathArg,
        key: str,
        params: Params | None = None,
    ) -> tuple[list[Any], dict[str, Any]]:
        """Fetch one page of a bulk endpoint. Returns (items, paging_meta)."""
        items, meta, _ = await self._get_page_sized(method, *path_args, key=key, params=params)
        return items, meta

    async def _get_page_sized(
        self,
        method: str,
        *path_args: PathArg,
        key: str,
        params: Params | None = None,
    ) -> tuple[list[Any], dict[str, Any], int]:
        if method not in READ_METHODS:
            raise MethodNotAllowedError(f"{method!r} is not a read method.")
        data, size = await self._request_sized(method, path_args, params=params)
        items, meta = extract_items(data, key)
        return items, meta, size

    async def get_all(
        self,
        method: str,
        *path_args: PathArg,
        key: str,
        params: Params | None = None,
        max_items: int = DEFAULT_MAX_ITEMS,
        stop: Callable[[list[Any]], bool | Awaitable[bool]] | None = None,
    ) -> tuple[list[Any], bool]:
        """Follow ``_links.next`` until exhausted, ``max_items`` reached, or ``stop``.

        The next link is only used as a signal; the follow-up request is rebuilt from
        the same allowlisted method with an advanced ``offset``, so a server-provided
        URL can never redirect us to a different method.

        ``stop(collected)`` is checked after each page; returning True ends the walk early
        (e.g. once the caller's output budget is full), saving API calls and rate limit.
        It may be async (e.g. to shape items in a worker thread).

        The walk also stops (as truncated) once the pages read add up to more than
        ``max_total_bytes`` (MAX_TOTAL_RESPONSE_BYTES), whatever ``max_items`` allows.

        Returns (items, truncated).
        """
        base_params = dict(params or {})
        offset = int(base_params.pop("offset", 0) or 0)
        collected: list[Any] = []
        total_bytes = 0
        while True:
            page_params = dict(base_params)
            if offset:
                page_params["offset"] = offset
            items, meta, size = await self._get_page_sized(
                method, *path_args, key=key, params=page_params
            )
            total_bytes += size
            if not meta.get("paginated"):
                # TestRail < 6.7 returns the whole list as a bare array and ignores
                # limit/offset, so apply the offset here. There are no further pages.
                items = items[offset:]
                more = False
            else:
                more = bool(meta.get("has_more")) and bool(items)
            collected.extend(items)
            if len(collected) > max_items or (len(collected) == max_items and more):
                return collected[:max_items], True
            if not more:
                return collected, False
            if total_bytes >= self._max_total_bytes:
                logger.warning("%s: stopped after %d bytes in total", method, total_bytes)
                return collected, True
            if stop is not None:
                done = stop(collected)
                if inspect.isawaitable(done):
                    done = await done
                if done:
                    return collected, True
            offset += len(items)

    async def get_statuses(self, *, refresh: bool = False) -> list[dict[str, Any]]:
        """Return result statuses, cached briefly then refreshed."""
        aged = (time.monotonic() - self._status_cache_at) > self._status_ttl
        if self._status_cache is None or refresh or aged:
            data = await self.get("get_statuses")
            self._status_cache = list(data or [])
            self._status_cache_at = time.monotonic()
        return self._status_cache
