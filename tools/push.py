#!/usr/bin/env python3
"""push.py — 面向定时提醒与主动通知的轻量封装（复用 ilink.py proactive）。

核心加固：
1. 防同日重复内容误去重：幂等键由 (task_id, scheduled_at/分钟桶, owner_id, msg_type, 内容摘要)
   共同生成；同一次计划任务重试复用同一个 key，同一天不同时间自动生成不同 key。
2. 强制主人白名单校验：默认只允许发给 owner.json 中的 owner_ids。
3. 严格控制备用 Webhook 触发权限：--no-fallback 或普通优先级提醒 (reminder-normal)
   绝不会意外继承环境变量 PUSH_FALLBACK_WEBHOOK；且校验 Webhook 返回 JSON 业务码，
   拒绝把 HTTP 200 但 errcode!=0 / ok=false 的响应误判为成功。
4. --dry-run 保证对账本与 push_status.jsonl 零写入。
5. 内置隐私日志清理策略 prune_push_status（按天数与最大行数轮转，保持 0600 权限）。
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

from _common import (  # noqa: E402
    TZ_SHANGHAI,
    append_private_jsonl,
    get_data_dir,
    get_ilink_client,
    load_json,
    load_owner_config,
    now_shanghai,
    write_private_text,
)

DEFAULT_WARN_HOURS = 20.0
DEFAULT_RENEW_HINT = "（顺手回我一个字，保持明日定时提醒通道活跃）"


def resolve_and_validate_recipient(
    data_dir: Path,
    explicit_to: str | None,
    *,
    allow_non_owner: bool = False,
) -> str:
    primary, allowlist = load_owner_config(data_dir)
    target = explicit_to.strip() if explicit_to and explicit_to.strip() else primary
    if not target:
        raise ValueError(f"未指定 --to 且无法从 {data_dir / 'owner.json'} 读取 owner_id")
    if not allow_non_owner:
        if not allowlist:
            raise ValueError(
                f"{data_dir / 'owner.json'} 缺失或为空，拒绝发送（请先完成主人绑定）"
            )
        if target not in allowlist:
            raise ValueError(
                f"收件人 {target} 不在 owner.json 白名单中（如需强制发送请显式传入 --allow-non-owner）"
            )
    return target


def estimate_token_age_hours(
    data_dir: Path,
    owner_id: str,
    now_ts: float | None = None,
) -> float | None:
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
    *,
    recipient: str = "",
    task_id: str | None = None,
    scheduled_at: str | None = None,
    msg_type: str = "proactive",
    now: dt.datetime | None = None,
) -> str:
    if explicit_key and explicit_key.strip():
        return explicit_key.strip()

    current = now or now_shanghai()
    slot = (scheduled_at or current.strftime("%Y%m%dT%H%M")).strip()
    tid = (task_id or "adhoc").strip()
    mtype = (msg_type or "proactive").strip()
    raw = f"{tid}|{slot}|{recipient}|{mtype}|{text}"
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]
    safe_slot = "".join(ch for ch in slot if ch.isalnum())[:14] or current.strftime("%Y%m%dT%H%M")
    return f"push-{safe_slot}-{digest}"


def classify_push_result(returncode: int, stdout: str, stderr: str) -> str:
    combined = f"{stdout}\n{stderr}"
    low = combined.lower()
    if "SEND_ALREADY_SENT" in combined:
        return "skipped_already_sent"
    if "TOKEN_EXPIRED" in combined or "ret=-2" in combined or "context_token" in low:
        if returncode != 0:
            return "token_expired"
    if returncode != 0 and any(
        tok in low
        for tok in ("timed out", "timeout", "connectionreset", "remotedisconnected", "incompleteread", "broken pipe")
    ):
        return "uncertain_outcome"
    if returncode == 0:
        return "sent"
    return "failed"


def validate_webhook_response(http_status: int, raw_body: bytes) -> tuple[bool, str]:
    """严格校验 HTTP 状态码与 Webhook 响应正文，拒绝 HTML 错误页或非预期错误正文。"""
    if not (200 <= http_status < 300):
        return False, f"http_{http_status}"
    text = raw_body.decode("utf-8", errors="replace").strip()
    if not text:
        return True, f"http_{http_status}_empty"
    low = text.lower()
    if low.startswith("<!doctype") or "<html" in low or "<body" in low or "<title" in low:
        return False, "biz_html_error_page"
    if low in ("ok", "success", "accepted", "queued"):
        return True, f"http_{http_status}_{low}"
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return False, "biz_non_json_unknown"
    if not isinstance(parsed, dict):
        return False, "biz_json_not_object"

    if "errcode" in parsed and parsed["errcode"] not in (0, "0", None):
        return False, f"biz_errcode_{parsed['errcode']}"
    if "code" in parsed and parsed["code"] not in (0, 200, "0", "200", "ok", "OK", None):
        return False, f"biz_code_{parsed['code']}"
    if parsed.get("ok") is False:
        return False, "biz_ok_false"
    if parsed.get("success") is False:
        return False, "biz_success_false"
    st = str(parsed.get("status", "")).lower()
    if st in ("error", "fail", "failed"):
        return False, f"biz_status_{st}"
    return True, f"http_{http_status}_ok"


def send_fallback_webhook(
    webhook_url: str,
    *,
    title: str | None,
    message: str,
    reason: str,
    idem_key: str,
    timeout: float = 10.0,
) -> tuple[bool, str]:
    payload = {
        "source": "my-muse-wechat",
        "reason": reason,
        "key": idem_key,
        "title": title or "Muse 提醒降级通知",
        "text": message,
        "ts": now_shanghai().isoformat(timespec="seconds"),
    }
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        webhook_url,
        data=data,
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw_body = resp.read()
            return validate_webhook_response(resp.status, raw_body)
    except (urllib.error.URLError, OSError) as exc:
        return False, str(exc)


def record_push_status(
    data_dir: Path,
    *,
    status: str,
    to: str,
    idem_key: str,
    task_id: str | None,
    scheduled_at: str | None,
    msg_type: str,
    token_age_hours: float | None,
    detail: str = "",
    fallback: str | None = None,
) -> None:
    append_private_jsonl(
        data_dir / "push_status.jsonl",
        {
            "ts": now_shanghai().isoformat(timespec="seconds"),
            "status": status,
            "to": to,
            "key": idem_key,
            "task_id": task_id,
            "scheduled_at": scheduled_at,
            "msg_type": msg_type,
            "token_age_hours": round(token_age_hours, 2) if token_age_hours is not None else None,
            "detail": detail[:300],
            "fallback": fallback,
        },
    )


def prune_push_status(
    data_dir: Path,
    *,
    max_days: int = 30,
    max_lines: int = 2000,
    now: dt.datetime | None = None,
) -> int:
    """清理过旧或超长的 push_status.jsonl 隐私日志，返回删除条数。"""
    log_path = data_dir / "push_status.jsonl"
    if not log_path.is_file():
        return 0
    current = (now or now_shanghai()).astimezone(TZ_SHANGHAI)
    cutoff = current - dt.timedelta(days=max_days)
    lines = log_path.read_text(encoding="utf-8").splitlines()
    kept: list[str] = []
    for line in lines:
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
            ts_str = obj.get("ts")
            if isinstance(ts_str, str):
                parsed = dt.datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=TZ_SHANGHAI)
                if parsed < cutoff:
                    continue
        except (json.JSONDecodeError, ValueError):
            pass
        kept.append(line)

    if max_lines > 0 and len(kept) > max_lines:
        kept = kept[-max_lines:]

    removed = len(lines) - len(kept)
    if removed > 0:
        content = ("\n".join(kept) + "\n") if kept else ""
        write_private_text(log_path, content)
    return removed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Muse 微信主动推送轻量封装（复用 ilink.py）")
    parser.add_argument("stdin_marker", nargs="?", help="传入 '-' 表示从 stdin 读取正文")
    parser.add_argument("--to", help="目标微信 ID（默认读取 owner.json 中的 owner_id）")
    parser.add_argument("--allow-non-owner", action="store_true", help="允许发送给非 owner.json 收件人")
    parser.add_argument("--title", help="消息标题（可选）")
    parser.add_argument("--item", action="append", default=[], help="合并推送的条目，可重复传入")
    parser.add_argument("--task-id", help="提醒任务 ID")
    parser.add_argument("--scheduled-at", help="本次计划触发时间（ISO 格式）")
    parser.add_argument("--msg-type", default="proactive", help="消息类型（默认 proactive）")
    parser.add_argument("--key", help="显式幂等键（覆盖自动生成规则）")
    parser.add_argument("--data-dir", help="覆盖 ILINK_DATA_DIR")
    parser.add_argument("--ilink", help="覆盖 ilink.py 路径")
    parser.add_argument(
        "--warn-hours",
        type=float,
        default=DEFAULT_WARN_HOURS,
        help="context_token 超过多少小时自动附带续期轻提示（默认 20h，设为 0 关闭）",
    )
    parser.add_argument("--no-renew-hint", action="store_true", help="关闭 24h 续期提示")
    parser.add_argument("--fail-on-duplicate", action="store_true", help="遇到 SEND_ALREADY_SENT 时返回退出码 3")
    parser.add_argument("--fallback-webhook", default=None, help="显式指定备用 Webhook URL")
    parser.add_argument("--no-fallback", action="store_true", help="明确禁止触发任何备用 Webhook")
    parser.add_argument("--prune-log-days", type=int, default=0, help="仅清理超过 N 天的 push_status.jsonl 并退出")
    parser.add_argument("--prune-log-max", type=int, default=2000, help="清理日志时保留的最大行数")
    parser.add_argument("--json", action="store_true", help="以 JSON 格式输出结构化结果")
    parser.add_argument("--dry-run", action="store_true", help="预演模式：零写入，不实际发送")

    args = parser.parse_args(argv)
    data_dir = get_data_dir(args.data_dir)

    if args.prune_log_days > 0:
        removed = prune_push_status(data_dir, max_days=args.prune_log_days, max_lines=args.prune_log_max)
        print(json.dumps({"pruned_lines": removed}, ensure_ascii=False))
        return 0

    ilink_path = str(get_ilink_client(args.ilink))

    stdin_body = ""
    if args.stdin_marker == "-":
        stdin_body = sys.stdin.read()
    elif args.stdin_marker:
        stdin_body = args.stdin_marker

    try:
        owner_id = resolve_and_validate_recipient(
            data_dir,
            args.to,
            allow_non_owner=args.allow_non_owner,
        )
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

    idem_key = build_idempotency_key(
        args.key,
        message,
        recipient=owner_id,
        task_id=args.task_id,
        scheduled_at=args.scheduled_at,
        msg_type=args.msg_type,
    )
    cmd = [sys.executable, ilink_path, "proactive", owner_id, "-", "--key", idem_key]

    # 预演模式：绝对零写入
    if args.dry_run:
        info = {
            "status": "dry_run",
            "to": owner_id,
            "key": idem_key,
            "task_id": args.task_id,
            "scheduled_at": args.scheduled_at,
            "msg_type": args.msg_type,
            "token_age_hours": round(age_hours, 2) if age_hours is not None else None,
            "renew_hint_appended": need_hint,
            "cmd": cmd,
            "message": message,
        }
        print(json.dumps(info, ensure_ascii=False, indent=2))
        return 0

    # 决定是否允许备用 Webhook：--no-fallback 或普通提醒默认绝不继承环境变量
    effective_webhook = ""
    if not args.no_fallback:
        if args.fallback_webhook is not None:
            effective_webhook = args.fallback_webhook.strip()
        elif args.msg_type != "reminder-normal":
            effective_webhook = os.environ.get("PUSH_FALLBACK_WEBHOOK", "").strip()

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
    status = classify_push_result(proc.returncode, proc.stdout or "", proc.stderr or "")
    detail = (proc.stdout or proc.stderr or "").strip()
    fallback_result: str | None = None

    if status in ("failed", "token_expired") and effective_webhook:
        ok, fb_info = send_fallback_webhook(
            effective_webhook,
            title=args.title,
            message=message,
            reason=status,
            idem_key=idem_key,
        )
        fallback_result = f"ok:{fb_info}" if ok else f"err:{fb_info}"
        if ok:
            status = "fallback_sent"

    record_push_status(
        data_dir,
        status=status,
        to=owner_id,
        idem_key=idem_key,
        task_id=args.task_id,
        scheduled_at=args.scheduled_at,
        msg_type=args.msg_type,
        token_age_hours=age_hours,
        detail=detail,
        fallback=fallback_result,
    )

    if args.json:
        print(
            json.dumps(
                {
                    "status": status,
                    "to": owner_id,
                    "key": idem_key,
                    "returncode": proc.returncode,
                    "detail": detail,
                    "fallback": fallback_result,
                },
                ensure_ascii=False,
            )
        )
    else:
        if proc.stdout:
            sys.stdout.write(proc.stdout)
        if proc.stderr:
            sys.stderr.write(proc.stderr)
        if status == "skipped_already_sent":
            print(f"PUSH_SKIPPED_ALREADY_SENT key={idem_key}", file=sys.stderr)
        elif status == "fallback_sent":
            print(f"PUSH_FALLBACK_SENT key={idem_key} ({fallback_result})", file=sys.stderr)

    if status == "skipped_already_sent" and args.fail_on_duplicate:
        return 3
    if status == "fallback_sent":
        return 0
    return proc.returncode


if __name__ == "__main__":
    raise SystemExit(main())
