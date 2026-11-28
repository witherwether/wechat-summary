# OCR → relay 文本契约

适用范围：截图 OCR 侧**只产出文本行**，不实现写库、不抓屏、不另造 writer。所有入库一律经
`python wechat_summary.py relay --from-ocr`：它只读调用方显式给的文本（stdin 或 `--file`），
不登录、不联网、不读聊天库、不猜身份。数据固定为 `source_kind=relay|export`、
`confidence=reported`，不代表实时全群监听。

本仓库基于 Andrew-liu/wechat-summary（MIT，版权归 Andrew-liu）；以下约定是本机分支的增量。

## 一、OCR 侧最小输出格式

一行一条消息，UTF-8，字段用半角或全角竖线分隔，两侧空白会被去掉：

```
群名 | 发言人 | 时间 | 正文 [ | id=消息ID uid=成员ID to=@负责人 screenshot_seq=截图序号]
```

示例：

```
项目群 | 阿梨 | 2026-11-27 13:20:00 | @fortuna 发布窗口定了吗 | id=evt-1 uid=u-alice
项目群 | Bob | 2026-11-27 13:21:00 | 我今天在地铁上 | id=evt-2 uid=u-bob
项目群 | 阿梨 |  | 时间栏没读到，留空 | id=evt-3 uid=u-alice
项目群 | 阿梨 |  | 好的 | uid=u-alice screenshot_seq=shot-2
项目群 | 张三 | 09:12 | 跨工具串联那条 | line_no=1 id=screen:a1b2 to=@fortuna
```

规则：

1. **时间栏**取截图里消息自带的时间；没有读到就**留空**（两个竖线相邻，`|  |`），不得填截图
   captured 时间、当前时间或任何猜测值。QQ 截图常见的**部分时间** `HH:MM`、`MM-DD HH:MM`、
   `昨天 HH:MM`（含单独的「昨天」）一律接受：`sent_at=null`，原文进 `time_anchor`，
   `warnings` 写「部分时间，仅作锚点」，绝不归一化成 `09:12:00` 或推算日期。`--:--`
   占位符按缺失处理；真正的乱码按行 `rejected`。
2. **发言人**不能留空：读不出来就写 `rejected`，不猜是谁；能从别处确认身份时显式给 `uid=`。
3. **群名**不能留空；OCR 读不到群名时由操作者显式传 `--chat 群名` 补，否则 `rejected`。
4. **正文**不能为空。多行正文请拆成多行、各自重复前三个字段；OCR 不应把「时间戳下一行接正文」
   的格式喂给这个模式。
5. `id=` 是上游消息 ID（有就给，没有就让 relay 生成稳定 ID）；`uid=` 是成员 ID，用于同名不同人。
   `to=@昵称` 是明确的负责人标记，优先于正文里的 @；`screenshot_seq=` 是可选的截图序号；
   `line_no=` 是截图内物理行号，即使 `id=` 抢了 `platform_id` 也单独存进 `ocr_line_no`。
   `id=screen:<hash>` 是按截图内序号+内容派生的：滚动后换一张截图，同一条消息会得到不同
   `id`，于是以 `possible_duplicate` 出现两条。这是有意的保守行为——比静默合并安全；归并要
   人工做，或以后按时间锚点/内容另行处理，本版不改派生规则。
   没有 `id=` 时派生键包含**行号**；有 `screenshot_seq=` 时用它取代粘贴文件的行号（它是 OCR
   行的稳定身份）。所以同一人连发两条「好的」不会合并，而同一 OCR 行重复粘贴（截图序号相同）
   仍按原去重键合并。
6. 不能解析的行逐行进入 JSON 的 `rejected`，带 `line_no`、原因和最多 200 字原文；不会静默丢弃。
7. 重复粘贴按既有去重键 `(source_kind, group, platform_id)`：同主键只写首条、记入 `dropped`；
   同文不同主键标 `possible_duplicate` 保留。其中同文但发言人不同单列为
   `cross_sender_same_text`，不混进重复粘贴的 `possible_duplicates` 计数。
8. 缺口按类别聚合：无日期锚点整批一条（`kind=anchor_no_date`、`reason=anchor_without_date`），
   时间栏完全空一条（`kind=missing_time`、`reason=missing_time`），逐行明细在 `line_nos` /
   `items`，不按消息条数生成同质 gap。两条都带 `reason_parent=sent_time_unknown`：它是总类/
   兼容值；`coverage.py` / `evidence.py` 的 canonical 缺口原因仍只用 `sent_time_unknown`，
   语义未改。

## 二、字段映射与降级

| OCR 文本栏 | `qq_jsonl` / `Message.extra` | 语义 |
|---|---|---|
| 群名 | `group` / `chat_name`；`chat_id` 由群名派生 | 群名缺失只能由 `--chat` 补，不猜 |
| 发言人 | `sender_name`；`sender_id` 取 `uid=` 或由「群名+发言人」稳定派生 | 缺发言人 → `rejected`，不造身份 |
| 时间（完整日期） | `sent_at` = ISO 8601（平台时钟）；记录的 `timestamp` 同为它 | 能解析才写 |
| 时间（部分锚点） | `sent_at: null`、`time_anchor` = 原文、`time_anchor_note` = 「部分时间，仅作锚点」；`sent_time_unknown: true` | 原文是审计证据，不归一化、不推算日期；`warnings` 记一类 |
| 时间（留空 / `--:--`） | `sent_at: null`、`sent_time_unknown: true`、记录的 `timestamp: null`；`captured_at` 才是 relay/采集时钟 | relay 缺口记 `reason=missing_time`，`messages_on_day` 跳过该行；强承诺段被 `assert_honest` 拒绝 |
| 正文 | `text`、`content_hash` | 逐行保留 |
| `id=` / `uid=` / `screenshot_seq=` / `line_no=` | `platform_id` / `sender_id` / `screenshot_seq` / `ocr_line_no` | 去重键与身份的稳定性来源；无 `id=` 时派生键含粘贴行号，有截图序号则以它为准；`line_no=` 与派生 id 用途不同，并存 |
| `to=` 或正文里的 @ | `addressee=me` 仅当昵称与 `--owner-name` 完全一致；`to=` 指向别人记 `other`；其余 `none` | OCR 认错的 @ 不升级为点名，标 `addressee_ocr_degraded: true` 并降为 `none`；@ 整个丢了无法检测，只能保持 `none` |

**截图 captured 时间永不进 `sent_at`。** 无平台时钟的行在本地归档/排序需要一个坐标；relay 模式用
采集时钟、export 模式用落盘时刻，并用 `timestamp_is_capture_not_sent: true` 明确标记；写进
`qq_jsonl` 时该行的 `timestamp` 为 `null`，`canonical_fields()` 也尊重显式 `sent_at=null`，
不会拿 `Message.timestamp` 重新包装成发送时间。

## 三、调用方式

```bash
python wechat_summary.py relay --from-ocr \
  --file D:/safe-export/ocr-lines.txt \
  --out D:/safe-export/qq-ocr-20261128.jsonl \
  --owner-name fortuna --json
```

输出 JSON 给出 `counts.accepted_lines / written_messages / rejected_lines /
sent_time_unknown_lines / possible_duplicates / cross_sender_same_text / dropped_duplicates`、
`gaps`（`kind=anchor_no_date`/`missing_time`，`reason=anchor_without_date`/`missing_time`，
两者 `reason_parent=sent_time_unknown`）、`warnings`、逐行 `rejected`，以及 `dedupe_key`。`--out` 已存在直接拒绝覆盖，每批换新文件名。普通转贴不带 `--from-ocr` 时
行为不变（空时间仍按旧契约拒绝）。

## 四、给 Jack 的可直接引用说明

> OCR 侧只产出这种文本行：`群名 | 发言人 | 时间 | 正文 [ | id=... uid=... to=... screenshot_seq=...]`。
> 时间读不出就留空，绝不写截图 captured 时间；`HH:MM` / `MM-DD HH:MM` / `昨天 HH:MM` 只作锚点，原文进 `time_anchor`、`sent_at=null`，不推算日期；`--:--` 按缺失；发言人读不出就报错，不猜身份；无 `id=` 时派生键含行号/截图序号，两条字面相同的短消息不会合并。
> `line_no=` 即使有 `id=` 也存进 `extra.ocr_line_no`（物理位置 vs 派生 id）；`id=screen:<hash>` 跨截图会变，同一消息两次截图以 possible_duplicate 出现，需人工或按时间锚点归并，暂不改派生规则。
> 不实现 writer、不抓屏、不读聊天库、不发消息。统一入库走
> `wechat_summary.py relay --from-ocr`，由它映射成 `qq_jsonl` / `Message.extra`：
> 空时间 → `sent_at=null` + `missing_time` 缺口，部分时间锚点 → `anchor_without_date` 缺口（两者同属 `sent_time_unknown` 总类）；@ 认错 → `addressee_ocr_degraded`
> 且 `addressee=none`；不能解析的行带行号进 `rejected`；重复粘贴按
> `(source_kind, group, platform_id)` 去重。

## 五、合成测试

`tests/test_ocr_relay.py` 覆盖：时间缺失（含回落 `sent_time_unknown`、不被 captured_at 冒充、
经 `qq_jsonl` 往返仍为 null）、Jack 的 12 行合成夹具（`tests/fixtures/ocr-screenshot-real.txt`）、跨工具 3 行样本与 `ocr_line_no`、跨截图 id 的 possible_duplicate、部分时间原文锚点、`--:--` 占位、gap 按类聚合且成因 reason 可区分、同文不同发言人单列、发言人缺失、群名缺失、同名不同人、跨群同 ID、重复行、
OCR 认错/@丢失的 addressee 降级、无 `id=` 时相同正文不同行号拆成两条独立消息、同一 OCR 行重复粘贴仍合并、截图序号参与派生键、非 OCR 模式不变、CLI `--from-ocr` 端到端。
全部文本手写，无抓屏、无真实聊天数据。
