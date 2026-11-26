# 示例（全部为虚构数据）

| 文件 | 说明 |
|---|---|
| `group-messages.json` | 统一消息 JSON：2 个虚构群、2026-10-19 至 10-23 共 35 条消息，含引用、链接、文件、zstd 长消息、系统消息、撤回、同名消歧、提示注入测试句 |
| `semantic.weekly.json` | 针对上面数据的周报语义稿示例（模拟 Agent 输出），可直接通过 `validate` |
| `qq-neutral.jsonl` | QQ 用户导出/脱敏中立格式，含群、私聊和不同证据字段 |
| `qq-official-events.jsonl` | 虚构的官方网关事件导出：`GROUP_MESSAGE_CREATE` / `GROUP_AT_MESSAGE_CREATE`、跨群同消息 ID、同名不同人、重复/补采事件、断线缺口、字段缺失降级 |

生成同样数据的明文镜像（WeinanHu 目录布局）：

```bash
python -m wechat_summary.demo_data ./demo-mirror
```

用 JSON 跑通全流程：

```bash
python wechat_summary.py prepare --source-json examples/group-messages.json \
  --chats "独立开发者交流群,周末徒步小队" --period weekly --date 2026-10-21 --out-root ./out
python wechat_summary.py validate --run <run_dir> --semantic examples/semantic.weekly.json
python wechat_summary.py render --run <run_dir> --theme all --format md,html,png
```

示例语义稿里有 `for_me`，需要在配置里设置 `me.names: [阿栗]`（或 `me.ids: [wxid_demo_self]`），否则校验会提示“未配置我的身份”。

官方事件导出示例（离线，不连接 QQ）：

```bash
python wechat_summary.py doctor --source-qq-official-events examples/qq-official-events.jsonl --json
python wechat_summary.py brief --source-qq-official-events examples/qq-official-events.jsonl \
  --chats "合成项目群 A" --period daily --date 2026-11-26 --out ./out/qq-official-brief
```
