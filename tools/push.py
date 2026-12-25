#!/usr/bin/env python3
"""push.py — 面向定时提醒与主动通知的轻量封装（复用 ilink.py proactive）。

设计目标：
1. 自动从 $ILINK_DATA_DIR/owner.json 读取默认主号 owner_id，避免硬编码用户 ID；
2. 默认使用北京时间 (Asia/Shanghai) 生成可读时间戳与确定性幂等键 (--key)，防止重复推送；
3. 支持多条内容合并为单条精简消息，减少触发 iLink 高频限流 (ret=-2)；
4. 检查 contacts.json 中 context_token 的活跃时间：若接近 24h 失效阈值（默认 >=20h），
   可选自动在文末附加一句轻互动提示，引导主人在微信回一个字续期；
5. 发送前做正文守卫：拒绝空正文或以 "--" 开头的误传参数。

用法示例：
  python3 tools/push.py --title "早安提醒" --item "08:00 高数课" --item "今天阴有小雨"
  echo "服务器磁盘使用率 85%" | python3 tools/push.py --key alert-disk-20261225 -
  python3 tools/push.py --dry-run --title "测试" --item "只预览不发送"
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

TZ_SHANGHAI = dt.timezone(dt.timedelta(hours=8), name="Asia/Shanghai")
DEFAULT_WARN_HOURS = 20.0
DEFAULT_RENEW_HINT = "（顺手回我一个字，保持明日定时提醒通道活跃）"


def get_data_dir(explicit: str | None = None) -> Path:
    if explicit:
        return Path(explicit).expanduser()
    env = os.environ.get("ILINK_DATA_DIR")
    if env:
        return Path(env).expanduser()
    return Path.cwd() / "data"


def load_json(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def resolve_owner_id(data_dir: Path, explicit_to: str | None) -> str:
    if explicit_to:
        return explicit_to.strip()
    owner = load_json(data_dir / "owner.json")
    if owner and isinstance(owner.get("owner_id"), str) and owner["owner_id"].strip():
        return owner["owner_id"].strip()
    raise ValueError(f"未指定 --to 且无法从 {data_dir / 'owner.json'} 读取 owner_id")


def estimate_token_age_hours(
    data_dir: Path,
    owner_id: str,
    now_ts: float | None = None,
) -> float | None:
    """估算 owner_id 缓存的 context_token 已存在的小时数；无法判断时返回 None。"""
    contacts = load_json(data_dir / "contacts.json")
    if not contacts:
        return None
    entry = contacts.get(owner_id)
    if not isinstance(entry, dict):
        return None

    now = now_ts if now_ts is not None else dt.datetime.now(dt.timezone.utc).timestamp()
    for field in ("updated_at", "context_token_updated_at", "last_seen", "ts"):
        raw = entry.get(field)
        if isinstance(raw, (int, float)) and raw > 0:
            # 兼容毫秒时间戳与秒时间戳
            ts = raw / 1000.0 if raw > 1e12 else float(raw)
            return max(0.0, (now - ts) / 3600.0)
        if isinstance(raw, str) and raw.strip():
            try:
                parsed = dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=TZ_SHANGHAI)
                return max(0.0, (now - parsed.timestamp()) / 3600.0)
            except ValueError:
                continue
    return None


def compose_message(
    *,
    title: str | None = None,
    items: list[str] | None = None,
    body: str | None = None,
    append_renew_hint: bool = False,
    renew_hint: str = DEFAULT_RENEW_HINT,
) -> str:
    parts: list[str] = []
    if title and title.strip():
        parts.append(f"**{title.strip()}**")
    if items:
        cleaned = [x.strip() for x in items if x and x.strip()]
        if cleaned:
            if len(cleaned) == 1 and not title:
                parts.append(cleaned[0])
            else:
                parts.append("\n".join(f"- {line}" for line in cleaned))
    if body and body.strip():
        parts.append(body.strip())

    text = "\n\n".join(parts).strip()
    if not text:
        raise ValueError("推送正文为空，已拒绝发送")
    if text.startswith("--"):
        raise ValueError("推送正文以 '--' 开头，疑似参数误传入，已拒绝发送")
    if append_renew_hint and renew_hint.strip():
        text = f"{text}\n\n{renew_hint.strip()}"
    return text


def build_idempotency_key(
    explicit_key: str | None,
    text: str,
    now: dt.datetime | None = None,
) -> str:
    if explicit_key and explicit_key.strip():
        return explicit_key.strip()
    current = now or dt.datetime.now(TZ_SHANGHAI)
    day = current.strftime("%Y%m%d")
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]
    return f"push-{day}-{digest}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Muse 微信主动推送轻量封装（复用 ilink.py）")
    parser.add_argument("stdin_marker", nargs="?", help="传入 '-' 表示从 stdin 读取正文")
    parser.add_argument("--to", help="目标微信 ID（默认读取 owner.json 中的 owner_id）")
    parser.add_argument("--title", help="消息标题（可选）")
    parser.add_argument("--item", action="append", default=[], help="合并推送的条目，可重复传入")
    parser.add_argument("--key", help="幂等键（默认按北京时间日期+正文哈希生成）")
    parser.add_argument("--data-dir", help="覆盖 ILINK_DATA_DIR")
    parser.add_argument(
        "--ilink",
        default=str(Path(__file__).resolve().parent.parent / "ilink.py"),
        help="ilink.py 路径",
    )
    parser.add_argument(
        "--warn-hours",
        type=float,
        default=DEFAULT_WARN_HOURS,
        help="context_token 超过多少小时自动附带续期轻提示（默认 20h，设为 0 关闭）",
    )
    parser.add_argument("--no-renew-hint", action="store_true", help="关闭 24h 续期提示")
    parser.add_argument("--dry-run", action="store_true", help="仅打印将发送的命令和正文，不实际发送")

    args = parser.parse_args(argv)
    data_dir = get_data_dir(args.data_dir)

    stdin_body = ""
    if args.stdin_marker == "-":
        stdin_body = sys.stdin.read()
    elif args.stdin_marker:
        stdin_body = args.stdin_marker

    try:
        owner_id = resolve_owner_id(data_dir, args.to)
    except ValueError as exc:
        print(f"PUSH_CONFIG_ERROR: {exc}", file=sys.stderr)
        return 2

    age_hours = estimate_token_age_hours(data_dir, owner_id)
    need_hint = (
        not args.no_renew_hint
        and args.warn_hours > 0
        and age_hours is not None
        and age_hours >= args.warn_hours
    )

    try:
        message = compose_message(
            title=args.title,
            items=args.item,
            body=stdin_body,
            append_renew_hint=need_hint,
        )
    except ValueError as exc:
        print(f"PUSH_GUARD_REJECTED: {exc}", file=sys.stderr)
        return 2

    idem_key = build_idempotency_key(args.key, message)
    cmd = [sys.executable, args.ilink, "proactive", owner_id, "-", "--key", idem_key]

    if args.dry_run:
        info = {
            "to": owner_id,
            "key": idem_key,
            "token_age_hours": round(age_hours, 2) if age_hours is not None else None,
            "renew_hint_appended": need_hint,
            "cmd": cmd,
            "message": message,
        }
        print(json.dumps(info, ensure_ascii=False, indent=2))
        return 0

    env = os.environ.copy()
    env["ILINK_DATA_DIR"] = str(data_dir)
    proc = subprocess.run(
        cmd,
        input=message,
        text=True,
        encoding="utf-8",
        env=env,
        capture_output=True,
    )
    if proc.stdout:
        sys.stdout.write(proc.stdout)
    if proc.stderr:
        sys.stderr.write(proc.stderr)
    return proc.returncode


if __name__ == "__main__":
    raise SystemExit(main())
