---
name: kage
description: Autonomous AI Project Agent & Cron Task Runner. Orchestrates repetitive AI-driven engineering tasks with state persistence (Memory) and advanced workflow controls.
---

# kage - Autonomous AI Project Agent

`kage` is an autonomous execution layer for AI agents. It maintains state across executions (Memory), decomposes high-level goals into Todo lists, and provides robust workflow controls.

## Core Features

- **Autonomous Workflow**: Decomposes tasks into Markdown checklists and tracks progress via Memory.
- **Execution Modes**: `continuous` (default), `once` (run once and deactivate), `autostop` (stop when AI signals completion).
- **Hybrid Task Types**: AI-driven prompts (Markdown body) or direct shell commands (`command` front matter).
- **Concurrency Control**: `allow`, `forbid` (skip if running), `replace` (kill old and restart).
- **Time Windows**: `allowed_hours: "9-17"` or `denied_hours: "12"`.
- **Task Suspension**: `suspended_until` pauses future starts without changing `active`.
- **State Persistence**: `.kage/memory/{task}/{date}.json`.
- **Connectors**: Integrate with Discord/Slack/Telegram for task notifications (always on) and optional bi-directional chat (`poll = true` for polling or `realtime = true` for immediate reception on Discord and Telegram; realtime listeners are managed by `kage cron run <dir>`). Telegram shows a typing indicator while generating a reply.
- **Layered Config**: `.kage/config.local.toml` > `.kage/config.toml` > `~/.kage/config.toml` > defaults.

## CLI

- `kage quest new <name> --direction "..."` — Create a new event-driven quest. A quest dispatches a team of role agents (scout → poc → strategist) as a mind-map graph, one node per cron tick, with a `--max-agent-runs` runaway budget. `kage cron run <dir>` advances active quests automatically; `kage quest list/show/stop/resume/abort-node` manage them. Quest state lives in SQLite (`quests`, `quest_nodes`, `quest_edges`), not `.kage/tasks/`. Runs flow through the normal executor, so `kage runs` / `kage logs` show quest work too.
- `kage onboard` — Setup global directories and `kage cron`.
- `kage init` — Initialize in current directory.
- `kage exec -p "<instructions>"` — Execute once synchronously in the current directory without a task file or project registration. Uses existing project/default/built-in agent and provider resolution. Answer goes to stdout, run ID and diagnostics to stderr; inspect with `kage runs` / `kage logs --run <run_id>`. Failure exits nonzero; Ctrl+C stops the provider and exits 130. Human-shell use only; agent-run calls are rejected. No JSON or stdin mode.
- `kage run <task>` — Execute a specific task immediately; add `--force` to bypass suspension.
- `kage compile <task>` — Compile a prompt task into a sibling `.lock.sh` override.
- `kage cron run <dir>` — Execute the scheduler loop once (used by cron/launchd). If a delayed launch skips a scheduled minute, the next one catches up and runs the task once. It looks back less than 5 minutes, so schedules missed during sleep or a longer-running task are not replayed. Catch-up runs never start while the task is suspended or outside its time window.
- `kage runs` — List execution runs in a relative-time table; add `--absolute-time` for detailed timestamps.
- `kage dispatch --name <label> --prompt <instructions>` — From a connector run, start detached one-off agent work and return its run ID immediately. Use this for lengthy ad-hoc connector requests that do not have a task file. The worker uses a verified COMPLETE / CONTINUE / BLOCKED contract and can continue pending remote work in the same run for up to three provider turns.
- `kage runs show <exec_id>` — Inspect run metadata and log paths.
- `kage runs stop <exec_id>` — Stop a running execution.
- `kage logs [<task>]` — Open raw logs for the latest run of a task, or merge all task logs when omitted.
- `kage logs --run <exec_id>` — Open raw logs for a specific run.
- `kage task list` — List tasks with short project names, effective type, and provider/command.
- `kage task show <name>` — Detailed task configuration, suspension state, and current prompt hash.
- `kage task suspend <name> --for 2w --reason "Vacation"` — Pause future starts without disabling the task.
- `kage task suspend <name> --until 2026-05-09` — Pause until an ISO date/datetime; date-only resumes at task-local midnight.
- `kage task resume <name>` — Remove suspension metadata without starting the task.
- `kage connector list` — List all configured connectors.
- `kage connector setup <type>` — Show setup guide for a connector (discord, slack, telegram).
- `kage connector send <name> -m <text> [-f <file>]` — Send immediately, including from detached background work.
- `kage connector poll` — Manually trigger polling for all connectors.
- `kage connector realtime start [name]` — Start detached realtime listeners.
- `kage connector realtime stop [name]` — Stop realtime listeners.
- `kage connector realtime restart [name]` — Restart realtime listeners.
- `kage connector realtime status` — Show running realtime listeners.
- `kage connector realtime run [name]` — Run realtime listener in foreground.
- `kage doctor` — Diagnose config and environment.
- `kage migrate install` — Run pending install-time migrations manually.
- `kage ui` — Open web dashboard.
- `kage tui` — Open the Textual terminal dashboard with logs, tasks, connectors, and settings tabs.

Shell completion covers positional task/run arguments as well, so `kage run <task>`, `kage compile <task>`, `kage logs [<task>]`, `kage task run <name>`, `kage task show <name>`, `kage task suspend <name>`, `kage task resume <name>`, `kage runs show <exec_id>`, and `kage stop <exec_id>` can all suggest concrete values after `kage completion install bash|zsh`. `kage doctor` reports whether those completion scripts are installed.

If a prompt task has a sibling compiled lock like `.kage/tasks/nightly.lock.sh`, kage executes that lock instead of the Markdown prompt body only while the stored `prompt_hash` still matches the current prompt body. If the prompt body changes, the lock becomes stale and must be regenerated with `kage compile <task>`. `kage doctor`, `kage task list`, and the UI all surface whether the lock is fresh, stale, or missing, and `kage task show <name>` prints the current prompt hash.

In `kage task list`, prompt tasks render as `Prompt` or `Prompt (Compiled)`, stale compiled locks are highlighted, the project column uses only the leaf directory name, and inherited providers show up explicitly as values like `gemini (Inherited)`. The built-in `codex` command template runs `codex exec --yolo ...` by default.

If a workspace still uses the built-in `gemini` provider, kage warns in CLI output about the Gemini CLI consumer sunset on June 18, 2026 and points users to the Google blog migration announcement. Prefer `antigravity` for new consumer workflows.

For connector chat replies with the built-in `antigravity` provider, kage uses a concise final-answer prompt and keeps model arguments before `--print`. This avoids Antigravity returning CLI session metadata or tool-use narration instead of the user's requested answer.

Suspension is separate from `active`: cron and normal manual runs skip a task while `suspended_until` is in the future, or while the value is invalid. Use `kage run <task> --force` or `kage task run <task> --force` for a deliberate one-off run. Connector-driven agents should use `kage task suspend` / `kage task resume` instead of editing `.kage/tasks/*.md` directly.

Connector poll replies are recorded as normal runs. Use `kage runs --source connector_poll` to find them and `kage logs --run <exec_id>` to inspect raw AI CLI output.

Install-time migrations are discovered automatically from `src/kage/migrations/install/`. New migration modules added there are picked up by both `kage migrate install` and `install.sh`.

`kage tui` is the terminal-first dashboard. Its Logs tab filters logs from a task list and run list, its Tasks tab shows task details, its Connector tab shows connector history, and its Settings tab shows the resolved global config.

## Task File Template (`.kage/tasks/*.md`)

```markdown
---
name: <Task Name>
cron: "<cron expression>"
provider: <provider name>           # e.g. codex, claude, gemini, antigravity, opencode, copilot, aider
mode: continuous                    # continuous | once | autostop
concurrency_policy: allow           # allow | forbid | replace
timeout_minutes: 60                 # minutes (optional)
working_dir: ../../workspace        # optional; relative to this task file, or absolute path
timezone: "Asia/Tokyo"              # e.g. "UTC", "Asia/Tokyo" (optional)
allowed_hours: "9-17"               # e.g. "9-17,21" (optional)
denied_hours: "0-5"                 # e.g. "0-5,12" (optional)
suspended_until: "2026-05-09T18:30:00+09:00" # optional suspension deadline
suspended_reason: "Vacation"        # optional suspension reason
notify_connectors: ["discord"]      # list of connector names (optional)
active: true
---

# Task: <Title>

<Describe what the AI agent should do here.>
```

### Shell-Command Task Variant

```markdown
---
name: <Task Name>
cron: "<cron expression>"
command: "<shell command>"
shell: bash
working_dir: ../../workspace
---
```

## Connectors

Connectors integrate with external chat services. Sending (task notifications via `notify_connectors`) is **always enabled** as long as credentials are configured. Bi-directional chat is controlled by the `poll` flag (1-minute polling) or the `realtime` flag (WebSocket-based instant replies).

Connector-aware runs export `KAGE_ARTIFACT_DIR` as a workspace-local staging directory (for example `.kage/tmp/connector-artifacts/<run_id>`). Incoming connector attachments are downloaded to `KAGE_ARTIFACT_DIR/incoming` for that run and mentioned in the prompt so the provider can decide whether to use them. Discord, Slack, and Telegram upload every top-level file left in `KAGE_ARTIFACT_DIR` with the text reply, so leave only the intended final deliverables in that directory and delete unwanted Markdown/Marp/HTML, downloaded images, and other intermediate assets before the run ends.

For lengthy ad-hoc work requested through a connector, call `kage dispatch --name <short-label> --prompt <self-contained-instructions>`. It creates a detached child agent run and automatically delivers the final output and artifacts to the source connector. Do not attempt to select an agent or connector: dispatch derives them from the DB-anchored source run, preserves the immutable agent binding, and rejects cross-agent delivery. The child must keep running until all nested commands, sub-agents, polling, and remote operations required by the request are finished; never return an interim progress report as the final result. Dispatch asks the provider for a final COMPLETE / CONTINUE / BLOCKED marker. CONTINUE, a missing marker, a contradicted COMPLETE marker, or abandoned background tasks cause another provider turn in the same run, up to three turns. Antigravity structured `print_timeout` errors (exit 3) also continue within the same three-turn limit; other errors remain terminal. Save operation IDs, output paths, completed side effects, and remaining steps to `.kage/tmp/dispatch-<run_id>.md` before waiting. Use foreground polls of at most 30 seconds, never background waiters. Return CONTINUE with that checkpoint before ten minutes to avoid the built-in 15-minute print timeout. Honor user waiting deadlines across all turns. Once `kage dispatch` returns, tell the user the run ID rather than claiming completion.

Outside a dispatch worker, detached work that will finish after the parent run must call `kage connector send <name> --message <text> [--file "$KAGE_ARTIFACT_DIR/<file>"]` on completion. A dispatch worker must instead remain alive until its requested work is complete. Agent runs may send only through connectors bound to the same DB-anchored agent, and may attach only top-level files from their own `KAGE_ARTIFACT_DIR`; cross-agent sends are rejected.

```toml
[connectors.my_discord]
type = "discord"
# Choose ONE chat mode:
poll = false          # Set to true to enable 1-minute polling
# realtime = true     # Discord Gateway: immediate reception and typing
working_dir = "~/my-project"  # Optional: execution directory for this connector
bot_token = "..."
channel_id = "..."
```

Set `realtime = true` and `poll = false` for Telegram long polling. Use a dedicated bot token and leave the bot webhook disabled.

Manage realtime listeners with:

```bash
kage connector realtime start        # start once (detached)
kage connector realtime stop         # stop all listeners
kage connector realtime restart      # restart all listeners
kage connector realtime status       # show running listeners
kage connector realtime run          # run in foreground (for debugging)
```

If you already have `kage cron run <dir>` installed in your crontab, realtime listeners are managed automatically: enabling `realtime = true` in config will start the listener within one minute, and disabling it will stop the listener on the next cron tick.

Realtime logs are written to `~/.kage/logs/connector-realtime-<name>.log` and rotated on each start. Rotated logs older than 7 days or beyond the newest 5 files are cleaned up automatically.

> **⚠️ Security Warning**: Setting `poll = true` or `realtime = true` allows anyone in the channel to interact with the AI, which has **full access to your PC's file system and tools**. Only enable one chat mode, and only in private/trusted channels.

Telegram replies use recent messages from the same chat and bound agent across polls, up to the configured `history_limit`.

Telegram keeps delivered dispatch results in the originating chat and topic history, so follow-up questions can refer to them.

### Telegram rich replies

Use rich UI by default for substantive Telegram replies. Use a table for comparisons and reply buttons for concrete choices, even if the user did not request special formatting. Place a standalone `telegram-ui` JSON fence where the widget belongs. Use `buttons` with a caption and rows of `reply`, `link`, `copy`, or `web_app` buttons, or use `table`, `quote`, and `details` blocks. A reply button's label becomes the next user input. For a Mini App button, use the HTTPS URL of an existing application. Native WebView launch is available in private Bot chats.

For multiple images, save each JPEG/PNG separately in `KAGE_ARTIFACT_DIR` so Telegram can group the outgoing photos into an album. Use a `collage` or `slideshow` widget with exact outgoing filenames to place photos in the reply body.

Use plain Markdown for headings, emphasis, links, lists, dividers and language-tagged code. Ordinary message fallbacks still use Telegram formatting for emphasis, links and code. Use `map` (latitude, longitude, optional zoom/caption), `math` (expression), `anchor` (name, linked to with Markdown), or `media` (kind, outgoing filename, optional caption) between paragraphs. `media` kinds are `photo`, `video`, `animation`, `audio`, `voice_note`, and `document`. A gallery entry can specify `kind: "video"` for an outgoing MP4.
Use `widget` (html, fallback, optional caption/height) for a self-contained HTML message in a private chat. Widgets have touch controls and run without network access. Use `checklist` (title and items) for a native Business checklist when `business_connection_id` is configured, or an on-device checklist widget in private chats. Direct private-chat replies can show a draft while the provider streams the user-facing answer.

### Proactive conversation follow-up

Set `[connectors.<name>.follow_up]` with `enabled = true` to let that connector's bound agent infer recent interests and research changes worth sharing in the original chat. The existing `kage cron run <dir>` checks new conversations after six hours of user inactivity, regardless of the previous notice. It stretches rechecks to 1, 3, 7, 14 and then 30 days. Follow-up stays off unless explicitly enabled with a TOML boolean.

Follow-up uses ordinary connector prompts. Return a notice when verified developments, useful new information, or relevant progress are worth sharing now. Include a verified public source link when available. Telegram can include rich blocks inside its follow-up notice.

Pending notices are saved across restarts. New incoming messages cancel pending notices before sending begins. Telegram rate limits are retried, while uncertain deliveries appear in run metadata and are never automatically resent.

Use stable subject identifiers, attributes, values, and units in the notice fact so the scheduler can suppress repeated facts across rewrites.


## Isolated Linux agents

For a project container, set `[container]` in `.kage/config.toml`. Choose `build = "."` (root `Dockerfile`) or a prebuilt `image`. Run `kage container build <dir>` explicitly for a build and register through `kage cron install <dir> --container`. Host cron invokes `kage cron run-in-container <dir>` each minute. Use a dedicated Linux user per agent to enforce the host boundary.

The original project is bind-mounted at `/workspace`. Set the connector or agent `working_dir` to a path visible inside the container if it needs a different directory. Inspect with `kage container exec <dir> -- doctor`. Stop and remove the container before restarting with changed image or mount settings.

## Agents & Multi-tenant Isolation

An **Agent** is the top-level concept in kage. Each agent owns its projects, connectors, memory, and a system prompt, so conversations and state never cross between agents. The built-in agent `kage` always exists; connectors and projects with no explicit `agent` fall back to it.

```toml
[agents.public]
system_prompt = """
You are the public-facing assistant. Be brief and polite.
Never mention private projects or other agents.
"""
working_dir = "~/projects/public"

[connectors.discord_public]
type = "discord"
poll = true
bot_token = "..."
channel_id = "..."
agent = "public"
```

When kage spawns the AI provider it injects `KAGE_RUN_ID` (authoritative, DB-anchored — the `executions.agent_name` column is locked by a SQLite trigger) and `KAGE_AGENT_NAME` (display hint only). Inside the spawned shell, every `kage *` command is scoped to the running agent: a connector bound to a different agent cannot be polled, listed with details, or controlled. Human shells (no `KAGE_RUN_ID`) act as superusers and bypass the scope filter.

### Agent Memory

Each agent owns a topic-keyed memory space at `~/.kage/agents/<agent_name>/memory/<slug>.md`. kage injects an `<available_memories>` block (entries with `<name>`, `<description>`, `<updated_at>`) into the system prompt at the start of every run. File paths are hidden — use the CLI to read details.

```bash
kage memory list                              # list memories of the current agent
kage memory show <slug>                       # print the body
kage memory write <slug> --description "..."  # create/overwrite; body from stdin
kage memory delete <slug>                     # remove
kage memory search <query>                    # substring search across bodies
```

Memory is per-agent (not per-task), overwrite-style (latest state only, `updated_at` refreshed). The previous per-task memory system (`.kage/memory/<task>/YYYY-MM-DD.json` and `task.json`) is removed; install migration 0004 backs up and replaces legacy `system_prompt.md` files and archives legacy memory directories.

## Configuration Hierarchy

1. `.kage/config.local.toml` (Git-ignored overrides)
2. `.kage/config.toml` (Project-shared)
3. `~/.kage/config.toml` (User-global)
4. Library Defaults
- **Background Loop**: Runs via `kage cron install <dir>` (cron/launchd).

## Provider Model Fallback

Providers support a `models` array for automatic fallback when a model hits a rate or usage limit. kage tries each model in order and only falls back when the failure looks like a rate/usage limit. If every model fails, the run fails. Reset hints from the provider (e.g. "resets in 2 hours" or "resets Jan 29 at 1pm (Asia/Tokyo)") are parsed and stored so the next run can skip still-limited models and reduce overhead.

```toml
[providers.claude]
models = ["claude-sonnet-4-5", "claude-haiku-4-5"]
```
