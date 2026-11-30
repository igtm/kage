import hashlib
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from typer.testing import CliRunner

from kage import isolation
from kage.main import app


@pytest.fixture
def profile(monkeypatch, tmp_path):
    pwd = pytest.importorskip("pwd")
    home = tmp_path / "account"
    home.mkdir(mode=0o700)
    (home / "kage-data").mkdir(mode=0o700)
    monkeypatch.setattr(isolation, "backend_problem", lambda: None)
    controllers = tmp_path / "cgroup.controllers"
    controllers.write_text("cpu memory pids")
    monkeypatch.setattr(isolation, "CGROUP_CONTROLLERS", controllers)
    monkeypatch.setattr(isolation.os, "getuid", lambda: 1001)
    monkeypatch.setattr(isolation.os, "geteuid", lambda: 1001)
    monkeypatch.setattr(
        pwd,
        "getpwuid",
        lambda uid: SimpleNamespace(pw_name="tenant", pw_dir=str(home), pw_gid=1001),
    )
    monkeypatch.setattr(isolation, "_private_directory", Mock())
    settings = isolation.Profile(user="tenant", image="localhost/kage:test")
    monkeypatch.setattr(isolation, "_load_profile", lambda name: settings)

    def podman(argv, **kwargs):
        if argv[4] == "info":
            return subprocess.CompletedProcess(
                argv,
                0,
                '{"host":{"security":{"rootless":true},"cgroupVersion":"v2","cgroupManager":"systemd"}}',
                "",
            )
        raise AssertionError(argv[4:])

    monkeypatch.setattr(isolation.subprocess, "run", podman)
    return isolation.IsolatedAgent("demo")


def test_run_containers_only_mount_private_agent_data(profile):
    args = profile._run_args()
    assert args[args.index("--volume") + 1] == (
        f"{profile.home / 'kage-data'}:/home/kage:rw,nosuid,nodev,bind"
    )
    assert args.count("--volume") == 1
    assert f"HOME={isolation.CONTAINER_HOME}" in args
    assert {"--network=none", "--read-only", "--cap-drop=ALL", "--pull=never"} <= set(
        args
    )
    assert "--privileged" not in args
    assert str(profile.home) == profile.env["HOME"]
    assert "SSH_AUTH_SOCK" not in profile.env
    assert "CONTAINER_HOST" not in profile.env
    old_settings = '{"user":"tenant","image":"localhost/kage:test","network":"none","memory_mb":1024,"cpus":1,"pids_limit":128}'
    old_policy = f"1:demo:{profile.data}:{old_settings}"
    assert profile.identity == hashlib.sha256(old_policy.encode()).hexdigest()


def test_profile_mounts_workspace_separately(profile, tmp_path):
    workspace = tmp_path / "workspace with spaces"
    workspace.mkdir()
    profile.profile.workspace = str(workspace)
    agent = isolation.IsolatedAgent("demo")
    args = agent._run_args()
    volumes = [args[index + 1] for index, arg in enumerate(args) if arg == "--volume"]
    assert volumes == [
        f"{agent.data}:/home/kage:rw,nosuid,nodev,bind",
        f"{workspace}:/workspace:rw,nosuid,nodev,bind,rprivate",
    ]
    assert agent.identity != profile.identity
    workspace.rename(tmp_path / "old-workspace")
    workspace.mkdir()
    assert isolation.IsolatedAgent("demo").identity != agent.identity


def test_profile_rejects_unsafe_workspace_sources(profile, tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    link = tmp_path / "alias"
    link.symlink_to(workspace, target_is_directory=True)
    file = tmp_path / "file"
    file.touch()
    for source, error in [
        ("relative", "absolute host directory"),
        (f"{workspace}:ro", "absolute host directory"),
        (str(link), "without symlinks"),
        (str(tmp_path / "missing"), "unavailable"),
        (str(file), "accessible and writable"),
        (str(profile.home), "cannot contain the agent data directory"),
    ]:
        profile.profile.workspace = source
        with pytest.raises(isolation.IsolationError, match=error):
            isolation.IsolatedAgent("demo")


def test_tick_starts_once_and_runs_only_inside_container(profile, monkeypatch):
    container_id = "a" * 64
    running = False
    requests = []

    def podman(*args, **kwargs):
        nonlocal running
        requests.append(args)
        if args[:2] == ("container", "exists"):
            return subprocess.CompletedProcess(args, int(not running), "", "")
        if args[:2] == ("container", "inspect"):
            return subprocess.CompletedProcess(
                args, 0, f"{container_id} true {profile.identity}", ""
            )
        if args[0] == "run":
            running = True
            return subprocess.CompletedProcess(args, 0, "", "")
        if args[0] == "exec":
            return subprocess.CompletedProcess(args, 0, "", "")
        raise AssertionError(args)

    monkeypatch.setattr(profile, "_podman", podman)
    monkeypatch.setattr(isolation, "IsolatedAgent", lambda _: profile)
    runner = CliRunner()
    for _ in range(2):
        assert runner.invoke(app, ["isolation", "tick", "demo"]).exit_code == 0
    assert sum(args[0] == "run" for args in requests) == 1
    exec_requests = [args for args in requests if args[0] == "exec"]
    assert (
        exec_requests
        == [
            (
                "exec",
                "--interactive",
                container_id,
                "/usr/local/bin/kage",
                "cron",
                "run",
            ),
        ]
        * 2
    )


def test_lifecycle_refuses_foreign_container(profile, monkeypatch):
    podman = Mock(
        side_effect=[
            subprocess.CompletedProcess([], 0, "", ""),
            subprocess.CompletedProcess([], 0, f"{'a' * 64} true other-profile", ""),
        ]
    )
    monkeypatch.setattr(profile, "_podman", podman)
    with pytest.raises(isolation.IsolationError, match="does not match"):
        profile.run_kage(["cron", "run"])
    assert len(podman.call_args_list) == 2


def test_unsupported_platform_fails_closed(monkeypatch):
    monkeypatch.setattr(isolation.sys, "platform", "darwin")
    result = CliRunner().invoke(app, ["isolation", "tick", "demo"])
    assert result.exit_code == 1
    assert "requires Linux" in result.output


def test_profile_and_directory_validation(tmp_path, monkeypatch):
    monkeypatch.setattr(isolation, "PROFILE_DIR", Path(tmp_path))
    with pytest.raises(isolation.IsolationError, match="Invalid"):
        isolation._load_profile("../other")
    exposed = tmp_path / "shared"
    exposed.mkdir(mode=0o755)
    with pytest.raises(isolation.IsolationError, match="private directory"):
        isolation._private_directory(exposed, exposed.stat().st_uid)
    with pytest.raises(ValueError):
        isolation.Profile(user="tenant", image="--privileged")


def test_missing_memory_controller_stops_before_start(profile, monkeypatch):
    isolation.CGROUP_CONTROLLERS.write_text("cpu pids")
    podman = Mock()
    monkeypatch.setattr(profile, "_podman", podman)
    with pytest.raises(isolation.IsolationError, match="unavailable: memory"):
        profile.start()
    podman.assert_not_called()
