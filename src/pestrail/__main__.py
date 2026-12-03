"""Entry point: ``pestrail`` / ``python -m pestrail`` runs the MCP server over stdio.

stdout carries MCP protocol messages only; all diagnostics go to stderr.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from pathlib import Path

from . import __version__


def _load_dotenv() -> None:
    """Load the per-user .env file, or the one named by PESTRAIL_ENV_FILE.

    See config.env_file_location for which file is used (never the working directory's
    .env implicitly) and config.apply_env_file for the merge rules (real env wins, only
    TESTRAIL_*/PESTRAIL_* keys, no destination settings from the file when the API key
    comes from the environment).
    """
    from .config import ConfigError, apply_env_file, env_file_location

    path, explicit = env_file_location()
    if path is None:
        return
    if not path.is_file():
        if explicit:
            raise ConfigError(f"PESTRAIL_ENV_FILE not found: {path}")
        return
    from dotenv import dotenv_values

    # interpolate=False: a value like ${TESTRAIL_API_KEY} stays literal text, so a setting
    # can never copy the key into a field whose validation error is printed.
    applied, ignored = apply_env_file(dotenv_values(path, interpolate=False), os.environ)
    log = logging.getLogger("pestrail")
    if applied:
        log.info("Loaded %s from %s", ", ".join(sorted(applied)), path)
    if ignored:
        log.warning("Ignored non-pestrail keys in %s: %s", path, ", ".join(sorted(ignored)))


#: Libraries whose logs stay at WARNING or above, even with PESTRAIL_LOG_LEVEL=DEBUG: httpx
#: logs every request URL at INFO, and httpcore's DEBUG output includes response headers
#: (e.g. Set-Cookie session cookies).
QUIET_LOGGERS = ("httpx", "httpcore")
LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR")


def configure_logging(level: str) -> None:
    """Diagnostics go to stderr only (stdout carries the MCP protocol)."""
    logging.basicConfig(
        level=level, stream=sys.stderr, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    for name in QUIET_LOGGERS:
        logging.getLogger(name).setLevel(max(logging.WARNING, logging.getLogger().level))


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="pestrail", description="Safety-first MCP server for TestRail (stdio)."
    )
    parser.add_argument("--version", action="version", version=f"pestrail {__version__}")
    parser.add_argument(
        "--log-level",
        # argparse applies type= to a text default (so "debug" works) but checks choices
        # only for command-line values, so PESTRAIL_LOG_LEVEL is checked below.
        default=(os.environ.get("PESTRAIL_LOG_LEVEL") or "").strip() or "WARNING",
        type=str.upper,
        choices=LOG_LEVELS,
        help="Log level for stderr output (default: WARNING).",
    )
    args = parser.parse_args(argv)
    level: str = args.log_level
    if level not in LOG_LEVELS:
        print(
            f"pestrail: configuration error: PESTRAIL_LOG_LEVEL must be one of "
            f"{', '.join(LOG_LEVELS)}, got {args.log_level[:40]!r}",
            file=sys.stderr,
        )
        sys.exit(2)

    configure_logging(level)

    from .config import ConfigError, env_file_location, load_config

    try:
        _load_dotenv()
        config = load_config()
    except ConfigError as exc:
        message = f"pestrail: configuration error: {exc}"
        local_env = Path.cwd() / ".env"
        if "Missing required" in str(exc) and local_env.is_file():
            path, _ = env_file_location()
            message += (
                f"\npestrail: note: {local_env} exists but is not loaded automatically. "
                "Set PESTRAIL_ENV_FILE to its path to use it"
                + (f", or move it to {path}." if path else ".")
            )
        print(message, file=sys.stderr)
        sys.exit(2)

    from .server import create_server

    server = create_server(config)
    server.run("stdio")


if __name__ == "__main__":
    main()
