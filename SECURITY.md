# Security policy

## Reporting a vulnerability

Please **don't** report security issues in public GitHub issues. Use GitHub's private
reporting instead: **Security > Report a vulnerability** on this repository. Include steps
to reproduce and the affected version or commit.

You'll get an acknowledgement as soon as possible. Fixes are released before the details are
made public.

## Scope

The most relevant areas are anything that could let an assistant or a crafted TestRail
response:

- call TestRail API methods outside the allowlist, or delete, edit or close data;
- upload local files from outside `TESTRAIL_ATTACHMENT_ROOTS`;
- bypass `TESTRAIL_READ_ONLY` or the project/run write allowlists;
- create test cases without `TESTRAIL_ALLOW_CASE_CREATION`, outside the allowed projects,
  or change an existing case;
- leak the API key (logs, error messages, URLs, tool output);
- make pestrail send credentials to an unintended host.

The design is described in [docs/safety.md](docs/safety.md).

## Releases

Releases after 0.2.0 are built, tested and uploaded to PyPI by the
[release workflow](.github/workflows/release.yml) on GitHub Actions, from the tagged commit
on `main`. It uses PyPI Trusted Publishing, so no PyPI API token exists, and each file
comes with a signed attestation: its PyPI page shows the repository and workflow that
built it. The files are built in a separate job that runs no tests and installs no
development tools, with the build backend pinned by hash. The Claude Desktop extension
installs the dependency versions that existed when its release was published.

From 1.2.0 the same workflow lists each release in the official
[MCP Registry](https://registry.modelcontextprotocol.io) as `io.github.poyrazemun/pestrail`.
It also uses a short-lived GitHub token instead of a stored secret. The registry entry
([server.json](server.json)) only describes the PyPI package; it contains no code.
