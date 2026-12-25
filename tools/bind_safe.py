#!/usr/bin/env python3
"""bind_safe.py — 加固首次主人绑定流程（一次性随机验证码 + 脱敏身份确认 + 防误覆盖）。

在不修改上游 ilink.py 协议层的前提下，补齐首次绑定的安全护栏：
1. 若 owner.json 已存在，默认拒绝重绑（必须显式传入 --rebind 确认）；
2. 生成 6 位一次性随机验证码写入 $ILINK_DATA_DIR/bind_challenge.json (0600, 10 分钟有效)，
   要求主人在微信发送包含该验证码的消息，方便 Muse 主聊天核对归属；
3. 调用 ilink.py bind 完成底层绑定后，自动展示脱敏后的 owner_id（如 wx_***1234）供主人二次确认。
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import secrets
import subprocess
import sys
from pathlib import Path

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

from _common import (  # noqa: E402
    get_data_dir,
    get_ilink_client,
    load_owner_config,
    mask_id,
    now_shanghai,
    write_private_text,
)


def create_challenge(data_dir: Path, ttl_seconds: int = 600) -> dict[str, str]:
    code = f"{secrets.randbelow(1_000_000):06d}"
    now = now_shanghai()
    expires = now + dt.timedelta(seconds=ttl_seconds)
    challenge = {
        "code": code,
        "created_at": now.isoformat(timespec="seconds"),
        "expires_at": expires.isoformat(timespec="seconds"),
    }
    write_private_text(
        data_dir / "bind_challenge.json",
        json.dumps(challenge, ensure_ascii=False, indent=2) + "\n",
    )
    return challenge


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="加固版主人绑定入口（一次性验证码 + 脱敏确认）")
    parser.add_argument("--data-dir", help="覆盖 ILINK_DATA_DIR")
    parser.add_argument("--ilink", help="覆盖 ilink.py 路径")
    parser.add_argument("--rebind", action="store_true", help="显式确认覆盖已有 owner.json 重新绑定")
    parser.add_argument("--challenge-only", action="store_true", help="仅生成一次性绑定验证码，不调用 ilink.py bind")
    args = parser.parse_args(argv)

    data_dir = get_data_dir(args.data_dir)
    primary, allowlist = load_owner_config(data_dir)
    if primary and not args.rebind:
        print(
            f"BIND_ALREADY_CONFIGURED: owner={mask_id(primary)} (total={len(allowlist)}). "
            "如需重新绑定，请先在主聊天获主人明确确认后传入 --rebind。",
            file=sys.stderr,
        )
        return 4

    challenge = create_challenge(data_dir)
    print(f"BIND_CHALLENGE_CODE:{challenge['code']}")
    print(f"BIND_CHALLENGE_EXPIRES:{challenge['expires_at']}")
    print(
        f"请在 Muse 主聊天通知主人：10 分钟内向微信机器人发送「绑定 {challenge['code']}」完成绑定。"
    )

    if args.challenge_only:
        return 0

    ilink_path = str(get_ilink_client(args.ilink))
    cmd = [sys.executable, ilink_path, "bind"]
    if args.rebind:
        cmd.append("--force")

    env = os.environ.copy()
    env["ILINK_DATA_DIR"] = str(data_dir)
    proc = subprocess.run(cmd, env=env, text=True, capture_output=True)
    if proc.stdout:
        sys.stdout.write(proc.stdout)
    if proc.stderr:
        sys.stderr.write(proc.stderr)

    new_primary, _ = load_owner_config(data_dir)
    if proc.returncode == 0 and new_primary:
        print(f"BIND_SAFE_CONFIRMED: masked_owner={mask_id(new_primary)} (请向主人展示此脱敏 ID 确认无误)")
        challenge_file = data_dir / "bind_challenge.json"
        if challenge_file.exists():
            challenge_file.unlink(missing_ok=True)
    return proc.returncode


if __name__ == "__main__":
    raise SystemExit(main())
