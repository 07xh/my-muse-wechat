# my-muse-wechat

基于成熟开源实现二次封装的 **Meta Muse AI ↔ 微信（腾讯官方 iLink / ClawBot 协议）** 桥接项目，专注 **路线 A：直接部署在 Muse 自带云电脑内**，零额外服务器、日常手机无需代理，并内置**独立的分钟级 SQLite 定时提醒引擎**。

## 架构与复用说明

本项目遵循“**协议与可靠性层复用成熟上游 + 部署/安全/提醒业务层自主加固**”原则，第三方 MIT 许可归属见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)：

| 层级 | 文件 / 目录 | 说明 |
| --- | --- | --- |
| 核心协议与状态机 | `ilink.py`、`daemon.py`、`tests/` | 原样复用 `gfydfhcf/wechat-ilink-muse-bridge`（MIT） |
| 生产级 Hybrid 驱动 | `examples/muse-hook/*` | 原样复用上游 Hybrid 轮询 + Hook 唤醒 + 分发器 + keeper |
| 加固交付与安全层 | `tools/install.sh`、`tools/qr2png.py`、`tools/bind_safe.py` | 一键自检、统一 `env.sh` 与无占位符 `ilink-daemon.service` 备份、目录 `700`/文件 `600` 权限、6 位随机绑定验证码 + 脱敏身份确认 |
| 独立提醒与推送层 | `tools/reminders.py`、`tools/push.py`、`tools/_common.py` | SQLite 分钟级定时提醒（单次/每日/每周/间隔/延后/免打扰/过期策略）、防同日误去重幂等键、主人白名单强制校验、推送状态日志与备用 Webhook 降级 |
| 中文部署契约 | `AGENTS.md` | 对齐最新 Hybrid + 独立提醒调度器架构的中文版 Muse 运行契约 |

## 快速部署（发给 Muse 即可）

```text
请帮我在你自己的云端运行环境中部署微信 iLink 桥接与独立定时提醒系统。
仓库地址：https://github.com/07xh/my-muse-wechat

请严格按以下要求执行：
1. 先克隆仓库并完整阅读 AGENTS.md 与 tools/install.sh；
2. 运行 bash tools/install.sh 并 source "$HOME/.config/my-muse-wechat/env.sh"，确认输出 INSTALL_CHECK_OK；
3. 遇到微信扫码时把二维码发给我（若仅返回 QR_URL，用 tools/qr2png.py 转成 PNG）；
4. 使用两阶段安全绑定：`python3 tools/bind_safe.py start` → `python3 tools/bind_safe.py wait`（独占驱动锁接收验证码消息）→ 主聊天核对脱敏 ID 后执行 `python3 tools/bind_safe.py confirm`；
5. 通过 install.sh 生成的 run-watch.sh（每 5s）、run-dispatch.sh（每 2m）、run-reminders.sh（每 1m）完成挂载，若支持 systemd 则安装生成的 $ILINK_DATA_DIR/ilink-daemon.service；
6. 默认使用北京时间 Asia/Shanghai，所有日常提醒写入 tools/reminders.py；
7. 部署后运行 ilink.py health、ilink.py smoke-test 与 tools/push.py --dry-run 验收，再通知我进行微信收发、2 分钟提醒及关代理实测。如遇限制或失败请如实汇报。
```

## 常用本地命令

```bash
# 1. 一键环境自检与统一配置生成
bash tools/install.sh
source "$HOME/.config/my-muse-wechat/env.sh"

# 2. 独立 SQLite 定时提醒（支持同一天不同时间相同内容，绝不误去重）
python3 tools/reminders.py add --title "喝水提醒" --message "喝水" --type daily --spec "08:00"
python3 tools/reminders.py add --title "喝水提醒" --message "喝水" --type daily --spec "14:00"
python3 tools/reminders.py list
python3 tools/reminders.py snooze 1 --minutes 10
python3 tools/reminders.py run-due --dry-run

# 3. 主动推送封装（强制主人白名单、按 task_id+scheduled_at 防误去重、20h+ 续期提示、支持备用 Webhook）
python3 tools/push.py --dry-run --task-id daily-brief --scheduled-at "2026-12-25T08:00+08:00" --title "早安日程" --item "08:00 高数课"

# 4. 运行全部单元测试（零外部测试框架依赖）
python3 -m unittest discover -s tests -v
```

## 已知协议边界（腾讯 iLink 侧限制）

- **主动推送依赖 `context_token`（约 24 小时失效）**：若超过 1 天未在微信给机器人发消息，主动推送会返回 `ret=-2`。`tools/push.py` 在 token 超过 20 小时会自动附加续期轻提示，重要提醒可配置 `PUSH_FALLBACK_WEBHOOK` 启用备用通知通道。
- **不支持发送语音条、出站引用、工具调用进度卡片**（腾讯通道侧限制）。
- **媒体加密为 AES-128-ECB**（协议要求，无完整性校验），敏感文件不建议走此通道。
- **单实例仅支持单微信账号**，且只能收到发给机器人的私聊消息。

## License

MIT — 完整许可与上游版权归属见 [LICENSE](LICENSE) 与 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。
