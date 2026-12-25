#!/usr/bin/env python3
"""reminders.py — 独立、精确到分钟的 SQLite 定时提醒持久化数据库与调度器。

不依赖 AI 推理即可按分钟级 cron 准时触发提醒：
  * * * * * bash "$HOME/.config/my-muse-wechat/run-reminders.sh"

支持能力：
- SQLite 持久化 ($ILINK_DATA_DIR/reminders.db，权限 0600)
- 单次 (once)、每日 (daily)、每周指定星期 (weekly)、固定间隔 (interval)
- 延后 (snooze)、完成 (done)、取消 (cancel)、列表查询 (list)、发送记录 (history)
- 重要级别 (normal / high / critical) 与免打扰时段 (quiet hours)
- 过期策略 (skip / deliver) 与确定性幂等键 (task_id + scheduled_at)，彻底杜绝同日相同内容误去重
- 重要提醒在微信发送失败时自动走备用 Webhook 降级通道
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sqlite3
import sys
from pathlib import Path
from typing import Any

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

from _common import (  # noqa: E402
    TZ_SHANGHAI,
    chmod_safe,
    ensure_private_dir,
    get_data_dir,
    now_shanghai,
)
import push as push_tool  # noqa: E402

WEEKDAY_MAP = {
    "mon": 0, "1": 0, "周一": 0,
    "tue": 1, "2": 1, "周二": 1,
    "wed": 2, "3": 2, "周三": 2,
    "thu": 3, "4": 3, "周四": 3,
    "fri": 4, "5": 4, "周五": 4,
    "sat": 5, "6": 5, "周六": 5,
    "sun": 6, "7": 6, "0": 6, "周日": 6, "周天": 6,
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS reminders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    message TEXT NOT NULL,
    schedule_type TEXT NOT NULL,      -- once | daily | weekly | interval
    schedule_spec TEXT NOT NULL,      -- ISO / HH:MM / mon,wed@HH:MM / minutes
    priority TEXT NOT NULL DEFAULT 'normal',  -- normal | high | critical
    overdue_policy TEXT NOT NULL DEFAULT 'skip', -- skip | deliver
    max_overdue_mins INTEGER NOT NULL DEFAULT 60,
    next_run_at TEXT,                 -- ISO +08:00
    status TEXT NOT NULL DEFAULT 'active',    -- active | done | cancelled
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS reminder_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    reminder_id INTEGER NOT NULL,
    scheduled_at TEXT NOT NULL,
    executed_at TEXT NOT NULL,
    status TEXT NOT NULL,             -- sent | skipped_already_sent | token_expired | failed | fallback_sent | expired_skipped | quiet_deferred
    idem_key TEXT,
    detail TEXT,
    FOREIGN KEY (reminder_id) REFERENCES reminders(id)
);
"""


def db_path(data_dir: Path) -> Path:
    return data_dir / "reminders.db"


def connect_db(data_dir: Path) -> sqlite3.Connection:
    ensure_private_dir(data_dir)
    path = db_path(data_dir)
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    chmod_safe(path, 0o600)
    return conn


def parse_shanghai_dt(raw: str) -> dt.datetime:
    s = raw.strip().replace(" ", "T")
    parsed = dt.datetime.fromisoformat(s)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=TZ_SHANGHAI)
    return parsed.astimezone(TZ_SHANGHAI).replace(second=0, microsecond=0)


def parse_hhmm(spec: str) -> tuple[int, int]:
    parts = spec.strip().split(":")
    if len(parts) != 2:
        raise ValueError(f"时间格式应为 HH:MM，收到: {spec}")
    h, m = int(parts[0]), int(parts[1])
    if not (0 <= h <= 23 and 0 <= m <= 59):
        raise ValueError(f"时间越界: {spec}")
    return h, m


def parse_weekly_spec(spec: str) -> tuple[list[int], int, int]:
    if "@" not in spec:
        raise ValueError("weekly 规则格式应为 'mon,wed,fri@08:30'")
    days_raw, hhmm = spec.split("@", 1)
    h, m = parse_hhmm(hhmm)
    days: list[int] = []
    for tok in days_raw.split(","):
        key = tok.strip().lower()
        if key not in WEEKDAY_MAP:
            raise ValueError(f"无法识别的星期: {tok}")
        d = WEEKDAY_MAP[key]
        if d not in days:
            days.append(d)
    if not days:
        raise ValueError("weekly 规则至少需要一个星期几")
    return sorted(days), h, m


def compute_next_run(
    schedule_type: str,
    schedule_spec: str,
    after: dt.datetime,
    *,
    inclusive: bool = False,
) -> dt.datetime | None:
    ref = after.astimezone(TZ_SHANGHAI).replace(second=0, microsecond=0)

    if schedule_type == "once":
        target = parse_shanghai_dt(schedule_spec)
        if inclusive:
            return target if target >= ref else target
        return None

    if schedule_type == "daily":
        h, m = parse_hhmm(schedule_spec)
        cand = ref.replace(hour=h, minute=m)
        if (cand < ref) or (not inclusive and cand <= ref):
            cand += dt.timedelta(days=1)
        return cand

    if schedule_type == "weekly":
        days, h, m = parse_weekly_spec(schedule_spec)
        for offset in range(0, 8):
            cand = (ref + dt.timedelta(days=offset)).replace(hour=h, minute=m)
            if cand.weekday() in days:
                if (inclusive and cand >= ref) or (not inclusive and cand > ref):
                    return cand
        return None

    if schedule_type == "interval":
        mins = int(schedule_spec.strip())
        if mins <= 0:
            raise ValueError("interval 分钟数必须 > 0")
        return ref + dt.timedelta(minutes=mins)

    raise ValueError(f"不支持的 schedule_type: {schedule_type}")


def in_quiet_hours(now: dt.datetime, quiet_start: str | None, quiet_end: str | None) -> bool:
    if not quiet_start or not quiet_end:
        return False
    sh, sm = parse_hhmm(quiet_start)
    eh, em = parse_hhmm(quiet_end)
    cur = now.hour * 60 + now.minute
    start = sh * 60 + sm
    end = eh * 60 + em
    if start == end:
        return False
    if start < end:
        return start <= cur < end
    return cur >= start or cur < end


def add_reminder(
    conn: sqlite3.Connection,
    *,
    title: str,
    message: str,
    schedule_type: str,
    schedule_spec: str,
    priority: str = "normal",
    overdue_policy: str = "skip",
    max_overdue_mins: int = 60,
    now: dt.datetime | None = None,
) -> int:
    current = (now or now_shanghai()).astimezone(TZ_SHANGHAI).replace(second=0, microsecond=0)
    next_dt = compute_next_run(schedule_type, schedule_spec, current, inclusive=True)
    if next_dt is None:
        raise ValueError("无法计算下一次触发时间")
    ts = current.isoformat(timespec="seconds")
    cur = conn.execute(
        """
        INSERT INTO reminders
            (title, message, schedule_type, schedule_spec, priority,
             overdue_policy, max_overdue_mins, next_run_at, status, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?)
        """,
        (
            title.strip(),
            message.strip(),
            schedule_type,
            schedule_spec.strip(),
            priority,
            overdue_policy,
            max_overdue_mins,
            next_dt.isoformat(timespec="seconds"),
            ts,
            ts,
        ),
    )
    conn.commit()
    return int(cur.lastrowid)


def list_reminders(conn: sqlite3.Connection, *, include_all: bool = False) -> list[dict[str, Any]]:
    if include_all:
        rows = conn.execute("SELECT * FROM reminders ORDER BY id ASC").fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM reminders WHERE status = 'active' ORDER BY next_run_at ASC, id ASC"
        ).fetchall()
    return [dict(r) for r in rows]


def snooze_reminder(
    conn: sqlite3.Connection,
    reminder_id: int,
    minutes: int = 10,
    *,
    now: dt.datetime | None = None,
) -> str:
    if minutes <= 0:
        raise ValueError("延后分钟数必须 > 0")
    current = (now or now_shanghai()).astimezone(TZ_SHANGHAI).replace(second=0, microsecond=0)
    new_time = (current + dt.timedelta(minutes=minutes)).isoformat(timespec="seconds")
    cur = conn.execute(
        "UPDATE reminders SET next_run_at = ?, status = 'active', updated_at = ? WHERE id = ?",
        (new_time, current.isoformat(timespec="seconds"), reminder_id),
    )
    conn.commit()
    if cur.rowcount == 0:
        raise ValueError(f"未找到提醒 #{reminder_id}")
    return new_time


def set_status(
    conn: sqlite3.Connection,
    reminder_id: int,
    new_status: str,
    *,
    now: dt.datetime | None = None,
) -> None:
    current = (now or now_shanghai()).astimezone(TZ_SHANGHAI)
    cur = conn.execute(
        "UPDATE reminders SET status = ?, updated_at = ? WHERE id = ?",
        (new_status, current.isoformat(timespec="seconds"), reminder_id),
    )
    conn.commit()
    if cur.rowcount == 0:
        raise ValueError(f"未找到提醒 #{reminder_id}")


def run_due_reminders(
    conn: sqlite3.Connection,
    data_dir: Path,
    *,
    now: dt.datetime | None = None,
    quiet_start: str | None = None,
    quiet_end: str | None = None,
    ilink_path: str | None = None,
    fallback_webhook: str = "",
    dry_run: bool = False,
) -> list[dict[str, Any]]:
    current = (now or now_shanghai()).astimezone(TZ_SHANGHAI).replace(second=0, microsecond=0)
    now_iso = current.isoformat(timespec="seconds")
    rows = conn.execute(
        "SELECT * FROM reminders WHERE status = 'active' AND next_run_at IS NOT NULL ORDER BY next_run_at ASC"
    ).fetchall()

    results: list[dict[str, Any]] = []
    for row in rows:
        due_dt = parse_shanghai_dt(row["next_run_at"])
        if due_dt > current:
            continue

        rid = int(row["id"])
        overdue_mins = int((current - due_dt).total_seconds() // 60)

        # 1. 过期处理
        if row["overdue_policy"] == "skip" and overdue_mins > int(row["max_overdue_mins"]):
            next_dt = compute_next_run(row["schedule_type"], row["schedule_spec"], current, inclusive=False)
            new_status = "active" if next_dt else "done"
            conn.execute(
                "UPDATE reminders SET next_run_at = ?, status = ?, updated_at = ? WHERE id = ?",
                (next_dt.isoformat(timespec="seconds") if next_dt else None, new_status, now_iso, rid),
            )
            conn.execute(
                "INSERT INTO reminder_runs (reminder_id, scheduled_at, executed_at, status, detail) VALUES (?, ?, ?, ?, ?)",
                (rid, row["next_run_at"], now_iso, "expired_skipped", f"overdue={overdue_mins}m"),
            )
            conn.commit()
            results.append({"id": rid, "status": "expired_skipped", "overdue_mins": overdue_mins})
            continue

        # 2. 免打扰检查（critical 优先放行）
        if row["priority"] != "critical" and in_quiet_hours(current, quiet_start, quiet_end):
            results.append({"id": rid, "status": "quiet_deferred"})
            continue

        # 3. 构造独立幂等键并通过 tools/push.py 发送
        task_id = f"rem-{rid}"
        scheduled_at = row["next_run_at"]
        push_argv = [
            "--data-dir", str(data_dir),
            "--title", row["title"],
            "--item", row["message"],
            "--task-id", task_id,
            "--scheduled-at", scheduled_at,
            "--msg-type", f"reminder-{row['priority']}",
            "--json",
        ]
        if ilink_path:
            push_argv.extend(["--ilink", ilink_path])
        if fallback_webhook and row["priority"] in ("high", "critical"):
            push_argv.extend(["--fallback-webhook", fallback_webhook])
        if dry_run:
            push_argv.append("--dry-run")

        # 捕获 push.main 输出
        import contextlib
        import io

        out_buf, err_buf = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
            rc = push_tool.main(push_argv)

        raw_out = out_buf.getvalue().strip()
        raw_err = err_buf.getvalue().strip()
        parsed: dict[str, Any] = {}
        if raw_out:
            try:
                parsed = json.loads(raw_out)
            except json.JSONDecodeError:
                parsed = {"detail": raw_out}

        run_status = parsed.get("status") or ("sent" if rc == 0 else "failed")
        idem_key = parsed.get("key")
        detail = parsed.get("detail") or raw_err

        if not dry_run:
            # 仅在发送成功、已去重或备用通道成功时推进下一次触发时间；
            # token_expired 或临时失败时不静默推进单次任务，保留记录供告警/排查。
            if run_status in ("sent", "skipped_already_sent", "fallback_sent"):
                next_dt = compute_next_run(row["schedule_type"], row["schedule_spec"], current, inclusive=False)
                new_status = "active" if next_dt else "done"
                conn.execute(
                    "UPDATE reminders SET next_run_at = ?, status = ?, updated_at = ? WHERE id = ?",
                    (next_dt.isoformat(timespec="seconds") if next_dt else None, new_status, now_iso, rid),
                )
            elif run_status == "token_expired" and row["schedule_type"] != "once":
                # 周期任务在 token 过期时避免每分钟死循环刷接口：推到下一轮并记录 token_expired
                next_dt = compute_next_run(row["schedule_type"], row["schedule_spec"], current, inclusive=False)
                conn.execute(
                    "UPDATE reminders SET next_run_at = ?, updated_at = ? WHERE id = ?",
                    (next_dt.isoformat(timespec="seconds") if next_dt else None, now_iso, rid),
                )

            conn.execute(
                """
                INSERT INTO reminder_runs (reminder_id, scheduled_at, executed_at, status, idem_key, detail)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (rid, scheduled_at, now_iso, run_status, idem_key, (detail or "")[:300]),
            )
            conn.commit()

        results.append(
            {
                "id": rid,
                "title": row["title"],
                "scheduled_at": scheduled_at,
                "status": run_status,
                "key": idem_key,
                "returncode": rc,
            }
        )
    return results


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="独立 SQLite 定时提醒管理器与分钟级调度器")
    parser.add_argument("--data-dir", help="覆盖 ILINK_DATA_DIR")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_add = sub.add_parser("add", help="新增提醒")
    p_add.add_argument("--title", required=True, help="提醒标题")
    p_add.add_argument("--message", required=True, help="提醒正文")
    p_add.add_argument("--type", dest="schedule_type", choices=["once", "daily", "weekly", "interval"], required=True)
    p_add.add_argument("--spec", required=True, help="once: YYYY-MM-DD HH:MM | daily: HH:MM | weekly: mon,wed@HH:MM | interval: 分钟数")
    p_add.add_argument("--priority", choices=["normal", "high", "critical"], default="normal")
    p_add.add_argument("--overdue-policy", choices=["skip", "deliver"], default="skip")
    p_add.add_argument("--max-overdue-mins", type=int, default=60)

    p_list = sub.add_parser("list", help="查看提醒列表")
    p_list.add_argument("--all", action="store_true", help="包含已完成/已取消")
    p_list.add_argument("--json", action="store_true", help="输出 JSON")

    p_snooze = sub.add_parser("snooze", help="延后提醒")
    p_snooze.add_argument("id", type=int)
    p_snooze.add_argument("--minutes", type=int, default=10)

    p_done = sub.add_parser("done", help="标记已完成")
    p_done.add_argument("id", type=int)

    p_cancel = sub.add_parser("cancel", help="取消提醒")
    p_cancel.add_argument("id", type=int)

    p_run = sub.add_parser("run-due", help="检查并触发所有到期提醒（供 1 分钟 cron 调用）")
    p_run.add_argument("--quiet-start", default=os.environ.get("REMINDER_QUIET_START", ""))
    p_run.add_argument("--quiet-end", default=os.environ.get("REMINDER_QUIET_END", ""))
    p_run.add_argument("--ilink", help="覆盖 ilink.py 路径")
    p_run.add_argument("--fallback-webhook", default=os.environ.get("PUSH_FALLBACK_WEBHOOK", ""))
    p_run.add_argument("--dry-run", action="store_true")

    p_hist = sub.add_parser("history", help="查看最近执行历史")
    p_hist.add_argument("--limit", type=int, default=20)

    args = parser.parse_args(argv)
    data_dir = get_data_dir(args.data_dir)
    conn = connect_db(data_dir)

    try:
        if args.cmd == "add":
            rid = add_reminder(
                conn,
                title=args.title,
                message=args.message,
                schedule_type=args.schedule_type,
                schedule_spec=args.spec,
                priority=args.priority,
                overdue_policy=args.overdue_policy,
                max_overdue_mins=args.max_overdue_mins,
            )
            row = dict(conn.execute("SELECT * FROM reminders WHERE id = ?", (rid,)).fetchone())
            print(json.dumps(row, ensure_ascii=False))
            return 0

        if args.cmd == "list":
            rows = list_reminders(conn, include_all=args.all)
            if args.json:
                print(json.dumps(rows, ensure_ascii=False, indent=2))
            elif not rows:
                print("当前没有活跃的定时提醒。")
            else:
                for r in rows:
                    print(
                        f"#{r['id']} [{r['status']}/{r['priority']}] {r['title']} — {r['message']} "
                        f"({r['schedule_type']}:{r['schedule_spec']}, 下次: {r['next_run_at']})"
                    )
            return 0

        if args.cmd == "snooze":
            new_time = snooze_reminder(conn, args.id, args.minutes)
            print(f"SNOOZED #{args.id} -> {new_time}")
            return 0

        if args.cmd == "done":
            set_status(conn, args.id, "done")
            print(f"DONE #{args.id}")
            return 0

        if args.cmd == "cancel":
            set_status(conn, args.id, "cancelled")
            print(f"CANCELLED #{args.id}")
            return 0

        if args.cmd == "run-due":
            res = run_due_reminders(
                conn,
                data_dir,
                quiet_start=args.quiet_start or None,
                quiet_end=args.quiet_end or None,
                ilink_path=args.ilink,
                fallback_webhook=args.fallback_webhook,
                dry_run=args.dry_run,
            )
            print(json.dumps(res, ensure_ascii=False))
            return 0

        if args.cmd == "history":
            rows = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM reminder_runs ORDER BY id DESC LIMIT ?", (args.limit,)
                ).fetchall()
            ]
            print(json.dumps(rows, ensure_ascii=False, indent=2))
            return 0
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
