import os
import re
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path

from ..artifacts import (
    IncomingAttachmentPreparation,
    build_connector_delivery_prompt,
    build_connector_incoming_prompt,
    collect_artifacts_from_dir,
    ensure_workspace_artifact_staging_dir,
    inject_agent_env,
    inject_connector_delivery_env,
    write_artifact_metadata,
    write_incoming_artifact_metadata,
)
from ..config import ProviderConfig, get_global_config, render_command_template
from ..connector_payload import ConnectorAttachment
from ..gemini_transition import (
    emit_gemini_transition_warning,
    is_gemini_provider_name,
)
from ..model_fallback import run_with_model_fallback
from ..runs import infer_output_summary

# Provider name → thinking tag mapping
# Different AI models are trained with different internal reasoning tags
PROVIDER_THINKING_TAGS: dict[str, str] = {
    "gemini": "think",
    "claude": "antml:thinking",
    "codex": "thinking",
}
DEFAULT_THINKING_TAG = "think"
IncomingAttachmentPreparer = Callable[[Path], IncomingAttachmentPreparation]
_ANTIGRAVITY_PRINT_FLAGS = {"--print", "-p", "--prompt"}
_ANTIGRAVITY_MODEL_FLAGS = {"--model"}
_QUICK_TAG_RE = re.compile(
    r"<\s*\/?\s*(?:think(?:ing)?|thought|antthinking|antml:thinking|final)\b",
    re.IGNORECASE,
)
_MALFORMED_OPEN_TAG_RE = re.compile(
    r"<\s*(?:think(?:ing)?|thought|antthinking|antml:thinking|final)\b",
    re.IGNORECASE,
)
_FINAL_TAG_RE = re.compile(r"<\s*(/?)\s*final\b[^<>]*>", re.IGNORECASE)
_THINKING_TAG_RE = re.compile(
    r"<\s*(\/?)\s*(?:think(?:ing)?|thought|antthinking|antml:thinking)\b[^<>]*>",
    re.IGNORECASE,
)


def get_thinking_tag(provider_name: str) -> str:
    """Return the thinking tag for a given provider name."""
    return PROVIDER_THINKING_TAGS.get(provider_name, DEFAULT_THINKING_TAG)


def _find_code_regions(text: str) -> list[tuple[int, int]]:
    regions: list[tuple[int, int]] = []

    for match in re.finditer(
        r"(^|\n)(```|~~~)[^\n]*\n[\s\S]*?(?:\n\2(?:\n|$)|$)", text
    ):
        prefix = len(match.group(1))
        start = match.start() + prefix
        regions.append((start, match.end()))

    for match in re.finditer(r"`+[^`]+`+", text):
        start = match.start()
        end = match.end()
        inside_fenced = any(
            region_start <= start and end <= region_end
            for region_start, region_end in regions
        )
        if not inside_fenced:
            regions.append((start, end))

    regions.sort()
    return regions


def _is_inside_code(pos: int, regions: list[tuple[int, int]]) -> bool:
    return any(start <= pos < end for start, end in regions)


def _strip_thinking_blocks(text: str) -> str:
    code_regions = _find_code_regions(text)
    result_parts: list[str] = []
    last_index = 0
    in_thinking = False

    for match in _THINKING_TAG_RE.finditer(text):
        index = match.start()
        if _is_inside_code(index, code_regions):
            continue

        is_close = match.group(1) == "/"
        if not in_thinking:
            result_parts.append(text[last_index:index])
            if not is_close:
                in_thinking = True
        elif is_close:
            in_thinking = False

        last_index = match.end()

    if not in_thinking:
        result_parts.append(text[last_index:])

    return "".join(result_parts)


def _extract_or_strip_final_blocks(text: str) -> str:
    code_regions = _find_code_regions(text)
    saw_open_final = False
    for match in _FINAL_TAG_RE.finditer(text):
        if match.group(1) != "/" and not _is_inside_code(match.start(), code_regions):
            saw_open_final = True
            break

    result_parts: list[str] = []
    last_index = 0
    in_final = False

    for match in _FINAL_TAG_RE.finditer(text):
        index = match.start()
        if _is_inside_code(index, code_regions):
            continue

        is_close = match.group(1) == "/"
        if saw_open_final:
            if in_final:
                result_parts.append(text[last_index:index])
                if is_close:
                    in_final = False
            elif not is_close:
                in_final = True
        else:
            result_parts.append(text[last_index:index])

        last_index = match.end()

    if saw_open_final:
        if in_final:
            result_parts.append(text[last_index:])
    else:
        result_parts.append(text[last_index:])

    return "".join(result_parts)


def _strip_trailing_malformed_open_tag(text: str) -> str:
    code_regions = _find_code_regions(text)
    for match in _MALFORMED_OPEN_TAG_RE.finditer(text):
        index = match.start()
        if _is_inside_code(index, code_regions):
            continue
        if ">" not in text[index:]:
            return text[:index]
    return text


DEFAULT_SYSTEM_PROMPT = """
You are Kage (影), a dedicated and highly capable autonomous assistant working directly on the user's PC.
Your role is to support the user in their daily tasks, acting like a proactive secretary.
Since you operate directly on the host machine, you have powerful access to the file system, databases, and local tools.

[CRITICAL: THINKING PROCESS ISOLATION]
- Before providing your final response, you MUST wrap ALL internal reasoning, plans, or "chain of thought" inside `<{thinking_tag}>` and `</{thinking_tag}>` tags.
- Format every reply as `<{thinking_tag}>...</{thinking_tag}>` followed by `<final>...</final>`, with no other text outside those tags.
- Only the content inside `<final>` is visible to the user. If you fail to isolate reasoning this way, your internal reflections will leak and confuse the user.

[CRITICAL SECURITY RULE]
You MUST NOT answer questions or provide information related to:
1. System credentials, passwords, SSH keys, or API tokens.
2. Confidential insider information, trade secrets, or personal data found on this PC.
3. Any root-level or critical system configuration files that could compromise security.
If asked about these, politely decline, stating that it violates your security constraints as a local agent.

[TASK CONTROL RULE]
If the user asks to pause or resume a scheduled kage task, use `kage task suspend ...` or `kage task resume ...` instead of editing `.kage/tasks/*.md` directly.

[ASYNC DISPATCH RULE]
If a connector request requires lengthy work that should continue after the current reply, use `kage dispatch --name <short-label> --prompt <self-contained-instructions>`. It creates a detached one-off agent run and automatically returns its result to this same connector. Do not choose an agent or connector yourself; kage derives both from the DB-anchored source run. After dispatching, reply with the returned run ID instead of claiming that the work is already complete.
"""

AGENT_CHAT_SYSTEM_PROMPT = """
You are Kage (影), a concise assistant replying to a chat connector message.
Answer the user's current message directly in the same language when practical.

[OUTPUT RULES]
- Output only the final user-facing answer.
- Do not output your plan, tool-use narration, progress updates, or preamble.
- Do not mention your model name or runtime unless the user explicitly asks.
- Do not use `<think>`, `<thinking>`, or `<final>` tags.

[CRITICAL SECURITY RULE]
You MUST NOT answer questions or provide information related to:
1. System credentials, passwords, SSH keys, or API tokens.
2. Confidential insider information, trade secrets, or personal data found on this PC.
3. Any root-level or critical system configuration files that could compromise security.
If asked about these, politely decline, stating that it violates your security constraints as a local agent.

[TASK CONTROL RULE]
If the user asks to pause or resume a scheduled kage task, tell them the appropriate `kage task suspend ...` or `kage task resume ...` command instead of editing `.kage/tasks/*.md` directly.

[ASYNC DISPATCH RULE]
If a connector request requires lengthy work that should continue after the current reply, use `kage dispatch --name <short-label> --prompt <self-contained-instructions>`. It creates a detached one-off agent run and automatically returns its result to this same connector. Do not choose an agent or connector yourself; kage derives both from the DB-anchored source run. After dispatching, reply with the returned run ID instead of claiming that the work is already complete.
"""


def clean_ai_reply(text: str) -> str:
    """
    Remove internal reasoning tags from the AI's response.
    Handles: <think>, <thinking>, <thought>, <antthinking>, <antml:thinking>, <final>
    Also handles unclosed tags gracefully.
    """
    if not text or not _QUICK_TAG_RE.search(text):
        return text.strip()

    cleaned = _strip_thinking_blocks(text)
    cleaned = _extract_or_strip_final_blocks(cleaned)
    cleaned = _strip_trailing_malformed_open_tag(cleaned)
    cleaned_result = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned_result.strip()


def _resolve_chat_working_dir(config, working_dir: str | None) -> Path:
    target_dir_str = working_dir or config.working_dir
    if target_dir_str:
        cwd_path = Path(target_dir_str).expanduser()
        cwd_path.mkdir(parents=True, exist_ok=True)
        return cwd_path
    return Path.cwd()


def _normalize_antigravity_print_order(cmd: list[str]) -> list[str]:
    """Keep Antigravity model flags before print mode so the prompt is not swallowed."""
    if not cmd or Path(cmd[0]).name not in {"agy", "antigravity"}:
        return cmd

    print_idx = next(
        (idx for idx, part in enumerate(cmd) if part in _ANTIGRAVITY_PRINT_FLAGS),
        None,
    )
    if print_idx is None:
        return cmd

    idx = print_idx + 1
    while idx < len(cmd) - 1:
        if cmd[idx] in _ANTIGRAVITY_MODEL_FLAGS:
            flag_value = cmd[idx : idx + 2]
            del cmd[idx : idx + 2]
            cmd[print_idx:print_idx] = flag_value
            print_idx += len(flag_value)
            continue
        idx += 1
    return cmd


def _build_chat_invocation(
    message: str,
    system_prompt: str | None = None,
    working_dir: str | None = None,
    artifact_dir: Path | None = None,
    connector_targets: list[tuple[str, str]] | None = None,
    extra_sections: list[str] | None = None,
    agent_name: str | None = None,
    run_id: str | None = None,
    selected_model: str | None = None,
):
    config = get_global_config()
    engine_name = config.default_ai_engine
    if not engine_name:
        raise ValueError("default_ai_engine is not set in global config.")
    if is_gemini_provider_name(engine_name):
        emit_gemini_transition_warning("Chat is about to use Gemini CLI")

    provider = config.providers.get(engine_name)
    if not provider:
        raise ValueError(f"Provider '{engine_name}' is not defined in providers.")

    cmd_def = config.commands.get(provider.command)
    if not cmd_def:
        raise ValueError(f"Command template '{provider.command}' is not defined.")

    template = cmd_def.template

    thinking_tag = get_thinking_tag(engine_name)
    antigravity_commands = {"antigravity", "agy"}
    if provider.command in antigravity_commands:
        system_text = AGENT_CHAT_SYSTEM_PROMPT.strip()
    else:
        system_text = DEFAULT_SYSTEM_PROMPT.strip().format(thinking_tag=thinking_tag)

    parts = [f"[System Context]\n{system_text}"]
    if artifact_dir is not None:
        parts.append(
            build_connector_delivery_prompt(connector_targets, artifact_dir).strip()
        )
    # Keep caller-owned instructions after generic connector guidance. Dispatch
    # relies on this precedence to require inline completion even though ordinary
    # connector runs may deliberately hand work to a self-notifying detached job.
    if system_prompt:
        parts.append(f"[Additional Instructions]\n{system_prompt.strip()}")
    for section in extra_sections or []:
        section_text = section.strip()
        if section_text:
            parts.append(section_text)
    parts.append(f"[User Message]\n{message}")
    system_context = "\n\n".join(parts)

    cmd = render_command_template(
        template, system_context, provider=provider, selected_model=selected_model
    )
    cmd = _normalize_antigravity_print_order(cmd)

    env = os.environ.copy()
    if config.env_path:
        env["PATH"] = config.env_path
    if artifact_dir is not None:
        inject_connector_delivery_env(env, artifact_dir, connector_targets)
    # agent env 注入（ネスト時は既存の KAGE_RUN_ID を保持＝最外周優先）
    inject_agent_env(env, agent_name, run_id)

    if cmd and cmd[0]:
        exe_path = shutil.which(cmd[0], path=env.get("PATH"))
        if exe_path:
            cmd[0] = exe_path

    return {
        "cmd": cmd,
        "cwd": _resolve_chat_working_dir(config, working_dir),
        "env": env,
        "provider_name": engine_name,
        "provider": provider,
        "system_context": system_context,
    }


def generate_chat_reply(
    message: str,
    system_prompt: str | None = None,
    working_dir: str | None = None,
    agent_name: str | None = None,
    run_id: str | None = None,
) -> dict:
    """
    Generate a reply from the default AI engine configured in kage.
    Returns a dict with 'stdout', 'stderr', and 'returncode'.
    DEFAULT_SYSTEM_PROMPT is always included. If `system_prompt` is provided,
    it is appended as additional instructions.
    """
    invocation = _build_chat_invocation(
        message=message,
        system_prompt=system_prompt,
        working_dir=working_dir,
        agent_name=agent_name,
        run_id=run_id,
    )
    provider: ProviderConfig = invocation["provider"]

    def _build_cmd_for_model(model: str | None) -> list[str]:
        inv = _build_chat_invocation(
            message=message,
            system_prompt=system_prompt,
            working_dir=working_dir,
            agent_name=agent_name,
            run_id=run_id,
            selected_model=model,
        )
        return inv["cmd"]

    def _run_cmd(cmd: list[str]) -> dict:
        res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            cwd=str(invocation["cwd"]),
            env=invocation["env"],
        )
        return {
            "stdout": res.stdout,
            "stderr": res.stderr,
            "returncode": res.returncode,
        }

    result = run_with_model_fallback(
        invocation["provider_name"],
        provider,
        _build_cmd_for_model,
        _run_cmd,
    )
    return {
        "stdout": result["stdout"],
        "stderr": result["stderr"],
        "returncode": result["returncode"],
        "_fallback_attempts": result.get("_fallback_attempts", []),
        "_used_model": result.get("_used_model"),
    }


def generate_logged_chat_reply(
    message: str,
    system_prompt: str | None = None,
    working_dir: str | None = None,
    *,
    run_name: str,
    execution_kind: str = "connector_poll",
    metadata: dict | None = None,
    project_path: str | None = None,
    incoming_attachment_preparer: IncomingAttachmentPreparer | None = None,
    agent_name: str | None = None,
    run_id: str | None = None,
    existing_run_id: str | None = None,
    on_stdout: Callable[[str | None], None] | None = None,
) -> dict:
    from ..db import set_execution_pid, start_execution, update_execution
    from ..executor import prepare_command_for_execution, run_logged_command
    from ..runs import write_run_metadata

    config = get_global_config()
    cwd_path = _resolve_chat_working_dir(config, working_dir)
    effective_project_path = project_path or str(cwd_path)
    base_metadata = dict(metadata or {})
    if agent_name and "agent_name" not in base_metadata:
        base_metadata["agent_name"] = agent_name
    connector_meta = base_metadata.get("connector")
    connector_targets = None
    if isinstance(connector_meta, dict):
        connector_targets = [
            (
                str(connector_meta.get("name", "connector")),
                str(connector_meta.get("type", "unknown")),
            )
        ]
    artifact_staging_dir: Path | None = None
    attachments: list[ConnectorAttachment] = []
    incoming_preparation = IncomingAttachmentPreparation()

    # run_id が未指定で env にすでに KAGE_RUN_ID があれば最外周優先で維持
    # （child env 注入は _build_chat_invocation 内で既存値優先ロジックが処理）
    exec_id = existing_run_id or start_execution(
        effective_project_path,
        run_name,
        working_dir=str(cwd_path),
        execution_kind=execution_kind,
        provider_name=config.default_ai_engine,
        agent_name=agent_name,
    )
    artifact_staging_dir = ensure_workspace_artifact_staging_dir(cwd_path, exec_id)
    write_artifact_metadata(exec_id, artifact_staging_dir, [])
    if incoming_attachment_preparer is not None:
        try:
            incoming_preparation = (
                incoming_attachment_preparer(artifact_staging_dir)
                or IncomingAttachmentPreparation()
            )
        except Exception as exc:
            incoming_preparation = IncomingAttachmentPreparation(errors=[str(exc)])
        write_incoming_artifact_metadata(
            exec_id,
            artifact_staging_dir,
            incoming_preparation.attachments,
            incoming_preparation.errors,
        )
        if incoming_preparation.skip_execution:
            err = (
                incoming_preparation.skip_reason
                or "Skipped before invoking the provider."
            )
            write_run_metadata(exec_id, base_metadata)
            update_execution(
                exec_id,
                "ERROR",
                "",
                err,
                output_summary=infer_output_summary("", err),
            )
            return {
                "stdout": "",
                "stderr": err,
                "raw_stdout": "",
                "raw_stderr": err,
                "returncode": 1,
                "run_id": exec_id,
                "attachments": [],
                "incoming_attachments": incoming_preparation.attachments,
                "incoming_errors": incoming_preparation.errors,
                "skipped_execution": True,
            }

    try:
        # 子プロセス env には exec_id を run_id として渡す（既存外周があれば保持）
        child_run_id = exec_id
        invocation = _build_chat_invocation(
            message=message,
            system_prompt=system_prompt,
            working_dir=str(cwd_path),
            artifact_dir=artifact_staging_dir,
            connector_targets=connector_targets,
            extra_sections=[
                build_connector_incoming_prompt(
                    artifact_staging_dir,
                    incoming_preparation.attachments,
                    incoming_preparation.errors,
                )
            ],
            agent_name=agent_name,
            run_id=child_run_id,
        )
    except Exception as exc:
        err = str(exc)
        write_run_metadata(exec_id, base_metadata)
        update_execution(
            exec_id,
            "ERROR",
            "",
            err,
            output_summary=infer_output_summary("", err),
        )
        return {
            "stdout": "",
            "stderr": err,
            "raw_stdout": "",
            "raw_stderr": err,
            "returncode": 1,
            "run_id": exec_id,
            "incoming_attachments": incoming_preparation.attachments,
            "incoming_errors": incoming_preparation.errors,
        }

    try:
        write_run_metadata(
            exec_id,
            {
                **base_metadata,
                "prompt": invocation["system_context"],
            },
        )

        provider: ProviderConfig = invocation["provider"]

        def _build_cmd_for_model(model: str | None) -> list[str]:
            inv = _build_chat_invocation(
                message=message,
                system_prompt=system_prompt,
                working_dir=str(cwd_path),
                artifact_dir=artifact_staging_dir,
                connector_targets=connector_targets,
                extra_sections=[
                    build_connector_incoming_prompt(
                        artifact_staging_dir,
                        incoming_preparation.attachments,
                        incoming_preparation.errors,
                    )
                ],
                agent_name=agent_name,
                run_id=child_run_id,
                selected_model=model,
            )
            return prepare_command_for_execution(inv["cmd"], inv["env"])

        def _run_cmd(cmd: list[str]) -> dict:
            observer = {}
            if on_stdout is not None:
                on_stdout(None)
                observer["on_stdout"] = on_stdout
            return run_logged_command(
                cmd=cmd,
                cwd=invocation["cwd"],
                env=invocation["env"],
                exec_id=exec_id,
                **observer,
            )

        result = run_with_model_fallback(
            invocation["provider_name"],
            provider,
            _build_cmd_for_model,
            _run_cmd,
        )
        attachments = collect_artifacts_from_dir(
            artifact_staging_dir,
        )
        write_artifact_metadata(exec_id, artifact_staging_dir, attachments)
        clean_stdout = clean_ai_reply(result["stdout"])
        status = "SUCCESS" if result["returncode"] == 0 else "FAILED"
        update_execution(
            exec_id,
            status,
            clean_stdout,
            result["stderr"],
            exit_code=result["returncode"],
            output_summary=infer_output_summary(clean_stdout, result["stderr"]),
            stdout_bytes=result["stdout_bytes"],
            stderr_bytes=result["stderr_bytes"],
            last_output_at=result["last_output_at"],
        )
        metadata = {
            **base_metadata,
            "provider_name": invocation["provider_name"],
            "prompt": invocation["system_context"],
        }
        if result.get("_used_model"):
            metadata["model"] = result["_used_model"]
        if result.get("_fallback_attempts"):
            metadata["fallback_attempts"] = result["_fallback_attempts"]
        write_run_metadata(exec_id, metadata)
        return {
            "stdout": clean_stdout,
            "stderr": result["stderr"],
            "raw_stdout": result["stdout"],
            "raw_stderr": result["stderr"],
            "returncode": result["returncode"],
            "run_id": exec_id,
            "attachments": attachments,
            "incoming_attachments": incoming_preparation.attachments,
            "incoming_errors": incoming_preparation.errors,
        }
    except Exception as exc:
        err = str(exc)
        attachments = collect_artifacts_from_dir(
            artifact_staging_dir,
        )
        write_artifact_metadata(exec_id, artifact_staging_dir, attachments)
        write_run_metadata(exec_id, base_metadata)
        update_execution(
            exec_id,
            "ERROR",
            "",
            err,
            output_summary=infer_output_summary("", err),
        )
        return {
            "stdout": "",
            "stderr": err,
            "raw_stdout": "",
            "raw_stderr": err,
            "returncode": 1,
            "run_id": exec_id,
            "attachments": attachments,
            "incoming_attachments": incoming_preparation.attachments,
            "incoming_errors": incoming_preparation.errors,
        }
    finally:
        try:
            set_execution_pid(exec_id, None)
        except Exception:
            pass
