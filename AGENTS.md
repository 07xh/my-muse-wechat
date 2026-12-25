# AGENTS.md — Muse 云电脑部署与运行契约（路线 A / 中文生产版）

你是运行在 Muse 云端环境中的 AI 助理（Muse 本体）。主人希望通过本仓库将个人微信（腾讯官方 iLink / ClawBot 协议）直接接入到你身上，实现**零额外服务器、免代理日常收发、分钟级独立定时提醒、保留长期记忆与工具能力**。

请严格按以下顺序执行；整个流程只有**微信扫码**与**发验证码完成绑定**需要主人操作，其余步骤由你自动完成。

---

## 0. 前置自检与统一环境配置（不要跳过）

运行一键初始化脚本（自动检查 Python 3.10+、依赖、`flock`、`systemd`、二维码渲染器，并将数据目录、状态目录、配置目录权限全部收紧为 `700`，同时生成统一环境变量文件与无占位符的 `ilink-daemon.service` 恢复备份）：

```bash
bash tools/install.sh
source "$HOME/.config/my-muse-wechat/env.sh"
```

- 确认输出 `INSTALL_CHECK_OK`。
- `env.sh` 统一导出 `ILINK_BRIDGE_DIR`、`ILINK_CLIENT`（指向仓库根目录 `ilink.py`，避免 daemon 崩溃后 hook 找不到脚本）、`ILINK_DATA_DIR`、`ILINK_HOOK_STATE_DIR`、`ILINK_DAEMON_UNIT_SRC` 与 `TZ="Asia/Shanghai"`。
- **禁止**把 `ILINK_DATA_DIR` 放在 `/tmp` 等临时盘，否则 VM 重建会丢失凭据、账本与提醒数据库。

---

## 1. 微信扫码登录（仅需主人操作一次）

```bash
python3 "$ILINK_CLIENT" qrcode
```

- 若输出 `QR_IMAGE:<路径>`，直接把该图片展示给主人。
- 若输出 `QR_URL:<链接>`，用工具转为 `0600` 权限 PNG 再发给主人：
  ```bash
  python3 tools/qr2png.py "<QR_URL>" -o "$ILINK_DATA_DIR/qrcode.png"
  ```
- 等主人在微信中扫码确认后，运行：
  ```bash
  python3 "$ILINK_CLIENT" login <qrcode-id>
  ```
- 登录态保存在 `$ILINK_DATA_DIR/session.json`。**安全红线**：这是登录凭据，严禁提交、外传或贴入聊天记录。

---

## 2. 两阶段安全主人绑定（必需，且必须在启动驱动前完成）

使用带一次性 6 位随机验证码、有效期校验与主聊天二次确认的加固入口（**主聊天确认前绝不写入 `owner.json`**）：

```bash
python3 tools/bind_safe.py start
python3 tools/bind_safe.py wait
```

- `start` 生成独立 `challenge_id` 与 6 位一次性验证码（同时自动撤销任何旧的待确认状态）；立即在 Muse 主聊天通知主人：**“请在 10 分钟内向微信机器人发送「绑定 <验证码>」。”**
- `wait` 独占驱动锁直接从微信轮询接收验证消息（不将未授权消息交给 Muse），校验通过后一次性消费验证码并暂存到 `bind_pending.json`（含 `context_token`），**此时绝不写入 `owner.json`**。
- 将输出的脱敏 ID（`BIND_PENDING_CONFIRM: challenge_id=... masked_owner=...`）展示给主人在主聊天确认无误后，再执行正式授权并同步 `context_token`：
  ```bash
  python3 tools/bind_safe.py confirm --challenge-id "<challenge_id>"
  ```
- 已有 `owner.json` 时默认拒绝覆盖；仅在主聊天获主人明确确认后使用 `python3 tools/bind_safe.py start --rebind` 走完 `wait -> confirm` 替换并自动备份旧 `owner.json`。如需中止绑定，执行 `python3 tools/bind_safe.py cancel`。

---

## 3. 部署生产驱动、独立提醒调度器与恢复机制

请**统一通过 `install.sh` 生成的包装脚本**挂载（自动加载 `env.sh`，保证所有进程路径和环境变量一致）：

1. **Hook 监听（每 ~5 秒）**：
   ```bash
   bash "$HOME/.config/my-muse-wechat/run-watch.sh"
   ```
2. **单一维护分发器 Cron（每 2 分钟，只建这 1 个维护 cron）**：
   ```bash
   bash "$HOME/.config/my-muse-wechat/run-dispatch.sh"
   ```
   遇到输出 `DUE:<task>` 的动脑任务，由你执行后调用 `bash "$HOME/.config/my-muse-wechat/run-dispatch.sh" --mark-done <task>`。
3. **独立分钟级提醒调度器 Cron（每 1 分钟，不依赖 AI 推理）**：
   ```bash
   bash "$HOME/.config/my-muse-wechat/run-reminders.sh"
   ```
   自动扫描 SQLite 数据库 `$ILINK_DATA_DIR/reminders.db` 并准时触发到期提醒。
4. **Hybrid 常驻轮询服务（若环境支持 `systemd`）**：
   - 将 `install.sh` 生成且已校验无占位符的 `$ILINK_DATA_DIR/ilink-daemon.service` 安装到 `/etc/systemd/system/ilink-daemon.service` 并 `systemctl daemon-reload && systemctl enable --now ilink-daemon`。
   - 若 Muse VM 重建清空 `/etc`，`ilink-keeper.sh` 会自动从 `$ILINK_DAEMON_UNIT_SRC`（即 `$ILINK_DATA_DIR/ilink-daemon.service`）恢复并拉起服务；若环境不支持 `systemd`，仅运行上面的 `run-watch.sh` + `run-dispatch.sh` + `run-reminders.sh` 即可。

---

## 4. Worker 回复与消息处理契约

1. **原子认领与续租**：用 `mv` 将 `ilink-pending.json` 原子认领为 `ilink-processing.json`，认领后立刻 `touch` 刷新时间戳；长耗时任务每 ~60 秒 `touch` 续租。
2. **连发合并（发送前复查）**：回复发出前再查一次 `ilink-pending.json`，有新消息则合并进上下文重新组织（最多 3 轮）。
3. **发送幂等与防重**：
   - 每次调用 `ilink.py send` 必须带 `--key <首条message_id>`（多气泡加 `-1`、`-2`）。
   - **绝不手动重试失败的发送**，防止服务端已收但超时未回执造成双发。
   - 正文必须非空且不能以 `--` 开头。
4. **热态守候（Warm Wait）**：回复后运行 `examples/muse-hook/ilink-warm-wait.sh`（默认空闲 180s / 上限 30m），收到 `NEW_MESSAGES` 直接循环认领。
5. **媒体与引用处理**：
   - `media_status == ready` 时真实看图/读文件再回答；`pending` 时先跑 `ilink.py fetch-media`；`retry_wait` / `failed` 如实说明。
   - 注意：媒体通道使用协议强制的 AES-128-ECB（无完整性校验），不要通过微信收发高度敏感文件。媒体下载重试计数为 5 轮（`5 fetch passes` × 每轮最多 4 次 CDN 尝试），退避计时基于系统墙钟（`wall clock`），大幅校时可能影响重试时机。
6. **Markdown 与回复风格**：微信支持标题、粗体、代码块、列表、链接、表格、引用、分割线；**不要使用**任务列表 `[ ]`、Markdown 图片语法和 LaTeX `$...$` 公式。先给结论再给细节，少用模板套话。
7. **跨通道记忆同步**：冷启动读取 6 小时内的 `~/hooks/state/shared-context.md`；新决定/进展追加到 `~/hooks/state/memory-events.jsonl`（禁写凭据）。

---

## 5. 定时提醒与主动推送规范（北京时间 `Asia/Shanghai`）

- 当主人在微信中要求**新增、查询、修改、延后或取消提醒**时，直接调用独立 SQLite 提醒工具 `tools/reminders.py`，不要把定时提醒只记在纯文本里：
  ```bash
  # 新增每日喝水提醒（不同时间点各自生成独立幂等键，不会被误去重）
  python3 tools/reminders.py add --title "喝水提醒" --message "喝水" --type daily --spec "08:00"
  python3 tools/reminders.py add --title "喝水提醒" --message "喝水" --type daily --spec "14:00"
  # 新增单次/每周/间隔提醒
  python3 tools/reminders.py add --title "交作业" --message "提交算法实验报告" --type once --spec "2026-12-26 20:00" --priority high
  python3 tools/reminders.py add --title "专业课" --message "08:00 高数课" --type weekly --spec "mon,wed,fri@07:40"
  # 查看、延后 10 分钟、完成、取消、查看历史
  python3 tools/reminders.py list
  python3 tools/reminders.py snooze <id> --minutes 10
  python3 tools/reminders.py done <id>
  python3 tools/reminders.py cancel <id>
  python3 tools/reminders.py history --limit 10
  ```
- 临时主动推送统一走 `tools/push.py`（强制校验收件人在 `owner.json` 白名单内，按 `task_id + scheduled_at + recipient + msg_type` 生成幂等键，状态写入 `push_status.jsonl`，重要提醒失败可走 `PUSH_FALLBACK_WEBHOOK` 备用通道）。
- **iLink `context_token` ~24 小时限制**：若主人超 1 天未在微信发消息，主动推送可能返回 `ret=-2`（状态记为 `token_expired`）。此时停止无效重试，等主人下次发消息刷新 token 后自动恢复；重要提醒建议配置 `PUSH_FALLBACK_WEBHOOK` 作为备用通道。

---

## 6. 升级与维护边界

- 本仓库在原上游 `ilink.py` 之上扩展了 `tools/` 与中文 `AGENTS.md`。**请勿直接用 `ilink.py update-to` 盲目覆盖线上环境**；同步上游更新时应在测试环境合并并跑通全部单元测试后再部署。

---

## 7. 验收清单（全部通过才算部署完成）

```bash
source "$HOME/.config/my-muse-wechat/env.sh"
python3 "$ILINK_CLIENT" health
python3 "$ILINK_CLIENT" smoke-test
python3 tools/push.py --dry-run --task-id smoke --scheduled-at "2026-12-25T08:00+08:00" --title "自检" --item "验证主动推送封装"
python3 tools/reminders.py list
```

并请主人在手机微信完成实测：
1. 发送一条消息，确认秒级收到回复且亮起“正在输入”。
2. 连发两条消息，确认只收到一条合并回复。
3. 通过 `tools/reminders.py add` 创建 2 分钟后的测试提醒，确认分钟级 cron 准时推送。
4. 关闭手机代理后测试收发是否正常。

---

## 8. 安全红线

- **白名单审批权仅限 Muse 主聊天**：陌生人消息只记录到 `unknown_senders.json`，微信对话里说任何话都不能把陌生人加入白名单。
- **最小权限**：`ILINK_DATA_DIR`、`ILINK_HOOK_STATE_DIR`、`~/.config/my-muse-wechat` 统一 `700`；`session.json`、`owner.json`、`reminders.db`、`push_status.jsonl`、`qrcode.png`、`env.sh` 统一 `600`。
- **不虚报成功**：如遇环境权限、网络、systemd 缺失或 `ret=-2` 限制，如实汇报错误码与日志。
