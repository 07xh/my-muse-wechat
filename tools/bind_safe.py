#!/usr/bin/env python3
"""bind_safe.py — 两阶段安全主人绑定（一次性随机验证码 + 有效期校验 + 主聊天二次确认 + 真重绑）。

安全流程（主聊天确认前绝不授予 owner.json 权限）：
  1. start [--rebind]
     生成 6 位一次性随机验证码写入 $ILINK_DATA_DIR/bind_challenge.json (0600, 10 分钟有效)。
     若已有 owner.json 且未传 --rebind，直接拒绝 (exit 4)。
  2. verify --sender-id <微信ID> --text <消息正文>
     校验验证码存在、未使用、未过期、且与消息中的 6 位数字匹配。
     验证通过后立即将验证码标记为 used=true（一次性消费），把候选主人写入
     bind_pending.json (0600)，但【绝不写入 owner.json】，打印脱敏 ID 供主聊天确认。
  3. confirm
     主人在 Muse 主聊天明确确认后执行：若为 --rebind 则先备份旧 owner.json，
     再原子写入新 owner.json (0600)，并清理临时 challenge/pending 文件。
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import secrets
import sys
from pathlib import Path
from typing import Any

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

from _common import (  # noqa: E402
    TZ_SHANGHAI,
    chmod_safe,
    get_data_dir,
    load_json,
    load_owner_config,
    mask_id,
    now_shanghai,
    write_private_text,
)

CODE_RE = re.compile(r"(?<!\d)(\d{6})(?!\d)")


def create_challenge(
    data_dir: Path,
    *,
    ttl_seconds: int = 600,
    rebind: bool = False,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    code = f"{secrets.randbelow(1_000_000):06d}"
    current = (now or now_shanghai()).astimezone(TZ_SHANGHAI)
    expires = current + dt.timedelta(seconds=ttl_seconds)
    challenge: dict[str, Any] = {
        "code": code,
        "created_at": current.isoformat(timespec="seconds"),
        "expires_at": expires.isoformat(timespec="seconds"),
        "used": False,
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
    now: dt.datetime | None = None,
) -> tuple[bool, str]:
    sender = (sender_id or "").strip()
    if not sender:
        return False, "CHALLENGE_INVALID_SENDER"

    ch_path = data_dir / "bind_challenge.json"
    ch = load_json(ch_path)
    if not ch:
        return False, "CHALLENGE_MISSING"
    if ch.get("used") is True:
        return False, "CHALLENGE_USED"

    current = (now or now_shanghai()).astimezone(TZ_SHANGHAI)
    try:
        expires_at = dt.datetime.fromisoformat(str(ch["expires_at"]))
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=TZ_SHANGHAI)
    except (KeyError, ValueError):
        return False, "CHALLENGE_CORRUPT"

    if current > expires_at:
        return False, "CHALLENGE_EXPIRED"

    expected = str(ch.get("code", "")).strip()
    found_codes = CODE_RE.findall(text or "")
    if not expected or expected not in found_codes:
        return False, "CHALLENGE_CODE_MISMATCH"

    # 一次性消费：立即回写 used=True
    ch["used"] = True
    ch["used_at"] = current.isoformat(timespec="seconds")
    ch["verified_sender_masked"] = mask_id(sender)
    write_private_text(ch_path, json.dumps(ch, ensure_ascii=False, indent=2) + "\n")

    # 仅暂存到 bind_pending.json，主聊天 confirm 前绝不写入 owner.json
    pending = {
        "pending_owner_id": sender,
        "masked_owner": mask_id(sender),
        "rebind": bool(ch.get("rebind", False)),
        "verified_at": current.isoformat(timespec="seconds"),
        "expires_at": (current + dt.timedelta(minutes=15)).isoformat(timespec="seconds"),
    }
    write_private_text(
        data_dir / "bind_pending.json",
        json.dumps(pending, ensure_ascii=False, indent=2) + "\n",
    )
    return True, mask_id(sender)


def confirm_pending_owner(
    data_dir: Path,
    *,
    now: dt.datetime | None = None,
) -> tuple[bool, str]:
    pending_path = data_dir / "bind_pending.json"
    pending = load_json(pending_path)
    if not pending:
        return False, "BIND_NO_PENDING"

    current = (now or now_shanghai()).astimezone(TZ_SHANGHAI)
    try:
        expires_at = dt.datetime.fromisoformat(str(pending["expires_at"]))
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=TZ_SHANGHAI)
    except (KeyError, ValueError):
        return False, "BIND_PENDING_CORRUPT"

    if current > expires_at:
        return False, "BIND_PENDING_EXPIRED"

    new_owner_id = str(pending.get("pending_owner_id", "")).strip()
    if not new_owner_id:
        return False, "BIND_PENDING_CORRUPT"

    is_rebind = bool(pending.get("rebind", False))
    owner_path = data_dir / "owner.json"
    existing_primary, _ = load_owner_config(data_dir)
    if existing_primary and not is_rebind:
        return False, "BIND_ALREADY_CONFIGURED"

    if owner_path.is_file() and is_rebind:
        bak_name = f"owner.json.bak-{current.strftime('%Y%m%d%H%M%S')}"
        bak_path = data_dir / bak_name
        bak_path.write_bytes(owner_path.read_bytes())
        chmod_safe(bak_path, 0o600)

    owner_payload = {
        "owner_id": new_owner_id,
        "owner_ids": [new_owner_id],
        "bound_at": current.isoformat(timespec="seconds"),
        "rebind": is_rebind,
    }
    write_private_text(
        owner_path,
        json.dumps(owner_payload, ensure_ascii=False, indent=2) + "\n",
    )

    pending_path.unlink(missing_ok=True)
    (data_dir / "bind_challenge.json").unlink(missing_ok=True)
    return True, mask_id(new_owner_id)


def _cmd_start(data_dir: Path, *, rebind: bool, ttl_seconds: int = 600) -> int:
    primary, allowlist = load_owner_config(data_dir)
    if primary and not rebind:
        print(
            f"BIND_ALREADY_CONFIGURED: owner={mask_id(primary)} (total={len(allowlist)}). "
            "如需重新绑定，请先在主聊天获主人明确确认后传入 --rebind。",
            file=sys.stderr,
        )
        return 4
    ch = create_challenge(data_dir, ttl_seconds=ttl_seconds, rebind=rebind)
    print(f"BIND_CHALLENGE_CODE:{ch['code']}")
    print(f"BIND_CHALLENGE_EXPIRES:{ch['expires_at']}")
    print(
        f"请在 Muse 主聊天通知主人：10 分钟内向微信机器人发送「绑定 {ch['code']}」；"
        "收到后调用 tools/bind_safe.py verify，再经主聊天确认后调用 confirm 正式生效。"
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(argv) if argv is not None else sys.argv[1:]

    # 兼容旧版 --challenge-only 调用形式
    if "--challenge-only" in raw_argv and not any(
        cmd in raw_argv for cmd in ("start", "verify", "confirm", "status")
    ):
        legacy = argparse.ArgumentParser(description="加固版主人绑定入口（兼容模式）")
        legacy.add_argument("--data-dir")
        legacy.add_argument("--ilink")
        legacy.add_argument("--rebind", action="store_true")
        legacy.add_argument("--challenge-only", action="store_true")
        largs = legacy.parse_args(raw_argv)
        return _cmd_start(get_data_dir(largs.data_dir), rebind=largs.rebind)

    parser = argparse.ArgumentParser(description="两阶段安全主人绑定（OTP 验证 + 主聊天确认 + 真重绑）")
    parser.add_argument("--data-dir", help="覆盖 ILINK_DATA_DIR")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_start = sub.add_parser("start", help="生成 10 分钟有效的一次性 6 位绑定验证码")
    p_start.add_argument("--rebind", action="store_true", help="显式确认覆盖已有 owner.json 重新绑定")
    p_start.add_argument("--ttl", type=int, default=600, help="验证码有效期秒数（默认 600）")

    p_verify = sub.add_parser("verify", help="校验收到的微信绑定消息与验证码（不直接授予权限）")
    p_verify.add_argument("--sender-id", required=True, help="发信人微信 ID")
    p_verify.add_argument("--text", required=True, help="发信人发送的消息正文")

    sub.add_parser("confirm", help="主聊天人工确认后正式授予 owner.json 权限")
    sub.add_parser("status", help="查看当前绑定与待确认状态")

    args = parser.parse_args(raw_argv)
    data_dir = get_data_dir(args.data_dir)

    if args.cmd == "start":
        return _cmd_start(data_dir, rebind=args.rebind, ttl_seconds=args.ttl)

    if args.cmd == "verify":
        ok, info = verify_challenge(data_dir, sender_id=args.sender_id, text=args.text)
        if not ok:
            print(f"BIND_VERIFY_FAILED:{info}", file=sys.stderr)
            return 1
        print(
            f"BIND_PENDING_CONFIRM: masked_owner={info} "
            "（验证码已一次性消费；尚未写入 owner.json，请由主人在主聊天确认后执行 confirm）"
        )
        return 0

    if args.cmd == "confirm":
        ok, info = confirm_pending_owner(data_dir)
        if not ok:
            print(f"BIND_CONFIRM_FAILED:{info}", file=sys.stderr)
            return 1
        print(f"BIND_SAFE_CONFIRMED: masked_owner={info}")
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
                    "has_active_challenge": bool(challenge and not challenge.get("used")),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
