#!/usr/bin/env python3
"""qr2png.py — 把 ilink.py qrcode 打印的 QR_URL 变成一张权限受控 (0600) 的 PNG。

背景：iLink 有时下发的是 `qrcode_img_content` 的 URL（liteapp 链接）而不是
data:image base64，此时 `ilink.py qrcode` 只打印 `QR_URL:<链接>`，没有图片文件。
本脚本补这一步，并确保生成的二维码图片文件权限为 0600，防止本机其他用户读取。

用法：
    python3 tools/qr2png.py <QR_URL> [-o qrcode.png]
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path


def _arg(argv: list[str], flag: str, default: str | None = None) -> str | None:
    if flag in argv:
        i = argv.index(flag)
        if i + 1 < len(argv):
            return argv[i + 1]
    return default


def _clean(argv: list[str]) -> list[str]:
    out, skip = [], False
    for a in argv:
        if skip:
            skip = False
            continue
        if a in ("-o", "--out"):
            skip = True
            continue
        out.append(a)
    return out


def _tighten_perm(path: Path) -> None:
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def main(argv: list[str]) -> int:
    rest = _clean(argv[1:])
    url = rest[0] if rest else ""
    if not url.startswith("http"):
        print("用法: python3 tools/qr2png.py <QR_URL> [-o qrcode.png]", file=sys.stderr)
        return 2
    out = Path(_arg(argv, "-o") or _arg(argv, "--out") or "qrcode.png").expanduser()
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(f".{out.name}.tmp.{os.getpid()}")

    try:
        os.umask(0o077)
    except AttributeError:
        pass

    if shutil.which("qrencode"):
        subprocess.run(["qrencode", "-o", str(tmp), "-s", "8", "-m", "2", url], check=True)
        _tighten_perm(tmp)
        os.replace(tmp, out)
        _tighten_perm(out)
        print(f"QR_PNG:{out}")
        return 0

    try:
        import qrcode  # noqa: F401
    except ImportError:
        print(
            "没有可用的二维码渲染器。任选其一后重跑：\n"
            "  apt install qrencode\n"
            "  pip install 'qrcode[pil]'\n"
            f"原始链接（可直接在手机上打开，或用任意二维码工具生成）：\n{url}",
            file=sys.stderr,
        )
        return 2

    import qrcode

    img = qrcode.make(url)
    img.save(str(tmp))
    _tighten_perm(tmp)
    os.replace(tmp, out)
    _tighten_perm(out)
    print(f"QR_PNG:{out}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
