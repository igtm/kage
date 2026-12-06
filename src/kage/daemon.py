import hashlib
import plistlib
import shlex
import subprocess
import shutil
import typer
import sys
import os
from pathlib import Path
from contextlib import contextmanager


def get_platform():
    return sys.platform


def get_kage_path():
    return shutil.which("kage") or "kage"


def _read_linux_crontab() -> str:
    try:
        return subprocess.check_output(
            ["crontab", "-l"],
            text=True,
            stderr=subprocess.PIPE,
            env={**os.environ, "LC_ALL": "C"},
        )
    except subprocess.CalledProcessError as exc:
        if exc.returncode == 1 and (exc.stderr or "").startswith("no crontab for "):
            return ""
        raise OSError(exc.stderr or "Could not read the user crontab.") from exc


def _write_linux_crontab(content: str) -> bool:
    proc = subprocess.Popen(["crontab", "-"], stdin=subprocess.PIPE, text=True)
    proc.communicate(content)
    return proc.returncode == 0


@contextmanager
def _registration_lock():
    import fcntl

    from .config import KAGE_GLOBAL_DIR

    KAGE_GLOBAL_DIR.mkdir(parents=True, exist_ok=True)
    with (KAGE_GLOBAL_DIR / "cron.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def _linux_update(project: Path, action: str, command: list[str] | None = None) -> None:
    marker = f"# kage-project:{_project_key(project)}"
    with _registration_lock():
        lines = _read_linux_crontab().splitlines()
        entries = [line for line in lines if line.endswith(f" {marker}")]
        if action == "status":
            state = "not installed"
            if entries:
                state = "stopped" if entries[0].startswith("# ") else "scheduled"
            typer.echo(f"{project}: {state}")
            return
        lines = [line for line in lines if not line.endswith(f" {marker}")]
        if command is not None:
            # cron treats % specially even within shell quotes.
            shell_command = shlex.join(command).replace("%", r"\%")
            lines.append(f"* * * * * {shell_command} {marker}")
        elif action != "remove":
            if not entries:
                raise typer.BadParameter(
                    "Project is not installed. Run kage cron install <dir>."
                )
            entry = entries[0].removeprefix("# ")
            lines.append(f"# {entry}" if action == "stop" else entry)
        if (entries or command is not None) and not _write_linux_crontab(
            "".join(f"{line}\n" for line in lines)
        ):
            raise typer.BadParameter("Could not update the user's crontab.")


def _project_key(project: Path) -> str:
    return hashlib.sha256(os.fsencode(project)).hexdigest()[:24]


def _macos_update(project: Path, action: str, command: list[str] | None = None) -> None:
    label = f"com.kage.scheduler.{_project_key(project)}"
    path = Path.home() / "Library" / "LaunchAgents" / f"{label}.plist"
    domain = f"gui/{os.getuid()}"
    service = f"{domain}/{label}"
    with _registration_lock():
        if action == "status":
            if not path.exists():
                typer.echo(f"{project}: not installed")
                return
            loaded = (
                subprocess.run(
                    ["launchctl", "print", service], capture_output=True
                ).returncode
                == 0
            )
            typer.echo(f"{project}: {'scheduled' if loaded else 'stopped'}")
            return
        if not path.exists() and command is None:
            if action == "remove":
                return
            raise typer.BadParameter(
                "Project is not installed. Run kage cron install <dir>."
            )
        subprocess.run(["launchctl", "bootout", service], capture_output=True)
        if action == "remove":
            path.unlink(missing_ok=True)
            return
        if action == "stop":
            return
        if command is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("wb") as stream:
                plistlib.dump(
                    {
                        "Label": label,
                        "ProgramArguments": command,
                        "StartInterval": 60,
                        "WorkingDirectory": str(project),
                        "EnvironmentVariables": {
                            "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
                        },
                    },
                    stream,
                )
        subprocess.run(["launchctl", "enable", service], capture_output=True)
        if subprocess.run(["launchctl", "bootstrap", domain, str(path)]).returncode:
            raise typer.BadParameter(f"Could not load {path}.")


def _update(project: Path, action: str, command: list[str] | None = None) -> None:
    if any(char in str(project) for char in "\r\n"):
        raise typer.BadParameter("Project directory cannot contain line breaks.")
    platform = get_platform()
    try:
        if platform.startswith("linux"):
            _linux_update(project, action, command)
        elif platform == "darwin":
            _macos_update(project, action, command)
        else:
            raise typer.BadParameter(f"Unsupported scheduler platform: {platform}")
    except OSError as exc:
        raise typer.BadParameter(
            f"Could not access the system scheduler: {exc}"
        ) from exc


def install(project: Path, *, container: bool = False) -> None:
    if container:
        from .container import ContainerError, backend_problem, load_container_config

        if problem := backend_problem():
            raise typer.BadParameter(problem)
        try:
            load_container_config(project)
        except ContainerError as exc:
            raise typer.BadParameter(str(exc)) from exc
    command = [
        get_kage_path(),
        "cron",
        "run-in-container" if container else "run",
        str(project),
    ]
    if any("\r" in word or "\n" in word for word in command):
        raise typer.BadParameter("Scheduler arguments cannot contain line breaks.")
    # A custom per-line PATH preserves the user's providers without changing
    # the environment of other crontab entries.
    if get_platform().startswith("linux"):
        path = os.defpath + ":/usr/local/bin:" + str(Path.home() / ".local" / "bin")
        command = ["/usr/bin/env", f"PATH={path}", *command]
    _update(project, "install", command)


def remove(project: Path) -> None:
    _update(project, "remove")


def start(project: Path) -> None:
    _update(project, "start")


def stop(project: Path) -> None:
    _update(project, "stop")


def restart(project: Path) -> None:
    _update(project, "start")


def status(project: Path) -> None:
    _update(project, "status")
