from pathlib import Path
from types import SimpleNamespace
from datetime import datetime, timedelta, timezone as dt_timezone

import pytest

from kage.parser import TaskDef
from kage.scheduler import run_scheduled_tasks


@pytest.fixture(autouse=True)
def isolated_global_dir(mocker, tmp_path):
    mocker.patch("kage.config.KAGE_GLOBAL_DIR", tmp_path / "global")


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


def _at(hour, minute, second=0):
    return datetime(2026, 12, 25, hour, minute, second, tzinfo=dt_timezone.utc)


def test_schedule_matches_the_start_of_the_minute():
    from kage.scheduler import should_run

    now = datetime(2026, 12, 6, 8, 15, tzinfo=dt_timezone.utc)
    assert should_run("15 8 * * *", now)
    assert not should_run("16 8 * * *", now)


@pytest.fixture
def run_ticks(mocker, tmp_path):
    """指定した時刻ごとに tick を実行し、task が動いた時刻を返す。"""
    current = None

    class SteppingDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return current if tz is None else current.astimezone(tz)

    mocker.patch("kage.scheduler.datetime", SteppingDateTime)
    mocker.patch(
        "kage.scheduler.get_global_config",
        return_value=SimpleNamespace(timezone="UTC"),
    )
    mocker.patch("kage.connectors.runner.run_connectors")
    mocker.patch("kage.quest.tick")
    mocker.patch("kage.connectors.realtime_manager.manage_realtime_processes")
    mocker.patch("kage.follow_up.tick")
    load = mocker.patch("kage.scheduler.load_project_tasks")
    execute = mocker.patch("kage.scheduler.execute_task")

    def run(ticks, cron, **options):
        nonlocal current
        task = TaskDef(name="T", cron=cron, command="true", **options)
        load.return_value = [(tmp_path / "t.md", SimpleNamespace(task=task))]
        ran = []
        execute.side_effect = lambda *_, **__: ran.append(current)
        for current in ticks:
            run_scheduled_tasks(tmp_path)
        return ran

    return run


@pytest.mark.parametrize(
    ("ticks", "expected"),
    [
        # 10:40 を飛ばしたら 10:41 に拾い、次の tick では繰り返さない
        ([_at(10, 39, 50), _at(10, 41, 5), _at(10, 42, 20)], [_at(10, 41, 5)]),
        # 同じ分に 2 回起動しても 1 回だけ
        ([_at(10, 40, 1), _at(10, 40, 50), _at(10, 41, 50)], [_at(10, 40, 1)]),
        # 初回の tick は遡らない
        ([_at(10, 41)], []),
        # 4 分遅れまでは拾い、5 分遅れは拾わない
        ([_at(3, 1), _at(10, 44)], [_at(10, 44)]),
        ([_at(3, 1), _at(10, 45)], []),
        # 時計が戻ったときは今の分だけを判定する
        ([_at(11, 0), _at(10, 41)], []),
        ([_at(11, 0), _at(10, 40)], [_at(10, 40)]),
    ],
)
def test_skipped_schedule_runs_once_on_the_next_tick(run_ticks, ticks, expected):
    assert run_ticks(ticks, "40 * * * *") == expected


def test_ticks_every_75_seconds_do_not_lose_schedules(run_ticks):
    start = _at(9, 48, 50)
    ticks = [start + timedelta(seconds=75 * i) for i in range(48)]
    # 1 時間で 12 件の予定を、どれも 1 回ずつ実行する
    assert len(run_ticks(ticks, "*/5 * * * *")) == 12


def test_unsaved_tick_does_not_repeat_the_schedule(run_ticks, mocker):
    run_ticks([_at(8, 59)], "0 9 * * *")
    mocker.patch.object(Path, "write_text", side_effect=PermissionError)
    ticks = [_at(9, minute) for minute in range(6)]
    assert run_ticks(ticks, "0 9 * * *") == [_at(9, 0)]


@pytest.mark.parametrize(
    "options",
    [
        # 実際の時刻が枠の外
        {"allowed_hours": "8"},
        {"denied_hours": "9"},
        # 予定時刻が枠の外・停止中
        {"allowed_hours": "9"},
        {"denied_hours": "8"},
        {"suspended_until": "2026-12-25T09:00:00+00:00"},
    ],
)
def test_catch_up_respects_time_windows_and_suspension(run_ticks, options):
    ticks = [_at(8, 58, 55), _at(9, 0, 10)]
    assert run_ticks(ticks, "59 8 * * *") == [_at(9, 0, 10)]
    assert run_ticks(ticks, "59 8 * * *", **options) == []


def test_repeating_schedule_continues_when_daylight_saving_ends(run_ticks):
    start = datetime(2026, 11, 1, 4, 0, tzinfo=dt_timezone.utc)
    ticks = [start + timedelta(minutes=i) for i in range(180)]
    ran = run_ticks(ticks, "*/5 * * * *", timezone="America/New_York")
    assert len(ran) == 36


def test_broken_last_tick_file_is_ignored(tmp_path):
    from kage.scheduler import _swap_last_tick

    assert _swap_last_tick(tmp_path, _at(10, 0)) is None
    assert _swap_last_tick(tmp_path, _at(10, 1)) == _at(10, 0)
    from kage import config

    (state,) = (config.KAGE_GLOBAL_DIR / "run").glob("cron-last-tick-*")
    for broken in ("", "broken", "2026-12-25T10:00:00"):
        state.write_text(broken)
        assert _swap_last_tick(tmp_path, _at(10, 2)) is None
