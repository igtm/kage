from pathlib import Path
from types import SimpleNamespace
from datetime import datetime, timezone as dt_timezone

from kage.parser import TaskDef
from kage.scheduler import run_scheduled_tasks


def test_scheduler_skips_current_and_invalid_suspensions(mocker, tmp_path: Path):
    project_dir = tmp_path / "proj"
    future_file = project_dir / ".kage" / "tasks" / "future.md"
    invalid_file = project_dir / ".kage" / "tasks" / "invalid.md"
    expired_file = project_dir / ".kage" / "tasks" / "expired.md"

    future_task = TaskDef(
        name="Future",
        cron="* * * * *",
        command="echo future",
        suspended_until="2999-01-01T00:00:00+00:00",
    )
    invalid_task = TaskDef(
        name="Invalid",
        cron="* * * * *",
        command="echo invalid",
        suspended_until="not-a-date",
    )
    expired_task = TaskDef(
        name="Expired",
        cron="* * * * *",
        command="echo expired",
        suspended_until="2000-01-01T00:00:00+00:00",
    )

    mocker.patch(
        "kage.scheduler.get_global_config",
        return_value=SimpleNamespace(timezone="UTC"),
    )
    mocker.patch(
        "kage.scheduler.load_project_tasks",
        return_value=[
            (future_file, SimpleNamespace(task=future_task)),
            (invalid_file, SimpleNamespace(task=invalid_task)),
            (expired_file, SimpleNamespace(task=expired_task)),
        ],
    )
    execute_task = mocker.patch("kage.scheduler.execute_task")
    mocker.patch("kage.connectors.runner.run_connectors")
    mocker.patch("kage.quest.tick")
    mocker.patch("kage.connectors.realtime_manager.manage_realtime_processes")
    mocker.patch("kage.follow_up.tick")

    run_scheduled_tasks(project_dir)

    execute_task.assert_called_once_with(
        project_dir,
        expired_task,
        task_file=expired_file,
    )


def test_scheduler_uses_project_timezone_for_date_only_suspension(
    mocker, tmp_path: Path
):
    project_dir = tmp_path / "proj"
    task_file = project_dir / ".kage" / "tasks" / "nightly.md"
    task = TaskDef(
        name="Nightly",
        cron="* * * * *",
        command="echo hi",
        suspended_until="2026-05-09",
    )

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            current = datetime(2026, 5, 8, 16, 0, 30, tzinfo=dt_timezone.utc)
            return current if tz is None else current.astimezone(tz)

    mocker.patch("kage.scheduler.datetime", FrozenDateTime)
    mocker.patch(
        "kage.scheduler.get_global_config",
        side_effect=lambda workspace_dir=None: SimpleNamespace(
            timezone="Asia/Tokyo" if workspace_dir else "UTC"
        ),
    )
    mocker.patch(
        "kage.scheduler.load_project_tasks",
        return_value=[(task_file, SimpleNamespace(task=task))],
    )
    execute_task = mocker.patch("kage.scheduler.execute_task")
    mocker.patch("kage.connectors.runner.run_connectors")
    mocker.patch("kage.quest.tick")
    mocker.patch("kage.connectors.realtime_manager.manage_realtime_processes")
    mocker.patch("kage.follow_up.tick")

    run_scheduled_tasks(project_dir)

    execute_task.assert_called_once_with(project_dir, task, task_file=task_file)


def test_cron_install_and_remove_only_change_the_selected_project(mocker, tmp_path):
    from kage import daemon

    other_line = "*/5 * * * * /usr/bin/true"
    crontab = other_line + "\n"

    def write_crontab(value):
        nonlocal crontab
        crontab = value
        return True

    mocker.patch("kage.config.KAGE_GLOBAL_DIR", tmp_path / "home")
    mocker.patch.object(daemon, "get_platform", return_value="linux")
    mocker.patch.object(daemon, "get_kage_path", return_value="/path with spaces/kage")
    mocker.patch.object(daemon, "_read_linux_crontab", side_effect=lambda: crontab)
    mocker.patch.object(daemon, "_write_linux_crontab", side_effect=write_crontab)
    a, b = tmp_path / "project 100%", tmp_path / "second"
    daemon.install(a)
    daemon.install(b)
    daemon.install(a)
    assert len(crontab.splitlines()) == 3
    assert "'/path with spaces/kage' cron run " in crontab
    assert r"project 100\%" in crontab
    daemon.stop(a)
    assert any(
        line.startswith("# ") and "project 100" in line for line in crontab.splitlines()
    )
    daemon.start(a)
    assert all(not line.startswith("# ") for line in crontab.splitlines())
    daemon.remove(b)
    assert "second" not in crontab
    assert crontab.splitlines()[0] == other_line


def test_cron_selects_connectors_from_the_requested_project(mocker, tmp_path):
    from kage.config import get_global_config, get_project_connector_names

    one, two = tmp_path / "one", tmp_path / "two"
    for directory in (one, two):
        (directory / ".kage").mkdir(parents=True)
    (one / ".kage/config.toml").write_text("[connectors.declared]\nrealtime = true\n")
    config = tmp_path / "config.toml"
    config.write_text(
        '[connectors.declared]\ntype = "telegram"\nbot_token = "example"\n'
        '[connectors.bound]\ntype = "telegram"\n'
        f'working_dir = "{two}"\n'
    )
    mocker.patch("kage.config.KAGE_CONFIG_PATH", config)
    assert get_project_connector_names(get_global_config(one), one) == {"declared"}
    assert get_project_connector_names(get_global_config(two), two) == {"bound"}


def test_schedule_matches_the_start_of_the_minute():
    from kage.scheduler import should_run

    now = datetime(2026, 12, 6, 8, 15, tzinfo=dt_timezone.utc)
    assert should_run("15 8 * * *", now)
    assert not should_run("16 8 * * *", now)
