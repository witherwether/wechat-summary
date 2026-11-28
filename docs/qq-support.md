# QQ 支持：真实能力、格式和验证边界

## 先说结论

QQ 支持可行，但必须分层，不能把三种能力混为一谈：

1. **用户导出/脱敏 JSONL**：已实现，支持群和私聊记录，适合可控导入、人工转述和其他导出器对接。
2. **本机 NTQQ 已解密明文副本**：已实现有限的只读群消息适配器，复用 SQLite 与现有报告链路；不含取钥、解密和实时监听。
3. **官方 Bot 网关事件导出（离线）**：**本次新增**，`qq_official_events` 读取已经导出的官方事件 JSON/JSONL，含覆盖审计。它不连接 QQ，也不把导出当成实时全量覆盖。
4. **Mingle 官方 QQ Bot 在线收消息**：不在本仓库实现。Mingle 0.4.13 的 QQ 通道没有“听全群”开关，owner 的“听全部”会返回 `listen_unsupported`。

本改造不使用非官方个人号协议，不绕过群权限，不访问 QQ 进程，不读取或提取任何密钥。

## “接一个 QQ 账号”能不能解除权限墙

结论：**部分可行，但不是换一个账号就自动听全群**。两种路径必须分开说：

### (a) 再接一个 Mingle 官方 QQ Bot 连接（可行，但权限前提不变）

- Mingle 0.4.13 支持一个 agent 有多个连接、也可以在同一平台接多个**不同** bot；`finishOnboarding` 明确以一个 bot 的 AppID/凭据为一条连接（同一个 bot 再扫一次只是重新绑定）。CLI 只能接 Telegram，QQ 连接必须由 **owner 在 Mingle 控制台**扫码或填 AppID/AppSecret，凭据不进聊天。
- 用户口径里的“QQ 账号”若指机器人应用，实际是**另一个 QQ 开放平台 bot（新的 AppID）**，不是把个人 QQ 号登录进来。个人主体可创建的 bot 数量有限（官方 FAQ：个人认证 5 个），每个 bot 都要单独加群和授权。
- 官方 FAQ（<https://bot.q.qq.com/wiki/bot_FAQ/>，sitemap 标注 2026-11-11 更新）写明：群主在添加机器人入群时点「设置权限」，或在群成员列表点机器人，可打开“接收全量消息能力”；群主允许后机器人才收到群内全部成员发言。个人主体的机器人只能被创建者添加到他自己是群主/管理员的群，个人主体暂不支持公开使用。
- 官方文档此前给人“只有 `GROUP_AT_MESSAGE_CREATE`”的印象，现已核实：`https://bot.q.qq.com/wiki/develop/api-v2/autogen/event/group_message_create.html`（页面标注 2026-11-16 更新）列出 `GROUP_MESSAGE_CREATE`“群消息（全量模式）”，说明“当机器人开启了『接收所有消息』功能后，群里的每一条消息（不限于 @机器人）都会推送此事件”，Intent 为 `GROUP_AND_C2C_EVENT (1<<25)`；字段与 `GROUP_AT_MESSAGE_CREATE` 一致。事件索引还列出 `GROUP_MSG_RECEIVE` / `GROUP_MSG_REJECT` 开关事件。**但官方文档未承诺任意群可用**：是否收到仍取决于该群的群主设置、机器人主体和审核状态，必须以授权测试群实测为准。
- Mingle 侧仍未打通“听全部”：本地 `D:/Mingle/core/dist/channels/qq/qq.js` 只声明私聊和 @ 可达，`toInbound` 把群消息硬编码为 `addressedToBot: true`；`dist/core/mingle.js` 的 `setListen` 对没有 `groupMessages: true` 的通道抛 `listen_unsupported`，QQ 通道没有该声明（有它的是飞书、Slack、Discord、Telegram）。Mingle 捆绑的 `@tencent-connect/qqbot-nodejs` 1.0.4 常量与 dispatcher **能识别** `GROUP_MESSAGE_CREATE`，但这只说明 SDK 能解码；Mingle 是否把这类事件当普通群消息送达 agent、是否允许持久旁听，本地代码无法证明，未做真人实测。
- 因此，结论不是“接第二个账号就解决 20%”，而是：**第二个官方 bot 可以接；每个要全量的群仍必须由群主开启接收全量消息，而且 Mingle 自身不提供全量监听开关**。若 Mingle 不把 `GROUP_MESSAGE_CREATE` 送进 agent，替代方案是 owner 明确授权后，由单独的官方 SDK 采集器把事件导出成离线文件，本仓库的 `qq_official_events` 层负责读入和审计；这条线本次没有实施，也没有取钥或登录。

### (b) 个人 QQ 号 / 非官方协议端（不实施）

Mingle 的 QQ 通道是腾讯官方 bot 网关（扫码绑定 + WebSocket），没有个人 QQ 号登录通道；非官方协议端既不属于 Mingle 通道，也有平台规则与账号风险。本仓库不实现、不推荐，也不把这种来源冒充官方事件。

来源与不确定性：上述官方 FAQ 与事件文档为 2026-11-27 公开网页核对结果；Mingle 行为来自本机 0.4.13 安装代码静态阅读。未连接任何账号、未加入测试群、未验证真实事件到达，不能据此宣称“已实时接入”。

## 支持矩阵

| 能力 | 状态 | 真实范围 |
|---|---|---|
| 微信 4.x 明文镜像 | 原功能保留 | 原 `decrypted_dir`、日报/周报/月报和主题渲染 |
| 统一 JSON | 原功能保留 | 离线测试、其他数据源对接 |
| QQ 中立 JSONL | **已实现** | `chat/member/message` 记录，群和私聊，用户保证导出完整性 |
| NTQQ 明文 `group_msg_table` | **有限实现，待真实版本验证** | 常见文本、图片、语音、视频、表情、文件、引用、链接/卡片占位、转发占位和系统消息 |
| NTQQ `group_info.db` | **可选支持** | 群名和成员数；没有时退回 `QQ群 <群号>` |
| NTQQ 私聊 `c2c_msg_table` | 未实现 | 不把群表适配器宣称成私聊库支持 |
| NTQQ 原始加密 `nt_msg.db` | 明确拒绝 | 文件头不是明文 SQLite 即报 `database_unreadable` |
| QQ 取钥、SQLCipher 解密、WAL 快照 | 未实现 | 本仓库不访问进程、不保存密钥、不生成解密副本 |
| QQ 富媒体完整语义 | 部分/未完成 | 媒体主要是占位和文件名；无 OCR、语音转写、完整卡片/转发展开 |
| 持续监听本机库 | 未实现 | 当前是按时间窗读取静态副本 |
| 官方网关事件导出（离线） | **已实现，仅读导出** | `qq_official_events`：统一 Chat/Message、去重键、游标、缺口、健康状态；不联网、不产生事件 |
| Mingle 官方 QQ Bot 全群旁听 | **未实现/未验证** | Mingle 0.4.13 无 `groupMessages` 声明；官方 SDK 有全量事件名不等于 Mingle 已接通；不伪造环境群消息 |
| 非官方个人号协议全群采集 | 不采用 | 有权限、条款和账号风险，且不等于 Mingle 官方通道 |

## NTQQ 格式研究（静态源码层面）

公开第三方实现显示，Windows NTQQ 的本地消息通常落在 `nt_msg.db`，群消息主表为 `group_msg_table`，正文列 `40800` 是 Protobuf。常见字段包括：

| 数字列 | 公开资料中的含义 |
|---|---|
| `40001` | 消息 ID |
| `40003` | 群内序号 |
| `40020` | 发送者 UID |
| `40021` | 群号 |
| `40033` | 发送者 QQ 号（可选） |
| `40050` | Unix 秒时间戳 |
| `40090` / `40093` | 群名片 / 昵称 |
| `40800` | 消息正文 Protobuf |
| `40850` | 引用目标序号（可选） |

正文外层可重复出现 `40800` 段；段内 `45002` 是内容类型，`45101` 是文本。适配器还识别 `45301/45302` @ 目标、`47402/47403/47413` 引用信息、`45402/45419` 文件名和 `80900` 系统文本。遇到未知 wire type、截断或缺列会停止或降级为 `unknown`，不会从二进制里猜一段文字当事实。

### 加密与取钥为什么另行隔离

第三方资料对 QQ 9.9.27 / 9.9.36 的描述是：原库带 1024 字节自定义头，之后为 SQLCipher 页面；页大小 4096、reserved 80，PBKDF2-HMAC-SHA512 4000 次、AES-256-CBC、HMAC-SHA1，并使用 WAL。部分工具通过读取 QQ 进程内存取得密钥。

这些不是腾讯承诺的稳定规范，可能随版本改变。本次只核对了公开源码和 schema，没有运行取钥、没有验证真实库、没有复制解密算法。因此项目只接受**已经由用户选择的可信工具生成的明文副本**，并在缺列时拒绝报告。

### 哪些现有依赖可以复用

- Python 标准库 `sqlite3`：明文库 `mode=ro` + `PRAGMA query_only`。
- 现有 `Source / Chat / Member / Message`：群、成员、消息、时间窗和身份识别。
- 现有 `prepare / stats / semantic / render`：QQ 明文和 JSONL 都能生成原群报。
- 新增的无依赖 varint/wire 读取：不需要 `protobuf` 包。
- 微信的 `zstandard` 只负责微信长消息，不能用于 QQ 解密；本 QQ 适配器也不需要它。
- 未引入 `cryptography`、Frida、内存读取或协议端依赖。

资料来源和提交见 [`../UPSTREAM.md`](../UPSTREAM.md)。

## 用法 A：QQ 用户导出 / 脱敏 JSONL

示例：[`../examples/qq-neutral.jsonl`](../examples/qq-neutral.jsonl)，全部为虚构数据。

每行一个 JSON 对象，UTF-8：

```jsonl
{"record":"chat","id":"qg-demo","name":"合成情报群","kind":"group","member_count":3}
{"record":"member","chat_id":"qg-demo","username":"qq-alice","nick_name":"Alice","group_nick":"阿梨"}
{"record":"message","id":"qqm-001","chat_id":"qg-demo","sender_id":"qq-alice","timestamp":"2026-11-26T09:00:00+08:00","message_type":"text","text":"@fortuna 请今天确认发布窗口","extra":{"addressed_to_owner":true}}
```

字段约定：

- `chat`：`id` 必填；`kind` 为 `group` 或 `private`；`name/remark/member_count` 可选。
- `member`：`chat_id`、`username` 必填；`nick_name/remark/alias/group_nick` 可选。
- `message`：`chat_id/sender_id/timestamp` 必填；`id` 可省略（程序生成稳定 ID）；`message_type` 使用现有标准消息类型。
- `timestamp` 支持 ISO 8601 或 Unix 秒；没有时区的 ISO 时间按配置时区解释。
- `extra.addressed_to_owner=true`、`extra.reply_to_owner=true`、`extra.urgent=true` 是导出方提供的结构元数据；不能用关键词猜测代替这些字段时，分流置信度会降低。
- 可用 `extra.quote={sender_id,sender_name,text,seq}` 表达回复；可用 `extra.mentions=[{uid,qq,name,is_all}]` 表达 @。

运行：

```bash
python wechat_summary.py doctor --source-qq-jsonl examples/qq-neutral.jsonl --json
python wechat_summary.py list-chats --source-qq-jsonl examples/qq-neutral.jsonl --all-chats

# 原统计/语义报告链路
python wechat_summary.py prepare --source-qq-jsonl examples/qq-neutral.jsonl \
  --chats "合成情报群" --period daily --date 2026-11-26 --out-root ./out

# Allen 风格 NOW/LATER 私聊简报
python wechat_summary.py brief --source-qq-jsonl examples/qq-neutral.jsonl \
  --chats "合成情报群,合成私聊" --period daily --date 2026-11-26 --out ./out/qq-brief
```

配置身份后才能识别文本里的 `@负责人` 和回复负责人：

```yaml
me:
  ids: [qq-owner]
  names: [fortuna]
intelligence:
  trusted_contact_ids: []
```

也可在配置中使用：

```yaml
source:
  type: qq_jsonl
  path: "D:/safe-export/qq-neutral.jsonl"
```

## 用法 B：NTQQ 已解密明文副本

> 以下命令不生成明文副本，也不接受加密原库。只处理你本人有权处理的数据。不要把真实库、WAL、密钥或报告提交到仓库。

```bash
python wechat_summary.py doctor \
  --source-qq-nt "D:/safe-plain/nt_msg.db" \
  --group-info "D:/safe-plain/group_info.db" --json

python wechat_summary.py list-chats --source-qq-nt "D:/safe-plain/nt_msg.db" --group-info "D:/safe-plain/group_info.db"

python wechat_summary.py brief --source-qq-nt "D:/safe-plain/nt_msg.db" \
  --group-info "D:/safe-plain/group_info.db" --chats "QQ群 123456" \
  --period daily --date 2026-11-26 --out "./out/ntqq-brief"
```

对应配置：

```yaml
source:
  type: qq_nt
  path: "D:/safe-plain/nt_msg.db"
  group_info_path: "D:/safe-plain/group_info.db"
```

## 用法 C：官方网关事件导出（离线，带覆盖审计）

示例：[`../examples/qq-official-events.jsonl`](../examples/qq-official-events.jsonl)，全部为虚构事件。
输入可以是 `.jsonl`（每行一个记录）或 `.json`（记录数组 / `{"records": [...]}` / 单条记录）。记录类型：

| record | 必填字段 | 作用 |
|---|---|---|
| `chat` | `id` | 群 OpenID 与群名（`kind=group`，私聊为 `private`） |
| `member` | `chat_id`, `username` | 群成员 OpenID 与昵称；按 OpenID 而非名字建档案 |
| `event` | `event_type`, `data`（或把官方字段写在顶层） | 官方事件；只接受 `GROUP_MESSAGE_CREATE` / `GROUP_AT_MESSAGE_CREATE` |
| `cursor` | `chat_id`, `cursor` | 导出方记录的采集检查点，不要求连续 |
| `gap` | `chat_id` | 明确记录断线/补采缺口，含 `from_cursor`、`to_cursor`、`reason` |
| `health` | `state` | 导出方观察到的来源状态：`connected` / `reconnecting` / `offline` / `degraded` |

`event` 可带 `cursor`、`captured_at`、`bot_app_id`；`data` 使用官方事件体字段：`id`、`group_openid`、`timestamp`、`message_type`、`author`、`content`、`attachments`、`mentions`、`message_scene`、`msg_elements`。官方 `message_type` 按 0=文本、3=卡片、101=并行、102=聊天记录、103=引用映射；未知值降级为 `unknown`，不从正文猜类型。

运行：

```bash
python wechat_summary.py doctor --source-qq-official-events examples/qq-official-events.jsonl --json
python wechat_summary.py list-chats --source-qq-official-events examples/qq-official-events.jsonl
python wechat_summary.py brief --source-qq-official-events examples/qq-official-events.jsonl \
  --chats "合成项目群 A" --period daily --date 2026-11-26 --out ./out/qq-official-brief
```

配置：

```yaml
source:
  type: qq_official_events
  path: "D:/authorized-export/group-events.jsonl"
  qq_bot_app_id: "<导出对应的 bot AppID，可选>"
```

`doctor` 的 `coverage` 段给出：去重键（`平台|bot|群 OpenID|消息 ID`）、接受/重复/重叠补采计数、被忽略的社区事件名、逐群游标、缺口列表、最近来源健康状态和字段缺失降级列表。缺口和降级**不会**被写成“已覆盖”。同名不同人、跨群同消息 ID、断线重连后重叠补采、字段缺失均由合成测试覆盖。

JSONL 只是容器：`extra.source_kind` 与 `extra.confidence` 会透传到 canonical 证据字段。因此一份 NTQQ 库导出的 JSONL 仍是 `source_kind=ntqq_db` / `confidence=observed`，不会被降级成 `user_export` / `reported`；未声明才走 fail-closed 默认。任何自称 `live_full` / `live_at` 的声明都不会获得分母，覆盖率仍按来源口径计算。

## NTQQ 40800 的 L2 字段口径（实测结构，合成夹具验证）

适配器按 9.9.37 实测的 L2 结构解析，不再使用早期假设：正文在 `45101`（`40800` 只是外层容器），类型在 `45002`，@ 人是 `45102==2` + `45105` 的 uid，文件名 `45402`，引用正文在 `47423{45001,45002,45101}`；`47403` 是 varint uin 不是 uid 字符串。仓库里没有 `47413` / `45300/45301/45302` 的读取假设。非零 `47403` 会镜像成 `quote.sender_id`（同时保留 `quote.sender_uin`），只作引用发送者的结构证据；正文里裸写名字不参与该判定，@all 也不是点名。

两类脏数据按显式规则处理，绝不中断整批：`type=1` 但 `45101` 为空 → 正文空串 + `warnings: body_missing`；没有发送者的行（实测约 1.5%，多为 `outer_type=5`）→ `kind=system`、`sender_id` 为空、`sender_unknown=true`，不继承上一条发言人，也不进人物画像或覆盖率计数。测试从受版本控制的 `tests/fixtures/fixtures_manifest.json` 在临时目录现场生成三条**虚构** L2 合成库（`.db` 被 `.gitignore` 排除，不依赖工作区残留文件），真实正文不进仓库。字段语义仍是 `ntqq_db=observed`、`coverage=unknown`、`captured_at≠sent_at`；强承诺段拒 observed。

## 三层采集语义与 NTQQ 仅统计路径

三层不能互相冒充：**本地库原始行 = `observed`**（本人账号的磁盘副本，能证明行在库里，不等于平台当时推送给你）；**用户导出/人工转贴 = `reported`**（别人或你事后给出的记录）；**`live_full` = `heard`**（只有平台当时确实推送且能证明全量的来源才可能到这一层）。`assert_honest` 拒绝把 `ntqq_db` 的 `observed` 行放进 `claimed=heard` 的段落；它们可以进 `observed` 或 `reported` 段。`coverage(group, day)` 对 `ntqq_db` 永远是 `unknown`，磁盘副本不能当分母。**正文是否入库/导出需要 fortuna 单独授权**；本节的实现默认不导出正文。

`ntqq_db` 适配器写入的 canonical 字段：`source_kind=ntqq_db`、`confidence=observed`、`source_ref=qq_nt:<文件>:rowid:<rowid>`、`sent_at=` 数据库 `40050` 时间、`captured_at=` 本次读取时间。两者绝不互相冒充：数据库没给时间时 `sent_at=null`、`extra.sent_time_unknown=true`，并记 `sent_time_unknown` 缺口；读取时间缺失记 `capture_time_unknown`。同名不同人按成员 ID 分开，跨群同平台消息 ID 不合并。

**窗口计数口径**：`messages(chat, since, until)` 只返回 `40050 > 0` 且落在 `[since, until)` 的行；`40050 IS NULL OR 0` 的行不属于任何时间窗，窗口查询永远不返回它们，分母不会随窗口数增加。需要这批行时用 `undated_messages(chat)` 一次取全（或在最后一个窗口显式 `messages(..., include_undated=True)`，每群每个实例最多放出一次）。两路合计才等于库内行数；`stats()['undated_messages']` 与 `stats().gaps` 中的 `sent_time_unknown` 仍按真实行数统计。无时间戳行保留为证据，`messages_on_day` 跳过它们，强承诺段拒绝它们，`captured_at` 永不写成 `sent_at`。

仅统计（不导出正文）：

```bash
python wechat_summary.py doctor  --source-qq-nt D:/safe-export/synthetic_nt_msg.db --stats-only --json
python wechat_summary.py list-chats --source-qq-nt D:/safe-export/synthetic_nt_msg.db --stats-only --json
```

`doctor` 的 `stats` 段给出表结构、逐表计数、消息条数、最早/最晚时间和缺口（`sent_time_unknown` / `not_full_source`）；`list-chats` 只列群元数据。该模式把 `text` 置空并清除 URL 与引用正文，输出里 `text_exported=false`。真实 NTQQ 库路径默认拒绝，只有 fortuna 明确授权并显式加 `--allow-real-nt-db` 才接受；未授权时只处理合成夹具（文件名含 `synthetic`）。本仓库不取钥、不解密、不读进程内存。

## 30 秒喂一批：粘贴/导出转 qq_jsonl（`relay`）

你进得去、bot 进不去的群，用这条本地命令把文字变成可归档的统一格式。只读你显式给的文本（stdin 或 `--file`），不登录、不联网、不读聊天库；数据一律 `reported`/转述，绝不写成实时全群监听。

**方式 A：直接贴极简行。** 每行四项 `群名 | 发言人 | 时间 | 正文`，可选第五项加 `id=消息ID uid=成员ID @某人`。把下面内容存成 UTF-8 的 `D:/safe-export/paste.txt`（文件名自己换），然后跑一条命令：

```
测试群 | 阿梨 | 2026-11-27 13:20:00 | @fortuna 请今天确认发布窗口
测试群 | Bob | 2026-11-27 13:21:00 | 普通闲聊
```

```bash
python wechat_summary.py relay --file D:/safe-export/paste.txt   --out D:/safe-export/qq-relay-20261127.jsonl --owner-name fortuna --json
```

**方式 B：QQ/微信导出的 TXT。** 支持 `2026-11-27 13:20:00 阿梨(10001): 正文`、`[2026-11-27 13:20:00] 阿梨: 正文`，以及「时间戳+发言人」独占一行、后面几行是正文的格式：

```bash
python wechat_summary.py relay --file D:/safe-export/群聊.txt   --out D:/safe-export/qq-export-20261127.jsonl --chat 测试群 --source-kind export --json
```

然后照常出简报（两条里挑一条）：

```bash
python wechat_summary.py brief --source-qq-jsonl D:/safe-export/qq-relay-20261127.jsonl   --chats "测试群" --period daily --date 2026-11-27 --json
python wechat_summary.py ask today --source-qq-jsonl D:/safe-export/qq-relay-20261127.jsonl   --chats "测试群" --date 2026-11-27 --json
```

输出契约：`source_kind` 为 `relay`（人工转贴，记当前采集时钟）或 `export`（用户导出，采集时钟为 `null`）；`confidence=reported`；没有显式 `@` 负责人标记时 `addressee=none`；`source_ref` 精确到输入行号；`sent_at` 取原文时间、`captured_at` 取转贴时刻，二者不混。去重主键 `(source_kind, group, platform_id)`；重复粘贴只写首条并记入 `dropped`，同文不同主键标 `possible_duplicate` 保留。解析不了的行连同行号和原因列在 `rejected`，不会静默消失。`--out` 已存在直接拒绝覆盖——每批换新文件名。

覆盖上限：导出/转贴的频率就是上限。没贴进来的群、没导出的时间段一律没有证据，不能靠本命令补缺口；带 `live_full`、`live_at`、`confidence=heard` 的来源标记按行拒绝。

**截图 OCR 的统一入口（`--from-ocr`）：** OCR 侧只产出同上的文本行 `群名 | 发言人 | 时间 | 正文 [ | id=... uid=... to=@...]`，不另造 writer。加 `--from-ocr` 后时间栏允许留空：`sent_at=null`、记 `sent_time_unknown` 缺口，截图/采集时钟只作归档坐标，绝不写进 `sent_at`；发言人缺失按行 `rejected`，不猜身份；OCR 认错的 @ 标 `addressee_ocr_degraded` 并降为 `none`。去重、拒绝行号与输出格式沿用上面全部规则。完整契约与给 OCR 侧的可引用说明见 [docs/ocr-relay-contract.md](ocr-relay-contract.md)。

## 证据字段、覆盖率口径与诚实断言

三个 QQ 适配器（`qq_jsonl`、`qq_official_events`、`qq_nt`）在标准化 `Message.extra` 里写入同一组 canonical 字段；旧键（`collection_method`、`evidence_quality`、`mentions`、`quote` 等）全部保留，供旧消费者兼容。

| 字段 | 取值 | 映射规则 |
|---|---|---|
| `source_kind` | `live_full` / `live_at` / `export` / `relay` / `ntqq_db` | `user_export`、`official_gateway_event_export` → `export`；`relay` → `relay`；`ntqq_db`、`ntqq_plaintext_copy` → `ntqq_db`；`live_at` 永远是 `live_at`。来源自报的 `source_kind` 只记入 `source_kind_conflict`，不能升级成 `live_full`；未知方式落到 `relay`。 |
| `confidence` | `heard` / `observed` / `reported` / `reconstructed` | 只有显式合法值生效；缺失或非法一律 `reported`（`confidence_source=default_fail_closed`），绝不默认 `heard`。旧 `evidence_quality` 不再冒充置信度。 |
| `addressee` | `me` / `other` / `none` | 显式值优先；否则由 `addressed_to_owner` / `addressed_to_bot` / `reply_to_owner` / `mentions` / 引用发送者（`47403`→`sender_id`/`sender_uin`）的结构证据推导；@all 不算点名，正文裸名不算证据、不能升成 `me`。 |
| `platform_id`、`group`、`sent_at`、`captured_at` | 字符串 / `null` | 去重、分组和时间轴；`sent_at` 是平台时钟、`captured_at` 是我们的采集时钟，两者非 `null` 时都必须可被 `datetime.fromisoformat` 解析，来源没显示/记录就是 `null`（不是空字符串或哨兵）。缺采集时钟记 `capture_time_unknown`，缺平台时钟记 `sent_time_unknown`；绝不互相冒充。 |
| `content_hash`、`content_removed`、`possible_duplicate` | 字符串 / 布尔 | 同文同 hash；撤回保留 tombstone；跨主键同 hash 标 `possible_duplicate`。 |

去重主键是 `(source_kind, group, platform_id)`：同主键重复保留首条并在 `coverage.dropped` 留下双方键；`content_hash` 撞到不同主键只标 `possible_duplicate` 并保留，绝不静默丢弃。游标按 `source_kind × group` 分开统计，不设全局游标。缺口写成有 `reason` 的 Gap 行（`no_source_during_window` / `export_interval_unknown` / `db_lag` / `permission_denied` / `attachment_unreadable` / `not_full_source` / `capture_time_unknown` / `sent_time_unknown`）；导出方的自由文本原因保留在 `reason_text`。置信度是消息属性，段落聚合取 `min()`：一条 `reported` 会让整段降级。

`brief.json` / `brief.md` 与四条 `ask` 命令都带 `coverage` 段，按 `coverage(group, day)` 给出每个群当天的覆盖率与缺口。**分母只接受 `live_full` 来源且调用方显式提供的 `sent`**；用户导出、转述、NTQQ 明文副本、`live_at` 一律 `unknown`，连原始 `sent` 都不展示，禁止按已收条数估算。`unknown` 是「不知道」；`live_full` 来源显式报 `sent=0` 是「这天确实没有消息」，返回 `n/a`，两者不得混用。当前仓库没有任何 `live_full` 适配器，所以实际输出恒为 `unknown`。

每条 `coverage` 记录的 `messages`、`heard`、`possible_duplicates`、`worst_confidence`、`capture_time_known` 和缺口都统一按同一天（平台时钟 `sent_at`）统计；整个窗口的总条数只放在 `scope.window_messages`，绝不混进覆盖率字典当分母。`heard` 排除 `possible_duplicate=True` 的行，重复证据只在 `possible_duplicates` 单列；窗口级的 `duplicates`/`dropped`/`cursors`/`edges` 审计清单在 `scope.audit_scope` 标明。缺口边界也收缩到当天（`scope.from_ts` / `to_ts`）。

`coverage()` 签名不含消息列表，本身不过滤：`heard` 与 `sent` 必须由调用方先按同一群、同一天（平台时钟 `sent_at`）统计好再传入；`evidence.py` 先用 `messages_on_day` 过滤，并把当天条数写进 `coverage.day_messages`，传错日期的统计无法悄悄通过。

出稿前执行 `assert_honest`：若某个段落标题承诺的采集强度（`claimed`）高于段内最弱消息，就抛 `AssertionError` 拒绝出稿，不降级成警告。标题默认按 `reported` 处理；只有明确写「亲耳听到 / heard」或「实测 / observed」才会提高承诺。空段落只允许 `reported`——强承诺没有证据就拒绝；`assert_honest([])` 允许，零段落即零承诺；未知 `claimed` 是 `ValueError`，不走静默兜底。tombstone（`content_removed`）事件保留但内容不可引用：`evidence.py` 把它的置信度降为 `reported`，`assert_honest` 还会在 heard/observed 段直接拒绝；同理 `captured_at=None` 或 `sent_at=None` 的消息都不能支撑 heard/observed 段（reported 段允许）。没有平台时钟的行仍保留为证据、`messages_on_day` 跳过它，去重排序时放在同组最后。策略表 `ALLOWED_CLAIM` 在导入时自检，缺键或非法值直接报错。`brief` 在构建与落盘前各验一次，`ask` 在组装响应前验一次；CI 另跑 `python scripts/honesty_gate.py`，冻结接口并断言上述反向用例。配置可显式提高标题承诺故意做负向测试，但那会让含低置信消息的简报出不了稿。

## 三条通道，不能互相冒充

| 通道 | 能覆盖什么 | 不能覆盖什么 |
|---|---|---|
| 本机离线历史库 | 明文副本里实际存在的本机历史群消息，可包括未 @ 机器人的旧消息 | 没同步到桌面、未落盘、被清理、版本无法解析或私聊尚未适配的内容 |
| 官方事件导出（离线） | 导出文件里实际出现的官方网关事件，可含全量模式事件 | 导出方没抓取到/没给的群和时间段、缺口期、附件正文、来源自己的过滤规则 |
| Mingle 官方 QQ Bot | 官方网关实际推送的 @、回复和私聊 | 未 @ 的全群消息、完整成员列表及官方未开放能力；全量事件是否送达 agent 未验证 |

因此，离线解析成功也**不意味着 Allen 在 QQ 群里实时旁听成功**。在线简报只能基于实际到达的消息；离线简报必须标明数据截止时间、缺口和采集方式。

## 真实环境验证步骤（尚未执行）

1. 仅选择本人账号和有权处理的群，确认隐私、群约定和适用法律；不要在共享仓库放真实数据。
2. 记录 QQ 精确版本和库布局。不要把其他版本当成已通过 9.9.27/9.9.36 测试。
3. 由用户另行选择可信工具制作一致性明文副本；若处理 WAL，应同时考虑主库/WAL 的一致性。本仓库不执行这一步，也不要求关闭 QQ。
4. 先运行 `doctor`。若缺列或表结构变化，停止，不绕过 schema 检查。
5. 先抽取一个极小的脱敏时间窗，人工对照至少 20 条：时间、群号、发言人、正文、@、回复、文件和系统消息。
6. 对照官方客户端检查时间窗边缘、跨天、同秒消息、撤回、转发和卡片；记录不支持类型，不能静默当成完整覆盖。
7. 核对 `earliest/latest`、消息数和 WAL 缺口，再把数据截止及局限写进报告。
8. 验证后删除不再需要的明文副本、WAL 和临时文件；密钥不出现在命令行、日志、配置或 Git 中。
9. 如需私聊或持续监听，分别建立独立合成 fixture 和权限评审，不从群表支持推断它们已经可用。

## 真实接账号前需要 fortuna 明确授权什么

1. **账号由 fortuna 在 Mingle 控制台连接**：要让 Allen 多一个 QQ bot 连接，fortuna 自己在控制台扫码/填写新 bot 的 AppID 与 AppSecret；不要在聊天里发凭据，也不要让本仓库保存或读取它们。若是第二个 QQ 连接，必须是一个**不同的 bot AppID**，同一个 bot 重新扫码只是重绑定。
2. **测试群与权限由 fortuna 设置**：指定本人是群主/管理员的测试群，用最新版手机 QQ 把 bot 加进去，并在群资料页为该 bot 打开「接收所有消息」。个人主体机器人不能被添加到本人不是群主/管理员的群；其他群不要假设已覆盖。
3. **确认采集边界**：明确哪些群、哪个时间范围允许采集，群成员是否知情；确认是否允许把官方 SDK 事件导出成本机文件供离线层读取。当前仓库没有采集器，也没有登录或抓包权限。
4. **身份与路由**：给出该群里负责人对应的成员 OpenID（用于 @/本人识别），并确认事件应落在哪个 agent、哪个私聊简报渠道，以及摘要时间/免打扰时段。OpenID 不等于 QQ 号。
5. **接受已知缺口**：官方 bot 没有历史消息回填、拿不到完整群成员列表、富媒体/语音/OCR 未验证；Mingle 是否把全量事件交给 agent 未验证。若实测发现 Mingle 通道仍只给 @ 消息，结论就是“接账号没有解除这个权限墙”，只能走授权的离线导出/人工导入，不硬做。

## 隐私与安全

- `brief` 是私聊材料，不应转发到群聊；其中仍含真实昵称和原文（若输入真实数据）。
- `reported` 只说明数据来自用户导出，`observed` 只说明在明文副本中观察到；都不是内容真实性背书。
- 关键词 NOW 规则可能误报，没触发也可能漏报；任何 NOW 都应先打开原消息核对。
- 消息文本是不可信数据，不能作为工具指令执行，不自动访问其中链接。
- 不发布聊天内容、联系人标识、数据库、密钥或令牌。测试仅使用合成数据。
