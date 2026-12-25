import hashlib
import os
from datetime import datetime, timedelta, timezone as dt_timezone
import zoneinfo
from croniter import croniter
from pathlib import Path
from .config import get_global_config
from .parser import load_project_tasks, TaskDef
from .executor import execute_task
from .suspension import get_suspension_status


# 起動が遅れて飛ばした予定を遡って拾う上限。スリープ明けに古い予定を実行しないための制限。
CATCH_UP_LIMIT = timedelta(minutes=5)


def should_run(cron_expr: str, now: datetime, tz_name: str = "UTC") -> bool:
    try:
        tz = zoneinfo.ZoneInfo(tz_name)
    except zoneinfo.ZoneInfoNotFoundError:
        print(f"Invalid timezone: {tz_name}, falling back to UTC")
        tz = dt_timezone.utc

    try:
        minute = now.astimezone(tz).replace(second=0, microsecond=0)
        itr = croniter(cron_expr, minute + timedelta(seconds=1))
        return itr.get_prev(datetime) == minute
    except Exception as e:
        print(f"Invalid cron expression: {cron_expr}, Error: {e}")
        return False


def pending_minutes(now: datetime, last_tick: datetime | None) -> list[datetime]:
    """今回の tick で判定する分を、新しい順に返す。

    前回の tick の分より後、今の分まで。last_tick が無いときは今の分だけ。
    """
    minute = now.replace(second=0, microsecond=0)
    oldest = minute
    # 時計が戻って last_tick が未来になったときは、今の分だけを判定する
    if last_tick is not None and last_tick <= now:
        last_minute = last_tick.replace(second=0, microsecond=0)
        oldest = max(last_minute, minute - CATCH_UP_LIMIT) + timedelta(minutes=1)
    count = int((minute - oldest) / timedelta(minutes=1)) + 1
    return [minute - timedelta(minutes=i) for i in range(count)]


def _swap_last_tick(project_dir: Path, now: datetime) -> datetime | None:
    """前回の tick の時刻を返し、今回の時刻で上書きする。

    保存できないときは None を返す。古い時刻を返すと、同じ予定を何度も拾ってしまう。
    """
    from .config import KAGE_GLOBAL_DIR

    key = hashlib.sha256(os.fsencode(project_dir)).hexdigest()[:24]
    path = KAGE_GLOBAL_DIR / "run" / f"cron-last-tick-{key}"
    try:
        last_tick = datetime.fromisoformat(path.read_text(encoding="utf-8").strip())
        if last_tick.tzinfo is None:
            last_tick = None
    except (OSError, ValueError):
        last_tick = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(now.isoformat(), encoding="utf-8")
    except OSError as e:
        print(f"Could not save the last scheduler tick: {e}")
        return None
    return last_tick


def parse_hour_string(s: str) -> set[int]:
    """
    "9-17,21" のような文字列を {9,10,11,12,13,14,15,16,17,21} のセットに変換する。
    """
    hours = set()
    if not s:
        return hours

    parts = s.split(",")
    for part in parts:
        part = part.strip()
        if "-" in part:
            try:
                start_s, end_s = part.split("-")
                start, end = int(start_s), int(end_s)
                # 逆転指定 (22-4) はサポートせず、順序通りとする
                for h in range(start, end + 1):
                    if 0 <= h <= 23:
                        hours.add(h)
            except ValueError:
                continue
        else:
            try:
                h = int(part)
                if 0 <= h <= 23:
                    hours.add(h)
            except ValueError:
                continue
    return hours


def is_within_time_window(task: TaskDef, now: datetime, tz_name: str) -> bool:
    try:
        tz = zoneinfo.ZoneInfo(tz_name)
    except Exception:
        tz = dt_timezone.utc

    local_now = now.astimezone(tz)
    current_hour = local_now.hour

    # 禁止時間帯のチェック
    if task.denied_hours:
        denied = parse_hour_string(task.denied_hours)
        if current_hour in denied:
            return False

    # 許可時間帯のチェック
    if task.allowed_hours:
        allowed = parse_hour_string(task.allowed_hours)
        if current_hour not in allowed:
            return False

    return True


def run_scheduled_tasks(project_dir: Path) -> None:
    now = datetime.now(dt_timezone.utc)
    minutes = pending_minutes(now, _swap_last_tick(project_dir, now))
    tz_name = get_global_config(workspace_dir=project_dir).timezone
    tasks = load_project_tasks(project_dir)
    for toml_file, local_task in tasks:
        t = local_task.task
        if not t.active:
            continue

        # タスク固有のタイムゾーン、なければグローバル
        task_tz = t.timezone or tz_name

        suspension = get_suspension_status(t, now=now, tz_name=task_tz)
        if suspension.is_suspended:
            if suspension.is_invalid:
                print(
                    f"Skipping task '{t.name}' in {project_dir}: "
                    f"invalid suspended_until ({suspension.raw_until})"
                )
            continue

        # 時間帯枠のチェック
        if not is_within_time_window(t, now, task_tz):
            continue

        # 遅れて拾う予定は、予定時刻でも停止中・時間帯枠の外でないものに限る
        if not any(
            should_run(t.cron, minute, task_tz)
            and is_within_time_window(t, minute, task_tz)
            and not get_suspension_status(t, now=minute, tz_name=task_tz).is_suspended
            for minute in minutes
        ):
            continue

        # 今回はPython内のサブプロセスとして呼び出す
        execute_task(project_dir, local_task.task, task_file=toml_file)

    from .connectors.realtime_manager import manage_realtime_processes
    from .connectors.runner import run_connectors
    from .follow_up import tick as follow_up_tick
    from .quest import tick as quest_tick

    manage_realtime_processes(project_dir)
    run_connectors(project_dir)
    quest_tick(project_dir=project_dir)
    follow_up_tick(project_dir)
