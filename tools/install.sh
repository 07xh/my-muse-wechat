#!/usr/bin/env bash
# install.sh — Muse 云电脑（路线 A）一键环境自检、统一路径配置与服务模板生成脚本
#
# 用法:
#   bash tools/install.sh              自检 + 目录权限收紧 (700) + 生成 env.sh 与实际 service 备份 + preflight
#   bash tools/install.sh --check      仅检查，不安装依赖、不写配置
#   bash tools/install.sh --no-deps    生成配置与目录，跳过 pip 安装
#   bash tools/install.sh --status     安装后运行状态自检（权限、service 备份、凭据、心跳/进程、离线健康检查）
set -euo pipefail
umask 077

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
DATA_DIR="${ILINK_DATA_DIR:-$HOME/ilink-data}"
STATE_DIR="${ILINK_HOOK_STATE_DIR:-$HOME/hooks/state}"
CONFIG_DIR="${MY_MUSE_CONFIG_DIR:-$HOME/.config/my-muse-wechat}"
CHECK_ONLY=0
STATUS_ONLY=0
INSTALL_DEPS=1

for arg in "$@"; do
  case "$arg" in
    --check)   CHECK_ONLY=1; INSTALL_DEPS=0 ;;
    --status)  STATUS_ONLY=1; CHECK_ONLY=1; INSTALL_DEPS=0 ;;
    --no-deps) INSTALL_DEPS=0 ;;
    -h|--help) sed -n '2,9p' "$0"; exit 0 ;;
    *) echo "未知参数: $arg（使用 --help 查看用法）" >&2; exit 2 ;;
  esac
done

say()  { printf '%s\n' "$*"; }
ok()   { printf 'PASS %s\n' "$*"; }
bad()  { printf 'FAIL %s\n' "$*"; }
warn() { printf 'WARN %s\n' "$*"; }

say "== my-muse-wechat (路线 A / Muse 云电脑) 环境检查与初始化 =="
say "项目目录: $ROOT_DIR"
say "数据目录: $DATA_DIR"
say "状态目录: $STATE_DIR"
say "配置目录: $CONFIG_DIR"

# 1. Python 检查
if ! command -v python3 >/dev/null 2>&1; then
  bad "未找到 python3（需要 3.10+）"
  exit 1
fi
PYTHON_BIN="$(command -v python3)"
PY_VER="$("$PYTHON_BIN" -c 'import sys; print(".".join(map(str, sys.version_info[:3])))')"
if "$PYTHON_BIN" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)'; then
  ok "python3 $PY_VER ($PYTHON_BIN)"
else
  bad "python3 $PY_VER < 3.10"
  exit 1
fi

# 2. 持久化目录与权限收紧（DATA_DIR / STATE_DIR / CONFIG_DIR 全部 700）
case "$DATA_DIR" in
  /tmp|/tmp/*|/var/tmp|/var/tmp/*)
    warn "ILINK_DATA_DIR 位于临时目录 ($DATA_DIR)，VM 重建会丢失凭据与提醒数据库，建议改到 \$HOME 下"
    ;;
  *)
    ok "数据目录位于持久化区域"
    ;;
esac

if [ "$CHECK_ONLY" = "0" ]; then
  mkdir -p "$DATA_DIR" "$DATA_DIR/media" "$STATE_DIR" "$CONFIG_DIR"
  chmod 700 "$DATA_DIR" "$STATE_DIR" "$CONFIG_DIR" 2>/dev/null || warn "无法 chmod 700 私有目录（非致命）"
  ok "数据目录、状态目录、配置目录已创建并收紧权限为 700"
fi

# 3. 核心脚本完整性
for f in \
  "$ROOT_DIR/ilink.py" \
  "$ROOT_DIR/tools/_common.py" \
  "$ROOT_DIR/tools/qr2png.py" \
  "$ROOT_DIR/tools/push.py" \
  "$ROOT_DIR/tools/reminders.py" \
  "$ROOT_DIR/tools/bind_safe.py" \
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

# 4. 依赖检查：cryptography + 二维码渲染器 + flock + jq + systemd
if "$PYTHON_BIN" -c 'import cryptography' >/dev/null 2>&1; then
  ok "cryptography 已安装（支持图片/文件/视频加解密）"
elif [ "$INSTALL_DEPS" = "1" ]; then
  say "-- 安装依赖 cryptography..."
  if "$PYTHON_BIN" -m pip install --quiet -r "$ROOT_DIR/requirements.txt"; then
    ok "cryptography 安装成功"
  else
    warn "pip 安装失败：纯文字仍可用，媒体收发不可用"
  fi
else
  warn "cryptography 未安装：仅影响图片/文件/视频，纯文字不受影响"
fi

if command -v qrencode >/dev/null 2>&1; then
  ok "二维码渲染器可用: qrencode"
elif "$PYTHON_BIN" -c 'import qrcode, PIL' >/dev/null 2>&1; then
  ok "二维码渲染器可用: python qrcode[pil]"
else
  warn "未检测到 qrencode 或 python qrcode[pil]：若服务端只返回 QR_URL，tools/qr2png.py 将无法直接生成 PNG"
fi

if command -v flock >/dev/null 2>&1; then
  ok "flock 可用"
else
  warn "未找到 flock：Hybrid 分发器与 hook 单实例锁需要 flock"
fi

if command -v systemctl >/dev/null 2>&1 && systemctl --version >/dev/null 2>&1; then
  ok "检测到 systemd（支持 Hybrid 常驻 daemon + keeper 自动恢复）"
else
  warn "当前环境未启用 systemd：请使用纯 Hook 驱动（run-watch.sh + run-dispatch.sh + run-reminders.sh）"
fi

# 5. 生成统一环境配置 env.sh、包装入口脚本与无占位符的 ilink-daemon.service 备份
RUN_USER="$(id -un)"
UNIT_BACKUP="$DATA_DIR/ilink-daemon.service"
ENV_FILE="$CONFIG_DIR/env.sh"

if [ "$CHECK_ONLY" = "0" ]; then
  cat > "$ENV_FILE" <<EOF
# my-muse-wechat 统一运行时环境变量（由 tools/install.sh 自动生成，权限 600）
export ILINK_BRIDGE_DIR="$DATA_DIR"
export ILINK_CLIENT="$ROOT_DIR/ilink.py"
export ILINK_DATA_DIR="$DATA_DIR"
export ILINK_HOOK_STATE_DIR="$STATE_DIR"
export ILINK_DAEMON_UNIT_SRC="$UNIT_BACKUP"
export TZ="Asia/Shanghai"
EOF
  chmod 600 "$ENV_FILE"
  ok "已生成统一环境配置: $ENV_FILE"

  cat > "$CONFIG_DIR/run-watch.sh" <<EOF
#!/usr/bin/env bash
set -euo pipefail
source "$ENV_FILE"
exec bash "$ROOT_DIR/examples/muse-hook/ilink-watch.sh" "\$@"
EOF

  cat > "$CONFIG_DIR/run-dispatch.sh" <<EOF
#!/usr/bin/env bash
set -euo pipefail
source "$ENV_FILE"
exec bash "$ROOT_DIR/examples/muse-hook/ilink-dispatch.sh" "\$@"
EOF

  cat > "$CONFIG_DIR/run-reminders.sh" <<EOF
#!/usr/bin/env bash
set -euo pipefail
source "$ENV_FILE"
exec "$PYTHON_BIN" "$ROOT_DIR/tools/reminders.py" run-due "\$@"
EOF

  chmod 700 "$CONFIG_DIR/run-watch.sh" "$CONFIG_DIR/run-dispatch.sh" "$CONFIG_DIR/run-reminders.sh"
  ok "已生成统一入口脚本: run-watch.sh / run-dispatch.sh / run-reminders.sh"

  cat > "$UNIT_BACKUP" <<EOF
[Unit]
Description=iLink WeChat bridge hybrid poll daemon (my-muse-wechat)
After=network-online.target
Wants=network-online.target
StartLimitIntervalSec=300
StartLimitBurst=10

[Service]
Type=simple
WorkingDirectory=$ROOT_DIR
Environment=ILINK_DATA_DIR=$DATA_DIR
Environment=ILINK_HOOK_STATE_DIR=$STATE_DIR
Environment=ILINK_CLIENT=$ROOT_DIR/ilink.py
Environment=ILINK_BRIDGE_DIR=$DATA_DIR
Environment=TZ=Asia/Shanghai
ExecStart=$PYTHON_BIN $ROOT_DIR/ilink.py daemon
Restart=always
RestartSec=5
TimeoutStopSec=180
User=$RUN_USER

[Install]
WantedBy=multi-user.target
EOF
  chmod 600 "$UNIT_BACKUP"

  if grep -Eq '/path/to/|User=ilink' "$UNIT_BACKUP"; then
    bad "生成的 systemd unit 仍包含占位符，请检查: $UNIT_BACKUP"
    exit 1
  fi
  ok "已生成无占位符 systemd 恢复备份: $UNIT_BACKUP (User=$RUN_USER)"
fi

# 6. 运行态自检模式 (--status)
# 退出码: 0=正常 | 1=存在警告 | 2=未登录或未绑定 | 3=服务停止或心跳过期 | 4=配置或健康检查损坏
if [ "$STATUS_ONLY" = "1" ]; then
  CODE_BAD=0
  CODE_STOPPED=0
  CODE_NOT_READY=0
  CODE_WARN=0
  say "-- 运行态自检 (--status)"

  for d in "$DATA_DIR" "$STATE_DIR" "$CONFIG_DIR"; do
    if [ -d "$d" ]; then
      perm="$(stat -c '%a' "$d" 2>/dev/null || stat -f '%Lp' "$d" 2>/dev/null || echo unknown)"
      if [ "$perm" = "700" ]; then
        ok "目录权限 700: $d"
      else
        warn "目录权限为 $perm（建议 700）: $d"; CODE_WARN=1
      fi
    else
      bad "目录缺失: $d"; CODE_BAD=1
    fi
  done

  if [ -f "$ENV_FILE" ]; then
    ok "统一环境配置存在: $ENV_FILE"
  else
    bad "缺失环境配置: $ENV_FILE"; CODE_BAD=1
  fi

  if [ -f "$UNIT_BACKUP" ]; then
    if grep -Eq '/path/to/|User=ilink' "$UNIT_BACKUP"; then
      bad "service 备份仍含占位符: $UNIT_BACKUP"; CODE_BAD=1
    else
      ok "service 恢复备份有效: $UNIT_BACKUP"
    fi
  else
    warn "未找到 service 备份: $UNIT_BACKUP"; CODE_WARN=1
  fi

  if [ ! -f "$DATA_DIR/session.json" ]; then
    bad "尚未登录: $DATA_DIR/session.json 缺失"; CODE_NOT_READY=1
  else
    ok "登录态存在: session.json"
  fi
  if [ ! -f "$DATA_DIR/owner.json" ]; then
    bad "尚未绑定主人: $DATA_DIR/owner.json 缺失"; CODE_NOT_READY=1
  else
    ok "主人白名单存在: owner.json"
  fi

  # 检查 daemon 服务或 Hook 心跳真实年龄（超过 120s 视为过期）
  HEARTBEAT_FRESH=0
  NOW_EPOCH="$(date +%s)"
  if command -v systemctl >/dev/null 2>&1 && systemctl is-active --quiet ilink-daemon 2>/dev/null; then
    ok "systemd 服务 ilink-daemon 正在运行"
    HEARTBEAT_FRESH=1
  fi
  for hb in "$STATE_DIR/ilink-daemon-heartbeat" "$STATE_DIR/ilink-heartbeat"; do
    if [ -f "$hb" ]; then
      mtime="$(stat -c '%Y' "$hb" 2>/dev/null || stat -f '%m' "$hb" 2>/dev/null || echo 0)"
      age=$((NOW_EPOCH - mtime))
      if [ "$age" -le 120 ]; then
        ok "心跳新鲜 (${age}s): $hb"
        HEARTBEAT_FRESH=1
      else
        warn "心跳过期 (${age}s > 120s): $hb"
      fi
    fi
  done
  if [ "$HEARTBEAT_FRESH" = "0" ]; then
    bad "未检测到运行中的 ilink-daemon 或新鲜心跳 (<=120s)"; CODE_STOPPED=1
  fi

  # 检查定时任务挂载（非强制，仅提示）
  if command -v crontab >/dev/null 2>&1; then
    if crontab -l 2>/dev/null | grep -q 'run-reminders.sh'; then
      ok "crontab 已挂载 run-reminders.sh"
    else
      warn "crontab 未检测到 run-reminders.sh"; CODE_WARN=1
    fi
  fi

  # 检查最近提醒调度记录
  if [ -f "$DATA_DIR/reminders.db" ]; then
    last_run="$("$PYTHON_BIN" -c 'import sqlite3,sys; c=sqlite3.connect(sys.argv[1]); r=c.execute("SELECT executed_at,status FROM reminder_runs ORDER BY id DESC LIMIT 1").fetchone(); print(f"{r[0]} ({r[1]})" if r else "none")' "$DATA_DIR/reminders.db" 2>/dev/null || echo "unreadable")"
    ok "提醒数据库可读，最近调度: $last_run"
  fi

  set +e
  ILINK_DATA_DIR="$DATA_DIR" ILINK_HOOK_STATE_DIR="$STATE_DIR" ILINK_CLIENT="$ROOT_DIR/ilink.py" \
    "$PYTHON_BIN" "$ROOT_DIR/ilink.py" health --offline
  HC=$?
  set -e
  if [ "$HC" -eq 0 ]; then
    ok "ilink.py health --offline 通过"
  elif [ "$HC" -eq 1 ]; then
    warn "ilink.py health --offline 返回警告 (exit=1)"; CODE_WARN=1
  else
    bad "ilink.py health --offline 返回 BAD (exit=$HC)"; CODE_BAD=1
  fi

  if [ "$CODE_NOT_READY" -ne 0 ]; then
    say "INSTALL_STATUS_NOT_READY"
    exit 2
  fi
  if [ "$CODE_BAD" -ne 0 ]; then
    say "INSTALL_STATUS_BAD"
    exit 4
  fi
  if [ "$CODE_STOPPED" -ne 0 ]; then
    say "INSTALL_STATUS_STOPPED"
    exit 3
  fi
  if [ "$CODE_WARN" -ne 0 ]; then
    say "INSTALL_STATUS_WARN"
    exit 1
  fi
  say "INSTALL_STATUS_OK"
  exit 0
fi

# 7. 运行上游协议预检
say "-- 运行 ilink.py preflight"
set +e
ILINK_DATA_DIR="$DATA_DIR" ILINK_HOOK_STATE_DIR="$STATE_DIR" ILINK_CLIENT="$ROOT_DIR/ilink.py" \
  "$PYTHON_BIN" "$ROOT_DIR/ilink.py" preflight
PF=$?
set -e
if [ $PF -eq 0 ]; then
  ok "ilink.py preflight 通过"
else
  bad "ilink.py preflight 未通过（exit=$PF）"
fi

say ""
say "下一步（严格按顺序执行）："
say "  0) 加载统一环境: source \"$ENV_FILE\""
if [ ! -f "$DATA_DIR/session.json" ]; then
  say "  1) python3 \"$ROOT_DIR/ilink.py\" qrcode"
  say "     （若仅返回 QR_URL，用 python3 \"$ROOT_DIR/tools/qr2png.py\" \"<QR_URL>\" -o \"$DATA_DIR/qrcode.png\"）"
  say "  2) python3 \"$ROOT_DIR/ilink.py\" login <qrcode-id>"
else
  say "  [已完成] 登录态存在: $DATA_DIR/session.json"
fi
if [ ! -f "$DATA_DIR/owner.json" ]; then
  say "  3) python3 \"$ROOT_DIR/tools/bind_safe.py\" start && python3 \"$ROOT_DIR/tools/bind_safe.py\" wait"
  say "     （主聊天核对脱敏 ID 后再执行 python3 \"$ROOT_DIR/tools/bind_safe.py\" confirm）"
else
  say "  [已完成] 主人白名单存在: $DATA_DIR/owner.json"
fi
say "  4) 挂 Hook: bash \"$CONFIG_DIR/run-watch.sh\"（每 ~5 秒）"
say "  5) 挂维护 Cron: bash \"$CONFIG_DIR/run-dispatch.sh\"（每 2 分钟）"
say "  6) 挂独立提醒 Cron: bash \"$CONFIG_DIR/run-reminders.sh\"（每 1 分钟）"
say "  7) 如支持 systemd，安装 $UNIT_BACKUP 到 /etc/systemd/system/ilink-daemon.service 并 enable --now"
say "  8) 验收: python3 \"$ROOT_DIR/ilink.py\" health && python3 \"$ROOT_DIR/ilink.py\" smoke-test"

if [ $PF -ne 0 ]; then
  exit 1
fi
say "INSTALL_CHECK_OK"
