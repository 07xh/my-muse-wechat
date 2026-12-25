#!/usr/bin/env python3
"""qr2png.py — 把 ilink.py qrcode 打印的 QR_URL 变成一张可以直接发给主人的 PNG。

背景：iLink 有时下发的是 `qrcode_img_content` 的 URL（liteapp 链接）而不是
data:image base64，此时 `ilink.py qrcode` 只打印 `QR_URL:<链接>`，没有图片文件。
手机上要扫码就得有图，本脚本补这一步。

用法：
    python3 qr2png.py <QR_URL> [-o qr.png]

依赖顺序（都不在 requirements 里，能装哪个用哪个）：
    1) 系统命令 qrencode
    2) python 包 qrcode（pip install qrcode pillow）
    3) 都没有：打印链接并退出 2，让调用方自己渲染
"""
import shutil
import subprocess
import sys


def _arg(argv, flag, default=None):
    if flag in argv:
        i = argv.index(flag)
        if i + 1 < len(argv):
            return argv[i + 1]
    return default


def _clean(argv):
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


def main(argv):
    rest = _clean(argv[1:])
    url = rest[0] if rest else ""
    if not url.startswith("http"):
        print("用法: python3 qr2png.py <QR_URL> [-o qr.png]", file=sys.stderr)
        return 2
    out = _arg(argv, "-o") or _arg(argv, "--out") or "qrcode.png"

    if shutil.which("qrencode"):
        subprocess.run(["qrencode", "-o", out, "-s", "8", "-m", "2", url], check=True)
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
    img.save(out)
    print(f"QR_PNG:{out}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
