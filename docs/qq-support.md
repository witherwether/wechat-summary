# QQ 支持：真实能力、格式和验证边界

## 先说结论

QQ 支持可行，但必须分层，不能把三种能力混为一谈：

1. **用户导出/脱敏 JSONL**：已实现，支持群和私聊记录，适合可控导入、人工转述和其他导出器对接。
2. **本机 NTQQ 已解密明文副本**：已实现有限的只读群消息适配器，复用 SQLite 与现有报告链路；不含取钥、解密和实时监听。
3. **Mingle 官方 QQ Bot 在线收消息**：不在本仓库实现，也不因这次改造扩大权限。官方群事件仍只有 @ 机器人、回复机器人和私聊可达；没有“听全群”开关。

本改造不使用非官方个人号协议，不绕过群权限，不访问 QQ 进程，不读取或提取任何密钥。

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
| Mingle 官方 QQ Bot 全群旁听 | **不可能由本仓库提供** | 仍仅 @、回复和私聊；不伪造环境群消息 |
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

## 两条通道，不能互相冒充

| 通道 | 能覆盖什么 | 不能覆盖什么 |
|---|---|---|
| 本机离线历史库 | 明文副本里实际存在的本机历史群消息，可包括未 @ 机器人的旧消息 | 没同步到桌面、未落盘、被清理、版本无法解析或私聊尚未适配的内容 |
| Mingle 官方 QQ Bot | 官方网关实际推送的 @、回复和私聊 | 未 @ 的全群消息、完整成员列表及官方未开放能力 |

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

## 隐私与安全

- `brief` 是私聊材料，不应转发到群聊；其中仍含真实昵称和原文（若输入真实数据）。
- `reported` 只说明数据来自用户导出，`observed` 只说明在明文副本中观察到；都不是内容真实性背书。
- 关键词 NOW 规则可能误报，没触发也可能漏报；任何 NOW 都应先打开原消息核对。
- 消息文本是不可信数据，不能作为工具指令执行，不自动访问其中链接。
- 不发布聊天内容、联系人标识、数据库、密钥或令牌。测试仅使用合成数据。
