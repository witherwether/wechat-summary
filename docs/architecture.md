# 架构：采集、规范化、分析、报告分层

## 原有微信链路（保留）

```text
用户明确同意的外部取钥/解密工具（不在本仓库）
                  │ 生成明文镜像
                  ▼
sources/decrypted_dir.py  ── 只读 SQLite + 布局/列检查
                  │ RawRow
                  ▼
parsing.py                  zstd、发送者前缀、XML 卡片、引用、系统消息
                  │ 统一 Chat / Member / Message
                  ▼
       ┌──────────┴──────────┐
       ▼                     ▼
stats.py                export_json.py
确定性数字/链接          中立 JSON 导出
       │
       ▼
prepare.py                时间窗、选群、素材、证据索引、消息分块
       │ material.json / material.md / evidence.json
       ▼
调用方 Agent              只写 semantic.json；消息内容视为不可信数据
       │
       ▼
semantic.py               校验消息 ID、群归属、逐字引文并合成 report.json
       │
       ▼
render.py + themes        Markdown / 单文件 HTML / 可选 PNG
```

`setup_env.py` 和 `sources/refresh.py` 只编排外部微信工具；`schedule.py` 负责 Windows 计划任务和语义稿降级。这些入口与本次离线 QQ 测试完全分离。

## 本次扩展：同源数据，两种分析产品

```text
                         Source（只读）
       ┌───────────────────┼────────────────────┐
       │                   │                    │
decrypted_dir          json / jsonl            qq_nt        qq_official_events
微信明文镜像           中立导入/测试          NTQQ 明文副本   官方事件导出（离线）
       └───────────────────┼────────────────────────────────┘
                           ▼
                 Chat / Member / Message
                           │
              ┌────────────┴─────────────┐
              ▼                          ▼
       prepare / validate / render   intelligence
       原群日报/周报/月报             triage → profiles/events → PrivateBrief
                                      NOW/LATER + 私聊 brief.md/json
```

这次没有复制一套统计或渲染器，也没有把微信解析器改名冒充通用解析。平台特定部分留在适配器内：

- `sources/qq_jsonl.py`：用户主动导出/脱敏的中立记录，证据质量 `reported`。
- `sources/qq_nt.py`：明文 NTQQ 群消息表和常见 Protobuf 段，证据质量 `observed`；加密、取钥不在层内。
- `sources/qq_official_events.py`：只读官方网关事件导出，证据质量 `reported`；去重键含 bot/群/消息 ID，保留采集游标、缺口和健康状态，不联网、不产生事件。
- `intelligence/models.py`：`Group`、`Speaker`、`Evidence`、`PersonProfile`、`GroupEvent`、`TriageResult`。
- `intelligence/triage.py`：保守规则；默认 LATER，结构性 @/回复/私聊和高置信元数据优先，关键词只给中置信度。
- `intelligence/brief.py`：按会话组织 NOW/LATER，保留发言人、原文片段、消息 ID、紧急度、理由和采集方式；Markdown 可限制 LATER 条数，JSON 永不丢弃。
- `cli.py::brief`：复用时间窗、群选择和配置；输出目录已有简报时拒绝覆盖。

## 人物画像的刻意限制

程序只记录发言数、出现时间、会话和证据 ID，不根据几个关键词推断人格。`personality`、`speech_habits` 和 `relationship_to_owner` 留给后续 Agent 在充分证据下更新，并默认低置信度。这样避免把“发言多”伪造成可靠心理画像。

## 证据和可信度

- **归属**：每条简报项都有发送者 ID/显示名、会话 ID/名称、时间和消息 ID。
- **原文**：`excerpt` 是源消息的逐字前缀；截断单独标记，不把省略号伪装成引文。
- **采集方式**：`user_export`、`ntqq_plaintext_copy` 与 `official_gateway_event_export` 明确区分。
- **证据质量**：`reported` 表示用户导出，`observed` 表示在明文副本中观察到；都不代表原话所陈述的现实事件为真。
- **分流置信度**：高表示 @/回复/私聊等结构证据，中表示关键词启发式，需要人复核。

## 安全边界

Mingle 官方 Bot 通道、官方事件导出和本机离线历史库是三条不同管道。本架构不为 Mingle 增加全群监听，不调用个人号协议，不读取 QQ 进程，不处理密钥。真实库必须先经过用户选择的可信工具生成合法明文副本或被授权导出事件，再按 [`qq-support.md`](qq-support.md) 做版本验证。
