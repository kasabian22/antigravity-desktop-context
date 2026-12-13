# antigravity-desktop-context

A **Context Usage** side panel for the **Antigravity 2.0 desktop app**, based on the Antigravity CLI's `/context` command.

In contrast to other context monitors, which estimate usage from the conversation's transcript (roughly one token per four characters) and sort it into categories of their own, this panel reads the token breakdown that Antigravity records for every model call, the same data the CLI's `/context` uses. The accounting is ported from the CLI binary itself, so the categories, totals, checkpoints and files match `agy /context` on the same conversation, and the context window and model name come live from the app's model catalog.

> Forked and enhanced from [dimitr-io/antigravity-desktop-context](https://github.com/dimitr-io/antigravity-desktop-context) under the MIT license.

![The agy CLI's built-in /context next to the Context Usage panel in the Antigravity 2.0 desktop app, on the same conversation](docs/img/cli-vs-panel.png)

## What's New in v1.1.0

- **Compaction Budget Progress Bar**: Displays live progress against the per-request compaction budget (`request_budget_tokens`, e.g., `512k` on Gemini or `840k` on Claude) alongside the model's native context window, with warning colors at 75% and 90%.
- **Prompt Cache & Actual API Usage Card**: Shows last-turn prompt cache hit rate, actual API input/output/thinking tokens, delta vs. the CWM estimate, and cumulative session totals.
- **Interactive Category Drill-Down & Heaviest Steps**: Expand any category (such as `System tools` or `System prompt`) to inspect individual items, plus a **Heaviest steps** list showing the top 5 steps consuming context.
- **Context Growth Sparkline & Burn Rate**: Visualizes context growth over recent turns, highlights compaction drops, and estimates tokens/turn and remaining turns to the compaction budget.
- **Antigravity 2.0 Accuracy Fixes**:
  - Exact token attribution for `Skill files` from `chat_items` instead of `len(args) // 4`, with `compacted` badges for pre-checkpoint files.
  - Artifact detection for modern `write_file` / `edit_file` steps carrying `ArtifactMetadata`.
  - Includes `System messages` in the 100-dot usage grid.
  - Auto-detects `~/.gemini/config/{rules,skills,plugins}/` and workspace `AGENTS.md` / `GEMINI.md`, plus case-insensitive Windows drive path shortening.
- **Fast Persistent Worker & Hardening**: Runs `context_report.py --worker` as a persistent subprocess with SQLite query fast-paths on large conversations, request deduplication, LRU caching, loopback-only LS requests, and one-click JSON export and file-path copy.

## Installation

Requires the Antigravity 2.0 desktop app and Python 3 on your `PATH` (`python`, `py` or `python3`).

1. Clone this repository into your Antigravity plugins folder:

   ```bash
   # macOS / Linux
   git clone https://github.com/kasabian22/antigravity-desktop-context.git ~/.gemini/config/plugins/desktop-context
   ```

   ```powershell
   # Windows (PowerShell)
   git clone https://github.com/kasabian22/antigravity-desktop-context.git "$HOME\.gemini\config\plugins\desktop-context"
   ```

2. Restart Antigravity, open **Customizations → Installed**, and turn **Context Usage** on.
3. Open a conversation and open **Context Usage** in the right-side panel.

To update, run `git pull` inside that folder, then turn the plugin off and on again.

## What it shows

The report follows the CLI's `/context` (`cli/model.ContextModel` in agy 1.4.4), ported from the CLI binary:

- **Header & Compaction Budget**: model name, used/limit tokens and percentage, plus a compaction budget bar (`request_budget_tokens`).
- **Usage grid**: each dot is 1% of the context window. Segments, in order: system (prompt + tools + overhead), user messages, agent responses, tool calls, customizations, system messages, then free space. Every non-empty segment gets at least one dot.
- **Token usage (expandable)**: `User messages`, `Agent responses` and `Tool calls` always show; `System messages`, `System prompt`, `System tools`, `System overhead`, `Rules`, `Skills`, `Subagents`, `Legacy workflows`, `Workflows`, `Plugins` and `MCP tools` show only when non-zero, with expandable sub-breakdowns where available.
- **API & Cache**: last-turn prompt cache hit rate, actual input/output/thinking tokens, and session averages.
- **Context growth & Heaviest steps**: turn-by-turn sparkline, burn rate, and top 5 heaviest steps.
- **Before the first reply, or right after a compaction**: per-step estimates, like the CLI ("Estimated usage (awaiting generation)" / "Estimated after compaction · updates next turn").
- **Checkpoints**: the active checkpoint and how many older ones were summarized.
- **Files**: knowledge and artifact files written by the agent, skill files it opened (with exact tokens and `compacted` status), and the auto-loaded system folders, including `~/.gemini/config/` and the workspace's `AGENTS.md` / `.agents/` folders.

## How it works

```
plugin.json               plugin manifest
sidecars/context/
  sidecar.json            registers the side panel (runs main.mjs with Antigravity's Node)
  main.mjs                backend: serves the panel, /api/report, and manages the Python worker
  index.html              the panel (inline CSS and JS, zero external dependencies)
  context_report.py       the parser (supports CLI and persistent --worker mode)
tests/                    parser tests
```

- The panel gets the open conversation's ID and workspace folders from Antigravity's sidecar bridge and asks the backend for a report every 3 seconds (paused when hidden).
- The backend forwards requests to a persistent `context_report.py --worker` process on the conversation's database (`~/.gemini/antigravity/conversations/<id>.db`, opened read-only), only when the database or WAL file has changed. Otherwise it returns the LRU-cached report.
- On startup and every 10 minutes, the backend asks the app's local language server (`localhost` / `127.0.0.1` only) for its model catalog (`GetAvailableModels`), so the context window and model name come from the app, like in the CLI. If that call fails, the parser falls back to a built-in table (Gemini 1,048,576 · Claude 5.5 1,000,000 · Claude 4.6 250,000 · GPT-OSS 131,072 tokens).

## Command line and testing

The parser also runs on its own. It prints the CLI's text report:

```bash
# The most recently active desktop conversation
python sidecars/context/context_report.py

# A specific conversation, with its workspace
python sidecars/context/context_report.py --conversation-id <uuid> --workspace /path/to/workspace

# Any conversation database, e.g. one from the agy CLI; --json for structured output
python sidecars/context/context_report.py --db ~/.gemini/antigravity-cli/conversations/<uuid>.db
```

The test suite needs only the Python standard library. It builds synthetic conversation databases and checks the report end to end:

```bash
python -m unittest discover tests
```

## License

[MIT](LICENSE)
