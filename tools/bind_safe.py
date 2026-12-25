#!/usr/bin/env python3
"""bind_safe.py — 两阶段安全主人绑定（独立 wait 接收 + challenge_id 会话隔离 + 主聊天确认 + context_token 同步）。

完整闭环：
  1. start [--rebind] [--ttl 600]
     在互斥锁保护下生成独立 challenge_id 与 6 位一次性随机验证码写入 bind_challenge.json (0600)，
     同时立即撤销任何旧的 bind_challenge.json 和 bind_pending.json。
  2. wait [--timeout 600]
     独占微信轮询驱动锁 (ilink-driver.lock)，直接长轮询 iLink getupdates 接收绑定验证消息，
     绝不把未授权消息写入 Muse pending 队列；从真实微信响应中提取 from_user_id、正文与
     context_token，严格校验 challenge_id、有效期、重试次数上限 (默认 5 次) 与 6 位验证码。
     通过后一次性消费验证码，暂存到 bind_pending.json (0600)，不写入 owner.json。
  3. verify --sender-id <ID> --text <正文> [--context-token <tok>]
     独立校验接口（供程序/测试直接调用）。
  4. confirm [--challenge-id <id>]
     主人在 Muse 主聊天明确确认后执行：核对 challenge_id，若为 --rebind 先备份旧 owner.json
     （写入失败自动回滚），原子写入新 owner.json (0600)，并将捕获的 context_token 合并写入
     contacts.json (0600)，清理临时绑定状态。
  5. cancel / status
     取消当前绑定会话或查看脱敏状态。
"""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import json
import os
import re
import secrets
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parent.parent
TOOLS_DIR = Path(__file__).resolve().parent
for p in (str(ROOT), str(TOOLS_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

from _common import (  # noqa: E402
    TZ_SHANGHAI,
    chmod_safe,
    ensure_private_dir,
    get_data_dir,
    get_state_dir,
    load_json,
    load_owner_config,
    mask_id,
    now_shanghai,
    write_private_text,
)

CODE_RE = re.compile(r"(?<!\d)(\d{6})(?!\d)")
DEFAULT_MAX_ATTEMPTS = 5


@contextlib.contextmanager
def _file_lock(lock_path: Path, *, blocking: bool = True):
    ensure_private_dir(lock_path.parent)
    fh = open(lock_path, "a+", encoding="utf-8")
    chmod_safe(lock_path, 0o600)
    acquired = False
    try:
        if os.name == "nt":
            import msvcrt

            mode = msvcrt.LK_LOCK if blocking else msvcrt.LK_NBLCK
            try:
                msvcrt.locking(fh.fileno(), mode, 1)
                acquired = True
            except OSError:
                acquired = False
        else:
            import fcntl

            flags = fcntl.LOCK_EX if blocking else (fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                fcntl.flock(fh.fileno(), flags)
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


def _extract_text_from_msg(msg: dict[str, Any]) -> str:
    texts: list[str] = []
    for item in msg.get("item_list") or []:
        if not isinstance(item, dict):
            continue
        ti = item.get("text_item")
        if isinstance(ti, dict) and isinstance(ti.get("text"), str):
            texts.append(ti["text"])
        elif isinstance(item.get("text"), str):
            texts.append(item["text"])
    if not texts and isinstance(msg.get("text"), str):
        texts.append(msg["text"])
    return "\n".join(texts).strip()


def _merge_contact_token(data_dir: Path, owner_id: str, context_token: str, now_ts: float) -> None:
    if not context_token:
        return
    contacts_path = data_dir / "contacts.json"
    contacts: dict[str, Any] = {}
    if contacts_path.is_file():
        loaded = load_json(contacts_path)
        if loaded is None:
            # 损坏文件不覆盖，避免破坏其他联系人缓存
            return
        contacts = loaded
    entry = contacts.get(owner_id)
    if not isinstance(entry, dict):
        entry = {}
    entry["context_token"] = context_token
    entry["updated_at"] = now_ts
    contacts[owner_id] = entry
    write_private_text(contacts_path, json.dumps(contacts, ensure_ascii=False, indent=2) + "\n")


def create_challenge(
    data_dir: Path,
    *,
    ttl_seconds: int = 600,
    rebind: bool = False,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    with _file_lock(data_dir / "bind_safe.lock", blocking=True):
        # 每次新建验证码立即撤销任何旧的待确认身份
        (data_dir / "bind_pending.json").unlink(missing_ok=True)
        code = f"{secrets.randbelow(1_000_000):06d}"
        challenge_id = f"ch-{uuid.uuid4().hex[:12]}"
        current = (now or now_shanghai()).astimezone(TZ_SHANGHAI)
        expires = current + dt.timedelta(seconds=ttl_seconds)
        challenge: dict[str, Any] = {
            "challenge_id": challenge_id,
            "code": code,
            "created_at": current.isoformat(timespec="seconds"),
            "expires_at": expires.isoformat(timespec="seconds"),
            "used": False,
            "failed_attempts": 0,
            "max_attempts": max(1, int(max_attempts)),
            "rebind": bool(rebind),
        }
        write_private_text(
            data_dir / "bind_challenge.json",
            json.dumps(challenge, ensure_ascii=False, indent=2) + "\n",
        )
        return challenge


def verify_challenge(
    data_dir: Path,
    *,
    sender_id: str,
    text: str,
    context_token: str | None = None,
    challenge_id: str | None = None,
    now: dt.datetime | None = None,
) -> tuple[bool, str]:
    sender = (sender_id or "").strip()
    if not sender:
        return False, "CHALLENGE_INVALID_SENDER"

    with _file_lock(data_dir / "bind_safe.lock", blocking=True):
        ch_path = data_dir / "bind_challenge.json"
        ch = load_json(ch_path)
        if not ch:
            return False, "CHALLENGE_MISSING"

        active_cid = str(ch.get("challenge_id") or "")
        if challenge_id and challenge_id.strip() != active_cid:
            return False, "CHALLENGE_ID_MISMATCH"

        if ch.get("used") is True:
            return False, "CHALLENGE_USED"

        max_attempts = int(ch.get("max_attempts") or DEFAULT_MAX_ATTEMPTS)
        failed_attempts = int(ch.get("failed_attempts") or 0)
        if failed_attempts >= max_attempts:
            ch["used"] = True
            write_private_text(ch_path, json.dumps(ch, ensure_ascii=False, indent=2) + "\n")
            return False, "CHALLENGE_MAX_ATTEMPTS"

        current = (now or now_shanghai()).astimezone(TZ_SHANGHAI)
        try:
            expires_at = dt.datetime.fromisoformat(str(ch["expires_at"]))
            if expires_at.tzinfo is None:
                expires_at = expires_at.replace(tzinfo=TZ_SHANGHAI)
        except (KeyError, ValueError):
            return False, "CHALLENGE_CORRUPT"

        if current > expires_at:
            ch["used"] = True
            write_private_text(ch_path, json.dumps(ch, ensure_ascii=False, indent=2) + "\n")
            return False, "CHALLENGE_EXPIRED"

        expected = str(ch.get("code", "")).strip()
        found_codes = CODE_RE.findall(text or "")
        if not expected or expected not in found_codes:
            failed_attempts += 1
            ch["failed_attempts"] = failed_attempts
            if failed_attempts >= max_attempts:
                ch["used"] = True
            write_private_text(ch_path, json.dumps(ch, ensure_ascii=False, indent=2) + "\n")
            if failed_attempts >= max_attempts:
                return False, "CHALLENGE_MAX_ATTEMPTS"
            return False, "CHALLENGE_CODE_MISMATCH"

        # 一次性消费
        ch["used"] = True
        ch["used_at"] = current.isoformat(timespec="seconds")
        ch["verified_sender_masked"] = mask_id(sender)
        write_private_text(ch_path, json.dumps(ch, ensure_ascii=False, indent=2) + "\n")

        pending = {
            "challenge_id": active_cid,
            "pending_owner_id": sender,
            "masked_owner": mask_id(sender),
            "context_token": (context_token or "").strip() or None,
            "rebind": bool(ch.get("rebind", False)),
            "verified_at": current.isoformat(timespec="seconds"),
            "expires_at": (current + dt.timedelta(minutes=15)).isoformat(timespec="seconds"),
        }
        write_private_text(
            data_dir / "bind_pending.json",
            json.dumps(pending, ensure_ascii=False, indent=2) + "\n",
        )
        return True, f"challenge_id={active_cid} masked_owner={mask_id(sender)}"


def wait_for_bind_message(
    data_dir: Path,
    *,
    state_dir: Path | None = None,
    poll_fn: Callable[[str], dict[str, Any]] | None = None,
    timeout_seconds: int = 600,
) -> tuple[bool, str]:
    """独占 iLink 驱动锁并轮询真实微信消息，校验通过后写入 bind_pending.json（不写 owner.json）。"""
    sdir = state_dir or get_state_dir()
    ch = load_json(data_dir / "bind_challenge.json")
    if not ch or ch.get("used") is True:
        return False, "CHALLENGE_MISSING_OR_USED"

    session_path = data_dir / "session.json"
    session = load_json(session_path)
    if poll_fn is None:
        if not session or not session.get("bot_token"):
            return False, "SESSION_MISSING"

    driver_lock = sdir / "ilink-driver.lock"
    with _file_lock(driver_lock, blocking=False) as locked:
        if not locked:
            return False, "BIND_DRIVER_RUNNING"

        buf = str((session or {}).get("cursor") or "")
        deadline = time.time() + max(1, int(timeout_seconds))

        if poll_fn is None:
            import ilink as ilink_mod

            token = str(session["bot_token"])

            def _live_poll(cursor: str) -> dict[str, Any]:
                return ilink_mod.api(
                    "POST",
                    "ilink/bot/getupdates",
                    {
                        "get_updates_buf": cursor,
                        "base_info": {"channel_version": ilink_mod.CHANNEL_VERSION},
                    },
                    token=token,
                    timeout=40,
                )

            effective_poll = _live_poll
        else:
            effective_poll = poll_fn

        while time.time() < deadline:
            cur_ch = load_json(data_dir / "bind_challenge.json")
            if not cur_ch or cur_ch.get("used") is True:
                return False, "CHALLENGE_CLOSED"

            try:
                data = effective_poll(buf)
            except Exception as exc:
                time.sleep(min(2.0, max(0.0, deadline - time.time())))
                if time.time() >= deadline:
                    return False, f"POLL_ERROR:{exc}"
                continue

            if isinstance(data, dict) and data.get("code") == -14:
                return False, "TOKEN_EXPIRED"

            new_buf = str((data or {}).get("get_updates_buf") or buf)
            msgs = (data or {}).get("msgs") or []

            for m in msgs:
                if not isinstance(m, dict) or m.get("message_type") != 1:
                    continue
                sender = str(m.get("from_user_id") or "").strip()
                if not sender:
                    continue
                text = _extract_text_from_msg(m)
                ctx = str(m.get("context_token") or "").strip() or None
                ok, info = verify_challenge(
                    data_dir,
                    sender_id=sender,
                    text=text,
                    context_token=ctx,
                )
                if ok:
                    if session is not None and new_buf and new_buf != buf:
                        session["cursor"] = new_buf
                        write_private_text(
                            session_path, json.dumps(session, ensure_ascii=False, indent=2) + "\n"
                        )
                    return True, info
                if info in ("CHALLENGE_MAX_ATTEMPTS", "CHALLENGE_EXPIRED", "CHALLENGE_USED"):
                    return False, info

            if session is not None and new_buf and new_buf != buf:
                session["cursor"] = new_buf
                write_private_text(
                    session_path, json.dumps(session, ensure_ascii=False, indent=2) + "\n"
                )
            buf = new_buf
            if poll_fn is not None and not msgs:
                time.sleep(0.05)

        return False, "BIND_TIMEOUT"


def confirm_pending_owner(
    data_dir: Path,
    *,
    challenge_id: str | None = None,
    now: dt.datetime | None = None,
) -> tuple[bool, str]:
    with _file_lock(data_dir / "bind_safe.lock", blocking=True):
        pending_path = data_dir / "bind_pending.json"
        pending = load_json(pending_path)
        if not pending:
            return False, "BIND_NO_PENDING"

        pending_cid = str(pending.get("challenge_id") or "")
        if challenge_id and challenge_id.strip() != pending_cid:
            return False, "CHALLENGE_ID_MISMATCH"

        current = (now or now_shanghai()).astimezone(TZ_SHANGHAI)
        try:
            expires_at = dt.datetime.fromisoformat(str(pending["expires_at"]))
            if expires_at.tzinfo is None:
                expires_at = expires_at.replace(tzinfo=TZ_SHANGHAI)
        except (KeyError, ValueError):
            return False, "BIND_PENDING_CORRUPT"

        if current > expires_at:
            pending_path.unlink(missing_ok=True)
            return False, "BIND_PENDING_EXPIRED"

        new_owner_id = str(pending.get("pending_owner_id", "")).strip()
        if not new_owner_id:
            return False, "BIND_PENDING_CORRUPT"

        is_rebind = bool(pending.get("rebind", False))
        owner_path = data_dir / "owner.json"
        existing_primary, _ = load_owner_config(data_dir)
        if existing_primary and not is_rebind:
            return False, "BIND_ALREADY_CONFIGURED"

        bak_path: Path | None = None
        if owner_path.is_file() and is_rebind:
            bak_name = f"owner.json.bak-{current.strftime('%Y%m%d%H%M%S')}"
            bak_path = data_dir / bak_name
            bak_path.write_bytes(owner_path.read_bytes())
            chmod_safe(bak_path, 0o600)

        owner_payload = {
            "owner_id": new_owner_id,
            "owner_ids": [new_owner_id],
            "bound_at": current.isoformat(timespec="seconds"),
            "challenge_id": pending_cid,
            "rebind": is_rebind,
        }
        try:
            write_private_text(
                owner_path,
                json.dumps(owner_payload, ensure_ascii=False, indent=2) + "\n",
            )
            ctx = pending.get("context_token")
            if isinstance(ctx, str) and ctx.strip():
                _merge_contact_token(data_dir, new_owner_id, ctx.strip(), current.timestamp())
        except Exception as exc:
            # 写入失败时自动恢复旧 owner.json
            if bak_path and bak_path.is_file():
                owner_path.write_bytes(bak_path.read_bytes())
                chmod_safe(owner_path, 0o600)
            return False, f"BIND_COMMIT_ERROR:{exc}"

        pending_path.unlink(missing_ok=True)
        (data_dir / "bind_challenge.json").unlink(missing_ok=True)
        return True, mask_id(new_owner_id)


def cancel_bind(data_dir: Path) -> None:
    with _file_lock(data_dir / "bind_safe.lock", blocking=True):
        (data_dir / "bind_challenge.json").unlink(missing_ok=True)
        (data_dir / "bind_pending.json").unlink(missing_ok=True)


def _cmd_start(data_dir: Path, *, rebind: bool, ttl_seconds: int = 600, max_attempts: int = DEFAULT_MAX_ATTEMPTS) -> int:
    primary, allowlist = load_owner_config(data_dir)
    if primary and not rebind:
        print(
            f"BIND_ALREADY_CONFIGURED: owner={mask_id(primary)} (total={len(allowlist)}). "
            "如需重新绑定，请先在主聊天获主人明确确认后传入 --rebind。",
            file=sys.stderr,
        )
        return 4
    ch = create_challenge(data_dir, ttl_seconds=ttl_seconds, rebind=rebind, max_attempts=max_attempts)
    print(f"BIND_CHALLENGE_ID:{ch['challenge_id']}")
    print(f"BIND_CHALLENGE_CODE:{ch['code']}")
    print(f"BIND_CHALLENGE_EXPIRES:{ch['expires_at']}")
    print(
        f"请在 Muse 主聊天通知主人：10 分钟内向微信机器人发送「绑定 {ch['code']}」，"
        "同时运行 `python3 tools/bind_safe.py wait` 接收验证消息；验证通过后经主聊天确认再运行 `confirm`。"
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(argv) if argv is not None else sys.argv[1:]

    if "--challenge-only" in raw_argv and not any(
        cmd in raw_argv for cmd in ("start", "wait", "verify", "confirm", "cancel", "status")
    ):
        legacy = argparse.ArgumentParser(description="加固版主人绑定入口（兼容模式）")
        legacy.add_argument("--data-dir")
        legacy.add_argument("--ilink")
        legacy.add_argument("--rebind", action="store_true")
        legacy.add_argument("--challenge-only", action="store_true")
        largs = legacy.parse_args(raw_argv)
        return _cmd_start(get_data_dir(largs.data_dir), rebind=largs.rebind)

    parser = argparse.ArgumentParser(description="两阶段安全主人绑定（独立 wait 接收 + OTP + 主聊天确认 + 真重绑）")
    parser.add_argument("--data-dir", help="覆盖 ILINK_DATA_DIR")
    parser.add_argument("--state-dir", help="覆盖 ILINK_HOOK_STATE_DIR")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_start = sub.add_parser("start", help="生成 10 分钟有效的一次性 6 位绑定验证码（自动撤销旧待确认状态）")
    p_start.add_argument("--rebind", action="store_true", help="显式确认覆盖已有 owner.json 重新绑定")
    p_start.add_argument("--ttl", type=int, default=600, help="验证码有效期秒数（默认 600）")
    p_start.add_argument("--max-attempts", type=int, default=DEFAULT_MAX_ATTEMPTS, help="最大错误尝试次数")

    p_wait = sub.add_parser("wait", help="独占驱动锁等待并校验微信发来的绑定验证码消息")
    p_wait.add_argument("--timeout", type=int, default=600, help="等待超时秒数（默认 600）")

    p_verify = sub.add_parser("verify", help="直接校验收到的微信绑定消息与验证码（不授予 owner.json）")
    p_verify.add_argument("--sender-id", required=True, help="发信人微信 ID")
    p_verify.add_argument("--text", required=True, help="发信人发送的消息正文")
    p_verify.add_argument("--context-token", default="", help="可选的微信 context_token")
    p_verify.add_argument("--challenge-id", default="", help="可选核对指定 challenge_id")

    p_confirm = sub.add_parser("confirm", help="主聊天人工确认后正式授予 owner.json 权限并同步 context_token")
    p_confirm.add_argument("--challenge-id", default="", help="可选核对指定 challenge_id")

    sub.add_parser("cancel", help="取消当前绑定会话并清理临时状态")
    sub.add_parser("status", help="查看当前绑定与待确认状态")

    args = parser.parse_args(raw_argv)
    data_dir = get_data_dir(args.data_dir)
    state_dir = get_state_dir(args.state_dir)

    if args.cmd == "start":
        return _cmd_start(data_dir, rebind=args.rebind, ttl_seconds=args.ttl, max_attempts=args.max_attempts)

    if args.cmd == "wait":
        ok, info = wait_for_bind_message(data_dir, state_dir=state_dir, timeout_seconds=args.timeout)
        if not ok:
            print(f"BIND_WAIT_FAILED:{info}", file=sys.stderr)
            return 3 if info == "BIND_TIMEOUT" else (5 if info == "BIND_DRIVER_RUNNING" else 1)
        print(f"BIND_PENDING_CONFIRM: {info} （请由主人在主聊天确认后执行 confirm）")
        return 0

    if args.cmd == "verify":
        ok, info = verify_challenge(
            data_dir,
            sender_id=args.sender_id,
            text=args.text,
            context_token=args.context_token or None,
            challenge_id=args.challenge_id or None,
        )
        if not ok:
            print(f"BIND_VERIFY_FAILED:{info}", file=sys.stderr)
            return 1
        print(f"BIND_PENDING_CONFIRM: {info} （验证码已一次性消费；请由主人在主聊天确认后执行 confirm）")
        return 0

    if args.cmd == "confirm":
        ok, info = confirm_pending_owner(data_dir, challenge_id=args.challenge_id or None)
        if not ok:
            print(f"BIND_CONFIRM_FAILED:{info}", file=sys.stderr)
            return 1
        print(f"BIND_SAFE_CONFIRMED: masked_owner={info}")
        return 0

    if args.cmd == "cancel":
        cancel_bind(data_dir)
        print("BIND_CANCELLED")
        return 0

    if args.cmd == "status":
        primary, allowlist = load_owner_config(data_dir)
        pending = load_json(data_dir / "bind_pending.json")
        challenge = load_json(data_dir / "bind_challenge.json")
        print(
            json.dumps(
                {
                    "owner_bound": bool(primary),
                    "masked_owner": mask_id(primary) if primary else None,
                    "owner_count": len(allowlist),
                    "has_pending_confirm": bool(pending),
                    "pending_challenge_id": pending.get("challenge_id") if pending else None,
                    "has_active_challenge": bool(challenge and not challenge.get("used")),
                    "active_challenge_id": challenge.get("challenge_id") if challenge else None,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
