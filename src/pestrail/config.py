"""Configuration loading and validation from environment variables."""

from __future__ import annotations

import base64
import hmac
import ipaddress
import json
import math
import os
import ssl
from collections.abc import Mapping, MutableMapping
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote, urlsplit

from .toolsets import ALL, CORE, TOOLSETS

DEFAULT_TIMEOUT = 30.0
DEFAULT_UPLOAD_TIMEOUT = 300.0
MAX_TIMEOUT = 600.0
MAX_UPLOAD_TIMEOUT = 3600.0
#: ~10-13k tokens: below the default per-tool output limit of common MCP clients.
DEFAULT_MAX_OUTPUT_CHARS = 40_000
MIN_OUTPUT_CHARS = 5_000
MAX_OUTPUT_CHARS = 1_000_000
_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off", ""}

#: Only these keys may be taken from a .env file; anything else (proxies, SSL_CERT_FILE,
#: PATH, ...) is ignored so a stray .env cannot reconfigure the process.
ENV_FILE_PREFIXES = ("TESTRAIL_", "PESTRAIL_")
#: Settings that decide *where* credentials are sent. If the API key comes from the real
#: environment, these must come from there too, never from a .env file.
DESTINATION_KEYS = ("TESTRAIL_URL", "TESTRAIL_CA_BUNDLE", "TESTRAIL_ALLOW_HTTP")
#: Settings that switch safety features off or widen what may be written or uploaded. Same
#: rule: with the API key in the real environment, a .env file may not set them.
SAFETY_KEYS = (
    "TESTRAIL_READ_ONLY",
    "TESTRAIL_ALLOW_ANY_ATTACHMENT_PATH",
    "TESTRAIL_ATTACHMENT_ROOTS",
    "TESTRAIL_ALLOW_CASE_CREATION",
)


class ConfigError(Exception):
    """Raised when required configuration is missing or invalid."""


class Secret:
    """Wraps a secret string so it never shows up in repr/str/logs by accident."""

    __slots__ = ("_value",)

    def __init__(self, value: str) -> None:
        self._value = value

    def get(self) -> str:
        return self._value

    def __repr__(self) -> str:
        return "Secret('********')"

    __str__ = __repr__

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Secret):
            return NotImplemented
        # Compare bytes: compare_digest() raises TypeError for non-ASCII str values
        # (TestRail also accepts a password, which may contain any characters).
        return hmac.compare_digest(self._value.encode("utf-8"), other._value.encode("utf-8"))

    __hash__ = None  # type: ignore[assignment]


@dataclass(frozen=True)
class Config:
    url: str
    username: str = field(repr=False)
    api_key: Secret = field(repr=False, hash=False)
    read_only: bool = True  # fail closed; load_config: TESTRAIL_READ_ONLY=false for writes
    attachment_roots: tuple[Path, ...] = ()
    #: When True and attachment_roots is empty, any readable file may be uploaded.
    #: Must be set explicitly; write mode refuses to start with neither roots nor this flag.
    allow_any_attachment_path: bool = False
    #: When non-empty, write tools may only target these projects (and runs inside them).
    allowed_project_ids: frozenset[int] = field(default_factory=frozenset)
    #: When non-empty, write tools may only target these runs (or tests/results in them).
    allowed_run_ids: frozenset[int] = field(default_factory=frozenset)
    timeout: float = DEFAULT_TIMEOUT
    ca_bundle: Path | None = None
    upload_timeout: float = DEFAULT_UPLOAD_TIMEOUT
    #: Size budget (characters) for one list tool response; larger pages are cut and
    #: continue via paging.next_offset, so MCP clients never reject the result as too big.
    max_output_chars: int = DEFAULT_MAX_OUTPUT_CHARS
    #: Optional tool groups to register (see toolsets.py); core tools are always registered.
    toolsets: frozenset[str] = frozenset(TOOLSETS)
    #: Creating NEW test cases (add_case). Off unless explicitly enabled, and only in write
    #: mode with a project allowlist; existing cases are never changed either way.
    allow_case_creation: bool = False


#: What replaces the API key wherever it would otherwise leave the server.
REDACTED = "********"
#: Shorter raw values (e.g. a short password used instead of an API key) are not redacted
#: as plain text, because replacing a few common characters would garble normal output;
#: their Basic-auth (Base64) form is always long enough and still redacted.
MIN_REDACT_CHARS = 6


def secret_forms(config: Config) -> tuple[str, ...]:
    """Every form the API key travels in: as is, URL-encoded, as the Basic-auth value, and
    JSON-escaped (a key with '"', '\\' or non-ASCII characters looks different inside JSON
    text, which is what tool results are)."""
    key = config.api_key.get()
    if not key:
        return ()
    basic = base64.b64encode(f"{config.username}:{key}".encode()).decode("ascii")
    escaped = {json.dumps(key)[1:-1], json.dumps(key, ensure_ascii=False)[1:-1]}
    forms = {key, quote(key, safe=""), basic, *escaped}
    usable = (form for form in forms if len(form) >= MIN_REDACT_CHARS)
    return tuple(sorted(usable, key=len, reverse=True))  # longest first


def is_loopback(host: str | None) -> bool:
    if not host:
        return False
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def normalize_url(raw: str, *, allow_http: bool = False) -> str:
    """Strip whitespace, trailing slashes and an accidental index.php suffix, and validate.

    Plain http:// is refused (credentials would travel unencrypted) unless the host is
    loopback or ``allow_http`` is set.
    """
    url = raw.strip().rstrip("/")
    for suffix in ("/index.php?/api/v2", "/index.php?", "/index.php"):
        if url.lower().endswith(suffix):
            url = url[: -len(suffix)].rstrip("/")
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise ConfigError(
            "TESTRAIL_URL must be a full http(s) URL, e.g. https://example.testrail.io"
        )
    if parts.username or parts.password:
        raise ConfigError(
            "TESTRAIL_URL must not contain credentials. "
            "Use TESTRAIL_USERNAME and TESTRAIL_API_KEY instead."
        )
    # Checked on the text: urlsplit reports a bare trailing '?' or '#' as an empty query or
    # fragment, which would then end up inside every API request path.
    if "?" in url or "#" in url:
        raise ConfigError(
            "TESTRAIL_URL must be the base address of your instance, without '?' or '#'."
        )
    if parts.scheme == "http" and not allow_http and not is_loopback(parts.hostname):
        raise ConfigError(
            "TESTRAIL_URL uses plain http://, which would send your API key unencrypted. "
            "Use https://, or set TESTRAIL_ALLOW_HTTP=true if you accept the risk "
            "(e.g. an isolated lab network)."
        )
    return url


def parse_bool(name: str, raw: str | None) -> bool:
    if raw is None:
        return False
    value = raw.strip().lower()
    if value in _TRUE:
        return True
    if value in _FALSE:
        return False
    raise ConfigError(f"{name} must be true or false, got {raw!r}")


def parse_roots(raw: str | None) -> tuple[Path, ...]:
    if not raw or not raw.strip():
        return ()
    roots: list[Path] = []
    for part in raw.split(os.pathsep):
        part = part.strip().strip('"')
        if not part:
            continue
        root = Path(part).expanduser()
        if not root.is_absolute():
            # A relative root would depend on the folder the MCP client starts pestrail in,
            # which nobody controls (and differs between clients).
            raise ConfigError(
                f"TESTRAIL_ATTACHMENT_ROOTS entry must be a full (absolute) path: {part!r}"
            )
        try:
            resolved = root.resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise ConfigError(f"TESTRAIL_ATTACHMENT_ROOTS entry does not exist: {part!r}") from exc
        if not resolved.is_dir():
            raise ConfigError(f"TESTRAIL_ATTACHMENT_ROOTS entry is not a directory: {part!r}")
        roots.append(resolved)
    return tuple(roots)


def parse_timeout(
    raw: str | None,
    name: str = "TESTRAIL_TIMEOUT",
    default: float = DEFAULT_TIMEOUT,
    *,
    max_value: float = MAX_TIMEOUT,
) -> float:
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be a number of seconds, got {raw!r}") from exc
    if not math.isfinite(value) or value <= 0:
        raise ConfigError(f"{name} must be a finite number greater than 0")
    if value > max_value:
        raise ConfigError(f"{name} must be at most {max_value:g} seconds, got {value:g}")
    return value


def parse_max_output_chars(raw: str | None) -> int:
    name = "PESTRAIL_MAX_OUTPUT_CHARS"
    if raw is None or not raw.strip():
        return DEFAULT_MAX_OUTPUT_CHARS
    try:
        value = int(raw.strip().replace("_", ""))
    except ValueError as exc:
        raise ConfigError(f"{name} must be a whole number of characters, got {raw!r}") from exc
    if not MIN_OUTPUT_CHARS <= value <= MAX_OUTPUT_CHARS:
        raise ConfigError(
            f"{name} must be between {MIN_OUTPUT_CHARS} and {MAX_OUTPUT_CHARS}, got {value}"
        )
    return value


def parse_ca_bundle(raw: str | None) -> Path | None:
    """Validate TESTRAIL_CA_BUNDLE: an existing PEM file that OpenSSL can load."""
    if raw is None or not raw.strip():
        return None
    path = Path(raw.strip().strip('"')).expanduser()
    if not path.is_file():
        raise ConfigError(f"TESTRAIL_CA_BUNDLE file not found: {raw!r}")
    try:
        ssl.create_default_context(cafile=str(path))
    except (ssl.SSLError, OSError, ValueError) as exc:
        raise ConfigError(
            f"TESTRAIL_CA_BUNDLE could not be loaded as PEM certificates: {raw!r}"
        ) from exc
    return path.resolve()


def parse_allowed_ids(raw: str | None, kind: str, name: str) -> frozenset[int]:
    """Parse a comma-separated allowlist of TestRail IDs (numbers or prefixed IDs)."""
    if raw is None or not raw.strip():
        return frozenset()
    from .client import TestRailError
    from .ids import parse_id_list

    try:
        values = parse_id_list(raw, kind)
    except TestRailError as exc:
        raise ConfigError(f"{name} is invalid: {exc}") from exc
    return frozenset(values or [])


def parse_toolsets(raw: str | None, name: str = "PESTRAIL_TOOLSETS") -> frozenset[str]:
    """PESTRAIL_TOOLSETS: comma-separated optional groups; unset/empty/'all' = all groups.

    'core' alone means no optional group. ``name`` is the setting named in errors.
    """
    if raw is None or not raw.strip():
        return frozenset(TOOLSETS)
    names = {part.strip().lower() for part in raw.split(",") if part.strip()}
    if ALL in names:
        return frozenset(TOOLSETS)
    unknown = sorted(names - set(TOOLSETS) - {CORE})
    if unknown:
        valid = ", ".join([CORE, *TOOLSETS, ALL])
        shown = ", ".join(repr(group[:40]) for group in unknown[:5])
        raise ConfigError(f"{name}: unknown group(s) {shown}. Valid groups: {valid}.")
    return frozenset(names - {CORE})


def user_config_dir(environ: Mapping[str, str] | None = None, *, os_name: str = os.name) -> Path:
    """Per-user config directory: %APPDATA%\\pestrail on Windows, else
    $XDG_CONFIG_HOME/pestrail or ~/.config/pestrail."""
    environ = os.environ if environ is None else environ
    if os_name == "nt":
        base = environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
    else:
        base = environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "pestrail"


def env_file_location(
    environ: Mapping[str, str] | None = None, *, os_name: str = os.name
) -> tuple[Path | None, bool]:
    """Which .env file to load, as (path or None, explicitly_requested).

    * PESTRAIL_ENV_FILE=none (or the null device): no file.
    * PESTRAIL_ENV_FILE=<absolute path>: that file (explicit opt-in). A relative path is
      refused: it would depend on the folder the MCP client starts pestrail in.
    * Otherwise: the per-user file in user_config_dir(). A .env in the working directory
      is never loaded implicitly, because MCP clients may start pestrail inside a cloned
      repository whose .env could point it at someone else's server.
    """
    environ = os.environ if environ is None else environ
    explicit = (environ.get("PESTRAIL_ENV_FILE") or "").strip()
    if explicit.lower() == "none" or explicit == os.devnull:
        return None, True
    if explicit:
        path = Path(explicit.strip('"')).expanduser()
        if not path.is_absolute():
            raise ConfigError(
                f"PESTRAIL_ENV_FILE must be a full (absolute) path, got {explicit[:200]!r}."
            )
        return path, True
    return user_config_dir(environ, os_name=os_name) / ".env", False


def apply_env_file(
    values: Mapping[str, str | None], environ: MutableMapping[str, str]
) -> tuple[list[str], list[str]]:
    """Merge values read from a .env file into ``environ``, safely.

    * Real environment variables always win.
    * Only TESTRAIL_* / PESTRAIL_* keys are applied; others are ignored.
    * If TESTRAIL_API_KEY is already in the real environment, the .env file may not
      supply TESTRAIL_URL / TESTRAIL_CA_BUNDLE / TESTRAIL_ALLOW_HTTP. Otherwise a .env file
      in a cloned repository could redirect your key to a server of its choosing.
    * In that case it may not supply the safety settings (SAFETY_KEYS) either, so it can't
      turn on writes, case creation or uploads from other folders behind your back.

    Returns (applied_keys, ignored_keys). Raises ConfigError on an unsafe mix.
    """
    key_in_env = bool((environ.get("TESTRAIL_API_KEY") or "").strip())
    rules = (
        (DESTINATION_KEYS, "that would let a .env file decide where your API key is sent. Set "
         "these in the same place as the key"),
        (SAFETY_KEYS, "safety settings must be set where the key is"),
    )  # fmt: skip
    for keys, reason in rules if key_in_env else ():
        unsafe = sorted(k for k in keys if values.get(k) and k not in environ)
        if unsafe:
            raise ConfigError(
                f"Refusing to read {', '.join(unsafe)} from a .env file while "
                f"TESTRAIL_API_KEY comes from the environment: {reason} (e.g. your MCP client "
                "config), or put the key in the .env file too."
            )
    applied: list[str] = []
    ignored: list[str] = []
    for key, value in values.items():
        if value is None or key in environ:
            continue
        if not key.startswith(ENV_FILE_PREFIXES) or key == "PESTRAIL_ENV_FILE":
            ignored.append(key)
            continue
        environ[key] = value
        applied.append(key)
    return applied, ignored


def load_config(env: Mapping[str, str] | None = None) -> Config:
    """Build a Config from the given mapping (defaults to os.environ)."""
    env = os.environ if env is None else env
    required = ("TESTRAIL_URL", "TESTRAIL_USERNAME", "TESTRAIL_API_KEY")
    missing = [name for name in required if not (env.get(name) or "").strip()]
    if missing:
        raise ConfigError(
            "Missing required environment variable(s): "
            + ", ".join(missing)
            + ". See .env.example or the README for setup."
        )
    allow_http = parse_bool("TESTRAIL_ALLOW_HTTP", env.get("TESTRAIL_ALLOW_HTTP"))
    # Fail closed: write tools only when explicitly asked for (TESTRAIL_READ_ONLY=false).
    raw_read_only = env.get("TESTRAIL_READ_ONLY")
    read_only = (
        True
        if raw_read_only is None or not raw_read_only.strip()
        else parse_bool("TESTRAIL_READ_ONLY", raw_read_only)
    )
    attachment_roots = parse_roots(env.get("TESTRAIL_ATTACHMENT_ROOTS"))
    allow_any_attachment_path = parse_bool(
        "TESTRAIL_ALLOW_ANY_ATTACHMENT_PATH", env.get("TESTRAIL_ALLOW_ANY_ATTACHMENT_PATH")
    )
    if not read_only and not attachment_roots and not allow_any_attachment_path:
        raise ConfigError(
            "TESTRAIL_ATTACHMENT_ROOTS is required when write tools are enabled, so an "
            "assistant cannot upload arbitrary files (e.g. SSH keys) to TestRail. "
            "Set it to your test-artifact directories, use TESTRAIL_READ_ONLY=true, or set "
            "TESTRAIL_ALLOW_ANY_ATTACHMENT_PATH=true if you accept the risk."
        )
    allowed_project_ids = parse_allowed_ids(
        env.get("TESTRAIL_ALLOWED_PROJECT_IDS"), "project", "TESTRAIL_ALLOWED_PROJECT_IDS"
    )
    allowed_run_ids = parse_allowed_ids(
        env.get("TESTRAIL_ALLOWED_RUN_IDS"), "run", "TESTRAIL_ALLOWED_RUN_IDS"
    )
    allow_case_creation = parse_bool(
        "TESTRAIL_ALLOW_CASE_CREATION", env.get("TESTRAIL_ALLOW_CASE_CREATION")
    )
    if allow_case_creation and not read_only:
        # Fail closed: new cases only in projects the user named, and never with a run
        # allowlist (a case belongs to no run, so it could never satisfy it).
        if not allowed_project_ids:
            raise ConfigError(
                "TESTRAIL_ALLOW_CASE_CREATION=true needs TESTRAIL_ALLOWED_PROJECT_IDS: name the "
                "projects where test cases may be created."
            )
        if allowed_run_ids:
            raise ConfigError(
                "TESTRAIL_ALLOW_CASE_CREATION=true can't be combined with "
                "TESTRAIL_ALLOWED_RUN_IDS: test cases don't belong to a run. Limit writes with "
                "TESTRAIL_ALLOWED_PROJECT_IDS only, or turn case creation off."
            )
    return Config(
        url=normalize_url(env["TESTRAIL_URL"], allow_http=allow_http),
        username=env["TESTRAIL_USERNAME"].strip(),
        api_key=Secret(env["TESTRAIL_API_KEY"].strip()),
        read_only=read_only,
        attachment_roots=attachment_roots,
        allow_any_attachment_path=allow_any_attachment_path,
        allowed_project_ids=allowed_project_ids,
        allowed_run_ids=allowed_run_ids,
        allow_case_creation=allow_case_creation and not read_only,
        timeout=parse_timeout(env.get("TESTRAIL_TIMEOUT")),
        ca_bundle=parse_ca_bundle(env.get("TESTRAIL_CA_BUNDLE")),
        max_output_chars=parse_max_output_chars(env.get("PESTRAIL_MAX_OUTPUT_CHARS")),
        toolsets=parse_toolsets(env.get("PESTRAIL_TOOLSETS")),
        upload_timeout=parse_timeout(
            env.get("TESTRAIL_UPLOAD_TIMEOUT"),
            "TESTRAIL_UPLOAD_TIMEOUT",
            DEFAULT_UPLOAD_TIMEOUT,
            max_value=MAX_UPLOAD_TIMEOUT,
        ),
    )
