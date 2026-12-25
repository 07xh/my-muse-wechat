# my-muse-wechat

基于成熟开源实现二次封装的 **Meta Muse AI ↔ 微信（腾讯官方 iLink / ClawBot 协议）** 桥接项目，专注 **路线 A：直接部署在 Muse 自带云电脑内**，零额外服务器、日常手机无需代理。

## 架构与复用说明

本项目严格遵循“**协议与可靠性层复用成熟上游 + 交付与业务层自主定制**”原则：

| 层级 | 文件 / 目录 | 来源与维护策略 |
| --- | --- | --- |
| 核心协议与状态机 | `ilink.py`、`requirements.txt`、`tests/` | 原样复用 [gfydfhcf/wechat-ilink-muse-bridge](https://github.com/gfydfhcf/wechat-ilink-muse-bridge)（MIT），不改协议代码，可无痛跟随上游同步更新 |
| 生产级 Hybrid 驱动 | `examples/muse-hook/*` | 原样复用上游 Hybrid 常驻轮询 + Hook 唤醒 + 单一维护分发器 (`ilink-dispatch.sh`) + VM 恢复 (`ilink-keeper.sh`) |
| 交付辅助工具 | `tools/qr2png.py` | 摘取自 [firstdreamlh/wechat-ilink-muse-kit](https://github.com/firstdreamlh/wechat-ilink-muse-kit)（MIT），解决仅返回 `QR_URL` 时的扫码出图问题 |
| 自研定制层 | `tools/install.sh`、`tools/push.py`、`AGENTS.md` | 面向 Muse 云电脑的一键自检、主动推送合并/幂等/24h token 预警封装，以及对齐上游最新 Hybrid 架构的中文部署与运行契约 |

## 快速部署（发给 Muse 即可）

将本仓库推送到你的 GitHub（或打包上传到 Muse 云电脑）后，直接把下面这句话发给 Muse：

```text
请先完整阅读仓库根目录的 AGENTS.md 和 tools/install.sh，按 AGENTS.md 的步骤把本项目的微信 iLink 桥接部署到你自己的云端运行环境中。
要求：
1. 数据目录放在持久化目录 $HOME/ilink-data，状态目录放在 $HOME/hooks/state；
2. 遇到扫码与 10 分钟绑定窗口时通知我操作；
3. 仅允许我的微信账号访问，默认使用北京时间 Asia/Shanghai；
4. 部署后运行 ilink.py health、smoke-test 及 tools/push.py --dry-run 验收，再通知我进行微信收发与关代理实测。
```

## 常用本地命令

```bash
# 1. 一键环境自检（不改登录态）
bash tools/install.sh --check

# 2. 主动推送封装（自动读 owner_id、合并多条、带幂等键、20h+ 自动附带续期轻提示）
python3 tools/push.py --title "晚间提醒" --item "22:30 复盘今日进度" --item "明天 08:00 有课"

# 3. 预览主动推送但不实际发送
python3 tools/push.py --dry-run --title "测试" --item "预览模式"

# 4. 运行单元测试
pytest
```

## 已知协议边界（腾讯 iLink 侧限制）

- **主动推送依赖 `context_token`（约 24 小时失效）**：若超过 1 天未在微信给机器人发消息，主动推送会返回 `ret=-2`，需你在微信发一条消息刷新 token 后恢复（`tools/push.py` 默认在超过 20 小时时自动附加续期轻提示）。
- **不支持发送语音条、出站引用、工具调用进度卡片**（腾讯通道侧限制）。
- **媒体加密为 AES-128-ECB**（协议要求，无完整性校验），敏感文件不建议走此通道。
- **单实例仅支持单微信账号**，且只能收到发给机器人的私聊消息。

## License

MIT — 保留上游 `gfydfhcf/wechat-ilink-muse-bridge` 与 `firstdreamlh/wechat-ilink-muse-kit` 的 MIT 版权声明，详见 [LICENSE](LICENSE)。
