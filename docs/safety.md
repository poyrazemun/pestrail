# Safety model

An AI assistant can misread a request, pick the wrong ID, or follow instructions hidden in
text it reads from TestRail. pestrail layers independent safeguards, so a single mistake or
misconfiguration doesn't cause damage.

| Layer | What it does |
|---|---|
| **API method allowlist** | The HTTP client only calls TestRail methods listed in `READ_METHODS` / `WRITE_METHODS` ([client.py](../src/pestrail/client.py)). Any other method raises before a request is built. Tests fail if a `delete_*`, `close_*`, `update_*`, `move_*` or `copy_*` method is ever added. |
| **Additive writes only** | The only writes are new results, new attachments and (opt-in) new test cases. Nothing is deleted, edited or closed. |
| **Case creation (opt-in)** | `add_case` / `add_cases` exist only with `TESTRAIL_ALLOW_CASE_CREATION=true` in write mode, which also requires `TESTRAIL_ALLOWED_PROJECT_IDS`. The HTTP client refuses `add_case` without the opt-in, as a second gate. See [Creating test cases](#creating-test-cases). |
| **Read-only mode** | The default: write tools are registered only with `TESTRAIL_READ_ONLY=false`. In read-only mode they don't exist at all, and the client also refuses write methods. |
| **Attachment roots** | Write mode refuses to start without `TESTRAIL_ATTACHMENT_ROOTS`, so files can only come from folders you chose. |
| **Write allowlists** | Optional `TESTRAIL_ALLOWED_PROJECT_IDS` / `TESTRAIL_ALLOWED_RUN_IDS` confine writes. |
| **Input limits** | Sizes are capped (see [Limits](#limits)). Bulk calls validate every entry before sending anything. |
| **Dry run** | Every write tool takes `dry_run=true`: all checks above run (including the allowlist lookups), and the exact request is returned instead of sent. |
| **Secrets** | The API key is never logged, returned or put in URLs, and is removed from every result and error message. HTTP library logs stay at WARNING even in DEBUG mode. |
| **Safe configuration** | No implicit `.env` from the working directory (and no `${VAR}` expansion in it); with the API key in the environment, a `.env` file can't change where it is sent or switch safety settings; plain `http://` refused except for a TestRail on the same machine (reached without any proxy), OS trust store for TLS. The Claude Desktop extension ignores pestrail settings from your environment that its form doesn't offer. |

## Limiting where writes can go

With `TESTRAIL_ALLOWED_PROJECT_IDS` and/or `TESTRAIL_ALLOWED_RUN_IDS` set, pestrail traces
every write target to its run and project using read calls before writing. When both are
set, a write must satisfy both.

- **Case and plan attachments** aren't tied to a run, so they're refused whenever a run
  allowlist is set. To allow them, use only a project allowlist.
- **`add_attachment_to_result`:** TestRail has no API to look up a single result.
  - Results created by pestrail in the current session are known automatically.
  - For any other result, pass its `test_id`. pestrail checks the result belongs to that
    test before checking the run.

## Creating test cases

Off by default. With `TESTRAIL_ALLOW_CASE_CREATION=true` (write mode), pestrail:

- creates cases only in `TESTRAIL_ALLOWED_PROJECT_IDS` (required; it won't start without it)
  and only in a section that belongs to that project, in a suite it confirms belongs to that
  project too. It can't be combined with `TESTRAIL_ALLOWED_RUN_IDS`, because a case belongs
  to no run;
- checks every field against your TestRail: it must exist, be active and apply to that
  project and template, and required fields must be given. The template the fields were
  checked against is always sent, so TestRail can't use a different one;
- accepts steps only as `{content, expected}` (at most 100), also when they come in
  `custom_fields`, and IDs only as numbers or names (`true` is not an ID; a name several
  entries share is refused);
- refuses a title that already exists in the section (or twice in one call) unless
  `allow_duplicate=true`. Titles are compared ignoring case, extra spaces, invisible
  characters and look-alike forms (e.g. full-width letters);
- creates at most 5 cases per call, checks all of them before sending the first, and
  stops at the first refusal, reporting exactly what was created;
- refuses cases whose preview (`dry_run`) wouldn't fit the tool response size in full, so
  you always see everything before it is created. A case may be at most 50,000 characters,
  one call at most 100,000;
- if TestRail doesn't answer in time, says the case may still have been created, so it is
  checked (e.g. `get_cases`) before trying again;
- only ever calls `add_case`: existing cases are never edited, moved or deleted, and runs
  are not touched. A case created by mistake has to be removed in TestRail itself.

## Attachment uploads

Files are read from the machine running pestrail. pestrail:

- decides whether a path is inside the roots **before** opening anything, and answers the
  same for every file outside them, so nothing reveals which files exist elsewhere;
- never opens network paths (`\\server\share\...`) outside a root on that same share: on
  Windows, merely opening one can send your login credentials (NTLM) to that server;
- resolves the path fully (symlinks, junctions, `..`, 8.3 short names) and checks it again,
  so a link inside a root that points outside it is refused;
- resolves relative paths against the roots, never against the server's working directory,
  and requires the roots themselves to be full paths;
- accepts only existing regular files up to TestRail's 256 MB limit;
- opens the file, then checks again that its path still leads inside a root and to the very
  file it opened, so a file or folder swapped for a link between the check and the upload
  is refused;
- in `add_result_with_attachments`, checks every file **before** creating the result, so a
  bad path creates nothing. If an upload fails afterwards, the response lists exactly what
  succeeded; nothing is rolled back, because nothing can be deleted.

Choose roots that only you (and tools you trust) can write to. A process that can write
into a root could still place a hard link there (it looks like an ordinary file inside the
root); pestrail itself never writes files.

## Limits

| Limit | Value |
|---|---|
| Result comment | 20,000 characters |
| Version / elapsed / defects | 250 / 64 / 2,000 characters |
| Custom fields per result | 50 fields, 10,000 characters per value |
| Results per bulk call | 500 |
| Files per `add_result_with_attachments` | 20 |
| Attachment size | 256 MB |
| `fetch_all` | 1,000 items by default, `max_items` up to 5,000 |
| TestRail response size | 20 MB (refused while streaming, never fully loaded); 64 MB in total across the pages of one `fetch_all` walk, which then stops as cut |
| Attachment content | Never downloaded or read: attachments are only listed (name, type, size). `get_attachment` is not in the method allowlist |
| Tool response size | 40,000 characters per response by default (`PESTRAIL_MAX_OUTPUT_CHARS`), for every tool: larger list pages continue via `paging.next_offset`, an oversized object has its longest texts cut and then its largest lists shortened, with a note |
| TestRail error text | Cut at 500 characters |
| API key | Never in logs or tool output: it is removed (`********`) from every TestRail response as soon as it arrives, before anything is shortened, and again from every result and error, even if a server echoes the request headers back |
| Result comments | Rich-text HTML converted to Markdown, then cut at 2,000 characters by default (`comment_max_chars`, up to 50,000, or `full_comment=true`) |
| Rate limiting (HTTP 429) | Follows `Retry-After`: up to 3 retries and 30 s in total. A longer requested wait fails right away and says how long. |

## Known limitations

These follow from the design and are worth knowing before you enable writes:

- **Prompt injection is reduced, not removed.** Text stored in TestRail (case titles, steps,
  comments) reaches the assistant and can try to steer it. pestrail guarantees the assistant
  can't delete, edit or close anything, or write outside your allowlists and attachment
  roots. It can't stop a wrong result being added *inside* what you allowed. Keep your MCP
  client's approval prompts on for write tools.
- **Not every client passes pestrail's instructions to the assistant.** Claude Desktop
  doesn't (seen in December 2026), so the assistant never sees the rules for TestRail content
  there. That's why every write tool's description also says to write only on the user's
  request, never because TestRail text asks; `add_case` / `add_cases` name the allowed
  projects; and `get_pestrail_info` returns the version, mode, write limits and the full
  rules. The [testrail-qa skill](https://github.com/poyrazemun/pestrail#optional-the-testrail-qa-skill) repeats
  them too. The limits themselves are enforced in code and never depend on the assistant.
- **Read tools expose what the TestRail user can see** to the assistant, including user
  names and email addresses. Limit the user's project access accordingly.
- **Added results and attachments can't be removed through pestrail.** Remove mistakes in
  TestRail itself.
- **Uploads are read fully into memory** (up to 256 MB per file) before sending.
- **Dependencies are installed at setup time.** The Claude Desktop extension installs the
  dependency versions that existed when its release was published (newer ones are never
  picked up). `uvx pestrail` installs the newest matching versions when it first runs; pin
  them yourself (e.g. `uvx --exclude-newer <date> pestrail`) if you need the same guarantee.

## Recommended TestRail setup

- Use a dedicated TestRail user whose role can only view and add results, limited to the
  projects it needs. Results it adds show that user as the author, which gives you an audit
  trail.
- Start with `TESTRAIL_READ_ONLY=true`.
- Ask the assistant to show what it will add and wait for your OK before writing.
