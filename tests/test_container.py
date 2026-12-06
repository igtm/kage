import subprocess
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from typer.testing import CliRunner

from kage import container
from kage.main import app


@pytest.fixture
def project(tmp_path):
    project_dir = tmp_path / "project with spaces"
    (project_dir / ".kage").mkdir(parents=True)
    return project_dir


@pytest.fixture
def launcher(monkeypatch, tmp_path, project):
    pwd = pytest.importorskip("pwd")
    home = tmp_path / "account"
    home.mkdir(mode=0o700)
    (project / ".kage/config.toml").write_text(
        '[container]\nimage = "docker.io/library/python:3.13-slim"\n'
    )
    monkeypatch.setattr(container, "backend_problem", lambda: None)
    controllers = tmp_path / "cgroup.controllers"
    controllers.write_text("cpu memory pids")
    monkeypatch.setattr(container, "CGROUP_CONTROLLERS", controllers)
    monkeypatch.setattr(container.os, "getuid", lambda: 1001)
    monkeypatch.setattr(container.os, "geteuid", lambda: 1001)
    monkeypatch.setattr(
        pwd,
        "getpwuid",
        lambda uid: SimpleNamespace(pw_name="tenant", pw_dir=str(home), pw_gid=1001),
    )
    monkeypatch.setattr(container, "_private_directory", Mock())

    def podman(argv, **kwargs):
        assert argv[4] == "info"
        return subprocess.CompletedProcess(
            argv,
            0,
            '{"host":{"security":{"rootless":true},"cgroupVersion":"v2","cgroupManager":"systemd"}}',
            "",
        )

    monkeypatch.setattr(container.subprocess, "run", podman)
    return container.ProjectContainer(project)


def test_container_binds_original_project_and_private_data(launcher, project):
    launcher._load_runtime_config()
    args = launcher._run_args("a" * 64, "policy")
    volumes = [args[index + 1] for index, arg in enumerate(args) if arg == "--volume"]
    assert volumes == [
        f"{launcher.data}:/home/kage:rw,nosuid,nodev,bind,rprivate",
        f"{project}:/workspace:rw,nosuid,nodev,bind,rprivate",
    ]
    assert args[args.index("--workdir") + 1] == "/workspace"
    assert {"--network=none", "--read-only", "--cap-drop=ALL", "--pull=never"} <= set(
        args
    )
    assert {"SSH_AUTH_SOCK", "CONTAINER_HOST"}.isdisjoint(launcher.env)


def test_container_tick_reuses_container_and_never_builds(launcher, monkeypatch):
    image_id, container_id = "a" * 64, "b" * 64
    requests = []
    identity = None

    def podman(*args, **kwargs):
        nonlocal identity
        requests.append(args)
        if args[:2] == ("image", "inspect"):
            return subprocess.CompletedProcess(args, 0, image_id, "")
        if args[:2] == ("container", "exists"):
            return subprocess.CompletedProcess(args, int(identity is None), "", "")
        if args[:2] == ("container", "inspect"):
            output = f"{container_id} true {launcher.project_key} {identity}"
            return subprocess.CompletedProcess(args, 0, output, "")
        if args[0] == "run":
            identity = next(
                arg.split("=")[1]
                for arg in args
                if arg.startswith(container.POLICY_LABEL)
            )
        else:
            assert args[0] == "exec"
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(launcher, "_podman", podman)
    monkeypatch.setattr(container, "ProjectContainer", lambda _: launcher)
    runner = CliRunner()
    for _ in range(2):
        result = runner.invoke(app, ["cron", "run-in-container", str(launcher.project)])
        assert result.exit_code == 0, result.output
    assert sum(args[0] == "run" for args in requests) == 1
    assert [args for args in requests if args[0] == "exec"] == [
        (
            "exec",
            "--interactive",
            container_id,
            "/usr/local/bin/kage",
            "cron",
            "run",
            "/workspace",
        )
    ] * 2


def test_missing_image_does_not_pull(launcher, monkeypatch):
    podman = Mock(return_value=subprocess.CompletedProcess([], 1, "", ""))
    monkeypatch.setattr(launcher, "_podman", podman)
    with pytest.raises(container.ContainerError, match="podman pull"):
        launcher.start()
    podman.assert_called_once()
    assert podman.call_args.args[:2] == ("image", "inspect")


def test_stop_works_even_if_project_config_was_deleted(launcher, monkeypatch):
    (launcher.project / ".kage/config.toml").unlink()
    container_id = "a" * 64
    podman = Mock(
        side_effect=[
            subprocess.CompletedProcess([], 0, "", ""),
            subprocess.CompletedProcess(
                [], 0, f"{container_id} true {launcher.project_key} policy", ""
            ),
            subprocess.CompletedProcess([], 0, "", ""),
        ]
    )
    monkeypatch.setattr(launcher, "_podman", podman)
    launcher.stop()
    podman.assert_called_with("stop", container_id, capture=True)


def test_lifecycle_refuses_foreign_container(launcher, monkeypatch):
    podman = Mock(
        side_effect=[
            subprocess.CompletedProcess([], 0, "", ""),
            subprocess.CompletedProcess(
                [], 0, f"{'a' * 64} true other-project policy", ""
            ),
        ]
    )
    monkeypatch.setattr(launcher, "_podman", podman)
    with pytest.raises(container.ContainerError, match="does not belong"):
        launcher.stop()


def test_unsupported_platform_fails_closed(monkeypatch, project):
    monkeypatch.setattr(container.sys, "platform", "darwin")
    result = CliRunner().invoke(app, ["cron", "run-in-container", str(project)])
    assert result.exit_code == 1
    assert "require Linux" in result.output


def test_missing_memory_controller_stops_before_start(launcher, monkeypatch):
    container.CGROUP_CONTROLLERS.write_text("cpu pids")
    podman = Mock()
    monkeypatch.setattr(launcher, "_podman", podman)
    with pytest.raises(container.ContainerError, match="unavailable: memory"):
        launcher.start()
    podman.assert_not_called()


def test_build_uses_explicit_project_context_and_file(launcher, monkeypatch):
    context = launcher.project / "context"
    context.mkdir()
    dockerfile = context / "Ai.Dockerfile"
    dockerfile.touch()
    path = launcher.project / ".kage/config.toml"
    path.write_text('[container.build]\ncontext = "context"\nfile = "Ai.Dockerfile"\n')
    podman = Mock()
    monkeypatch.setattr(launcher, "_podman", podman)
    launcher.build()
    podman.assert_called_once_with(
        "build", "--tag", launcher.image, "--file", str(dockerfile), str(context)
    )


def test_build_and_mounts_cannot_follow_symlinks_outside_project(project, tmp_path):
    (project / "escape").symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(container.ContainerError, match="inside the project"):
        container._project_path(project, "escape", project)
    with pytest.raises(container.ContainerError, match="inside the project"):
        container._volume_args(project, "project", ["./escape:/assets:ro"])
    for spec in [
        "./:/workspace/hidden",
        "/run/podman:/socket",
        "x:/home",
        "x:/a/../proc",
        "x://",
    ]:
        with pytest.raises(container.ContainerError):
            container._volume_args(project, "project", [spec])


def test_volume_and_port_short_syntax(project):
    (project / "assets").mkdir()
    assert container._volume_args(
        project, "project", ["./assets:/assets:ro", "cache:/cache"]
    ) == [
        "--volume",
        f"{project}/assets:/assets:ro,nosuid,nodev,bind,rprivate",
        "--volume",
        "kage-project-cache:/cache:rw,nosuid,nodev,nocopy,U",
    ]
    assert container._port_args(["8080:80", "[::1]:9090:90/udp"]) == [
        "--publish",
        "127.0.0.1:8080:80/tcp",
        "--publish",
        "[::1]:9090:90/udp",
    ]


def test_image_and_build_are_exclusive(project):
    path = project / ".kage/config.toml"
    path.write_text('[container]\nimage = "docker.io/library/ubuntu"\nbuild = "."\n')
    with pytest.raises(container.ContainerError, match="exactly one"):
        container.load_container_config(project)
