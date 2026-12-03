# Troubleshooting

| Symptom | Likely cause and fix |
|---|---|
| Won't start: `TESTRAIL_ATTACHMENT_ROOTS is required...` | Write mode needs attachment roots. Set them, or use `TESTRAIL_READ_ONLY=true`. |
| Won't start: `Missing required environment variable(s)` | A value is missing from the `env` block. A `.env` in the working directory is never loaded (see [configuration](configuration.md#env-files)). |
| Won't start: `TESTRAIL_ALLOW_CASE_CREATION=true needs TESTRAIL_ALLOWED_PROJECT_IDS` | Name the projects where cases may be created, or turn case creation off. |
| Won't start: `... can't be combined with TESTRAIL_ALLOWED_RUN_IDS` | Cases don't belong to runs. Use only `TESTRAIL_ALLOWED_PROJECT_IDS`, or turn case creation off. |
| No write tools (e.g. after updating to 1.2.0) | pestrail is read-only unless `TESTRAIL_READ_ONLY=false` is set. Before 1.2.0, leaving it unset meant write mode. |
| Won't start: `... must be a full (absolute) path` | Write each `TESTRAIL_ATTACHMENT_ROOTS` folder, and `PESTRAIL_ENV_FILE`, as a full path, e.g. `C:\Users\you\test-artifacts`. |
| Won't start: `Refusing to read ... from a .env file while TESTRAIL_API_KEY comes from the environment` | Your API key is in the MCP client config, but a `.env` file sets where it goes or a safety setting (e.g. `TESTRAIL_READ_ONLY`). Move those settings next to the key, or put the key in the `.env` file too (see [configuration](configuration.md#env-files)). |
| `... too large to show in full` when creating cases | The preview of all cases wouldn't fit one tool response, so they can't be reviewed. Send fewer cases per call or shorten their texts. |
| `... may still have received and saved it` | TestRail didn't answer in time after the request was sent. Check (e.g. `get_cases`, `get_results`) whether it was saved before sending it again. |
| `File ... is outside the allowed attachment directories` | The file isn't inside a `TESTRAIL_ATTACHMENT_ROOTS` folder. Network paths (`\\server\share`) need a root on that same share. |
| Won't start: `... entry does not exist` | A path in `TESTRAIL_ATTACHMENT_ROOTS` doesn't exist. Placeholder paths copied from `.env.example` cause this too. |
| `401 Authentication failed` | Wrong email or API key, or the API isn't enabled (**Administration > Site Settings > API**). |
| `403 Permission denied` | The user's role lacks the permission or project access. For user lookups, give the assistant your user ID instead. |
| `TLS certificate verification failed` | A company CA isn't trusted. Install it in the OS store or set `TESTRAIL_CA_BUNDLE`. |
| `does not support this API method` | Your TestRail version lacks that endpoint. |
| `... is outside TESTRAIL_ALLOWED_RUN_IDS / _PROJECT_IDS` | The write targets a run or project you didn't allow. This is the allowlist working as intended. |
| `Cannot check result ... no API to look up a single result` | Pass the result's `test_id` too (see [safety](safety.md#limiting-where-writes-can-go)). |
| Tools don't show up in Claude Desktop | Quit Claude Desktop completely and restart it. Check that the config you edited is the one opened via **Settings > Desktop app > Extensions > Manage > Edit Config**, then check the server log (below). |
| The assistant doesn't know pestrail's version, mode or where it may write | Some clients (e.g. Claude Desktop) don't pass pestrail's instructions to it. Ask it to call `get_pestrail_info`. |
| A new feature or fix is missing | You're on an older pestrail. Ask the assistant which version is running and compare it with the [latest release](https://github.com/poyrazemun/pestrail/releases/latest). The extension and `uvx` don't update themselves; see [Staying up to date](https://github.com/poyrazemun/pestrail#staying-up-to-date). |
| `uv sync` fails with "Access is denied" (Windows) | A running MCP client or editor extension is using the project's `.venv`. Close it and retry. |

## Logs

- **Claude Desktop:** `mcp-server-testrail.log` in its logs folder. That's
  `%APPDATA%\Claude\logs` on Windows and `~/Library/Logs/Claude` on macOS. The Microsoft
  Store version uses its own app-data folder.
- **Claude Code:** run `claude --debug`.
- For more detail, set `PESTRAIL_LOG_LEVEL=DEBUG`. Logs never contain your API key.
