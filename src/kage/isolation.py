"""Run one kage instance per dedicated Linux account in rootless Podman."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import tomllib
from contextlib import contextmanager
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

PROFILE_DIR = Path("/etc/kage/isolation")
PODMAN = Path("/usr/bin/podman")
CGROUP_CONTROLLERS = Path("/sys/fs/cgroup/cgroup.controllers")
CONTAINER = "kage-isolated"
CONTAINER_HOME = "/home/kage"
CONTAINER_WORKSPACE = "/workspace"
PROFILE_LABEL = "io.kage.isolation.profile"
# Changing the isolation policy requires replacing the existing container.
POLICY_VERSION = 1


class IsolationError(RuntimeError):
    pass


class Profile(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    user: str = Field(pattern=r"^[a-z_][a-z0-9_-]{0,31}$")
    image: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9./_:@-]{0,254}$")
    network: Literal["none", "outbound"] = "none"
    memory_mb: int = Field(default=1024, ge=128)
    cpus: int = Field(default=1, ge=1)
    pids_limit: int = Field(default=128, ge=32)
    workspace: str | None = None


def backend_problem() -> str | None:
    if sys.platform != "linux":
        return "Agent isolation requires Linux."
    if not os.access(PODMAN, os.X_OK):
        return f"Install rootless Podman at {PODMAN}."
    return None


def _load_profile(name: str) -> Profile:
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", name):
        raise IsolationError("Invalid isolation profile name.")
    path = PROFILE_DIR / f"{name}.toml"
    try:
        for entry in (path, *path.parents):
            info = entry.lstat()
            expected = stat.S_ISREG if entry == path else stat.S_ISDIR
            if not expected(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
                raise IsolationError(
                    "Isolation profiles require a root-owned, protected path."
                )
        with path.open("rb") as file:
            return Profile.model_validate(tomllib.load(file))
    except FileNotFoundError as exc:
        raise IsolationError(f"Isolation profile not found: {path}") from exc
    except (OSError, ValueError) as exc:
        raise IsolationError(f"Could not load isolation profile {path}.") from exc


def _private_directory(path: Path, uid: int) -> None:
    try:
        info = path.lstat()
    except OSError as exc:
        raise IsolationError(
            f"Required private directory is unavailable: {path}"
        ) from exc
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != uid or info.st_mode & 0o077:
        raise IsolationError(
            f"{path} must be a private directory owned by the dedicated user."
        )


def _workspace_directory(source: str, data: Path) -> os.stat_result:
    path = Path(source)
    if not path.is_absolute() or any(char in source for char in ":,\r\n\0"):
        raise IsolationError("Workspace must be an absolute host directory path.")
    try:
        canonical = path.resolve(strict=True)
        info = path.stat()
    except (OSError, RuntimeError) as exc:
        raise IsolationError(f"Workspace is unavailable: {path}") from exc
    if canonical != path:
        raise IsolationError("Workspace must be a canonical path without symlinks.")
    if data.resolve().is_relative_to(path):
        raise IsolationError("Workspace cannot contain the agent data directory.")
    if not stat.S_ISDIR(info.st_mode) or not os.access(
        path, os.R_OK | os.W_OK | os.X_OK
    ):
        raise IsolationError(
            f"Workspace must be a directory accessible and writable by the dedicated user: {path}"
        )
    return info


class IsolatedAgent:
    def __init__(self, name: str):
        if problem := backend_problem():
            raise IsolationError(problem)
        import pwd

        self.uid = os.getuid()
        if not self.uid or self.uid != os.geteuid():
            raise IsolationError("Run isolation as the dedicated non-root Linux user.")
        try:
            account = pwd.getpwuid(self.uid)
        except KeyError as exc:
            raise IsolationError(
                "The dedicated Linux user must have a passwd entry."
            ) from exc
        self.profile = _load_profile(name)
        if self.profile.user != account.pw_name:
            raise IsolationError(
                "This isolation profile belongs to another Linux user."
            )
        self.home = Path(account.pw_dir)
        self.data = self.home / "kage-data"
        _private_directory(self.home, self.uid)
        _private_directory(self.data, self.uid)
        if any(char in str(self.data) for char in ":,\n"):
            raise IsolationError(
                "The agent data path cannot contain a colon, comma or newline."
            )
        self.gid = account.pw_gid
        self.env = {
            "HOME": str(self.home),
            "PATH": "/usr/bin:/bin",
            "USER": account.pw_name,
            "CONTAINERS_CONF": "/dev/null",
        }
        runtime_dir = Path(f"/run/user/{self.uid}")
        _private_directory(runtime_dir, self.uid)
        self.env["XDG_RUNTIME_DIR"] = str(runtime_dir)
        self.env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={runtime_dir}/bus"
        policy = f"{POLICY_VERSION}:{name}:{self.data}:{self.profile.model_dump_json(exclude_none=True)}"
        if self.profile.workspace is not None:
            info = _workspace_directory(self.profile.workspace, self.data)
            policy += f":{info.st_dev}:{info.st_ino}"
        self.identity = hashlib.sha256(policy.encode()).hexdigest()
        try:
            info = json.loads(
                self._podman("info", "--format", "json", capture=True).stdout
            )
            host = info["host"]
            security = host["security"]
            valid = (
                security["rootless"] is True
                and host["cgroupVersion"] == "v2"
                and host["cgroupManager"] == "systemd"
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise IsolationError(
                "Could not verify Podman's rootless and cgroup configuration."
            ) from exc
        if not valid:
            raise IsolationError(
                "Rootless Podman with systemd and cgroup v2 is required."
            )

    def _podman(self, *args: str, capture: bool = False, check: bool = True):
        try:
            result = subprocess.run(
                [
                    str(PODMAN),
                    "--remote=false",
                    "--cgroup-manager=systemd",
                    "--default-mounts-file=/dev/null",
                    *args,
                ],
                env=self.env,
                cwd=self.home,
                text=True,
                capture_output=capture,
                check=False,
                timeout=30 if capture else None,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise IsolationError("Could not invoke rootless Podman.") from exc
        if check and result.returncode:
            error = f"Rootless Podman {args[0]} failed (exit {result.returncode})."
            if result.stderr:
                error += (
                    f" {result.stderr.strip().splitlines()[-1]}"
                    if result.stderr.strip()
                    else ""
                )
            raise IsolationError(error)
        return result

    @contextmanager
    def _lock(self):
        import fcntl

        try:
            fd = os.open(
                self.home / ".kage-isolation.lock",
                os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC,
                0o600,
            )
        except OSError as exc:
            raise IsolationError(
                "Could not acquire the isolation lifecycle lock."
            ) from exc
        with os.fdopen(fd, "rb") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            yield

    def _container(self) -> tuple[str, bool] | None:
        exists = self._podman(
            "container", "exists", CONTAINER, capture=True, check=False
        )
        if exists.returncode == 1:
            return None
        if exists.returncode:
            raise IsolationError("Could not inspect the isolation container.")
        template = f'{{{{.Id}}}} {{{{.State.Running}}}} {{{{index .Config.Labels "{PROFILE_LABEL}"}}}}'
        result = self._podman(
            "container", "inspect", "--format", template, CONTAINER, capture=True
        )
        parts = result.stdout.split()
        if len(parts) != 3 or parts[2] != self.identity:
            raise IsolationError(
                "Existing container does not match this isolation profile. Review and remove it as the dedicated user before restarting."
            )
        container_id, running, _ = parts
        if not re.fullmatch(r"[0-9a-f]{64}", container_id) or running not in {
            "true",
            "false",
        }:
            raise IsolationError("Unexpected isolation container state.")
        return container_id, running == "true"

    def _run_args(self) -> list[str]:
        network = (
            "slirp4netns:allow_host_loopback=false"
            if self.profile.network == "outbound"
            else "none"
        )
        workspace_mount = []
        if self.profile.workspace is not None:
            workspace_mount = [
                "--volume",
                f"{self.profile.workspace}:{CONTAINER_WORKSPACE}:rw,nosuid,nodev,bind,rprivate",
            ]
        return [
            "run",
            "--detach",
            "--name",
            CONTAINER,
            "--label",
            f"{PROFILE_LABEL}={self.identity}",
            "--pull=never",
            "--init",
            "--image-volume=ignore",
            "--no-healthcheck",
            "--http-proxy=false",
            "--read-only",
            "--ipc=private",
            "--pid=private",
            "--userns=keep-id",
            "--user",
            f"{self.uid}:{self.gid}",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            f"--network={network}",
            "--pids-limit",
            str(self.profile.pids_limit),
            "--memory",
            f"{self.profile.memory_mb}m",
            "--cpus",
            str(self.profile.cpus),
            "--tmpfs",
            "/tmp:rw,nosuid,nodev,size=128m",
            "--volume",
            f"{self.data}:{CONTAINER_HOME}:rw,nosuid,nodev,bind",
            *workspace_mount,
            "--env",
            f"HOME={CONTAINER_HOME}",
            "--env",
            f"PATH={CONTAINER_HOME}/.local/bin:/usr/local/bin:/usr/bin:/bin",
            "--workdir",
            CONTAINER_HOME,
            "--entrypoint",
            "/usr/bin/sleep",
            self.profile.image,
            "infinity",
        ]

    def start(self) -> str:
        try:
            enabled = set(CGROUP_CONTROLLERS.read_text().split())
        except OSError as exc:
            raise IsolationError(
                "Could not verify the Linux cgroup controllers."
            ) from exc
        missing = {"cpu", "memory", "pids"} - enabled
        if missing:
            raise IsolationError(
                f"Linux cgroup controllers are unavailable: {', '.join(sorted(missing))}."
            )
        with self._lock():
            container = self._container()
            if container is None:
                self._podman(*self._run_args(), capture=True)
                container = self._container()
                if container is None or not container[1]:
                    raise IsolationError("Isolation container did not stay running.")
            elif not container[1]:
                self._podman("start", container[0], capture=True)
            return container[0]

    def status(self) -> str:
        with self._lock():
            container = self._container()
        return (
            "absent" if container is None else "running" if container[1] else "stopped"
        )

    def stop(self) -> None:
        with self._lock():
            container = self._container()
            if container is not None and container[1]:
                self._podman("stop", container[0], capture=True)

    def run_kage(self, args: list[str]) -> int:
        container_id = self.start()
        result = self._podman(
            "exec",
            "--interactive",
            container_id,
            "/usr/local/bin/kage",
            *args,
            check=False,
        )
        return result.returncode
