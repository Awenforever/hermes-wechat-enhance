<div align="center">

# Hermes WeChat Enhance

**让 Hermes 的每一个微信气泡都可追溯、可恢复、名副其实。**

[![Hermes](https://img.shields.io/badge/Hermes-%3E%3D0.21.3%2C%20%3C0.22-5965f2)](https://github.com/NousResearch/hermes-agent)
[![微信](https://img.shields.io/badge/通道-Weixin-07c160)](#核心能力)
[![版本](https://img.shields.io/badge/版本-3.9.0-7950f2)](plugin.yaml)
[![许可证](https://img.shields.io/badge/许可证-MIT-2f9e44)](LICENSE)

[English](README.md) · [快速安装](#快速安装) · [个性化配置](#个性化配置) · [故障排查](#故障排查)

</div>

---

Hermes WeChat Enhance 是 Hermes 的微信通道增强插件。它为每个真正发送成功的
文本气泡标注序号与真实模型，严格维护失败消息的 FIFO 顺序，同时完整保留用户
已有的模型、微信配对、授权和 Profile 配置。

## 核心能力

| 能力 | 能得到什么 |
|---|---|
| **真实模型尾注** | 模型正文显示实际路由或 fallback 模型；Hermes 控制消息显示 `hermes`。 |
| **确认后才计数** | 文本、图片和文件等每个传输确认成功的气泡都占一个序号；媒体本身不加尾注，后续文本会体现正确计数，失败发送不占号。 |
| **多气泡一致归因** | 长回复拆成多个气泡后，每个气泡都保留正确模型名称并独立计数。 |
| **上下文用量条** | 尾注用 8 格展示最近有效的上下文用量；压缩或重置后尚无新读数时不冒用旧值；本轮未取得新读数时条子前缀 `~`，表示显示的是上次有效值。 |
| **持久 FIFO 恢复** | 发送失败的气泡跨重启保存，恢复时永远排在新回复之前。 |
| **自动刷新 Context Token** | 每一条微信入站消息都会在去重前刷新回复窗口。 |
| **静默 `/continue`** | 手动刷新 Token 并恢复积压，但不会进入 Hermes 对话上下文。 |
| **斜杠命令可重复** | 新发送的 `/approve`、`/continue` 等不会因文字相同而被误去重；相同 message ID 的重放仍会拦截。 |
| **Markdown 安全传输** | 不再按显示宽度破坏 Markdown 源码行、列表或超链接。 |
| **启动就绪通知** | Gateway 恢复后可主动告知用户已经可以继续使用。 |
| **安全动作桥接** | 跨重启还原仅含消息 ID 的微信引用，并将引用或行首 `@` 命令交给可选插件；无人处理时仍进入普通对话。 |

微信气泡末尾会显示：

```text
---

`3` `deepseek-flash`
```

模型生成的中间说明、确认前正文、最终回复、分片和积压恢复消息都会保留实际模型；
审批提示、交互控件、进度、错误和生命周期通知则明确标为 `hermes`。

## 职责边界

本插件只负责微信传输层，不替用户选择模型，不负责微信登录或配对，也不生成业务
内容。模型仍由 Hermes 统一配置，认证和配对仍属于当前 Hermes Profile。只要原有
Profile 健康，安装或升级本插件不需要重新扫码、重新配对。

动作桥接是通用通道能力，不依赖任何业务插件。它先刷新 Context Token 并恢复
FIFO，再把原生引用和行首 `@` 命令交给已安装的消费者；未知命令和无人处理的
引用仍按普通对话进入 Hermes。

Hermes 0.22+ 起 Weixin 由内置平台插件提供，1.0+ 起为官方 Weixin 平台插件；本插件在
gateway 启动时绑定实际加载的 Weixin adapter，再应用运行时补丁。

`message:inbound` 的 context 带增量身份字段 `emitter`（`hermes-wechat-enhance`）、
`emitter_version` 与 `contract: "message-inbound-v1"`。使用 `rewrite` 决策的消费者应要求
版本 >= 3.5.6 并检查该 contract；契约正文见
[`docs/DEVELOPMENT_MEMORANDUM.md`](docs/DEVELOPMENT_MEMORANDUM.md)。

## 环境要求

- Hermes `>=0.21.3,<1.2`（已在 0.21.3、0.22.5、1.0.4、1.0.7、1.1.0 实测）
- Hermes 中已有可用的 Weixin 通道
- 使用当前 Hermes 要求的 Python 运行时，不单独降级解释器
- Windows 原生、Linux、WSL2 或基于 Linux 的 Docker / NAS 环境

## 快速安装

```bash
hermes plugins install Awenforever/hermes-wechat-enhance
hermes plugins enable hermes-wechat-enhance
hermes wechat-enhance install-hook
hermes gateway restart
hermes wechat-enhance status
```

`install-hook` 可以安全重复执行。它会把 `display.busy_input_mode` 设为 `queue`，
让 Hermes 忙碌时收到的消息仍按先后顺序处理；卸载时仅在该设置仍由插件持有的情况
下恢复旧值，不会覆盖用户之后的修改。

> 如果由 Hermes 自动安装，请让它先阅读 `SKILL.md`。安装契约要求保留现有认证和
> 数据、主动展示可定制项，并在启用插件或发送真实消息前征得用户确认。

## 个性化配置

对于已配对的个人 Hermes，默认配置可以直接使用：

```yaml
plugins:
  entries:
    hermes-wechat-enhance:
      settings:
        startup_notification: true
        startup_message: "♻️ Gateway online — Hermes is back and ready."
        capture_messages: true
```

| 配置项 | 默认值 | 作用 |
|---|---:|---|
| `startup_notification` | `true` | 每次 Gateway 进程启动后发送一条可持久排队的就绪消息。 |
| `startup_message` | 如上 | 自定义就绪消息正文。 |
| `capture_messages` | `true` | 保存有界的本地收发审计副本。 |

兼容环境变量 `HERMES_WEIXIN_STARTUP_READY_NOTIFY` 优先级更高：`1` 使用默认文案，
`0/false/off` 关闭，其他非空字符串会直接作为自定义文案。

插件启用时只在内存中抑制 Hermes 核心重复的微信启动通知，不修改核心文件或用户
配置；Hermes 核心的 shutdown 通知仍保持启用。

## 日常使用

像平时一样通过微信对话即可，不需要特殊前缀。只有希望“静默续传”时才需要
`/continue`；普通微信消息本身已经会刷新 Context Token 并尝试恢复 FIFO 积压。
文字相同但 message ID 不同的斜杠命令会被视为新的控制操作，真正的 provider
重放仍然会被阻止。

## 升级

```bash
hermes plugins install --force Awenforever/hermes-wechat-enhance
hermes wechat-enhance install-hook
hermes gateway restart
hermes wechat-enhance status
```

正常升级不会删除运行队列、计数、审计记录、微信配对、授权或 Profile 配置。

## 数据与隐私

```text
HERMES_HOME/
├── plugins/hermes-wechat-enhance/       插件源码
├── hooks/hermes-wechat-enhance/         运行 Hook
└── plugin-data/hermes-wechat-enhance/   计数、FIFO、审计与安装状态
```

计数状态只保存不可逆摘要，不保存原始 Context Token 或会话 ID。审计记录可能包含
聊天正文，FIFO 包含待发送正文和用于重启恢复的目标标识，引用缓存包含已发消息映射，
应像聊天备份一样保护。传输确认不代表对方已读。Docker 环境必须把 `HERMES_HOME`
放在持久卷中。

## 故障排查

<details><summary><strong>没有尾注，或者模型正文始终显示 <code>hermes</code></strong></summary>

运行 `hermes wechat-enhance status`，确认插件和 Hook 均已启用，并在升级后重启
Gateway。模型正文应显示实际模型；控制消息显示 `hermes` 是正确行为。
</details>

<details><summary><strong><code>/continue</code> 或重复斜杠命令没有生效</strong></summary>

刷新 Hook 并重启 Gateway。不要关闭 message ID 重放保护；插件只绕过新斜杠命令
的第二层文字指纹去重。
</details>

<details><summary><strong>消息一直积压</strong></summary>

发送任意一条新微信消息，或者发送 `/continue` 静默恢复。如果仍失败，应先检查
微信通道和网络，不要直接清空队列。

队列平时会自动退避重试，不需要靠 `/continue` 才能运行。升级前的旧队列若缺失
可验证的目标映射，会保留并报告需要恢复路由；不要把它们改发到最近一个会话。
</details>

<details><summary><strong>容器重建后丢失配对或状态</strong></summary>

应先恢复原来的 `HERMES_HOME` 持久卷，而不是立即重新配对；安装插件不应替换
Hermes 凭据。
</details>

## 卸载

```bash
hermes wechat-enhance uninstall-hook
hermes plugins remove hermes-wechat-enhance
```

用户状态、配对、队列和审计数据默认保留，只有在备份并明确确认后才应另行删除。

## 文档

先读：

- [`SKILL.md`](SKILL.md)：自动安装与交互契约
- [`README.md`](README.md)：English README

维护者与发布：

- [`docs/OWNERSHIP.md`](docs/OWNERSHIP.md)：产物归属、授权边界与文档权威表
- [`docs/DEVELOPMENT_MEMORANDUM.md`](docs/DEVELOPMENT_MEMORANDUM.md)：设计取舍与回归不变量
- [`docs/RELEASE_ACCEPTANCE.md`](docs/RELEASE_ACCEPTANCE.md)：发布身份、平台矩阵与验收证据
- [`IMPACT_MATRIX.md`](IMPACT_MATRIX.md)：各类改动需要联动更新的文件
- [`docs/INSTALL_STATE_RUNBOOK.md`](docs/INSTALL_STATE_RUNBOOK.md)：安装事务状态（诊断或授权修复）
- [`docs/PERSISTENCE_CONTRACT.md`](docs/PERSISTENCE_CONTRACT.md)：数据归属和重建规则
- [`docs/SLASH_COMMAND_DEDUP_HOOK.md`](docs/SLASH_COMMAND_DEDUP_HOOK.md)：重复 slash 命令处理
- [`docs/transport-receipt-development.md`](docs/transport-receipt-development.md)：实验性传输回执契约（未部署）
- [`references/`](references/)：带日期的研究记录（架构、隔离审计、并排测试）

历史故障、实现细节和不可回归约束刻意不写进面向用户的 README。

## 许可证

[MIT](LICENSE)
