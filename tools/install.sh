#!/usr/bin/env bash
# install.sh — Muse 云电脑（路线 A）一键环境自检与初始化脚本
#
# 用法:
#   bash tools/install.sh           环境检查 + 准备数据目录 + 安装依赖 + preflight
#   bash tools/install.sh --check   只做检查，不安装依赖，不改登录态
#   bash tools/install.sh --no-deps 检查并准备目录，跳过 pip 安装
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
DATA_DIR="${ILINK_DATA_DIR:-$HOME/ilink-data}"
STATE_DIR="${ILINK_HOOK_STATE_DIR:-$HOME/hooks/state}"
CHECK_ONLY=0
INSTALL_DEPS=1

for arg in "$@"; do
  case "$arg" in
    --check)   CHECK_ONLY=1; INSTALL_DEPS=0 ;;
    --no-deps) INSTALL_DEPS=0 ;;
    -h|--help) sed -n '2,8p' "$0"; exit 0 ;;
    *) echo "未知参数: $arg（使用 --help 查看用法）" >&2; exit 2 ;;
  esac
done

say()  { printf '%s\n' "$*"; }
ok()   { printf 'PASS %s\n' "$*"; }
bad()  { printf 'FAIL %s\n' "$*"; }
warn() { printf 'WARN %s\n' "$*"; }

say "== my-muse-wechat (路线 A / Muse 云电脑) 环境检查 =="
say "项目目录: $ROOT_DIR"
say "数据目录: $DATA_DIR"
say "状态目录: $STATE_DIR"

# 1. Python 版本检查
if ! command -v python3 >/dev/null 2>&1; then
  bad "未找到 python3（需要 3.10+）"
  exit 1
fi
PY_VER="$(python3 -c 'import sys; print(".".join(map(str, sys.version_info[:3])))')"
if python3 -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)'; then
  ok "python3 $PY_VER"
else
  bad "python3 $PY_VER < 3.10"
  exit 1
fi

# 2. 检查数据目录持久化位置（不要放 /tmp）
case "$DATA_DIR" in
  /tmp|/tmp/*|/var/tmp|/var/tmp/*)
    warn "ILINK_DATA_DIR 位于临时目录 ($DATA_DIR)，VM 重建会丢失凭据与去重账本，建议改到 \$HOME 下"
    ;;
  *)
    ok "数据目录路径位于持久化区域"
    ;;
esac

if [ "$CHECK_ONLY" = "0" ]; then
  mkdir -p "$DATA_DIR" "$DATA_DIR/media" "$STATE_DIR"
  chmod 700 "$DATA_DIR" 2>/dev/null || warn "无法 chmod 700 $DATA_DIR（非致命）"
  ok "数据目录与状态目录已就绪"
fi

# 3. 检查核心脚本完整性
for f in \
  "$ROOT_DIR/ilink.py" \
  "$ROOT_DIR/tools/qr2png.py" \
  "$ROOT_DIR/tools/push.py" \
  "$ROOT_DIR/examples/muse-hook/ilink-watch.sh" \
  "$ROOT_DIR/examples/muse-hook/ilink-dispatch.sh" \
  "$ROOT_DIR/examples/muse-hook/ilink-keeper.sh" \
  "$ROOT_DIR/examples/muse-hook/ilink-pending-watchdog.sh" \
  "$ROOT_DIR/examples/muse-hook/ilink-warm-wait.sh" \
  "$ROOT_DIR/examples/muse-hook/ilink-daemon.service"; do
  if [ -f "$f" ]; then
    ok "存在: ${f#$ROOT_DIR/}"
  else
    bad "缺失关键文件: ${f#$ROOT_DIR/}"
    exit 1
  fi
done

# 4. 检查依赖 cryptography
if python3 -c 'import cryptography' >/dev/null 2>&1; then
  ok "cryptography 已安装（支持图片/文件/视频加解密）"
elif [ "$INSTALL_DEPS" = "1" ]; then
  say "-- 安装依赖 cryptography..."
  if python3 -m pip install --quiet -r "$ROOT_DIR/requirements.txt"; then
    ok "cryptography 安装成功"
  else
    warn "pip 安装失败：纯文字仍可用，媒体收发不可用"
  fi
else
  warn "cryptography 未安装：仅影响图片/文件/视频，纯文字不受影响"
fi

# 5. 检查 flock（Hook 与分发器需要）
if command -v flock >/dev/null 2>&1; then
  ok "flock 可用"
else
  warn "未找到 flock：Hybrid 分发器与 hook 单实例锁需要 flock"
fi

# 6. 运行上游协议预检
say "-- 运行 ilink.py preflight"
set +e
ILINK_DATA_DIR="$DATA_DIR" ILINK_HOOK_STATE_DIR="$STATE_DIR" python3 "$ROOT_DIR/ilink.py" preflight
PF=$?
set -e
if [ $PF -eq 0 ]; then
  ok "ilink.py preflight 通过"
else
  bad "ilink.py preflight 未通过（exit=$PF）"
fi

say ""
say "下一步（严格按顺序执行，不要提前启动驱动）："
if [ ! -f "$DATA_DIR/session.json" ]; then
  say "  1) ILINK_DATA_DIR=\"$DATA_DIR\" python3 \"$ROOT_DIR/ilink.py\" qrcode"
  say "     （若仅返回 QR_URL，用 python3 \"$ROOT_DIR/tools/qr2png.py\" \"<QR_URL>\" -o qrcode.png 转图）"
  say "  2) ILINK_DATA_DIR=\"$DATA_DIR\" python3 \"$ROOT_DIR/ilink.py\" login <qrcode-id>"
else
  say "  [已完成] 登录态存在: $DATA_DIR/session.json"
fi
if [ ! -f "$DATA_DIR/owner.json" ]; then
  say "  3) ILINK_DATA_DIR=\"$DATA_DIR\" python3 \"$ROOT_DIR/ilink.py\" bind"
else
  say "  [已完成] 主人白名单存在: $DATA_DIR/owner.json"
fi
say "  4) 按 AGENTS.md 第 2 节启动 Hybrid（ilink-daemon + ilink-watch.sh + ilink-dispatch.sh）"
say "  5) ILINK_DATA_DIR=\"$DATA_DIR\" python3 \"$ROOT_DIR/ilink.py\" health && python3 \"$ROOT_DIR/ilink.py\" smoke-test"

if [ $PF -ne 0 ]; then
  exit 1
fi
say "INSTALL_CHECK_OK"
