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
                                                 │
                                                 ▼
                                      commands.OfflineCommandEngine
                                      today / mine / open / person（离线）
```

这次没有复制一套统计或渲染器，也没有把微信解析器改名冒充通用解析。平台特定部分留在适配器内：

- `sources/qq_jsonl.py`：用户主动导出/脱敏的中立记录，证据质量 `reported`。
- `sources/qq_nt.py`：明文 NTQQ 群消息表和实测 L2 的 40800 段（`45101` 正文、`45002` 类型、`45102/45105` @、`47423` 引用、`47403` varint uin），证据质量 `observed`；缺正文记 `body_missing`，无发送者记 `system`/`sender_unknown`，加密、取钥不在层内。
- `sources/qq_official_events.py`：只读官方网关事件导出，证据质量 `reported`；去重键含 bot/群/消息 ID，保留采集游标、缺口和健康状态，不联网、不产生事件。
- `intelligence/models.py`：`Group`、`Speaker`、`Evidence`、`PersonProfile`、`GroupEvent`、`TriageResult`。
- `intelligence/triage.py`：保守规则；默认 LATER，结构性 @/回复/私聊和高置信元数据优先，关键词只给中置信度。
- `intelligence/brief.py`：按会话组织 NOW/LATER，保留发言人、原文片段、消息 ID、紧急度、理由和采集方式；Markdown 可限制 LATER 条数，JSON 永不丢弃。
- `cli.py::brief`：复用时间窗、群选择和配置；输出目录已有简报时拒绝覆盖。
- `intelligence/memory.py`：证据型画像条目，可查询、纠正、停用、删除；兴趣候选与事实分开。
- `intelligence/triage_state.py`：处理账本，`delivered` / `read` / `completed` 三态分离，紧急项未 completed 就留在未完成清单。
- `intelligence/conversation.py`：引用图优先、时间/语义兜底的话题结构；取消/延期按证据更新，跨话题的公共 @ 前缀不作为关键词。
- `intelligence/coverage.py`：与总线工件 `C:/Users/ASUS/.mingle/agent-bus/artifacts/coverage.py` **逐字一致**（sha256 `aaaaec3ad4693b56530b0aed573e640012db85f7483c7616cb60e9a3cfbda982`），来源为 2026-11-27 Jack Kilby ↔ Allen Dulles 总线约定及 11 条审查意见；本文件不含 I/O，来源说明写在这里而不是在代码里另起一份版本。
- `intelligence/evidence.py`：把适配器的 `extra` 映射到 canonical 证据字段，执行去重/游标/缺口审计并生成 `coverage` 段；`live_at` 不升级、`confidence` 缺失 fail-closed 到 `reported`。
- `intelligence/commands.py` 与 `cli.py::ask`：四条离线命令的统一输出骨架，下面单列。

## 离线命令层（阶段 4 的不依赖账号部分）

`ask today|mine|open|person` 只读取调用方显式传入的消息集合（合成夹具或用户导出），不联网、不取钥、不登录、不监听实时事件，`mode` 恒为 `offline`、`not_a_live_feed` 恒为 `true`。它们与微信/QQ 的实时接入无关，也不能证明全量覆盖。

四条命令共用同一骨架：`NOW` / `LATER` 双通道、`grouped` 按会话分组、`evidence` 原文索引（消息 ID、发言人、采集方式、质量）、每条的 `confidence` 与 `uncertain`、`states`（`delivered` / `read` / `completed` / `pending` 分开）、`gaps`、`open_items` / `closed_items`、`warnings` / `notes`。

- 语音/图片/文件没有可核对的文本语义：仍进账本，但只出现在 `gaps`，不伪装成已理解的 NOW/LATER 条目。
- 取消/延期由对话层按证据更新：取消项连同原消息与取消消息 ID 进 `closed_items`，延期项保留原文并仍在未完成清单。
- 兴趣来自 `offline_commands.interest_candidates`，只作 `candidates`（`auto_promoted: false`），不写入记忆层事实。
- 跨群同一人只有在 `offline_commands.person_links` 中 `confirmed_by_user: true` 才合并；否则保持独立身份并列入 `links`。
- 偏好模板 `config.offline-commands.example.yaml` 全部留空/占位：程序既不替 fortuna 设摘要时间，也不注册常驻定时任务或写死真实通知渠道。

## 人物画像的刻意限制

程序只记录发言数、出现时间、会话和证据 ID，不根据几个关键词推断人格。`personality`、`speech_habits` 和 `relationship_to_owner` 留给后续 Agent 在充分证据下更新，并默认低置信度。这样避免把“发言多”伪造成可靠心理画像。

## 三层采集语义（本地库 / 导出转贴 / 实时）

`observed` 只表示行来自本人账号的本地明文库副本，不等于平台当时推送（`heard`）；`reported` 表示用户导出或人工转贴；`heard` 只能由能证明全量的 `live_full` 来源承担。`assert_honest` 拒绝 `ntqq_db` 的 observed 行出现在 `claimed=heard` 的段里；`coverage` 对 `ntqq_db` 永远 `unknown`。`ntqq_db` 的 `source_ref` 用 SQLite rowid，`sent_at` 取数据库时间、`captured_at` 取读取时间，互不相借；正文是否入库/导出需 fortuna 单独授权。`doctor` / `list-chats --stats-only` 只输出表结构、表数、消息数、时间范围和缺口，`text` 置空；真实库默认拒绝，需显式 `--allow-real-nt-db` 授权。

## 证据和可信度

- **归属**：每条简报项都有发送者 ID/显示名、会话 ID/名称、时间和消息 ID。
- **原文**：`excerpt` 是源消息的逐字前缀；截断单独标记，不把省略号伪装成引文。
- **采集方式**：`user_export`、`ntqq_plaintext_copy` 与 `official_gateway_event_export` 明确区分。
- **证据质量**：`reported` 表示用户导出，`observed` 表示在明文副本中观察到；都不代表原话所陈述的现实事件为真。
- **分流置信度**：高表示 @/回复/私聊等结构证据，中表示关键词启发式，需要人复核。
- **状态分离**：`delivered`（已提醒/已交付）不等于 `read`（已读），更不等于 `completed`（已完成）；紧急项即使已提醒，也必须留到有 completed 证据才从未完成清单移除。
- **采集置信度**：canonical `confidence` 只有显式合法值才生效，缺失即 `reported`；段落聚合取 `min()`。覆盖率只在 `live_full` 且调用方显式给出分母时给数，其余 `unknown`。
- **诚实门禁**：渲染/落盘前调用 `assert_honest`，标题承诺高于段内最弱消息即拒绝出稿；CI 用 `scripts/honesty_gate.py` 冻结接口和负向断言。

## 安全边界

Mingle 官方 Bot 通道、官方事件导出和本机离线历史库是三条不同管道。本架构不为 Mingle 增加全群监听，不调用个人号协议，不读取 QQ 进程，不处理密钥。真实库必须先经过用户选择的可信工具生成合法明文副本或被授权导出事件，再按 [`qq-support.md`](qq-support.md) 做版本验证。
