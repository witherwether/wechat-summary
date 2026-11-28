# 命令参考

入口：`python wechat_summary.py <子命令>`，等价于 `python -m wechat_summary <子命令>`。所有子命令都支持 `--config PATH` 和 `--json`。

## 退出码

| 码 | 含义 |
|---|---|
| 0 | 成功 |
| 2 | 部分成功（如 PNG 缺浏览器被跳过） |
| 1 | 失败；`--json` 时输出 `{"ok": false, "error": {"code", "message", "hint", "details"}}` |

## 子命令

| 命令 | 作用 | 主要参数 |
|---|---|---|
| `install` | 预检环境并把技能链接到 Agent 技能目录（codex：`~/.agents/skills`；claude：`~/.claude/skills`；with：`~/.bg-agent/config-with-app/skills`）。一句话安装用仓库根目录的 `install.ps1`，它拉取代码后调用本命令 | `--agent codex|claude|with|all|auto` `--force` |
| `setup` | 一键接入：装外部工具、找微信数据、取钥（需 `--extract-key`）、解密、写配置、体检；同时写入用户偏好并返回 `onboarding` 进度。`needs_user` 时退出码 2 | `--extract-key` `--key-wait` `--me-name` `--me-id` `--wechat-data` `--tool-dir` `--skip-decrypt` `--status` |
| `setup`（偏好） | 只写偏好，不重新解密（已接入时自动走快速路径） | `--group-set 名 --chats ...` `--remove-group-set 名` `--theme` `--format` `--schedule-skip` |
| `previews` | 用内置示例数据渲染全部主题，生成 `gallery.html` 供用户挑风格 | `--out` `--png` |
| `schedule add` | 注册 Windows 计划任务（任务计划程序 `\wechat-summary\` 目录） | `--name` `--group-set`/`--chats` `--period daily|weekly|monthly` `--time HH:MM` `--weekday` `--monthday 1..28` `--mode` `--runner codex|claude|stats` `--theme` `--format` `--dry-run` |
| `schedule list` / `remove` / `run` | 查看（含下次运行、上次结果、已覆盖到的时间）、删除、立即执行（自动补出错过的周期，已出过的跳过） | `--name`；`run` 另有 `--force`（重出最新一期）`--dry-run` |
| `doctor` | 数据源可读性、布局、覆盖范围、配置摘要（密钥脱敏）、接入进度 `onboarding` | `--source-dir` / `--source-json` / `--source-qq-jsonl` / `--source-qq-nt` / `--group-info` / `--account` |
| `refresh` | 执行配置中的外部解密命令刷新镜像 | — |
| `list-chats` | 列群：名称、ID、成员数、最近消息时间 | `--filter` `--limit` `--all-chats` |
| `prepare` | 取数、统计、生成素材包 | `--chats` `--group-set` `--period` `--date` `--since` `--until` `--mode` `--out-root` |
| `brief` | 生成 NOW/LATER 私聊情报简报；所有消息完整写入 JSON，Markdown 可限制 LATER 展开数 | `--chats` `--group-set` `--period` `--date` `--since` `--until` `--out` / `--out-root` `--later-limit` |
| `ask` | 离线用户命令（见下）；`today` / `mine` / `open` / `person` 四选一 | `--chats` `--group-set` `--date` `--since` `--until` `--all-time`（person）`--name`（person） |
| `validate` | 校验 semantic.json，生成 report.json | `--run` `--semantic` |
| `render` | 渲染 MD / HTML / PNG | `--run` `--theme` `--format` `--stats-only` |
| `list-themes` | 列出可用主题 | — |

`--chats` 和 `--theme`、`--format` 都可以重复或用逗号分隔。`--theme all` 渲染全部主题。

## 离线用户命令 `ask`

在记忆 / 分流 / 对话层之上提供四条离线回查命令，所有参数与其他子命令一致，`--json` 返回统一骨架：

| action | 中文名 | 行为 |
|---|---|---|
| `today` | 总结今天 | 全窗口消息按 NOW / LATER 分组；语音/图片/文件只列入 `gaps` |
| `mine` | 只看与我相关 | 只收 @负责人、回复负责人、私聊、受信任联系人明确请求；普通群聊不算 |
| `open` | 未完成事项 | 账本里 NOW 且未 completed 的项 + 未关闭/延期话题；已提醒（`delivered`）仍未完成者保留，`completed` 进 `closed_items` |
| `person` | 这个人之前怎么说 | 按姓名/ID 回查消息证据与记忆层结论；兴趣候选只进 `candidates`，跨群同人未确认不合并 |

```bash
python -m wechat_summary ask today --source-qq-jsonl examples/qq-neutral.jsonl \
  --chats "合成情报群" --date 2026-11-26 --json
python -m wechat_summary ask person --name 阿梨 --source-qq-jsonl examples/qq-neutral.jsonl \
  --chats "合成情报群" --all-time --json
```

`ask` 默认取配置时区的**今天**（与 `brief` 默认取昨天不同），`--date` 可指定日期，`--since/--until` 走自定义窗；`person` 另可用 `--all-time` 回查所选会话的全部可用消息。所有动作只读显式指定的数据源，不联网、不取钥、不登录、不监听实时事件；`mode` 恒为 `offline`，`not_a_live_feed` 恒为 `true`。`--name` 缺失时 person 动作返回退出码 1。

统一输出骨架含：`NOW` / `LATER` 双通道、`grouped` 按会话分组、每条消息的 `message_id` 与 `evidence` 原文索引（含发言人、`source` 采集方式、`quality`）、`confidence` / `uncertain`、`states`（`delivered` / `read` / `completed` / `pending` 分开，三者互不替代）、`gaps`、`open_items` / `closed_items`、`warnings` 与 `notes`。跨群人物关联只在 `offline_commands.person_links` 中 `confirmed_by_user: true` 时合并；兴趣候选取自 `offline_commands.interest_candidates`，标记 `auto_promoted: false`，不写入事实。完整偏好字段见 `config.offline-commands.example.yaml`。

## 时间窗

一律左闭右开 `[since, until)`，按配置 `timezone`（默认 Asia/Shanghai）。

| period | 不给 `--date` | 给 `--date D` |
|---|---|---|
| daily | 昨天 | D 当天 |
| weekly | 上一个完整自然周（`week_start` 默认周一） | D 所在周 |
| monthly | 上一个完整自然月 | D 所在月 |
| custom | 必须 `--since` + `--until` | — |

只要给了 `--since/--until`，就按 custom 处理。

## 输出目录

```text
<output.root>/<period>/<slug>_<集合名>_<HHMMSS>/
  run.json                 本轮元信息
  status.json              渲染/同步状态（render 后）
  index.html               separate 模式的索引页
  <report_key>/            merged 模式为 report/；separate 模式每群一个
    material.json          统计 + 精简消息 + 写作说明（Agent 读）
    material.md            同内容可读版
    material.part-N.json   消息过多时的分块
    evidence.json          证据原文索引（程序用）
    semantic.json          Agent 写
    report.json            校验后合成的渲染输入
    report.md              GFM Markdown
    report.<theme>.html    单文件 HTML，无外部资源
    report.<theme>.png     长图（可选）
```

每次运行新建目录，不覆盖历史。

`brief --json` 的 `brief_json` / `brief_md` 字段有意返回**文件路径字符串**而不是完整对象，避免大简报把 CLI 输出撑爆；要读内容请按路径打开文件（`--json` 同时给出 counts/coverage 等摘要）。

## 粘贴/导出转档（`relay`）

`python wechat_summary.py relay --file paste.txt --out out.jsonl [--chat 群名] [--source-kind relay|export] [--owner-name 昵称] [--from-ocr]`：从 `--file` 或 stdin 读文本，写 `qq_jsonl`；`--out` 已存在即拒绝。输出 JSON 给出 `accepted/rejected/possible_duplicates/dropped` 审计。`--from-ocr` 是截图 OCR 文本行的严格模式：时间栏可留空（`sent_at=null` + `sent_time_unknown`）、缺发言人按行拒绝、@ 认错就降级。完整示例见 `docs/qq-support.md`，OCR 契约见 `docs/ocr-relay-contract.md`。

## 数据源

| `source.type` | 说明 |
|---|---|
| `decrypted_dir` | 外部工具生成的明文 SQLite 镜像。自动识别 WeinanHu 布局（`<wxid>/db_storage/{contact,session,message}/`）和平铺布局（`contact.db` 与 `message_N.db` 同目录）；也可用 `source.paths` 显式指定 `contact` / `session` / `message_dir` 或 `messages` 列表 |
| `json` | 统一消息 JSON，见 `examples/group-messages.json`；可用 `python -m wechat_summary.export_json` 从任意数据源导出 |
| `qq_jsonl` | 用户导出/脱敏 QQ 中立 JSONL，支持群和私聊；格式见 `docs/qq-support.md` 和 `examples/qq-neutral.jsonl` |
| `qq_nt` | NTQQ **已解密明文**副本，`source.path` 指向 `nt_msg.db`，可选 `source.group_info_path`；只支持有限群消息，不含取钥/解密 |
| `qq_official_events` | 已导出的官方网关事件 JSON/JSONL（含 `GROUP_MESSAGE_CREATE`），离线读取并审计缺口；不联网、不核实权限，不代表实时全量覆盖 |

`brief` 与 `ask` 的 JSON 输出包含 `coverage` 段（每个 `coverage(group, day)` 项与缺口列表）。分母缺失恒为 `unknown`（不知道），full 来源显式零消息为 `n/a`（确实没有），不得按已收消息数估算；出稿前 `assert_honest` 会拒绝标题承诺高于段内最弱消息的结果。字段映射与口径见 `docs/qq-support.md`。

命令行可分别用 `--source-qq-jsonl PATH`、`--source-qq-nt PATH`、`--source-qq-official-events PATH` 和 `--group-info PATH` 临时覆盖配置。所有数据库都以 SQLite `mode=ro` 打开并设置 `PRAGMA query_only`。QQ 原始加密库和未识别字段会被拒绝，真实版本验证与官方 Bot 权限边界见 `docs/qq-support.md`。

## 新增主题

在 `themes/<name>/` 下放三个文件即可，不需要改代码：

- `theme.json`：`name`、`label`、`description`、`order`、`chart_style`（`clean` 或 `sketch`）、`palette`（图表配色）
- `template.html`：可 `{% include "head.html" %}`、`"footnote.html"`、`"evidence.html" with item`
- `style.css`：会和 `themes/_shared/base.css` 一起内联

模板语法：`{{ x.y | filter }}`（默认转义，`| raw` 不转义）、`{% if %}{% elif %}{% else %}{% endif %}`、`{% for a in xs %}{% else %}{% endfor %}`（`loop.index` / `loop.first` / `loop.last`）。可用过滤器：`pct hm md date num pad2 plus1 join upper length trunc60 first rest`。可用变量见 `wechat_summary/render.py` 的 `build_view`。

渲染时会拦截 `<script src>`、`<img src>`、`<link href>`、CSS `url()` 等外部资源引用。
