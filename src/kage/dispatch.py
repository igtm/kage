"""Detached, one-off agent runs started from connector conversations."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
from pathlib import Path

from .agent import (
    AGENT_NAME_ENV_VAR,
    RUN_ID_ENV_VAR,
    assert_connector_command_allowed,
    build_full_system_prompt,
    get_agent,
)
from .connector_payload import ConnectorMessage
from .db import (
    get_execution_agent,
    get_execution_status,
    resume_execution,
    set_execution_pid,
    start_execution,
    update_execution,
)
from .runs import get_run, infer_output_summary, load_run_metadata, write_run_metadata


class DispatchError(RuntimeError):
    """Raised when a dispatch request cannot be safely created or executed."""


_ABANDONED_BACKGROUND_TASK_RE = re.compile(
    r"terminating\s+\d+\s+background task\(s\)\s+on exit", re.IGNORECASE
)
_DISPATCH_STATUS_RE = re.compile(
    r"(?:^|\n)\s*\[KAGE_DISPATCH_STATUS:\s*"
    r"(COMPLETE|CONTINUE|BLOCKED)\s*\]\s*$",
    re.IGNORECASE,
)
_INCOMPLETE_LINE_RE = re.compile(
    r"(?:"
    r"(?:まだ|現在).{0,80}(?:処理中|実行中|進行中|待機中|未完了)"
    r"|(?:未完了|未反映|未取得|未処理|追記が必要|再開が必要|対応が必要)"
    r"|(?:still|currently).{0,80}(?:running|processing|pending|waiting)"
    r"|(?:incomplete|not yet complete|follow[- ]?up required)"
    r")",
    re.IGNORECASE,
)
_RESOLVED_LINE_RE = re.compile(
    r"(?:完了しました|完了済み|解消済み|resolved|completed|finished)", re.IGNORECASE
)
_MAX_DISPATCH_TURNS = 3
_CONTINUATION_OUTPUT_LIMIT = 6000


def _abandoned_background_tasks(stderr: str) -> bool:
    """Return whether the provider exited while owned background work remained."""
    return bool(_ABANDONED_BACKGROUND_TASK_RE.search(stderr or ""))


def _antigravity_print_timeout(result: dict, provider_name: str | None) -> bool:
    """Recognize only agy's structured partial-turn timeout, not arbitrary errors."""
    if provider_name != "antigravity" or result.get("returncode") != 3:
        return False
    for line in str(result.get("stderr") or "").splitlines():
        if not line.startswith("AGY_ERROR: "):
            continue
        try:
            error = json.loads(line.removeprefix("AGY_ERROR: "))
        except ValueError:
            continue
        if isinstance(error, dict) and (
            error.get("status") == "DEADLINE_EXCEEDED"
            and error.get("reason") == "print_timeout"
        ):
            return True
    return False


def _parse_dispatch_status(stdout: str) -> tuple[str | None, str]:
    """Return the structured completion status and user-visible output."""
    match = _DISPATCH_STATUS_RE.search(stdout or "")
    if match is None:
        return None, (stdout or "").strip()
    return match.group(1).upper(), (stdout[: match.start()] or "").strip()


def _find_incomplete_evidence(stdout: str) -> str | None:
    """Find unresolved-work evidence near the provider's final answer."""
    tail = (stdout or "")[-_CONTINUATION_OUTPUT_LIMIT:]
    for raw_line in reversed(tail.splitlines()):
        line = raw_line.strip()
        if not line:
            continue
        incomplete = _INCOMPLETE_LINE_RE.search(line)
        if incomplete is None:
            continue
        resolved = _RESOLVED_LINE_RE.search(line, incomplete.end())
        if resolved is None:
            return line[:500]
    return None


def _continuation_prompt(
    original_prompt: str,
    previous_output: str,
    reason: str,
    turn: int,
) -> str:
    tail = previous_output[-_CONTINUATION_OUTPUT_LIMIT:]
    return (
        "Continue the same dispatch request. Kage rejected the previous turn as "
        f"incomplete (continuation turn {turn}): {reason}\n\n"
        "Do not merely report progress. Resume or poll every pending remote "
        "operation and finish all requested deliverables. If an operation name "
        "appears below, reuse it instead of starting duplicate work. Read your "
        "saved checkpoint before doing anything; previous output may be partial. "
        "Verify existing results before retrying any side effect.\n\n"
        f"[Original Request]\n{original_prompt}\n\n"
        f"[Previous Turn Tail]\n{tail}"
    )


def _record_continuation(child_run_id: str, turn: int, reason: str) -> None:
    metadata = load_run_metadata(child_run_id)
    history = metadata.get("dispatch_continuations")
    entries = list(history) if isinstance(history, list) else []
    entries.append({"turn": turn, "reason": reason})
    write_run_metadata(
        child_run_id,
        {"dispatch_continuations": entries},
        merge=True,
    )


def _connector_agent_name(config, connector_name: str) -> str | None:
    c_dict = config.connectors.get(connector_name)
    if not c_dict:
        return None
    bound = c_dict.get("agent")
    if hasattr(bound, "unwrap"):
        bound = bound.unwrap()
    return str(bound or config.default_agent)


def _source_context(source_run_id: str) -> tuple[object, str, str, str]:
    """Return the DB-anchored source run, agent, connector name, and type."""
    from .config import get_global_config

    source_run = get_run(source_run_id)
    source_agent = get_execution_agent(source_run_id)
    if source_run is None or source_agent is None:
        raise DispatchError("KAGE_RUN_ID does not identify an agent-scoped run.")
    if source_run.status != "RUNNING" or not str(
        source_run.execution_kind or ""
    ).startswith("connector_"):
        raise DispatchError("Dispatch is available only from an active connector run.")

    metadata = load_run_metadata(source_run_id)
    connector_meta = metadata.get("connector")
    if not isinstance(connector_meta, dict):
        raise DispatchError("Dispatch is available only from a connector run.")
    connector_name = str(connector_meta.get("name") or "")
    connector_type = str(connector_meta.get("type") or "unknown")
    if not connector_name:
        raise DispatchError("The source run has no connector identity.")
    if source_run.task_name != f"connector:{connector_name}":
        raise DispatchError("The source connector identity does not match its run.")

    config = get_global_config()
    bound_agent = _connector_agent_name(config, connector_name)
    if bound_agent != source_agent:
        raise DispatchError(
            f"Connector '{connector_name}' is not bound to source agent "
            f"'{source_agent}'."
        )
    return source_run, source_agent, connector_name, connector_type


def start_dispatch(prompt: str, *, name: str = "one-off") -> tuple[str, int]:
    """Create a child run and launch its worker in a detached process."""
    from .connectors.realtime_manager import _kage_command

    source_run_id = os.environ.get(RUN_ID_ENV_VAR)
    if not source_run_id:
        raise DispatchError(
            "Dispatch requires KAGE_RUN_ID and can only be started from a connector run."
        )
    source_run, source_agent, connector_name, connector_type = _source_context(
        source_run_id
    )

    clean_prompt = prompt.strip()
    if not clean_prompt:
        raise DispatchError("Dispatch prompt must not be empty.")
    clean_name = " ".join(name.split()).strip() or "one-off"
    working_dir = source_run.working_dir or source_run.project_path
    from .config import get_global_config

    config = get_global_config()
    source_agent_config = get_agent(config, source_agent)
    if source_agent_config.name != source_agent:
        raise DispatchError(f"Agent '{source_agent}' is no longer configured.")

    child_run_id = start_execution(
        source_run.project_path,
        f"dispatch:{clean_name}",
        working_dir=working_dir,
        execution_kind="dispatch",
        provider_name=(source_agent_config.provider or config.default_ai_engine),
        agent_name=source_agent,
    )
    write_run_metadata(
        child_run_id,
        {
            "dispatch": {
                "parent_run_id": source_run_id,
                "name": clean_name,
                "request": clean_prompt,
            },
            "connector": {
                "name": connector_name,
                "type": connector_type,
            },
            "agent_name": source_agent,
        },
    )

    cmd = _kage_command() + ["_dispatch-worker", child_run_id]
    env = os.environ.copy()
    env[RUN_ID_ENV_VAR] = source_run_id
    env[AGENT_NAME_ENV_VAR] = source_agent
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=working_dir,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
            env=env,
        )
    except Exception as exc:
        error = f"Failed to start dispatch worker: {exc}"
        update_execution(
            child_run_id,
            "ERROR",
            "",
            error,
            output_summary=infer_output_summary("", error),
        )
        raise DispatchError(error) from exc

    return child_run_id, proc.pid


def _load_worker_context(child_run_id: str) -> tuple[object, str, str, str, str, str]:
    child_run = get_run(child_run_id)
    child_agent = get_execution_agent(child_run_id)
    metadata = load_run_metadata(child_run_id)
    dispatch_meta = metadata.get("dispatch")
    connector_meta = metadata.get("connector")
    if child_run is None or child_agent is None:
        raise DispatchError("Dispatch run does not exist or has no agent binding.")
    if child_run.execution_kind != "dispatch":
        raise DispatchError("Refusing to run a non-dispatch execution as a worker.")
    if not isinstance(dispatch_meta, dict) or not isinstance(connector_meta, dict):
        raise DispatchError("Dispatch metadata is incomplete.")

    parent_run_id = str(dispatch_meta.get("parent_run_id") or "")
    inherited_run_id = os.environ.get(RUN_ID_ENV_VAR)
    if not parent_run_id or inherited_run_id != parent_run_id:
        raise DispatchError("Dispatch worker parent-run authentication failed.")
    parent_agent = get_execution_agent(parent_run_id)
    if parent_agent != child_agent:
        raise DispatchError("Dispatch child agent does not match its parent run.")

    prompt = str(dispatch_meta.get("request") or "").strip()
    connector_name = str(connector_meta.get("name") or "")
    connector_type = str(connector_meta.get("type") or "unknown")
    if not prompt or not connector_name:
        raise DispatchError("Dispatch prompt or connector identity is missing.")
    parent_run = get_run(parent_run_id)
    if parent_run is None or parent_run.task_name != f"connector:{connector_name}":
        raise DispatchError("Dispatch connector does not match its parent run.")
    return (
        child_run,
        child_agent,
        parent_run_id,
        connector_name,
        connector_type,
        prompt,
    )


def run_dispatch_worker(child_run_id: str) -> None:
    """Execute a previously registered dispatch run and notify its source connector."""
    from .ai.chat import generate_logged_chat_reply
    from .config import get_global_config
    from .connectors.runner import get_connector

    authenticated = False
    try:
        (
            child_run,
            child_agent,
            parent_run_id,
            connector_name,
            connector_type,
            prompt,
        ) = _load_worker_context(child_run_id)
        authenticated = True
        set_execution_pid(child_run_id, os.getpid())
        config = get_global_config()
        if _connector_agent_name(config, connector_name) != child_agent:
            raise DispatchError("Connector binding changed across tenant boundaries.")
        agent = get_agent(config, child_agent)
        if agent.name != child_agent:
            raise DispatchError(f"Agent '{child_agent}' is no longer configured.")

        # From this point onward, all CLI calls made by the dispatched agent are
        # authorized against the immutable child execution, not its parent run.
        os.environ[RUN_ID_ENV_VAR] = child_run_id
        os.environ[AGENT_NAME_ENV_VAR] = child_agent
        worker_system_prompt = (
            f"{build_full_system_prompt(config, agent, project_dir=Path(child_run.project_path))}\n\n"
            "[Dispatch Worker Instructions]\n"
            "You are already running as a detached one-off dispatch. Perform the "
            "requested work directly. Do not call `kage dispatch` again for this "
            "same work. This worker is the only background boundary: do not leave "
            "sub-agents, shell commands, polling loops, or other background tasks "
            "running when you return. Wait for every required operation in this "
            "process using repeated foreground polls of at most 30 seconds each; "
            "do not delegate waiting to sub-agents or background tools. Save a "
            f"checkpoint at `.kage/tmp/dispatch-{child_run_id}.md` in the workspace "
            "before waiting: record operation IDs, "
            "output paths, completed side effects, and remaining steps, updating "
            "it as work advances. Include its path and pending operation IDs in "
            "your output so another provider turn can resume without duplicate "
            "jobs. For the built-in Antigravity command, each turn has a 15-minute "
            "print timeout: return CONTINUE with your checkpoint before 10 minutes "
            "elapse if remote work remains. Respect any shorter user-specified "
            f"deadline across all turns (this run started at {child_run.run_at}). "
            "If that deadline expires, return BLOCKED with the saved state and "
            "explain that the requested waiting budget was exhausted. Verify the "
            "requested result. Do not return an interim progress report as your "
            "completed final answer. CONTINUE is an internal checkpoint handoff "
            "when the turn budget requires another turn. Otherwise return only "
            "after the request is complete or a terminal blocker prevents "
            "completion. Do not call `kage connector send`; Kage "
            "delivers your final output automatically. End your final output with "
            "exactly one of these machine-readable lines: "
            "`[KAGE_DISPATCH_STATUS: COMPLETE]` only when every requested result "
            "is finished and no remote operation or follow-up remains; "
            "`[KAGE_DISPATCH_STATUS: CONTINUE]` when work is still running or "
            "pending; or `[KAGE_DISPATCH_STATUS: BLOCKED]` only for a terminal "
            "blocker that cannot be resolved in another turn. Kage will reject "
            "COMPLETE if your final answer still describes pending, missing, "
            "running, or follow-up work."
        )
        if connector_type == "telegram":
            from .connectors.telegram_ui import TELEGRAM_SYSTEM_PROMPT

            worker_system_prompt += (
                f"\n\n[Telegram System Prompt]\n{TELEGRAM_SYSTEM_PROMPT.strip()}"
            )
        turn_prompt = prompt
        result: dict = {}
        stdout = ""
        stderr = ""
        status = "ERROR"
        incomplete_error: str | None = None
        for turn in range(1, _MAX_DISPATCH_TURNS + 1):
            result = generate_logged_chat_reply(
                turn_prompt,
                system_prompt=worker_system_prompt,
                working_dir=child_run.working_dir or child_run.project_path,
                run_name=child_run.task_name,
                execution_kind="dispatch",
                metadata={
                    "dispatch": {
                        "parent_run_id": parent_run_id,
                        "request": prompt,
                    },
                    "connector": {
                        "name": connector_name,
                        "type": connector_type,
                    },
                    "agent_name": child_agent,
                },
                project_path=child_run.project_path,
                agent_name=child_agent,
                existing_run_id=child_run_id,
            )
            status = get_execution_status(child_run_id) or "ERROR"
            raw_stdout = str(result.get("stdout") or "").strip()
            stderr = str(result.get("stderr") or "").strip()
            declared_status, stdout = _parse_dispatch_status(raw_stdout)

            current = get_run(child_run_id)
            timed_out = status == "FAILED" and _antigravity_print_timeout(
                result, current.provider_name if current else None
            )
            if status != "SUCCESS" and not timed_out:
                break

            continuation_reason: str | None = None
            if timed_out:
                continuation_reason = (
                    "Antigravity print timeout interrupted a partial turn"
                )
            elif _abandoned_background_tasks(stderr):
                continuation_reason = (
                    "provider exited while owned background tasks were still running"
                )
            elif declared_status == "BLOCKED":
                incomplete_error = "Dispatch reported a terminal blocker."
                break
            elif declared_status == "CONTINUE":
                continuation_reason = "provider reported pending work"
            elif declared_status != "COMPLETE":
                continuation_reason = "provider omitted the required completion status"
            else:
                evidence = _find_incomplete_evidence(stdout)
                if evidence:
                    continuation_reason = (
                        "provider declared completion but described unresolved work: "
                        f"{evidence}"
                    )

            if continuation_reason is None:
                current = get_run(child_run_id)
                update_execution(
                    child_run_id,
                    "SUCCESS",
                    stdout,
                    stderr,
                    exit_code=result.get("returncode"),
                    output_summary=infer_output_summary(stdout, stderr),
                    stdout_bytes=len(stdout.encode("utf-8")),
                    stderr_bytes=len(stderr.encode("utf-8")),
                    last_output_at=current.last_output_at if current else None,
                )
                break

            _record_continuation(child_run_id, turn, continuation_reason)
            if turn >= _MAX_DISPATCH_TURNS:
                incomplete_error = (
                    "Dispatch remained incomplete after "
                    f"{_MAX_DISPATCH_TURNS} provider turns: {continuation_reason}."
                )
                break
            if not resume_execution(child_run_id, expected_status=status):
                status = get_execution_status(child_run_id) or "ERROR"
                break
            set_execution_pid(child_run_id, os.getpid())
            turn_prompt = _continuation_prompt(
                prompt,
                stdout,
                continuation_reason,
                turn + 1,
            )

        # Re-check the DB-anchored child identity and current connector binding
        # immediately before sending the result.
        assert_connector_command_allowed(config, connector_name)
        connector = get_connector(connector_name)
        if connector is None:
            raise DispatchError(f"Connector '{connector_name}' is unavailable.")
        status = get_execution_status(child_run_id) or "ERROR"
        if status in ("SUCCESS", "FAILED") and incomplete_error:
            merged_stderr = (
                f"{stderr}\n{incomplete_error}" if stderr else incomplete_error
            )
            update_execution(
                child_run_id,
                "ERROR",
                stdout,
                merged_stderr,
                exit_code=result.get("returncode"),
                output_summary=infer_output_summary(stdout, merged_stderr),
            )
            write_run_metadata(
                child_run_id,
                {"dispatch_error": incomplete_error},
                merge=True,
            )
            status = "ERROR"
            stderr = merged_stderr
        if status == "SUCCESS":
            message = stdout or f"Dispatch '{child_run.task_name}' completed."
        else:
            if incomplete_error:
                detail = incomplete_error
                if stdout:
                    detail += f"\n\nLast provider output:\n{stdout}"
            else:
                detail = stdout or stderr or "No error details were produced."
            message = (
                f"Dispatch '{child_run.task_name}' ended with {status}.\n\n{detail}"
            )
        delivery = connector.send_message(
            ConnectorMessage(
                text=message,
                attachments=list(result.get("attachments", [])),
                run_id=child_run_id,
            )
        )
        write_run_metadata(
            child_run_id,
            {"dispatch_delivery": delivery.to_metadata()},
            merge=True,
        )
    except Exception as exc:
        if not authenticated:
            raise
        error = str(exc)
        current = get_run(child_run_id)
        if current is not None and current.status != "STOPPED":
            stderr = current.stderr or ""
            if stderr:
                stderr += "\n"
            stderr += f"Dispatch worker error: {error}"
            update_execution(
                child_run_id,
                "ERROR",
                current.stdout or "",
                stderr,
                exit_code=current.exit_code,
                output_summary=infer_output_summary(current.stdout or "", stderr),
            )
        write_run_metadata(
            child_run_id,
            {"dispatch_error": error},
            merge=True,
        )
        raise
    finally:
        if authenticated:
            try:
                set_execution_pid(child_run_id, None)
            except sqlite3.Error:
                pass
