"""Prompt builder for dispatched steps: the step, the decision, the inputs, and how to report back.

The report-back commands are what closes the loop: the agent submits artifacts and completes the attempt
through the agent-handoff CLI, so completion arrives as a verifiable record instead of text scraped from a screen.
The role-brief library (milestone 5) will extend this; it only adds sections, the report-back part stays.
"""

from __future__ import annotations

import shlex
from pathlib import Path

from .board import Board


class ContextPrompt:
    def __init__(self, board: Board, python: str = "python3", src_dir: Path | str | None = None):
        self._board = board
        package_parent = Path(src_dir) if src_dir else Path(__file__).resolve().parent.parent
        self._prefix = (
            f"AGENT_HANDOFF_HOME={shlex.quote(str(board.store.home))} "
            f"PYTHONPATH={shlex.quote(str(package_parent))} {python} -m agent_handoff"
        )

    def __call__(self, view: dict) -> str:
        context = self._board.attempt_context(view["attempt_id"])
        step = context["step"]
        lines = [
            f"agent-handoff task {context['task_id']}: {context['task_title']}",
            f"Step {step['position']} (role: {step['role']}): {step['title']}",
        ]
        brief = self._board.get_role_brief(view["role_brief_sha256"]) if view.get("role_brief_sha256") else None
        if brief:
            lines += ["", "Role brief (pinned for this step):", brief.rstrip("\n"), ""]
        checkout = self._board.repo_checkout_path(context["task_id"])
        knowledge = self._board.repo_knowledge(context["task_id"])
        if checkout and knowledge:
            lines.append(f"Repo checkout on this machine: {checkout}")
        if knowledge:
            lines.append("Repo knowledge (this repository only; read each document before acting on it):")
            for note in knowledge:
                where = f" -> read {note['doc_relpath']} (sha256 {note['doc_sha256'][:8]}, status {note['status']})" if note["doc_relpath"] else ""
                extra = f" Evidence: artifact {note['evidence_artifact_id']}." if note["evidence_artifact_id"] else ""
                lines.append(f"- [{note['kind']}] {note['key']}: {note['summary']}{where}{extra}")
                if note["status"] in ("stale", "missing"):
                    lines.append(f"  WARNING: the document is {note['status']} since it was verified; re-check before relying on it.")
            lines.append("")
        if context["decision"] is not None:
            lines.append(f"Decision from the user (revision {context['decision']['revision']}): {context['decision']['text']}")
        if step["acceptance"]:
            lines.append("Acceptance criteria:")
            lines += [f"- {item['text']} [{item['check']}]" for item in step["acceptance"]]
        if context["inputs"]:
            lines.append("Inputs: first create a private folder with INPUT_DIR=$(mktemp -d), then export each input into it")
            lines.append("and read only those named copies (never browse the agent-handoff data folder):")
            lines += [
                f"- {self._board.artifact_name(ref['artifact_id'])} ({ref['artifact_id']} version {ref['version']}): "
                f"{self._prefix} artifact export --artifact {ref['artifact_id']} --version {ref['version']} --to \"$INPUT_DIR\""
                for ref in context["inputs"]
            ]
        lines += [
            "When you finish:",
            f"1. For each output file run: {self._prefix} artifact add --task {context['task_id']} "
            f"--file <path> --kind <kind> --by {step['role']}",
            f"2. Report the result: {self._prefix} attempt complete --attempt {view['attempt_id']} "
            "--outcome succeeded --note \"<one line>\"",
            "If the step does not say where to write a file, write it under a temporary directory, not in the repository.",
            "If you cannot finish, use --outcome failed with a one-line note. Do nothing outside this step.",
        ]
        return "\n".join(lines)


__all__ = ["ContextPrompt"]
