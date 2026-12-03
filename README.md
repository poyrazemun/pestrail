# pestrail

<!-- mcp-name: io.github.poyrazemun/pestrail -->

**A safety-first [MCP](https://modelcontextprotocol.io) server for TestRail.** Let Claude
Desktop, Claude Code or any MCP client do everyday QA work in TestRail: browse projects,
cases, runs and plans, read tests and results, **add results** and **attach files** (logs,
screenshots, reports).

**pestrail cannot delete anything**, cannot edit or move existing test cases, suites or
sections, and cannot close runs or plans. These operations are missing by design and
blocked in code, not just in prompts. Everything it writes is additive: new results, new
attachments and, only if you turn it on, new test cases. See [docs/safety.md](https://github.com/poyrazemun/pestrail/blob/main/docs/safety.md).

> Community project, **not affiliated with or endorsed by TestRail, Gurock Software or
> Idera, Inc.** "TestRail" is a trademark of its respective owner.

## Tools

- **Read (35):** projects, suites, sections, cases (with their change history), case/result
  fields, case types, templates, statuses, priorities, configs, milestones, plans, runs
  (and a one-call run summary: counts per status and assignee, failed and blocked tests),
  tests (e.g. only the ones assigned to you), results, attachment lists (name, type, size;
  the content is never downloaded), users, the current user, and `get_pestrail_info`
  (pestrail's own version, mode, write limits and rules).
- **Write (9, hidden in read-only mode):** `add_result`, `add_result_for_case`,
  `add_results_for_cases` (report a whole test session in one call),
  `add_result_with_attachments`, and `add_attachment_to_result` / `_run` / `_case` /
  `_plan` / `_plan_entry`. Each takes `dry_run=true` to preview the exact request without
  sending it.
- **Create test cases (2, off by default):** `add_case` and `add_cases` (up to 5 at a
  time) create **new** cases in a section, only with `TESTRAIL_ALLOW_CASE_CREATION=true`
  and only in `TESTRAIL_ALLOWED_PROJECT_IDS`. Fields are checked against your TestRail,
  and a title already in the section is refused. Existing cases are never changed.

IDs can be plain numbers or TestRail-style (`C1234`, `R56`, `T678`), and statuses can be
given by name (`"Failed"`, custom statuses too). Result comments written in the rich-text
editor or pasted from Word/Jira come back as readable Markdown, and large responses are
paged to fit your MCP client's limits.

## Quick start

1. **Get an API key.** A TestRail admin enables the API once (**Administration > Site
   Settings > API**). Then go to **My Settings > API Keys > Add Key**. Prefer a dedicated
   user with a role that can only view and add results.
2. **Install [uv](https://docs.astral.sh/uv/getting-started/installation/).** pestrail is on
   [PyPI](https://pypi.org/project/pestrail/), so `uvx pestrail` downloads and runs it; check with `uvx pestrail --version`.
3. **Add it to your MCP client.** Start read-only and enable writes later.

**Claude Desktop, as an extension (easiest):** download `pestrail-X.Y.Z.mcpb` from the
[latest release](https://github.com/poyrazemun/pestrail/releases/latest) and open it with
Claude Desktop. Fill in the form: TestRail URL, username, API key (stored securely),
**Read-only** (on by default) and, for writes, the **Attachment folders** uploads may come
from. Optional: **Allowed projects** / **Allowed runs** limit where Claude can write, and
**Tool groups** hides tools you don't use. It installs the matching pestrail release from
PyPI.

**Claude Desktop, by hand:** open **Settings > Desktop app > Extensions > Manage > Edit Config**, add the block below, then
quit Claude Desktop completely and start it again.

```json
{
  "mcpServers": {
    "testrail": {
      "command": "uvx",
      "args": ["pestrail"],
      "env": {
        "TESTRAIL_URL": "https://your-company.testrail.io",
        "TESTRAIL_USERNAME": "you@your-company.com",
        "TESTRAIL_API_KEY": "your-api-key",
        "TESTRAIL_READ_ONLY": "true",
        "PESTRAIL_ENV_FILE": "none"
      }
    }
  }
}
```

**Claude Code:**

```bash
claude mcp add testrail --scope user \
  -e TESTRAIL_URL=https://your-company.testrail.io \
  -e TESTRAIL_USERNAME=you@your-company.com \
  -e TESTRAIL_API_KEY=your-api-key \
  -e TESTRAIL_READ_ONLY=true \
  -e PESTRAIL_ENV_FILE=none \
  -- uvx pestrail
```

(In PowerShell, end lines with a backtick `` ` `` instead of `\`.)

**Enable writes:** set `TESTRAIL_READ_ONLY` to `false` (pestrail is read-only unless you do)
and set `TESTRAIL_ATTACHMENT_ROOTS` to the full paths of the folders holding your test
artifacts (`;`-separated on Windows, `:` on macOS/Linux). Write
mode won't start without it. Optionally limit writes with `TESTRAIL_ALLOWED_PROJECT_IDS` /
`TESTRAIL_ALLOWED_RUN_IDS`.

## Key settings

| Variable | Purpose |
|---|---|
| `TESTRAIL_URL`, `TESTRAIL_USERNAME`, `TESTRAIL_API_KEY` | Required. `https://` only. |
| `TESTRAIL_READ_ONLY` | Read-only unless set to `false` (which enables the write tools). |
| `TESTRAIL_ATTACHMENT_ROOTS` | Folders attachments may be uploaded from. Required in write mode. |
| `TESTRAIL_ALLOWED_PROJECT_IDS` / `TESTRAIL_ALLOWED_RUN_IDS` | Optional: confine writes to these projects/runs. |
| `PESTRAIL_TOOLSETS` | Optional: offer only some tool groups, e.g. `core` or `attachments,history`. Fewer tools = cheaper conversations. |

The full reference covers timeouts, `.env` files, proxies and corporate TLS:
[docs/configuration.md](https://github.com/poyrazemun/pestrail/blob/main/docs/configuration.md).

## Example prompts

- *"In run R56, which tests are assigned to me? My TestRail email is me@your-company.com."*
- *"How is run R56 doing? Who has failures?"*
- *"Show me all Failed or Retest tests in run R56 with their latest comment."*
- *"Report my session to run R56: C101 passed, C102 failed (defect UI-55), C103 blocked."*
- *"Add a Failed result to C1234 in R56 and attach `C:\artifacts\login.log`."*

Tip: ask the assistant to show you what it will add and wait for your OK. pestrail can't
remove a result once it's added.

## Optional: the testrail-qa skill

Each [release](https://github.com/poyrazemun/pestrail/releases/latest) also includes
`pestrail-skill-X.Y.Z.zip`, an agent skill that teaches the assistant pestrail's workflows:
run summaries, investigating failures, and reporting results with a `dry_run` preview
first. pestrail works without it.

- **Claude apps:** **Customize > Skills > + > Create skill > Upload a skill**, then choose
  the zip. Skills need code execution turned on (see
  [Using Skills in Claude](https://support.claude.com/en/articles/12512180-using-skills-in-claude)).
- **Claude Code:** unzip it into `~/.claude/skills/`, which gives
  `~/.claude/skills/testrail-qa/SKILL.md`.

## Staying up to date

pestrail never checks for updates itself: it only talks to your TestRail.

- **Get notified:** on [GitHub](https://github.com/poyrazemun/pestrail), click
  **Watch > Custom**, tick **Releases** and apply. Or follow the
  [release feed](https://github.com/poyrazemun/pestrail/releases.atom).
- **Check your version:** ask the assistant *"Which pestrail version is running?"* (it
  answers with `get_pestrail_info`).
- **Claude Desktop extension:** it doesn't update itself. Download the new
  `pestrail-X.Y.Z.mcpb` from the [latest release](https://github.com/poyrazemun/pestrail/releases/latest)
  and open it with Claude Desktop. Your settings are kept.
- **`uvx`:** keeps using the version it downloaded first. Run `uvx pestrail@latest --version`
  once to fetch the newest release, then restart your MCP client.

## More

- [Configuration](https://github.com/poyrazemun/pestrail/blob/main/docs/configuration.md): all settings, `.env` files, proxies/TLS, more
  client examples
- [Safety model and limits](https://github.com/poyrazemun/pestrail/blob/main/docs/safety.md)
- [Troubleshooting](https://github.com/poyrazemun/pestrail/blob/main/docs/troubleshooting.md)
- [Contributing](https://github.com/poyrazemun/pestrail/blob/main/CONTRIBUTING.md) · [Security policy](https://github.com/poyrazemun/pestrail/blob/main/SECURITY.md)

## License

[MIT](https://github.com/poyrazemun/pestrail/blob/main/LICENSE)
