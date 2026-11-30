# agent-handoff

A local Kanban board that hands work between coding-agent sessions (Claude Code, Codex) running in [Orca](https://orca.build).

> **Status:** early and unreleased. Expect breaking changes.

## Features

- Cards that keep the task, steps, decisions and produced files across sessions.
- Exactly-once hand-off of a step to the agent session you choose.
- Files stored by SHA-256, so a card can still show them after the worktree is gone.
- Roles per step (`planner`, `researcher`, `implementer`, `verifier`, `recorder`).
- Local web UI, SQLite storage, backup and restore. No third-party Python packages.

Viewing the board, saving a comment or waiting for a file never calls a model. Only "Save and send" does.

## Requirements

- Python 3.14
- Git
- Orca 1.4.x with the `orca` CLI, only to send work to agents. The rest works without it.
- Developed on macOS. Other platforms are untested.

## Installation

There is no package on PyPI yet. Run from source:

```bash
git clone <repository-url> agent-handoff
cd agent-handoff
export PYTHONPATH=src
export AGENT_HANDOFF_HOME=~/.agent-handoff   # database and files; default ~/.agent-handoff
```

## Usage

```bash
python3 -m agent_handoff task create --repo /path/to/repo --title "Extract table 3.2"
python3 -m agent_handoff step add --task T-1 --title "Normalize the table" --role implementer \
    --accept "no empty cell is invented:human"
python3 -m agent_handoff artifact add --task T-1 --file table.csv --kind data_file
python3 -m agent_handoff decision add --task T-1 --text "Keep empty cells empty"

python3 -m agent_handoff serve --no-dispatch
```

`serve` prints a URL such as `http://127.0.0.1:PORT/#token=...`. Open it in a browser. Without `--no-dispatch`, "Save and send" sends the prompt to the Orca terminal you pick.

Every command prints one JSON object. Run `python3 -m agent_handoff --help` for the full list: `task`, `step`, `artifact`, `decision`, `intent`, `attempt`, `note`, `dispatch`, `backup`, `restore`, `serve`.

## Security

The tool is single-user and trusts the local OS user. The web service binds to `127.0.0.1`, checks `Host` and `Origin`, and authenticates with a token from the URL fragment. Agents on the same OS user can still read the data folder directly.

## Tests

```bash
python3 -m unittest discover -s tests -p 'test_*.py'
```

## Contributing

Issues and pull requests are welcome. Keep code, comments and strings in English, add tests for behavior changes, and run the suite first.

## License

[MIT](LICENSE)
