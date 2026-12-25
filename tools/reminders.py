#!/usr/bin/env python3
"""reminders.py — 独立、精确到分钟的 SQLite 定时提醒持久化数据库与调度器。

核心特性：
- 事务性版本迁移 (PRAGMA user_version = 2)：先建基础表 -> 补齐新字段 -> 再建索引，兼容旧版 DB 无损升级
- 原始计划时间 (scheduled_at) 与重试时间 (next_run_at) 分离，同一次提醒固定 occurrence_id 与幂等键
- 乐观锁版本号 (version) + 原子租约认领 (BEGIN IMMEDIATE)，发送中被用户取消/完成/延后的提醒绝不被回写覆盖
- 逐任务异常隔离覆盖原子认领与执行全路径
- --dry-run 只读零写入（兼容未升级旧库只读预演）
- 区分明确失败与超时不确定结果 (uncertain_outcome)，避免网络超时引发重复投递
- 免打扰自动顺延至 quiet_end（不与过期策略冲突），支持 history / prune 清理
"""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import io
import json
import os
import sqlite3
import sys
import uuid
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

SCHEMA_VERSION = 2

WEEKDAY_MAP = {
    "mon": 0, "1": 0, "周一": 0,
    "tue": 1, "2": 1, "周二": 1,
    "wed": 2, "3": 2, "周三": 2,
    "thu": 3, "4": 3, "周四": 3,
    "fri": 4, "5": 4, "周五": 4,
    "sat": 5, "6": 5, "周六": 5,
    "sun": 6, "7": 6, "0": 6, "周日": 6, "周天": 6,
}

# 仅基础建表（不含依赖新列的索引），确保旧版 DB 先迁移再建索引
BASE_SCHEMA = """
CREATE TABLE IF NOT EXISTS reminders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    message TEXT NOT NULL,
    schedule_type TEXT NOT NULL,
    schedule_spec TEXT NOT NULL,
    priority TEXT NOT NULL DEFAULT 'normal',
    overdue_policy TEXT NOT NULL DEFAULT 'skip',
    max_overdue_mins INTEGER NOT NULL DEFAULT 60,
    next_run_at TEXT,
    status TEXT NOT NULL DEFAULT 'active',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS reminder_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    reminder_id INTEGER NOT NULL,
    scheduled_at TEXT NOT NULL,
    executed_at TEXT NOT NULL,
    status TEXT NOT NULL,
    idem_key TEXT,
    detail TEXT,
    FOREIGN KEY (reminder_id) REFERENCES reminders(id)
);
"""

MIGRATION_COLUMNS = {
    "claimed_by": "TEXT",
    "claimed_at": "TEXT",
    "lease_until": "TEXT",
    "retry_count": "INTEGER NOT NULL DEFAULT 0",
    "max_retries": "INTEGER NOT NULL DEFAULT 3",
    "last_error": "TEXT",
    "deferred_from": "TEXT",
    "scheduled_at": "TEXT",
    "occurrence_id": "TEXT",
    "version": "INTEGER NOT NULL DEFAULT 1",
}

INDEX_SQL = (
    "CREATE INDEX IF NOT EXISTS idx_reminders_due ON reminders(status, next_run_at, lease_until)",
    "CREATE INDEX IF NOT EXISTS idx_reminder_runs_rid_exec ON reminder_runs(reminder_id, executed_at)",
)

FAILURE_STATUSES = frozenset({
    "failed", "failed_permanent", "token_expired", "config_error", "error", "uncertain_outcome"
})


def db_path(data_dir: Path) -> Path:
    return data_dir / "reminders.db"


def _table_columns(conn: sqlite3.Connection, table: str = "reminders") -> set[str]:
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def _migrate_db(conn: sqlite3.Connection) -> None:
    """事务化升级数据库结构：建基础表 -> 补列 -> 回填 -> 建索引 -> 更新 user_version。"""
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.executescript(BASE_SCHEMA)
        existing = _table_columns(conn, "reminders")
        for col, ddl in MIGRATION_COLUMNS.items():
            if col not in existing:
                conn.execute(f"ALTER TABLE reminders ADD COLUMN {col} {ddl}")
        # 回填旧库缺失的 scheduled_at 与 occurrence_id
        conn.execute(
            "UPDATE reminders SET scheduled_at = next_run_at WHERE scheduled_at IS NULL AND next_run_at IS NOT NULL"
        )
        conn.execute(
            "UPDATE reminders SET occurrence_id = 'occ-' || id || '-' || scheduled_at "
            "WHERE occurrence_id IS NULL AND scheduled_at IS NOT NULL"
        )
        for idx_stmt in INDEX_SQL:
            conn.execute(idx_stmt)
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def connect_db(data_dir: Path, *, readonly: bool = False) -> sqlite3.Connection:
    path = db_path(data_dir)
    if readonly:
        uri = f"file:{path.as_posix()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=5.0)
        conn.row_factory = sqlite3.Row
        return conn

    ensure_private_dir(data_dir)
    conn = sqlite3.connect(str(path), timeout=10.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 5000")
    _migrate_db(conn)
    chmod_safe(path, 0o600)
    return conn


@contextlib.contextmanager
def _process_lock(data_dir: Path, enabled: bool):
    if not enabled:
        yield True
        return
    ensure_private_dir(data_dir)
    lock_path = data_dir / "reminders.lock"
    fh = open(lock_path, "a+", encoding="utf-8")
    chmod_safe(lock_path, 0o600)
    acquired = False
    try:
        if os.name == "nt":
            import msvcrt

            try:
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                acquired = True
            except OSError:
                acquired = False
        else:
            import fcntl

            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
            except OSError:
                acquired = False
        yield acquired
    finally:
        if acquired:
            try:
                if os.name == "nt":
                    import msvcrt

                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        fh.close()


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
        return target if inclusive else None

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


def next_quiet_end(now: dt.datetime, quiet_end: str) -> dt.datetime:
    eh, em = parse_hhmm(quiet_end)
    ref = now.astimezone(TZ_SHANGHAI).replace(second=0, microsecond=0)
    cand = ref.replace(hour=eh, minute=em)
    if cand <= ref:
        cand += dt.timedelta(days=1)
    return cand


def _make_occurrence_id(rid: int, scheduled_iso: str) -> str:
    return f"occ-{rid}-{scheduled_iso}"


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
    max_retries: int = 3,
    now: dt.datetime | None = None,
) -> int:
    current = (now or now_shanghai()).astimezone(TZ_SHANGHAI).replace(second=0, microsecond=0)
    next_dt = compute_next_run(schedule_type, schedule_spec, current, inclusive=True)
    if next_dt is None:
        raise ValueError("无法计算下一次触发时间")
    ts = current.isoformat(timespec="seconds")
    sched_iso = next_dt.isoformat(timespec="seconds")
    conn.execute("BEGIN IMMEDIATE")
    try:
        cur = conn.execute(
            """
            INSERT INTO reminders
                (title, message, schedule_type, schedule_spec, priority,
                 overdue_policy, max_overdue_mins, max_retries,
                 next_run_at, scheduled_at, status, version, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', 1, ?, ?)
            """,
            (
                title.strip(),
                message.strip(),
                schedule_type,
                schedule_spec.strip(),
                priority,
                overdue_policy,
                max_overdue_mins,
                max_retries,
                sched_iso,
                sched_iso,
                ts,
                ts,
            ),
        )
        rid = int(cur.lastrowid)
        conn.execute(
            "UPDATE reminders SET occurrence_id = ? WHERE id = ?",
            (_make_occurrence_id(rid, sched_iso), rid),
        )
        conn.commit()
        return rid
    except Exception:
        conn.rollback()
        raise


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
    conn.execute("BEGIN IMMEDIATE")
    try:
        cur = conn.execute(
            """
            UPDATE reminders
            SET next_run_at = ?, scheduled_at = ?, occurrence_id = ?,
                status = 'active', claimed_by = NULL, claimed_at = NULL,
                lease_until = NULL, retry_count = 0, deferred_from = NULL,
                version = version + 1, updated_at = ?
            WHERE id = ?
            """,
            (
                new_time,
                new_time,
                _make_occurrence_id(reminder_id, new_time),
                current.isoformat(timespec="seconds"),
                reminder_id,
            ),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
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
    conn.execute("BEGIN IMMEDIATE")
    try:
        cur = conn.execute(
            """
            UPDATE reminders
            SET status = ?, claimed_by = NULL, claimed_at = NULL, lease_until = NULL,
                version = version + 1, updated_at = ?
            WHERE id = ?
            """,
            (new_status, current.isoformat(timespec="seconds"), reminder_id),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    if cur.rowcount == 0:
        raise ValueError(f"未找到提醒 #{reminder_id}")


def prune_history(
    conn: sqlite3.Connection,
    *,
    max_days: int = 30,
    max_rows: int = 1000,
    now: dt.datetime | None = None,
) -> dict[str, int]:
    current = (now or now_shanghai()).astimezone(TZ_SHANGHAI)
    cutoff = (current - dt.timedelta(days=max_days)).isoformat(timespec="seconds")
    conn.execute("BEGIN IMMEDIATE")
    try:
        cur1 = conn.execute("DELETE FROM reminder_runs WHERE executed_at < ?", (cutoff,))
        runs_deleted = cur1.rowcount
        if max_rows > 0:
            cur2 = conn.execute(
                """
                DELETE FROM reminder_runs
                WHERE id NOT IN (SELECT id FROM reminder_runs ORDER BY id DESC LIMIT ?)
                """,
                (max_rows,),
            )
            runs_deleted += cur2.rowcount
        cur3 = conn.execute(
            "DELETE FROM reminders WHERE status IN ('done', 'cancelled', 'failed') AND updated_at < ?",
            (cutoff,),
        )
        reminders_deleted = cur3.rowcount
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return {"runs_deleted": runs_deleted, "reminders_deleted": reminders_deleted}


def _atomic_claim(
    conn: sqlite3.Connection,
    reminder_id: int,
    *,
    worker_id: str,
    now_iso: str,
    lease_until_iso: str,
) -> tuple[bool, int]:
    """原子认领任务租约并返回 (是否成功, 认领时的 version)。"""
    conn.execute("BEGIN IMMEDIATE")
    try:
        cur = conn.execute(
            """
            UPDATE reminders
            SET claimed_by = ?, claimed_at = ?, lease_until = ?
            WHERE id = ?
              AND status = 'active'
              AND next_run_at IS NOT NULL
              AND next_run_at <= ?
              AND (lease_until IS NULL OR lease_until <= ?)
            """,
            (worker_id, now_iso, lease_until_iso, reminder_id, now_iso, now_iso),
        )
        if cur.rowcount != 1:
            conn.commit()
            return False, 0
        ver_row = conn.execute("SELECT version FROM reminders WHERE id = ?", (reminder_id,)).fetchone()
        conn.commit()
        return True, int(ver_row[0]) if ver_row else 1
    except Exception:
        conn.rollback()
        raise


def _cas_update_reminder(
    conn: sqlite3.Connection,
    reminder_id: int,
    *,
    worker_id: str,
    expected_version: int,
    updates: dict[str, Any],
) -> bool:
    """带 status='active' + claimed_by + version 乐观锁的条件回写，防止覆盖用户取消/延后操作。"""
    set_clauses = [f"{k} = ?" for k in updates.keys()]
    set_clauses.append("version = version + 1")
    params = list(updates.values()) + [reminder_id, worker_id, expected_version]
    sql = (
        f"UPDATE reminders SET {', '.join(set_clauses)} "
        "WHERE id = ? AND status = 'active' AND claimed_by = ? AND version = ?"
    )
    conn.execute("BEGIN IMMEDIATE")
    try:
        cur = conn.execute(sql, params)
        conn.commit()
        return cur.rowcount == 1
    except Exception:
        conn.rollback()
        raise


def _record_run(
    conn: sqlite3.Connection,
    reminder_id: int,
    scheduled_at: str,
    executed_at: str,
    status: str,
    idem_key: str | None = None,
    detail: str = "",
) -> None:
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(
            """
            INSERT INTO reminder_runs (reminder_id, scheduled_at, executed_at, status, idem_key, detail)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (reminder_id, scheduled_at, executed_at, status, idem_key, (detail or "")[:300]),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise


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
    lease_seconds: int = 120,
    use_process_lock: bool = True,
) -> list[dict[str, Any]]:
    current = (now or now_shanghai()).astimezone(TZ_SHANGHAI).replace(second=0, microsecond=0)
    now_iso = current.isoformat(timespec="seconds")
    lease_until_iso = (current + dt.timedelta(seconds=lease_seconds)).isoformat(timespec="seconds")
    worker_id = f"w-{os.getpid()}-{uuid.uuid4().hex[:8]}"

    with _process_lock(data_dir, enabled=(use_process_lock and not dry_run)) as locked:
        if not locked:
            return []

        cols = _table_columns(conn, "reminders")
        has_lease = "lease_until" in cols

        if has_lease:
            candidates = conn.execute(
                """
                SELECT * FROM reminders
                WHERE status = 'active'
                  AND next_run_at IS NOT NULL
                  AND next_run_at <= ?
                  AND (lease_until IS NULL OR lease_until <= ?)
                ORDER BY next_run_at ASC, id ASC
                """,
                (now_iso, now_iso),
            ).fetchall()
        else:
            # 兼容未升级旧库上的只读 --dry-run
            candidates = conn.execute(
                """
                SELECT * FROM reminders
                WHERE status = 'active'
                  AND next_run_at IS NOT NULL
                  AND next_run_at <= ?
                ORDER BY next_run_at ASC, id ASC
                """,
                (now_iso,),
            ).fetchall()

        results: list[dict[str, Any]] = []
        for raw_row in candidates:
            row = dict(raw_row)
            rid = int(row["id"])
            title = row["title"]
            next_attempt_at = row["next_run_at"]
            orig_scheduled_at = row.get("scheduled_at") or next_attempt_at
            occurrence_id = row.get("occurrence_id") or _make_occurrence_id(rid, orig_scheduled_at)
            claimed_version = int(row.get("version") or 1)
            claimed = False

            try:
                # 原子认领纳入逐任务异常隔离
                if not dry_run:
                    claimed, claimed_version = _atomic_claim(
                        conn,
                        rid,
                        worker_id=worker_id,
                        now_iso=now_iso,
                        lease_until_iso=lease_until_iso,
                    )
                    if not claimed:
                        continue

                attempt_dt = parse_shanghai_dt(next_attempt_at)
                overdue_mins = int((current - attempt_dt).total_seconds() // 60)

                # 1. 免打扰检查（优先于过期跳过，critical 穿透）
                if row["priority"] != "critical" and in_quiet_hours(current, quiet_start, quiet_end):
                    defer_to = next_quiet_end(current, quiet_end).isoformat(timespec="seconds")
                    if not dry_run:
                        updated = _cas_update_reminder(
                            conn,
                            rid,
                            worker_id=worker_id,
                            expected_version=claimed_version,
                            updates={
                                "next_run_at": defer_to,
                                "deferred_from": row.get("deferred_from") or orig_scheduled_at,
                                "claimed_by": None,
                                "claimed_at": None,
                                "lease_until": None,
                                "updated_at": now_iso,
                            },
                        )
                        _record_run(
                            conn,
                            rid,
                            orig_scheduled_at,
                            now_iso,
                            "quiet_deferred" if updated else "stale_write_skipped",
                            detail=f"deferred_to={defer_to}",
                        )
                    results.append(
                        {"id": rid, "title": title, "status": "quiet_deferred", "deferred_to": defer_to}
                    )
                    continue

                # 2. 过期跳过策略（dry-run 零写入）
                if row["overdue_policy"] == "skip" and overdue_mins > int(row["max_overdue_mins"]):
                    next_dt = compute_next_run(row["schedule_type"], row["schedule_spec"], current, inclusive=False)
                    if not dry_run:
                        next_iso = next_dt.isoformat(timespec="seconds") if next_dt else None
                        new_status = "active" if next_dt else "done"
                        updated = _cas_update_reminder(
                            conn,
                            rid,
                            worker_id=worker_id,
                            expected_version=claimed_version,
                            updates={
                                "next_run_at": next_iso,
                                "scheduled_at": next_iso,
                                "occurrence_id": _make_occurrence_id(rid, next_iso) if next_iso else None,
                                "status": new_status,
                                "deferred_from": None,
                                "claimed_by": None,
                                "claimed_at": None,
                                "lease_until": None,
                                "retry_count": 0,
                                "updated_at": now_iso,
                            },
                        )
                        _record_run(
                            conn,
                            rid,
                            orig_scheduled_at,
                            now_iso,
                            "expired_skipped" if updated else "stale_write_skipped",
                            detail=f"overdue={overdue_mins}m",
                        )
                    results.append(
                        {"id": rid, "title": title, "status": "expired_skipped", "overdue_mins": overdue_mins}
                    )
                    continue

                # 3. 使用固定 occurrence_id 与原始 scheduled_at 生成稳定幂等键
                logical_slot = row.get("deferred_from") or orig_scheduled_at
                push_argv = [
                    "--data-dir", str(data_dir),
                    "--title", title,
                    "--item", row["message"],
                    "--task-id", occurrence_id,
                    "--scheduled-at", logical_slot,
                    "--msg-type", f"reminder-{row['priority']}",
                    "--json",
                ]
                if ilink_path:
                    push_argv.extend(["--ilink", ilink_path])
                if row["priority"] in ("high", "critical") and fallback_webhook:
                    push_argv.extend(["--fallback-webhook", fallback_webhook])
                else:
                    push_argv.append("--no-fallback")
                if dry_run:
                    push_argv.append("--dry-run")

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

                if rc == 2:
                    run_status = "config_error"
                else:
                    run_status = parsed.get("status") or ("sent" if rc == 0 else "failed")
                idem_key = parsed.get("key")
                detail = parsed.get("detail") or raw_err

                if not dry_run:
                    if run_status in ("sent", "skipped_already_sent", "fallback_sent"):
                        next_dt = compute_next_run(row["schedule_type"], row["schedule_spec"], current, inclusive=False)
                        next_iso = next_dt.isoformat(timespec="seconds") if next_dt else None
                        updates: dict[str, Any] = {
                            "next_run_at": next_iso,
                            "scheduled_at": next_iso,
                            "occurrence_id": _make_occurrence_id(rid, next_iso) if next_iso else None,
                            "status": "active" if next_dt else "done",
                            "deferred_from": None,
                            "claimed_by": None,
                            "claimed_at": None,
                            "lease_until": None,
                            "retry_count": 0,
                            "last_error": None,
                            "updated_at": now_iso,
                        }
                    elif run_status in ("token_expired", "config_error", "uncertain_outcome"):
                        # token 过期 / 配置错误 / 超时结果未知：不做盲目重试，推进周期任务或暂停单次任务
                        next_dt = (
                            compute_next_run(row["schedule_type"], row["schedule_spec"], current, inclusive=False)
                            if row["schedule_type"] != "once"
                            else None
                        )
                        next_iso = next_dt.isoformat(timespec="seconds") if next_dt else None
                        updates = {
                            "next_run_at": next_iso,
                            "scheduled_at": next_iso,
                            "occurrence_id": _make_occurrence_id(rid, next_iso) if next_iso else None,
                            "status": "active" if next_dt else "failed",
                            "claimed_by": None,
                            "claimed_at": None,
                            "lease_until": None,
                            "last_error": (detail or run_status)[:300],
                            "updated_at": now_iso,
                        }
                    else:
                        # 明确失败：指数退避重试，只改 next_run_at，严格保留 scheduled_at 与 occurrence_id！
                        retries = int(row.get("retry_count") or 0) + 1
                        max_retries = int(row.get("max_retries") or 3)
                        if retries < max_retries:
                            backoff_mins = 2 ** retries
                            retry_at = (current + dt.timedelta(minutes=backoff_mins)).isoformat(timespec="seconds")
                            updates = {
                                "next_run_at": retry_at,
                                "retry_count": retries,
                                "last_error": (detail or "failed")[:300],
                                "claimed_by": None,
                                "claimed_at": None,
                                "lease_until": None,
                                "updated_at": now_iso,
                            }
                        else:
                            run_status = "failed_permanent"
                            next_dt = (
                                compute_next_run(row["schedule_type"], row["schedule_spec"], current, inclusive=False)
                                if row["schedule_type"] != "once"
                                else None
                            )
                            next_iso = next_dt.isoformat(timespec="seconds") if next_dt else None
                            updates = {
                                "next_run_at": next_iso,
                                "scheduled_at": next_iso,
                                "occurrence_id": _make_occurrence_id(rid, next_iso) if next_iso else None,
                                "status": "active" if next_dt else "failed",
                                "retry_count": 0,
                                "last_error": (detail or "max_retries_exceeded")[:300],
                                "claimed_by": None,
                                "claimed_at": None,
                                "lease_until": None,
                                "updated_at": now_iso,
                            }

                    updated = _cas_update_reminder(
                        conn,
                        rid,
                        worker_id=worker_id,
                        expected_version=claimed_version,
                        updates=updates,
                    )
                    logged_status = run_status if updated else "stale_write_skipped"
                    _record_run(
                        conn,
                        rid,
                        orig_scheduled_at,
                        now_iso,
                        logged_status,
                        idem_key=idem_key,
                        detail=detail,
                    )

                results.append(
                    {
                        "id": rid,
                        "title": title,
                        "scheduled_at": orig_scheduled_at,
                        "occurrence_id": occurrence_id,
                        "status": run_status,
                        "key": idem_key,
                        "returncode": rc,
                    }
                )
            except Exception as exc:
                err_text = f"{type(exc).__name__}: {exc}"
                if not dry_run:
                    try:
                        if claimed:
                            _cas_update_reminder(
                                conn,
                                rid,
                                worker_id=worker_id,
                                expected_version=claimed_version,
                                updates={
                                    "claimed_by": None,
                                    "claimed_at": None,
                                    "lease_until": None,
                                    "last_error": err_text[:300],
                                    "updated_at": now_iso,
                                },
                            )
                        _record_run(conn, rid, orig_scheduled_at, now_iso, "error", detail=err_text)
                    except Exception:
                        pass
                results.append(
                    {"id": rid, "title": title, "scheduled_at": orig_scheduled_at, "status": "error", "detail": err_text}
                )
        return results


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="独立 SQLite 定时提醒管理器与分钟级调度器")
    parser.add_argument("--data-dir", help="覆盖 ILINK_DATA_DIR")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_add = sub.add_parser("add", help="新增提醒")
    p_add.add_argument("--title", required=True)
    p_add.add_argument("--message", required=True)
    p_add.add_argument("--type", dest="schedule_type", choices=["once", "daily", "weekly", "interval"], required=True)
    p_add.add_argument("--spec", required=True)
    p_add.add_argument("--priority", choices=["normal", "high", "critical"], default="normal")
    p_add.add_argument("--overdue-policy", choices=["skip", "deliver"], default="skip")
    p_add.add_argument("--max-overdue-mins", type=int, default=60)
    p_add.add_argument("--max-retries", type=int, default=3)

    p_list = sub.add_parser("list", help="查看提醒列表")
    p_list.add_argument("--all", action="store_true")
    p_list.add_argument("--json", action="store_true")

    p_snooze = sub.add_parser("snooze", help="延后提醒")
    p_snooze.add_argument("id", type=int)
    p_snooze.add_argument("--minutes", type=int, default=10)

    p_done = sub.add_parser("done", help="标记已完成")
    p_done.add_argument("id", type=int)

    p_cancel = sub.add_parser("cancel", help="取消提醒")
    p_cancel.add_argument("id", type=int)

    p_run = sub.add_parser("run-due", help="检查并触发所有到期提醒")
    p_run.add_argument("--quiet-start", default=os.environ.get("REMINDER_QUIET_START", ""))
    p_run.add_argument("--quiet-end", default=os.environ.get("REMINDER_QUIET_END", ""))
    p_run.add_argument("--ilink")
    p_run.add_argument("--fallback-webhook", default=os.environ.get("PUSH_FALLBACK_WEBHOOK", ""))
    p_run.add_argument("--now")
    p_run.add_argument("--dry-run", action="store_true")

    p_hist = sub.add_parser("history", help="查看最近执行历史")
    p_hist.add_argument("--limit", type=int, default=20)

    p_prune = sub.add_parser("prune", help="清理过旧执行记录与终结任务")
    p_prune.add_argument("--days", type=int, default=30)
    p_prune.add_argument("--max-rows", type=int, default=1000)

    args = parser.parse_args(argv)
    data_dir = get_data_dir(args.data_dir)

    if args.cmd == "run-due" and args.dry_run and not db_path(data_dir).is_file():
        print("[]")
        return 0

    readonly = args.cmd == "run-due" and args.dry_run
    conn = connect_db(data_dir, readonly=readonly)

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
                max_retries=args.max_retries,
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
            override_now = parse_shanghai_dt(args.now) if args.now else None
            res = run_due_reminders(
                conn,
                data_dir,
                now=override_now,
                quiet_start=args.quiet_start or None,
                quiet_end=args.quiet_end or None,
                ilink_path=args.ilink,
                fallback_webhook=args.fallback_webhook,
                dry_run=args.dry_run,
            )
            print(json.dumps(res, ensure_ascii=False))
            has_failure = any(r.get("status") in FAILURE_STATUSES for r in res)
            return 1 if has_failure else 0

        if args.cmd == "history":
            rows = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM reminder_runs ORDER BY id DESC LIMIT ?", (args.limit,)
                ).fetchall()
            ]
            print(json.dumps(rows, ensure_ascii=False, indent=2))
            return 0

        if args.cmd == "prune":
            res = prune_history(conn, max_days=args.days, max_rows=args.max_rows)
            print(json.dumps(res, ensure_ascii=False))
            return 0
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
