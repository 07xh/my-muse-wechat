"""_common.py — my-muse-wechat 自研工具层共享配置、权限与状态辅助模块。"""
from __future__ import annotations

import datetime as dt
import json
import os
from pathlib import Path
from typing import Any

TZ_SHANGHAI = dt.timezone(dt.timedelta(hours=8), name="Asia/Shanghai")


def get_repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def get_data_dir(explicit: str | None = None) -> Path:
    if explicit:
        return Path(explicit).expanduser()
    env = os.environ.get("ILINK_DATA_DIR")
    if env:
        return Path(env).expanduser()
    return Path.home() / "ilink-data"


def get_state_dir(explicit: str | None = None) -> Path:
    if explicit:
        return Path(explicit).expanduser()
    env = os.environ.get("ILINK_HOOK_STATE_DIR") or os.environ.get("ILINK_HOOK_STATE")
    if env:
        return Path(env).expanduser()
    return Path.home() / "hooks" / "state"


def get_ilink_client(explicit: str | None = None) -> Path:
    if explicit:
        return Path(explicit).expanduser()
    env = os.environ.get("ILINK_CLIENT")
    if env:
        return Path(env).expanduser()
    return get_repo_root() / "ilink.py"


def chmod_safe(path: Path, mode: int) -> None:
    try:
        os.chmod(path, mode)
    except OSError:
        pass


def ensure_private_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    chmod_safe(path, 0o700)
    return path


def write_private_text(path: Path, content: str) -> None:
    ensure_private_dir(path.parent)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    tmp.write_text(content, encoding="utf-8")
    chmod_safe(tmp, 0o600)
    os.replace(tmp, path)
    chmod_safe(path, 0o600)


def append_private_jsonl(path: Path, record: dict[str, Any]) -> None:
    ensure_private_dir(path.parent)
    line = json.dumps(record, ensure_ascii=False) + "\n"
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
    fd = os.open(str(path), flags, 0o600)
    try:
        os.write(fd, line.encode("utf-8"))
    finally:
        os.close(fd)
    chmod_safe(path, 0o600)


def load_json(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def load_owner_config(data_dir: Path) -> tuple[str | None, list[str]]:
    owner = load_json(data_dir / "owner.json")
    if not owner:
        return None, []
    primary = owner.get("owner_id")
    primary_str = primary.strip() if isinstance(primary, str) and primary.strip() else None
    raw_ids = owner.get("owner_ids")
    ids: list[str] = []
    if isinstance(raw_ids, list):
        for item in raw_ids:
            if isinstance(item, str) and item.strip() and item.strip() not in ids:
                ids.append(item.strip())
    if primary_str and primary_str not in ids:
        ids.insert(0, primary_str)
    return primary_str, ids


def mask_id(raw_id: str) -> str:
    s = raw_id.strip()
    if len(s) <= 6:
        return "***"
    return f"{s[:3]}***{s[-4:]}"


def now_shanghai() -> dt.datetime:
    return dt.datetime.now(TZ_SHANGHAI)
