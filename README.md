# agent-handoff

A local Kanban board for handing work between coding-agent sessions (such as Claude Code, Codex, or Antigravity) running in [Orca](https://orca.build) or as headless background processes on your machine. It tracks tasks, ordered steps with roles, decisions, SHA-256-indexed artifacts, and acceptance checks across sessions—with zero third-party Python or JavaScript dependencies.

## Requirements

- **Python 3.13+**
- **Git**
- **One way to run agents** (only needed to send work; the board, CLI, and web UI work without either):
  - **Orca** with the `orca` CLI, to run agents in Orca terminals and worker sessions, or
  - the agent's own CLI on `PATH` (`claude`, `codex`, or `agy` for Antigravity), to run it headless with `--host subprocess` (no Orca needed)

## Installation

Install it as a command-line tool:

```bash
pipx install .
# or
pip install .
```

This provides the `agent-handoff` command.

Or run directly from source without installing:

```bash
git clone <repository-url> agent-handoff
cd agent-handoff
export PYTHONPATH=src
python3 -m agent_handoff --help
```

By default, state is stored in `~/.agent-handoff`. Override it with `--home <dir>` or `AGENT_HANDOFF_HOME=<dir>`.

## Try It First, Check Your Setup

```bash
agent-handoff demo     # a throwaway board full of sample cards; nothing is sent, nothing is kept
agent-handoff doctor   # read-only checks: Python, Git, data folder, database, Orca CLI, agent profiles
```

`demo` needs no Orca and never touches your data folder; Ctrl+C deletes it. `doctor` only reads: a missing Orca is a warning, because it is needed only to send work to Orca-hosted profiles.

## 3-Minute Quick Start (No Orca Required)

Create a task, add a step, and start the local web UI:

```bash
agent-handoff task create --repo /path/to/your/repo --title "Normalize table 3.2"
agent-handoff step add --task T-1 --title "Clean empty cells" --role implementer \
    --accept "no empty cell is invented:human"
agent-handoff serve --no-dispatch
```

`serve` prints a local URL such as `http://127.0.0.1:8765/#token=...`. Open it in your browser to view the board. The token is kept in `service.json` in the data folder (mode 0600), so the URL stays the same across restarts; `agent-handoff serve --print-url` prints it again without starting a server, and deleting that file issues a new token on the next start. You can create cards (**New card**) and add steps from the page, read text artifacts inline, and record decisions; adding a card or a step never starts an agent. (`--no-dispatch` records intents without sending them to Orca.)

## Architecture

```mermaid
flowchart TB
  ui["Web UI<br/>Kanban page, plain JS"]
  cli["CLI<br/>agent-handoff"]
  service["Web service<br/>127.0.0.1, token checked"]
  board["Board<br/>Tasks, attempts, rules"]
  store[("Data folder<br/>SQLite and blobs")]
  dispatcher["Dispatcher<br/>Sends, recovers, checks"]
  worktrees["Worktree manager<br/>One copy per write"]
  transport["Session transports<br/>One adapter boundary"]
  orca(["Orca<br/>Terminals and workers"])
  agent(["Coding agent<br/>Claude, Codex, agy"])
  ui -->|"HTTP + user token"| service
  cli -->|"board commands"| service
  cli -->|"Local commands"| board
  service -->|"Read / write"| board
  board -->|"Transactions"| store
  dispatcher -->|"Claim, record state"| board
  dispatcher -->|"Prepare copy"| worktrees
  dispatcher -->|"Send once"| transport
  transport -->|"orca CLI"| orca
  transport -->|"Headless process"| agent
  orca -->|"Runs session"| agent
  agent -->|"Report result"| service
```

- **Board** holds the rules. The web service and the local commands both go through it; `agent-handoff board ...` goes through the web service instead.
- **Dispatcher** runs inside `agent-handoff serve` and is the only part that sends work to an agent. It sends each attempt once. If delivery cannot be proven, the attempt waits as `unknown_sent` and is never resent automatically.
- **Session transports** are the only code that talks to an agent host: an open Orca terminal, a new Orca worker, or a headless process.
- **Coding agents** report back to the web service with a token made for that one attempt.

| Path | Contents |
|---|---|
| `src/agent_handoff/` | The Python package: board, web service, dispatcher, transports and CLI |
| `src/agent_handoff/web/` | The web UI (HTML, CSS and JavaScript, no build step) |
| `src/agent_handoff/migrations/` | SQLite schema migrations |
| `roles/` | The brief given to each role |
| `tests/` | Unit tests |

## Core Features

### Cards, Steps, and Roles
Tasks (`task create`) are broken into ordered steps (`step add`), each assigned a role (`planner`, `researcher`, `implementer`, `verifier`, `recorder`, or `user`). Decisions (`decision add`) and files (`artifact add`, stored by SHA-256) stay attached to the card even after temporary worktrees are removed.

### Attempts and Recovery
Each time a step is sent to an agent, the board creates an attempt with its own isolated context and per-attempt token. If an agent stalls or hits a quota limit, you can retry or route the next attempt to another profile or fallback model without losing prior artifacts or decisions.

### Agent Profiles and Pools
A profile says which agent to start, with which model. Every profile that opens a new session needs a model, because the host refuses to start one without:

```bash
agent-handoff agent add --name codex-main --orca-agent codex --model gpt-6.2-sol --effort medium
agent-handoff agent list
```

A profile can also list models by tier (strong, balanced, fast) so the board picks the model from the step's role and from the quota each account has left. The Antigravity preset does this, and `--pool` groups accounts that are interchangeable; sending work to `pool:<name>` lets the board pick the account. `agent route` shows what would run now without sending anything:

```bash
agent-handoff agent add --name agy --orca-agent antigravity --model gemini-4-hydrogen-high \
    --preset antigravity --pool antigravity
# Every further account needs a launcher of its own on PATH (here agy2, signed in to the second account)
agent-handoff agent add --name agy2 --orca-agent antigravity --launch terminal \
    --terminal-title agy2 --launch-command agy2 --preset antigravity --pool antigravity
agent-handoff agent route --name pool:antigravity --role implementer
```

#### Running Agents Without Orca
Set `--host subprocess` to run `claude`, `codex`, or `antigravity` as a headless background process instead of in an Orca terminal. The board gives each write attempt its own git worktree, pipes the prompt over stdin (never on the command line or in logs), and keeps the process running across service restarts:

```bash
agent-handoff agent add --name claude-headless --agent-cli claude --host subprocess --model claude-sonnet-5-5
agent-handoff agent add --name agy-headless --agent-cli antigravity --host subprocess --preset antigravity --pool headless
# A second Antigravity account in the same pool reads quota (and starts) through its own launcher
agent-handoff agent add --name agy2-headless --agent-cli antigravity --host subprocess --preset antigravity \
    --pool headless --quota-command agy2
```

Subprocess profiles always open a new session (`--launch terminal` is refused). Use `--launch-arg` (repeatable, at most 12; write `--launch-arg=--flag` for a leading `-`) to pass extra CLI words.

#### Fallbacks, Reserves, and Holding for Quota
Pass `--fallback-model` to `agent add` to name models to use when one hits its quota, and `agent unblock --name <profile>` to lift a pause.

Set `--reserve-five-hour` and `--reserve-weekly` on `agent add` to whole percentages from 0 to 99, with omitted values retaining the existing reserves on replacement or defaulting to 10% on a new profile.

Add `--hold-for-quota` to a Codex profile outside a pool to keep queued work waiting until a fresh quota reading shows room above the reserves. The board allows one active attempt by default. Set `--max-active` to a value from 1 to 10 to change the limit. Use `agent unblock --name <profile>` to resume after a failure or after signing in again. A quota pause with a known reset time ends automatically. Use **Withdraw** in the card drawer or `board withdraw --attempt AT-n` to cancel queued work.

#### Suggested Profiles
`agent suggest` lists a profile first on the board page for steps with a given role. Nothing is suggested until you set it, and it never chooses for you:

```bash
agent-handoff agent suggest --name codex-main --role implementer
agent-handoff agent suggest --name codex-main --clear
```

A pool is suggested when one of its members is.

### Sessions
Inspect Orca agent terminals and attach a board card to a terminal that does not have one yet (Orca only):

```bash
agent-handoff session list
agent-handoff session card --handle <terminal-handle> --title "Investigate flaky test"
```

### Machine Acceptance Criteria
Attach a command to a step with `--accept-run` and the board runs it itself after an attempt succeeds (without a shell, with a time limit) instead of trusting the agent's word:

```bash
agent-handoff step add --task T-1 --title "Run unit tests" --role verifier \
    --accept-run "unit tests pass|python3 -m unittest discover -s tests -p 'test_*.py'"
```

You can also register approved check commands per repository as `tool` notes with a `check:` key, so the web UI and `board step add --accept-check` can pick them by key without defining commands over HTTP:

```bash
agent-handoff note add --repo /path/to/repo --kind tool --key check:unit --summary "full unit suite" \
    --run "python3 -m unittest discover -s tests -p test_*.py"
```

### Reporting Back Over HTTP (`remote`)
Dispatched agents report artifacts and attempt outcomes back to the running board service over HTTP using their per-attempt token (`AGENT_HANDOFF_URL` and `AGENT_HANDOFF_TOKEN`):

```bash
agent-handoff remote artifact add --attempt AT-1 --file output.csv --kind data_file
agent-handoff remote attempt complete --attempt AT-1 --outcome succeeded --note "Normalized 42 rows"
```

### Coordinating Over HTTP (`board`)
Coordinators drive the running board service over HTTP without opening SQLite or passing tokens on the command line. The client reads `user_token` from `<home>/service.json` (`--home` or `AGENT_HANDOFF_HOME`, default `~/.agent-handoff`) and targets `--url` / `AGENT_HANDOFF_URL` (default `http://127.0.0.1:8765`):

```bash
agent-handoff board card create --repo /path/to/repo --title "Add export command"
agent-handoff board card show --task T-1
agent-handoff board step add --task T-1 --title "Implement" --role implementer --accept "diff is clean:human" --accept-check "unit tests pass|check:unit"
agent-handoff board send --task T-1 --step T-1.S1 --target pool:antigravity --isolation working_tree --text "Follow the spec."
agent-handoff board send --task T-1 --step T-1.S2 --target pool:antigravity --isolation head_with_diffs --text "Verify the diff."
agent-handoff board wait --attempt AT-1
agent-handoff board reply --attempt AT-1 --message MSG-1 --text "Use UTF-8."
agent-handoff board step done --task T-1 --step T-1.S2 --note "Approved"
agent-handoff board worktree remove --attempt AT-1
agent-handoff board artifact apply --artifact A-1 --version 1
agent-handoff board artifact accept --artifact A-2 --version 1 --note "Reviewed"
```

Recover from a send that did not go as planned:

```bash
agent-handoff board resend --attempt AT-3     # new attempt for a failed or cancelled send
agent-handoff board withdraw --attempt AT-4   # cancel a queued attempt
agent-handoff board accept --attempt AT-5 --note "Good enough"   # keep the result of a failed attempt
agent-handoff board sessions cleanup          # preview leftover worker sessions; add --apply to reconcile
```

A working copy is kept until its card is done, or while an agent still has an open question. A copy whose folder has gone missing is reported as missing; `board worktree remove` (or **Remove** in the web UI) clears its record.

Files that Git ignores are not part of the saved changes. If a copy still holds some, such as a report in an ignored folder, it is not removed and the message lists them. Move out what you need, then use `board worktree remove --attempt AT-1 --discard-ignored` or **Remove and discard these files**. Caches, build output and files identical to your main checkout do not count.

Writes use a deterministic `event_id` by default. `board check rerun --attempt AT-n --index I` and `board check accept --attempt AT-n --index I [--note TEXT]` use a fresh ID for each invocation and a zero-based criterion index. Use `--event-id` to replay the same action. `board wait` exits `0` when the attempt finishes or has an open agent message, and `3` on timeout. Custom machine acceptance commands remain CLI-only via `agent-handoff step add --accept-run`.

Use `board quota` to read every account's remaining quota and reset times, or `board quota --account codex` for one account. `board quota --account codex --wait` polls until one quota group has at least 20% of its 5-hour window and 10% of its weekly window left (`--min-five-hour`, `--min-weekly`, `--interval`, `--timeout` change the defaults). On timeout it exits `3`, and `ready_at` gives the earliest reset that could free a group, or `null` when that is unknown.

Use `board artifact get --artifact A-1 [--version N] [--output PATH]` to write raw content to stdout or save it to a new file, using the latest version by default.

### Model Usage Report
View per-model attempts, outcomes, elapsed time, and quota usage:

```bash
agent-handoff report models
```

### Backup and Restore
Create, verify, and restore portable backups (optionally including git bundles):

```bash
agent-handoff backup create --dest /path/to/backup-dir --git-bundles
agent-handoff backup verify --src /path/to/backup-dir
agent-handoff restore --src /path/to/backup-dir --map REPO_ID=/new/repo/path
```

## Security

`agent-handoff` is a **single-user** local tool:
- **OS-user trust boundary:** Dispatched agents run as your own OS user and can access files your user can read.
- **Per-attempt tokens:** The web service binds to `127.0.0.1`, validates `Host` and `Origin`, and issues scoped per-attempt tokens (`AGENT_HANDOFF_TOKEN`) that limit what an agent can write through the HTTP API.
- **Private data folder:** Keep `~/.agent-handoff` (and any custom `--home` directory) private to your user account.

## Tests

Run the full unit test suite (requires Python 3.13+):

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p 'test_*.py'
```

## Contributing

Issues and pull requests are welcome. Keep code, comments, and strings in English, add tests for behavior changes, and run the full test suite before submitting.

## License

[MIT](LICENSE)
