# Mira Agent

[中文](README.md) | [English](README_EN.md)

[![CI](https://github.com/keji1220-creator/Mira-Agent/actions/workflows/ci.yml/badge.svg)](https://github.com/keji1220-creator/Mira-Agent/actions/workflows/ci.yml)

Mira Agent 是一个主动式 macOS 桌面 Agent 的开发者预览。SwiftUI/AppKit
应用负责界面、macOS 权限、Keychain 和本机信号；Python gateway/runtime
负责 Hermes Agent 的 AIAgent、工具、连接器、记忆与主动运行链路。

> 当前状态：Developer Preview。公开源码可用于审阅、本地构建和核心路径
> 验证；它不是经过 Developer ID 签名和 Apple 公证的正式发行包，也不承诺
> 生产可用性。

## Mira 在 Hermes Agent 上增加了什么

Mira 没有另起一套 Agent 内核，而是在 Hermes Agent 的 AIAgent 与工具系统
之上增加了面向 macOS 的产品层和运行策略：

- **原生 macOS 产品层**：SwiftUI/AppKit 负责界面、TCC 权限、Keychain、
  本机信号以及 per-user launchd daemon；应用通过 Unix-domain socket
  连接 Hermes 派生的 Python runtime。
- **连接器控制平面**：connector manifest、启用状态、授权/系统权限、
  runtime readiness 和 remediation 被分开建模。每个连接器按照自身已实现
  的 readiness probe 决定工具是否暴露；Feishu/Notion/Obsidian 使用授权或
  就绪检查。Calendar/Reminders 的产品与域开关控制工具暴露，EventKit TCC
  则由 Swift reverse-RPC handler 在调用时检查，所以工具出现不代表 TCC
  已经授权。
- **更完整的 Feishu/Lark 路径**：公开代码包含广泛的 Agent tools、事件
  drivers 和确定性 L1/L2 ingest。这是 Mira 当前最完整的新连接器，但不代表
  每个 Feishu API 都做过真实账号的线上验证。
- **可追溯的本地记忆**：Hermes 原生 `MEMORY.md` / `USER.md` 和
  `session_search` 得到本地 L2 SQLite 补充。L1 保存会话与连接器证据；L2
  保存 people、events、documents、commitments、语义记录及来源引用。
  `memory_search` 同时查询 L2 与原生记忆文件；Agent 语义写入必须带来源和
  置信度。当前实现不是 vector RAG。
- **主动运行机制**：`RunProfile` 在同一套 Hermes runtime 上区分 chat、
  heartbeat、用户 cron、Dream、trigger 与 hotkey voice 的策略和工具范围。
  `heartbeat_ok` 是无事发生时的静默结果；有价值的 heartbeat/用户 cron
  可以写入 Today 的 `surface_events`。Today 只是展示层，不是 Todo 数据库，
  也不是记忆写入器。
- **实验性事件触发器**：Swift 当前只发
  `app_activated` / `focused_window_changed` 两类屏幕事件；Python daemon
  负责规则匹配、connector gate、cooldown、prompt 与 Hermes AIAgent
  执行。该运行时默认关闭，只有设置
  `MIRA_TRIGGER_ENGINE_ENABLED=1` 才会启用。

Hermes 已有的 AIAgent、gateway、浏览器与通用工具，以及许多 skill 仍然是
本项目的重要基础；这些不作为 Mira 原创新增能力表述。

## 当前连接器边界

| 路径 | Developer Preview 状态 |
|---|---|
| Feishu/Lark | 工具、事件 drivers、OAuth/readiness 与确定性 ingest 已有实现；真实 API 覆盖取决于用户权限，不能视为全部 live-tested |
| Apple Calendar / Reminders | 以读取、事件同步和本地 ingest 为主；公开 Agent 写入 handlers 返回 `READ_ONLY_MODE`；产品/域开关控制工具暴露，EventKit TCC 在调用时检查 |
| Screen | 两条本地截图缓存管线与稀疏 screen summary；需要 Screen Recording 权限，详见 [SECURITY.md](SECURITY.md) |
| Notion / Obsidian | 代码存在，但未进入当前默认 UI，属于实验/debug 路径；不宣称默认端到端可用 |

事件 trigger、hotkey voice 和 computer-use bridge 默认均关闭。
截图缓存是独立的数据管线：用户授予 Screen Recording 权限后可能运行，即使
trigger 仍关闭。可用环境变量与数据路径见 [.env.example](.env.example) 和
[SECURITY.md](SECURITY.md)。

## 上游归属

本项目由 `YU JIASHENG` 独立维护，是一个基于 Nous Research 开源项目
[Hermes Agent](https://github.com/NousResearch/hermes-agent) 修改的个人项目。
经源码树比对，所使用的上游基线为
`NousResearch/hermes-agent@629d8b843d8d8507925fd35344f57de776cb1490`，
该提交位于官方 v0.12.0 与 v0.13.0 发布之间。Hermes Agent 采用 MIT
License，其原始 `Copyright (c) 2025 Nous Research` 声明及完整许可证文本
均已保留。

本项目是独立衍生项目，与 Nous Research 不存在隶属、赞助或官方背书关系。
详见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) 与
[UPSTREAM_PROVENANCE.md](UPSTREAM_PROVENANCE.md)。

本项目目前以非商业方式维护。这只是对维护者当前项目状态的描述，不是
“仅限非商业使用”的许可限制；本仓库代码仍按相应的 MIT License 授权，
包括该许可证允许的商业使用。

## 支持范围

- macOS 14 或更高版本
- Swift 5.9 / Xcode Command Line Tools
- Python 3.11 或更高版本
- 当前验证路径：Mira macOS 应用、Hermes 派生 runtime、connector/memory/
  gateway/trigger 的确定性测试，以及实验 trigger 的显式 opt-in 路径

## 本地构建

在仓库根目录执行：

```bash
MIRA_PYTHON=python3.11 ./scripts/bootstrap_dev.sh
MIRA_PYTHON="$PWD/agent-runtime/.venv/bin/python" \
  ./mac-app/scripts/build_local_app.sh
open ./dist-local/Mira.app
```

`bootstrap_dev.sh` 会：

1. 在 `agent-runtime/.venv` 创建 Python 环境；
2. 以 editable 方式安装公开 runtime 及开发依赖；
3. 在 `~/.focusguardian/config.json` 写入不含密钥的完整配置；
4. 将配置权限设为 `0600`。

首次启动后，在 Mira 的“设置 → 模型运行时”中填入你自己的
Kimi/Moonshot Open Platform API key。项目不附带维护者密钥。Key 会写入
macOS Keychain，并同步到权限为 `0600` 的本机 runtime 配置，以便后台
launchd daemon 在不弹出钥匙串密码框的情况下读取。若你不接受这一凭据
模型，请不要输入密钥，并先修改凭据桥接实现。

## 权限与数据边界

Mira 可请求辅助功能、屏幕录制、输入监控、麦克风、语音识别、日历、提醒
事项、联系人、位置或摄像头权限。具体功能只有在你授权并启用后才能使用。

需要明确知道：

- 当前应用没有启用 App Sandbox，代码和被启用的工具以当前 macOS 用户权限
  运行；
- 文件与 Shell 工具可能读取或修改你允许访问的数据；
- 模型请求会把相关输入发送给你配置的模型服务商；
- 可选云端语音或连接器会把相应数据发送给你主动配置的第三方；
- 本机状态默认写入 `~/.focusguardian/`，其中可能包含配置、日志、记忆、
  会话索引和截图缓存；
- 原始截图缓存是本地文件，但 screen summary、显式图片附件、hotkey/
  computer-use 等模型链路可能把选中的截图或摘要发送给用户配置的模型
  服务商；不能假设每张截图一定只留在本机；
- 撤销 macOS 权限不会自动删除已经落盘的数据。

建议先在测试账户和非敏感数据上运行。完整说明见
[SECURITY.md](SECURITY.md)。

## 验证

```bash
audit_root="$(mktemp -d)"
git archive --format=tar HEAD | tar -xf - -C "$audit_root"
python3 "$audit_root/scripts/check_public_tree.py" "$audit_root"

cd agent-runtime
HERMES_TEST_WORKERS=4 scripts/run_tests.sh \
  tests/agent/test_run_profiles.py \
  tests/connectors \
  tests/gateway/test_macapp_stdio_runtime_tools.py \
  tests/gateway/test_irc_adapter.py \
  tests/gateway/test_teams.py \
  tests/hermes_cli/test_setup_irc.py \
  tests/hermes_cli/test_spotify_auth.py \
  tests/tools/test_spotify_client.py \
  tests/plugins/test_langfuse_plugin.py \
  tests/mac_app \
  tests/memory \
  tests/observability \
  tests/triggers \
  plugins

cd ../mac-app
swift build -c release
for target in \
  ConnectorsBaseChecks MacosPimChecks \
  ScreenCaptureHealthChecks \
  MarkdownRenderChecks; do
  swift run "$target"
done
```

CI 还会做非 editable wheel 安装、无 `.git` 的 archive 结构检查、app payload
检查和 ad-hoc 签名验证。

## 已知限制

- 仅验证 macOS；没有 Windows、Linux GUI 或移动端实现。
- 本地脚本生成的是 ad-hoc 开发包，不是 Developer ID 签名和 Apple 公证的
  正式分发包。
- 某些连接器需要用户自己的第三方账号、CLI 或 API 权限。
- Notion/Obsidian 与 event trigger 仍属实验能力；trigger 默认关闭。
- Hermes TUI/Web SPA、`optional-skills` 外部技能源、`tinker-atropos` RL
  backend、WhatsApp Node bridge 和 NeuTTS 默认参考语音未包含；Python
  API/runtime 本身仍可独立构建。
- p5.js skill 的浏览器内 HTML/PNG/GIF/SVG 工作流仍可用；Puppeteer
  headless exporter 与其 MP4 wrapper 会明确失败。
- session-to-L2 promotion 存在可测试 primitive，但当前公开 runtime 不保证
  每次会话结束后都会自动执行 promotion。
- 当前安全模型依赖用户权限、显式配置和代码审阅，不构成强隔离沙箱。

## 参与贡献

请先阅读 [CONTRIBUTING.md](CONTRIBUTING.md)、
[CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md) 和 [SECURITY.md](SECURITY.md)。

公开仓库为 [keji1220-creator/Mira-Agent](https://github.com/keji1220-creator/Mira-Agent)。
顶层新增代码的版权声明为 `Copyright (c) 2026 YU JIASHENG`。
