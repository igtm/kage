# kage 影 - Autonomous AI Project Agent

![kage hero](./hero.png)

English | [日本語](./README_JA.md)

`kage` is an ultra-lightweight, OS-native execution layer for AI agents. By leveraging standard schedulers like **cron** and **launchd**, it runs official AI CLIs (`antigravity`, `gemini`, `claude`, `codex`, `opencode`, `copilot`, etc.) in headless mode with zero background overhead. You can install it on your work PC, define tasks in Markdown inside your project repository, and leave it running overnight. By morning, your AI agent has finished the work for you, delivering documented results while you were away.

> **Go to sleep. Wake up to results.** — kage runs your AI agents overnight, so you start every morning with answers, not questions.

## Design Philosophy

`kage` is built to be a **thin, transparent, and resource-efficient** execution layer.

- **OS Native**: Does not run a persistent background daemon. It leverages **cron (Linux)** and **launchd (macOS)** to wake up, execute tasks, and exit. Zero memory footprint when idle.
- **Headless CLI Mode**: Directly integrates with **official AI CLIs** (like `antigravity`, `gemini`, `claude`, `opencode`, `copilot`, etc.) in their standard mode. It doesn't rely on unofficial or unstable internal APIs.
- **Stateless & Transparent**: Every execution is logged, and states are managed simply via SQLite and Markdown files.

## Dashboard

| Execution Logs | Settings & Tasks |
|:-:|:-:|
| ![Execution Logs](./docs/execution-logs.png) | ![Settings & Tasks](./docs/settings-n-tasks.png) |

## Features

- **Autonomous Agent Logic**: Automatically decomposes tasks into GFM checklists and tracks progress.
- **Persistent Memory**: Stores task state in `.kage/memory/` to maintain context across runs.
- **Lightweight Execution**: Leverages OS-native schedulers. Zero background overhead.
- **Flexible Execution**: Supports AI prompt execution, shell commands, and custom scripts.
- **Compiled Task Overrides**: `kage compile <task>` can materialize a prompt task into a sibling `.lock.sh` script with a stored `prompt_hash`, and kage will only execute that lock script while it matches the current prompt body.
- **Advanced Workflow Controls**:
    - **Execution Modes**: `continuous`, `once`, `autostop`.
    - **Concurrency Policy**: `allow`, `forbid` (skip if running), `replace` (kill old).
    - **Time Windows**: Restrict execution using `allowed_hours: "9-17"` or `denied_hours: "12"`.
- **Markdown-First**: Define tasks using simple Markdown files with YAML front matter.
- **Layered Configuration**: `.kage/config.local.toml` > `.kage/config.toml` > `~/.kage/config.toml` > defaults.
- **Connectors**: Integrate with Discord/Slack/Telegram. Task notifications are always enabled; bi-directional chat uses `poll = true` (1-minute polling) or `realtime = true` (immediate reception in Discord and Telegram) (⚠️ grants channel members AI access to your PC).
- **Thinking Process Isolation**: AI workers automatically wrap reasoning in `<think>` tags. Notifications, summaries, and cleaned outputs hide them, while `kage logs` keeps the raw stream available for debugging.
- **Web Dashboard**: Execution history, task management, and AI chat — all in one place.

Connector-aware runs export `KAGE_ARTIFACT_DIR` as a workspace-local staging directory (for example `.kage/tmp/connector-artifacts/<run_id>`). Incoming connector attachments are downloaded to `KAGE_ARTIFACT_DIR/incoming` for that same run and called out in the prompt so the provider can decide whether to inspect them. Discord, Slack, and Telegram still upload every top-level file left in `KAGE_ARTIFACT_DIR` alongside the text output, so tasks should keep only the intended final deliverables there and delete unwanted Markdown/Marp/HTML, downloaded images, and other intermediate assets before finishing.

Default built-in AI providers: `codex`, `claude`, `gemini`, `antigravity`, `opencode`, `copilot`, `aider`.

Use `provider: antigravity` to target Antigravity CLI. The built-in command template prefers the official `agy` binary and automatically falls back to `antigravity` when that is the executable name exposed on your PATH. For connector chat replies, kage uses a concise final-answer prompt and keeps Antigravity model arguments before `--print` so the user message is handled as the prompt instead of CLI session metadata.

Check out the [Technical Architecture](ARCHITECTURE.md) for more details.

## Installation

```bash
curl -sSL https://raw.githubusercontent.com/igtm/kage/main/install.sh | bash
```

The installer automatically runs pending install-time migrations after upgrading `kage`.

You can also add this repository's skills with:
```bash
npx skills add https://github.com/igtm/kage
```

## Quick Start

```bash
cd your-project
kage init         # Initialize kage in the current directory
# Edit .kage/tasks/*.md to define your tasks
kage cron install .
kage ui           # Open the web dashboard
```

## Shell Completion

Typer-based completion is enabled for `kage`.

```bash
# Recommended: explicit shell install
kage completion install bash
kage completion install zsh
```

Preview or generate the script manually:

```bash
# bash
kage completion show bash > ~/.kage-complete.bash
echo 'source ~/.kage-complete.bash' >> ~/.bashrc

# zsh
kage completion show zsh > ~/.kage-complete.zsh
echo 'source ~/.kage-complete.zsh' >> ~/.zshrc
```

You can also use Typer's built-in option for current shell detection:

```bash
kage --install-completion
```

Reload your shell after installation (`exec $SHELL -l`).

Shell completion also suggests task names and recent run IDs for positional arguments like `kage run <task>`, `kage compile <task>`, `kage logs [<task>]`, `kage task run <name>`, `kage task suspend <name>`, `kage task resume <name>`, and `kage runs show <exec_id>`.
`kage doctor` also reports whether bash/zsh completion scripts are installed.

## Use Cases

### 🌙 Overnight Tech Evaluation (OCR Model Benchmark)

The killer use case: **go to sleep, wake up with a complete technology evaluation report.**

Create a single task that, on every cron run, picks the next untested OCR model, implements it, runs it against your test PDFs, and records the accuracy. By morning, you have a ranked comparison.

`.kage/tasks/ocr_benchmark.md`:
```markdown
---
name: OCR Model Benchmark
cron: "0 * * * *"
provider: claude
mode: autostop
denied_hours: "9-23"
working_dir: ../../benchmark
---

# Task: PDF OCR Technology Evaluation

You are conducting a systematic evaluation of free/open-source OCR solutions for extracting text from Japanese financial PDF documents.

## Target Models (test one per run)
- Tesseract (jpn + jpn_vert)
- EasyOCR
- PaddleOCR
- Surya OCR
- DocTR (doctr)
- manga-ocr (for vertical text)
- Google Vision API (free tier)

## Instructions
1. Check `.kage/memory/` for which models have already been tested.
2. Pick the NEXT untested model from the list above.
3. Install it and write a test script in `benchmark/test_{model_name}.py`.
4. Run it against the PDF files in `benchmark/test_pdfs/`.
5. Measure: Character accuracy (CER), processing time, memory usage.
6. Save results to `benchmark/results/{model_name}.json`.
7. Update `benchmark/RANKING.md` with a comparison table of all tested models so far.
8. When all models are tested, set status to "Completed" in memory.
```

`working_dir` is optional. Absolute paths are used as-is; relative paths are resolved from the task file directory (`.kage/tasks/`).

To pause a task without disabling it, use suspension metadata or the CLI:

```yaml
suspended_until: "2026-05-09T18:30:00+09:00"
suspended_reason: "Vacation for 2 weeks"
```

`kage task suspend <name> --for 2w --reason "Vacation"` writes those fields for you. `--for` accepts one token with `m`, `h`, `d`, or `w`; `--until` accepts an ISO date or datetime. Date-only values resume at midnight in the task timezone. Suspended tasks are skipped by cron and by manual `kage run`; use `kage run <task> --force` or `kage task run <task> --force` to run one intentionally.

When you wake up:
```
benchmark/
├── RANKING.md              ← Full comparison table, ready for decision
├── results/
│   ├── tesseract.json
│   ├── easyocr.json
│   ├── paddleocr.json
│   └── ...
└── test_pdfs/
    ├── invoice_001.pdf
    └── report_002.pdf
```

### 🔍 Overnight Codebase Audit

`.kage/tasks/audit.md`:
```markdown
---
name: Architecture Auditor
cron: "0 2 * * *"
provider: gemini
mode: continuous
denied_hours: "9-18"
---

# Task: Nightly Architecture Health Check
Analyze the codebase for:
- Dead code and unused exports
- Circular dependencies
- API endpoints without tests
- Security anti-patterns (hardcoded secrets, SQL injection risks)

Write findings to `reports/audit_{date}.md`.
```

### 🧪 Overnight PoC Builder

`.kage/tasks/poc_builder.md`:
```markdown
---
name: PoC Builder
cron: "30 0 * * *"
provider: claude
mode: autostop
denied_hours: "8-23"
---

# Task: Build a Proof of Concept

Read the spec in `specs/next_poc.md` and implement a working prototype.
- Create the implementation in `poc/` directory
- Include a README with setup instructions and demo commands
- Write basic tests to verify core functionality
- Set status to "Completed" when the PoC is functional
```

### ⚡ Simple Examples

**AI Task** — hourly health check:
```markdown
---
name: Project Auditor
cron: "0 * * * *"
provider: gemini
---
Analyze the current codebase for architectural drifts.
```

The same task can use Antigravity CLI with:

```markdown
---
name: Project Auditor
cron: "0 * * * *"
provider: antigravity
---
Analyze the current codebase for architectural drifts.
```

**Shell-Command Task** — nightly log cleanup:
```markdown
---
name: Log Cleanup
cron: "0 0 * * *"
command: "rm -rf ./logs/*.log"
shell: "bash"
---
Cleanup old logs every midnight.
```

## Commands

| Command | Description |
|---------|-------------|
| `kage quest new <name> --direction "..."` | Create an event-driven quest: a team of role agents (scout → poc → strategist) explores a vague direction as a mind-map graph, one node per cron tick, with a `--max-agent-runs` runaway budget |
| `kage quest list` | List quests and their node/run progress |
| `kage quest show <id>` | Show a quest, its nodes, and edges |
| `kage quest stop <id>` / `kage quest resume <id>` | Pause/resume a quest |
| `kage quest abort-node <node_id>` | Force-abort a single quest node |
| `kage onboard` | Initialize the user directories and database |
| `kage init` | Initialize kage in the current directory |
| `kage run <task>` | Run a specific task immediately; add `--force` to bypass suspension |
| `kage exec -p "<prompt>"` | Execute an inline prompt once in the current directory without a task file |
| `kage dispatch -n <label> -p <prompt>` | Start detached one-off agent work from a connector run and return immediately |
| `kage compile <task>` | Compile a prompt task into a sibling `.lock.sh` override |
| `kage runs` | List execution runs in a status-colored table with relative time |
| `kage runs show <exec_id>` | Show run metadata, paths, and status details |
| `kage runs stop <exec_id>` | Stop a running execution |
| `kage logs [<task>]` | Open raw logs for the latest run of a task, or merge all task logs when omitted |
| `kage logs --run <exec_id>` | Open raw logs for a specific run |
| `kage cron run <dir>` | Run the scheduler loop once (used by cron / launchd) |
| `kage cron install <dir>` | Register to system scheduler |
| `kage cron run-in-container <dir>` | Run one tick in the project’s rootless Podman container |
| `kage cron status <dir>` | Check background status |
| `kage container build <dir>` | Build the project’s configured image |
| `kage task list` | List tasks with status, effective type, and provider/command |
| `kage task show <name>` | Show detailed task configuration, suspension state, and prompt hash |
| `kage task suspend <name> --for 2w` | Suspend future starts without changing `active` |
| `kage task resume <name>` | Remove suspension metadata without starting the task |
| `kage connector list` | List all configured connectors |
| `kage connector setup <type>` | Show setup guide for a connector (discord, slack, telegram) |
| `kage connector send <name> -m <text> [-f <file>]` | Send immediately, including from a detached background job |
| `kage connector poll` | Manually poll connectors with `poll = true` |
| `kage connector realtime start [name]` | Start detached realtime listeners |
| `kage connector realtime stop [name]` | Stop realtime listeners |
| `kage connector realtime restart [name]` | Restart realtime listeners |
| `kage connector realtime status` | Show running realtime listeners |
| `kage connector realtime run [name]` | Run realtime listener in foreground |
| `kage migrate install` | Run pending install-time migrations manually |
| `kage doctor` | Diagnose configuration health |
| `kage skill` | Display agent skill guidelines |
| `kage ui` | Open the web dashboard |
| `kage tui` | Open the terminal dashboard with runs, tasks, connectors, and config tabs |

## Connectors

Connectors integrate with external chat services (Discord, Slack, Telegram). Task notifications via `notify_connectors` are **always enabled** as long as credentials are configured.

`kage exec -p "Explain this repository"` runs synchronously in the current directory without creating a task file. It uses the existing project-agent resolution (falling back to the default agent, then built-in `kage`) and provider settings. The answer goes to stdout; the run ID and diagnostics go to stderr. Runs and raw logs are available through `kage runs` and `kage logs --run <run_id>`. Failures exit nonzero; Ctrl+C stops the provider process group and exits 130. Run this command from a human shell; execution from inside an agent run is rejected. JSON output and stdin input are not added by this command.

For lengthy one-off work requested in connector chat, use `kage dispatch --name <label> --prompt <instructions>`. It creates a new detached run, returns its run ID immediately, and automatically sends the eventual result back to the source connector. No task Markdown is required. The command accepts no agent or connector option: both are derived from the source `KAGE_RUN_ID`, the child run keeps the same immutable agent binding, and cross-agent connector delivery is rejected. The worker uses a machine-readable `COMPLETE` / `CONTINUE` / `BLOCKED` contract. Pending remote work continues in the same run for up to three provider turns, reusing operation identifiers from prior output. A completion claim that still describes pending or missing work is rejected; exhausted continuations and abandoned background tasks end as errors instead of false successes. Antigravity structured `print_timeout` failures (exit 3) also continue within that three-turn limit. Workers save operation IDs and completed steps in `.kage/tmp/dispatch-<run_id>.md`, use foreground polls of at most 30 seconds, and are instructed to return a checkpoint before ten minutes so they can resume before the built-in 15-minute print timeout. Other provider failures remain terminal.

Outside a dispatch worker, detached work that finishes after its parent run must send its own completion message. The child process inherits `KAGE_RUN_ID`, `KAGE_AGENT_NAME`, and `KAGE_ARTIFACT_DIR`, so it can run:

```bash
kage connector send my_discord --message "Render complete" --file "$KAGE_ARTIFACT_DIR/output.mp4"
```

Inside an agent run, the DB-anchored agent for `KAGE_RUN_ID` must match the connector's bound `agent`; cross-agent sends are rejected. Agent-run attachments are restricted to top-level files in that run's `KAGE_ARTIFACT_DIR`. A human shell without agent environment variables remains an administrative context and may send through any configured connector.

For bi-directional chat, choose **one** mode per connector:

- `poll = true` — fetch messages every minute via cron/launchd. Telegram shows a typing indicator while generating a reply.
- `realtime = true` — Discord listens on Gateway WebSocket; Telegram waits for updates via long polling. Both can start a reply and show typing as soon as a message arrives.

For Telegram realtime, set `poll = false` and use a bot token dedicated to that receiving connector. The bot must use a single update receiver and have its webhook disabled.

If you already have `kage cron run <dir>` in your crontab, realtime listeners are managed automatically: set `realtime = true` and the listener starts within one minute; remove it and the listener stops on the next cron tick. You can also manage them manually:

```bash
kage connector realtime start [name]   # start detached listener(s)
kage connector realtime stop [name]    # stop listener(s)
kage connector realtime restart [name] # restart listener(s)
kage connector realtime status         # show running listeners
kage connector realtime run [name]     # run in foreground for debugging
```

Realtime logs are written to `~/.kage/logs/connector-realtime-<name>.log` and rotated on each start; old rotated logs are kept for 7 days (max 5 files).

> **⚠️ Security Warning**: `poll = true` or `realtime = true` allows anyone in the channel to interact with the AI, which has **full access to your PC's file system and tools**. Only enable one chat mode, and only in private/trusted channels.

Telegram replies include recent messages from the same chat and bound agent across polls. Use the connector’s `history_limit` to set the maximum number of previous messages.

Telegram conversation history includes delivered asynchronous dispatch replies, scoped to the originating chat and topic.

### Telegram rich replies

The Telegram system prompt uses rich UI by default for substantive replies, such as a table for comparisons or buttons for choices. It places `telegram-ui` JSON fences between paragraphs. kage renders button rows, tables, quotes, and expandable details in the message. Buttons can open links, copy text, or send the visible label back as the next user input. A Mini App button opens an existing HTTPS web app inside a private Bot chat and becomes a link in other chats.

If Telegram rejects the rich message format, kage preserves the order using text and a standard inline keyboard. Reply buttons can be used once by their intended recipient and expire after seven days.

Telegram groups consecutive JPEG/PNG attachments into native photo albums of up to 10 images. To place images between paragraphs, the AI can output a `collage` or `slideshow` block using the filenames of outgoing artifacts. If Telegram rejects an inline layout, the photos are sent as an album or individual images.

Markdown headings, lists, emphasis, links and fenced code render as native rich blocks. If Telegram rejects a rich reply, ordinary messages still use Telegram formatting for emphasis, links and code. Use `map` with verified coordinates, `math` for LaTeX, and `anchor` with a Markdown fragment link for in-message references. A `media` block places an outgoing photo, MP4, GIF, audio, voice note or document in the reply. Galleries may also contain MP4 video.

Private chats support self-contained, touch-operated HTML messages with a `widget` block, and preview the user-facing reply as the provider emits it. Use `checklist` for a checklist. Set `business_connection_id` on the Telegram connector for native Business checklists. Without a Business connection, a private chat gets a checklist widget whose checks are stored on that device. Other chats get a text list when the Business format is unavailable.

### Proactive conversation follow-up

kage can infer an interest from a recent conversation, finish the relevant research, and send useful developments back to the same chat. For example, if a vacuum cleaner you discussed drops into your price range, kage can compare it with a newer model before advising you.

Follow-up uses the same connector prompts as ordinary replies. The AI decides whether a verified development or newly found information is worth sharing now. kage can deliver that notice even if saving the research memo needs a retry. Telegram notices can use rich blocks such as tables and expandable details.

Follow-up is off by default. Add the following table to an existing connector to enable it for that connector's bound agent:

```toml
[connectors.my_telegram.follow_up]
enabled = true
```

Follow-up uses conversations received after opt-in. The existing `kage cron run <dir>` checks new conversations after six hours of user inactivity, regardless of when the previous notice was sent. Rechecks are spaced one, three, seven, fourteen, then thirty days apart, repeating every thirty days. Renewed interest restarts the cadence for that topic, and resolved topics close. Research appears in `kage runs`.

Pending notices survive a restart and are dropped if a new message arrives before delivery begins. Telegram rate-limit rejections are retried after the indicated delay. Deliveries that Telegram may already have accepted are recorded as uncertain and are never replayed. Use `kage runs show <id>` to see the delivery result.

kage compares structured facts across follow-up notices, so a rewritten notice key can still match an already handled change. Telegram orders notice delivery and incoming-message recording within the same conversation.

## Isolated Linux agents

Store `[container]` in the project's `.kage/config.toml`. Each project can use the root `Dockerfile` with `build = "."` or specify a prebuilt `image`. Use `kage container build .` for an explicit build, then `kage cron install . --container` to register its one-minute host schedule. The project directory is bind-mounted at `/workspace` and its realtime listeners run in the persistent container. Use a dedicated Linux user for each agent that needs an OS-level boundary. See the [Linux container guide](docs/linux-agent-containers.md).

## Agents & Multi-tenant Isolation

An **Agent** is a top-level concept that owns projects, connectors, memory, and a system prompt. The built-in agent `kage` always exists and cannot be removed; connectors and projects with no explicit agent fall back to it. Define your own agents to give connectors distinct personas and to prevent context from leaking between them — for example a private Discord channel can be bound to agent `private` while a public channel is bound to `public`, and conversations never cross over.

```toml
[agents.public]
system_prompt = """
You are the public-facing assistant. Answer briefly and politely.
Do not mention private projects or other agents.
"""
working_dir = "~/projects/public"

[agents.private]
system_prompt = "You are the user's private assistant. Be terse and direct."
working_dir = "~/projects/private"

[connectors.discord_public]
type = "discord"
poll = true
bot_token = "..."
channel_id = "..."
agent = "public"          # binds this connector to the public agent

[connectors.discord_private]
type = "discord"
poll = true
bot_token = "..."
channel_id = "..."
agent = "private"
```

When kage spawns the AI provider, it injects two environment variables:

- `KAGE_RUN_ID` — the authoritative execution id. The CLI looks up `executions.agent_name` in the SQLite database to decide which agent you run as. This column is protected by a SQLite trigger and cannot be updated or deleted.
- `KAGE_AGENT_NAME` — display hint only. Tampering with it has no effect: the database always wins.

From inside the spawned shell, `kage *` commands are scoped to the agent. You cannot list, show, or operate on connectors, tasks, or memory bound to another agent. Human shells (no `KAGE_RUN_ID` set) act as superusers and bypass the scope filter — use `kage doctor` to see the warning if you accidentally left these set in your shell environment.

### Agent Memory

Each agent owns a topic-keyed memory space at `~/.kage/agents/<agent_name>/memory/<slug>.md`. At the start of every run kage injects the list of available memories into the system prompt using an `<available_memories>` block (one entry per memory, with `<name>`, `<description>`, and `<updated_at>` — file paths are intentionally hidden). When the AI needs the body of a memory it calls the CLI:

```bash
kage memory list                              # show available memories of the current agent
kage memory show <slug>                       # print the body
kage memory write <slug> --description "..."  # create/overwrite; body is read from stdin
kage memory delete <slug>                     # remove
kage memory search <query>                    # substring search across bodies
```

Memory is scoped per agent (not per task), overwrite-style (latest state only, `updated_at` is refreshed), and `kage memory` commands are themselves scoped to the current agent when run from within an agent context. The previous per-task memory system (`.kage/memory/<task>/YYYY-MM-DD.json` and `task.json`) has been removed; the install migration backs up and replaces legacy `system_prompt.md` files and archives legacy memory directories.

### macOS launchd
Each project is registered as a separate one-minute launchd job on macOS. If a delayed launch skips a scheduled minute, the next one catches up and runs the task once. It looks back less than 5 minutes, so schedules missed during sleep or a longer-running task are not replayed. Catch-up runs never start while the task is suspended or outside its time window.

`kage runs` is the run-history view. By default it shows a compact table with relative timestamps like `4h ago`; add `--absolute-time` to show detailed local timestamps again. `kage logs` is the raw-output viewer backed by per-run log files (`stdout.log`, `stderr.log`, `events.jsonl`). `kage logs <task>` opens the latest run for one task, while bare `kage logs` merges all task logs in chronological order. Use `--follow` or `-f` to keep tailing appended output.

If a prompt task has a sibling compiled lock such as `.kage/tasks/nightly.lock.sh`, kage executes that lock instead of the prompt body only while its stored `prompt_hash` still matches the current prompt body. When the prompt changes, the lock becomes stale and you need to run `kage compile <task>` again. `kage doctor`, `kage task list`, and the UI task cards all show whether a lock is fresh, stale, or missing. `kage task show <name>` also prints the current prompt hash so you can inspect what the lock should match.

`kage task list` shortens the project column to the leaf directory name, shows prompt tasks as `Prompt` or `Prompt (Compiled)`, and resolves inherited providers as values like `gemini (Inherited)` so you can see what will actually run. Built-in `codex` runs now use `codex exec --yolo ...` in the default command template.

Suspension is separate from `active`: `active: false` disables a task, while `suspended_until` only blocks new starts until the deadline expires. Invalid `suspended_until` values fail closed, so the task is skipped until you fix the value or run `kage task resume <name>`.

Connector polling replies are recorded in the same run history. Use `kage runs --source connector_poll` to isolate them, then inspect the raw AI CLI output with `kage logs --run <exec_id>`.

Install-time migrations are discovered automatically from `src/kage/migrations/install/`. New migration modules added there are picked up by both `kage migrate install` and `install.sh`.

`kage tui` provides a terminal dashboard powered by Textual. It has four tabs: Logs, Tasks, Connector, and Settings. The Logs tab filters runs and rendered logs from a task/run sidebar, the Tasks tab shows task details, the Connector tab shows connector history, and the Settings tab shows the global config snapshot.

## Configuration

| File | Scope |
|------|-------|
| `~/.kage/config.toml` | Global settings (`default_ai_engine`, `working_dir`, `ui_port`, `ui_host`, etc.) |
| `.kage/config.toml` | Project-shared settings |
| `.kage/config.local.toml` | Local overrides (git-ignored) |
| `.kage/system_prompt.md` | Project-specific AI instructions |

Provider-specific model selection can be layered in the same files. You can set a single `model` or a fallback list with `models`:

```toml
[providers.codex]
model = "gpt-5-codex"

[providers.claude]
models = ["claude-sonnet-4-5", "claude-haiku-4-5"]

[providers.antigravity]
model = "Gemini 3.5 Flash"

[providers.opencode]
models = ["openai/gpt-5-codex", "openai/gpt-5-mini"]
```

When `models` is set, kage tries each model in order and falls back to the next one only when the previous hits a rate or usage limit. If all models fail, the run fails.

Built-in providers use `--model` by default. You can also set nested keys via CLI:

```bash
kage config default_ai_engine antigravity --global
kage config providers.antigravity.model "Gemini 3.5 Flash" --global
kage config providers.codex.model gpt-5-codex --global
kage config providers.claude.models '["claude-sonnet-4-5","claude-haiku-4-5"]' --global
kage config providers.codex.model gpt-5-mini --local
```

## License

MIT
