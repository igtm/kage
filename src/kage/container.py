"""Run an explicitly selected kage project in rootless Podman."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import re
import stat
import subprocess
import sys
import tomllib
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

PODMAN = Path("/usr/bin/podman")
CGROUP_CONTROLLERS = Path("/sys/fs/cgroup/cgroup.controllers")
CONTAINER_HOME = "/home/kage"
CONTAINER_WORKSPACE = "/workspace"
PROJECT_LABEL = "io.kage.container.project"
POLICY_LABEL = "io.kage.container.policy"
# Changing the isolation policy requires replacing the existing container.
POLICY_VERSION = 4


class ContainerError(RuntimeError):
    pass


class BuildConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    context: str = "."
    file: str | None = None


class ContainerConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    image: str | None = Field(
        default=None, pattern=r"^[A-Za-z0-9][A-Za-z0-9./_:@-]{0,254}$"
    )
    build: str | BuildConfig | None = None
    network: Literal["none", "outbound"] = "none"
    memory_mb: int = Field(default=1024, ge=128)
    cpus: int = Field(default=1, ge=1)
    pids_limit: int = Field(default=128, ge=32)
    volumes: list[str] = Field(default_factory=list)
    ports: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_runtime(self):
        if (self.image is None) == (self.build is None):
            raise ValueError("Set exactly one of image or build.")
        if self.image is not None and "/" not in self.image.split("@", 1)[0]:
            raise ValueError(
                "Qualify image with its registry, e.g. docker.io/library/ubuntu:24.04."
            )
        if self.ports and self.network == "none":
            raise ValueError('Publishing ports requires network = "outbound".')
        return self


def backend_problem() -> str | None:
    if sys.platform != "linux":
        return "Project containers require Linux."
    if not os.access(PODMAN, os.X_OK):
        return f"Install rootless Podman at {PODMAN}."
    return None


def load_container_config(
    project: Path, *, required: bool = True
) -> ContainerConfig | None:
    path = project / ".kage" / "config.toml"
    try:
        if not path.resolve().is_relative_to(project):
            raise ContainerError("Project configuration must be inside the project.")
        with path.open("rb") as stream:
            config = tomllib.load(stream)
    except FileNotFoundError:
        config = {}
    except (OSError, ValueError, RuntimeError) as exc:
        raise ContainerError(f"Could not load {path}: {exc}") from exc
    if "container" not in config:
        if required:
            raise ContainerError(f"Set [container] in {path}.")
        return None
    try:
        return ContainerConfig.model_validate(config["container"])
    except ValueError as exc:
        raise ContainerError(f"Invalid [container] in {path}: {exc}") from exc


def _project_path(base: Path, value: str, project: Path) -> Path:
    if not value or Path(value).is_absolute():
        raise ContainerError(f"Use a project-relative path: {value!r}")
    try:
        path = (base / value).resolve(strict=True)
    except (OSError, ValueError, RuntimeError) as exc:
        raise ContainerError(f"Project path is unavailable: {value!r}") from exc
    if not path.is_relative_to(project) or any(char in str(path) for char in ":,\r\n"):
        raise ContainerError(f"Invalid path inside the project: {value!r}")
    return path


def _volume_args(project: Path, project_key: str, volumes: list[str]) -> list[str]:
    args: list[str] = []
    targets: set[PurePosixPath] = set()
    reserved = {
        PurePosixPath(path)
        for path in (
            CONTAINER_WORKSPACE,
            CONTAINER_HOME,
            "/dev",
            "/proc",
            "/sys",
            "/run",
            "/tmp",
            "/usr",
            "/bin",
            "/sbin",
            "/lib",
            "/lib64",
            "/etc",
        )
    }
    for volume in volumes:
        parts = volume.split(":")
        if len(parts) not in (2, 3):
            raise ContainerError(
                f"Expected source:target[:ro|rw] for volume {volume!r}."
            )
        source, destination = parts[:2]
        mode = parts[2] if len(parts) == 3 else "rw"
        target = PurePosixPath(destination)
        if (
            mode not in {"ro", "rw"}
            or not re.fullmatch(r"/[A-Za-z0-9_./-]+", destination)
            or target.root != "/"
            or str(target) != destination
            or ".." in target.parts
            or any(
                target.is_relative_to(path) or path.is_relative_to(target)
                for path in reserved | targets
            )
        ):
            raise ContainerError(
                f"Invalid or overlapping volume target: {destination!r}"
            )
        targets.add(target)
        if source.startswith("./"):
            path = _project_path(project, source, project)
            if not (path.is_file() or path.is_dir()):
                raise ContainerError(
                    f"Only files and directories can be mounted: {source!r}"
                )
            volume_source = f"{path}:{target}:{mode},nosuid,nodev,bind,rprivate"
        elif re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", source):
            volume_source = (
                f"kage-{project_key}-{source}:{target}:{mode},nosuid,nodev,nocopy,U"
            )
        else:
            raise ContainerError(
                f"Use a named volume or a ./path inside the project: {source!r}"
            )
        args.extend(["--volume", volume_source])
    return args


def _port_args(ports: list[str]) -> list[str]:
    args: list[str] = []
    for port in ports:
        match = re.fullmatch(
            r"(?:(\d{1,3}(?:\.\d{1,3}){3}|\[[0-9a-fA-F:]+\]):)?([0-9]{1,5}):([0-9]{1,5})(?:/(tcp|udp))?",
            port,
        )
        if match is None:
            raise ContainerError(
                f"Expected [host:]host-port:container-port[/tcp|udp]: {port!r}"
            )
        address, host_port, container_port, protocol = match.groups()
        try:
            ipaddress.ip_address((address or "127.0.0.1").strip("[]"))
        except ValueError as exc:
            raise ContainerError(f"Invalid host address: {address!r}") from exc
        if any(not 1 <= int(number) <= 65535 for number in (host_port, container_port)):
            raise ContainerError(f"Port must be between 1 and 65535: {port!r}")
        args.extend(
            [
                "--publish",
                f"{address or '127.0.0.1'}:{int(host_port)}:{int(container_port)}/{protocol or 'tcp'}",
            ]
        )
    return args


def _private_directory(path: Path, uid: int) -> None:
    try:
        info = path.lstat()
    except OSError as exc:
        raise ContainerError(
            f"Required private directory is unavailable: {path}"
        ) from exc
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != uid or info.st_mode & 0o077:
        raise ContainerError(
            f"{path} must be a private directory owned by the dedicated user."
        )


def _workspace_directory(source: str, data: Path) -> os.stat_result:
    path = Path(source)
    if not path.is_absolute() or any(char in source for char in ":,\r\n\0"):
        raise ContainerError("Workspace must be an absolute host directory path.")
    try:
        canonical = path.resolve(strict=True)
        info = path.stat()
    except (OSError, RuntimeError) as exc:
        raise ContainerError(f"Workspace is unavailable: {path}") from exc
    if canonical != path:
        raise ContainerError("Workspace must be a canonical path without symlinks.")
    if data.resolve().is_relative_to(path):
        raise ContainerError("Workspace cannot contain the agent data directory.")
    if not stat.S_ISDIR(info.st_mode) or not os.access(
        path, os.R_OK | os.W_OK | os.X_OK
    ):
        raise ContainerError(
            f"Workspace must be a directory accessible and writable by the dedicated user: {path}"
        )
    return info


class ProjectContainer:
    def __init__(self, project: Path):
        if problem := backend_problem():
            raise ContainerError(problem)
        import pwd

        self.uid = os.getuid()
        if not self.uid or self.uid != os.geteuid():
            raise ContainerError(
                "Run the project container as its dedicated non-root Linux user."
            )
        try:
            account = pwd.getpwuid(self.uid)
        except KeyError as exc:
            raise ContainerError("The Linux user must have a passwd entry.") from exc
        self.project = project.resolve()
        self.project_key = hashlib.sha256(os.fsencode(self.project)).hexdigest()[:24]
        self.name = f"kage-{self.project_key}"
        self.home = Path(account.pw_dir)
        data_root = self.home / "kage-data"
        self.data = data_root / self.project_key
        _private_directory(self.home, self.uid)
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
        try:
            info = json.loads(
                self._podman("info", "--format", "json", capture=True).stdout
            )
            host = info["host"]
            valid = (
                host["security"]["rootless"] is True
                and host["cgroupVersion"] == "v2"
                and host["cgroupManager"] == "systemd"
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise ContainerError(
                "Could not verify Podman's rootless and cgroup configuration."
            ) from exc
        if not valid:
            raise ContainerError(
                "Rootless Podman with systemd and cgroup v2 is required."
            )

    def _load_config(self) -> None:
        self.config = load_container_config(self.project)
        self.image = self.config.image or f"localhost/{self.name}:latest"

    def _load_runtime_config(self) -> None:
        self._load_config()
        info = _workspace_directory(str(self.project), self.data.parent)
        if self.project.is_relative_to(self.data.parent):
            raise ContainerError("The project must be outside the kage-data directory.")
        self.volume_args = _volume_args(
            self.project, self.project_key, self.config.volumes
        )
        self.port_args = _port_args(self.config.ports)
        self.policy = json.dumps(
            [
                POLICY_VERSION,
                str(self.project),
                info.st_dev,
                info.st_ino,
                str(self.data),
                self.config.model_dump(),
                self.volume_args,
                self.port_args,
            ]
        )

    def _prepare_data(self) -> None:
        for directory in (self.data.parent, self.data):
            try:
                directory.mkdir(mode=0o700, exist_ok=True)
            except OSError as exc:
                raise ContainerError(f"Could not create {directory}: {exc}") from exc
            _private_directory(directory, self.uid)
        if any(char in str(self.data) for char in ":,\r\n"):
            raise ContainerError(
                "The persistent data path cannot contain a colon, comma or newline."
            )

    def build(self) -> None:
        self._load_config()
        definition = self.config.build
        if definition is None:
            raise ContainerError(
                "Set container.build to build an image. Pull container.image with Podman."
            )
        build = (
            BuildConfig(context=definition)
            if isinstance(definition, str)
            else definition
        )
        context = _project_path(self.project, build.context, self.project)
        if not context.is_dir():
            raise ContainerError(f"Build context must be a directory: {context}")
        filename = build.file
        if filename is None:
            filename = (
                "Dockerfile" if (context / "Dockerfile").exists() else "Containerfile"
            )
        dockerfile = _project_path(context, filename, self.project)
        if not dockerfile.is_file():
            raise ContainerError(f"Build file must be a regular file: {dockerfile}")
        with self._lock():
            self._podman(
                "build", "--tag", self.image, "--file", str(dockerfile), str(context)
            )

    def _image_id(self) -> str:
        result = self._podman(
            "image",
            "inspect",
            "--format",
            "{{.Id}}",
            self.image,
            capture=True,
            check=False,
        )
        if result.returncode:
            command = (
                "kage container build <dir>"
                if self.config.build is not None
                else f"podman pull {self.image}"
            )
            raise ContainerError(
                f"Image {self.image} is unavailable. Run {command} as the dedicated user."
            )
        image_id = result.stdout.strip()
        if not re.fullmatch(r"(?:sha256:)?[0-9a-f]{64}", image_id):
            raise ContainerError("Unexpected Podman image ID.")
        return image_id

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
            raise ContainerError("Could not invoke rootless Podman.") from exc
        if check and result.returncode:
            error = f"Rootless Podman {args[0]} failed (exit {result.returncode})."
            if result.stderr:
                error += (
                    f" {result.stderr.strip().splitlines()[-1]}"
                    if result.stderr.strip()
                    else ""
                )
            raise ContainerError(error)
        return result

    @contextmanager
    def _lock(self):
        import fcntl

        try:
            fd = os.open(
                self.home / f".{self.name}.lock",
                os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC,
                0o600,
            )
        except OSError as exc:
            raise ContainerError(
                "Could not acquire the container lifecycle lock."
            ) from exc
        with os.fdopen(fd, "rb") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            yield

    def _container(self) -> tuple[str, bool, str] | None:
        exists = self._podman(
            "container", "exists", self.name, capture=True, check=False
        )
        if exists.returncode == 1:
            return None
        if exists.returncode:
            raise ContainerError("Could not inspect the project container.")
        template = (
            "{{.Id}} {{.State.Running}}"
            f' {{{{index .Config.Labels "{PROJECT_LABEL}"}}}}'
            f' {{{{index .Config.Labels "{POLICY_LABEL}"}}}}'
        )
        result = self._podman(
            "container", "inspect", "--format", template, self.name, capture=True
        )
        parts = result.stdout.split()
        if len(parts) != 4 or parts[2] != self.project_key:
            raise ContainerError(
                f"Existing container does not belong to this project: {self.name}"
            )
        container_id, running, _, policy = parts
        if not re.fullmatch(r"[0-9a-f]{64}", container_id) or running not in {
            "true",
            "false",
        }:
            raise ContainerError("Unexpected project container state.")
        return container_id, running == "true", policy

    def _run_args(self, image_id: str, identity: str) -> list[str]:
        network = (
            "slirp4netns:allow_host_loopback=false"
            if self.config.network == "outbound"
            else "none"
        )
        return [
            "run",
            "--detach",
            "--name",
            self.name,
            "--label",
            f"{PROJECT_LABEL}={self.project_key}",
            "--label",
            f"{POLICY_LABEL}={identity}",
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
            str(self.config.pids_limit),
            "--memory",
            f"{self.config.memory_mb}m",
            "--cpus",
            str(self.config.cpus),
            "--tmpfs",
            "/tmp:rw,nosuid,nodev,mode=1777,size=128m",
            "--volume",
            f"{self.data}:{CONTAINER_HOME}:rw,nosuid,nodev,bind,rprivate",
            "--volume",
            f"{self.project}:{CONTAINER_WORKSPACE}:rw,nosuid,nodev,bind,rprivate",
            *self.volume_args,
            *self.port_args,
            "--env",
            f"HOME={CONTAINER_HOME}",
            "--env",
            "KAGE_REALTIME_RUN_DIR=/tmp/kage-run",
            "--env",
            f"PATH={CONTAINER_HOME}/.local/bin:/usr/local/bin:/usr/bin:/bin",
            "--workdir",
            CONTAINER_WORKSPACE,
            "--entrypoint",
            "/usr/bin/sleep",
            image_id,
            "infinity",
        ]

    def start(self) -> str:
        try:
            enabled = set(CGROUP_CONTROLLERS.read_text().split())
        except OSError as exc:
            raise ContainerError(
                "Could not verify the Linux cgroup controllers."
            ) from exc
        missing = {"cpu", "memory", "pids"} - enabled
        if missing:
            raise ContainerError(
                f"Linux cgroup controllers are unavailable: {', '.join(sorted(missing))}."
            )
        with self._lock():
            self._load_runtime_config()
            self._prepare_data()
            image_id = self._image_id()
            info = self.data.stat()
            identity = hashlib.sha256(
                f"{self.policy}:{image_id}:{info.st_dev}:{info.st_ino}".encode()
            ).hexdigest()
            container = self._container()
            if container is not None and container[2] != identity:
                raise ContainerError(
                    "Container configuration or image changed. Use kage container stop <dir> and kage container remove <dir> before restarting."
                )
            if container is None:
                self._podman(*self._run_args(image_id, identity), capture=True)
                container = self._container()
                if container is None or not container[1]:
                    raise ContainerError("Project container did not stay running.")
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

    def remove(self) -> None:
        with self._lock():
            container = self._container()
            if container is not None:
                if container[1]:
                    raise ContainerError(
                        "Stop the project container before removing it."
                    )
                self._podman("rm", container[0], capture=True)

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
